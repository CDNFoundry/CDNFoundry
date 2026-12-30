"""`cdnfoundry-fleet node ...`: add, remove and re-role a node while traffic and the control plane keep running.

Each change runs its plan from `node_lifecycle` step by step and stops at the first failure. It activates a target before it
drains a source: a new PoP is enrolled with its endpoint withdrawn and released only once it has acknowledged its domains, and a
PoP leaves DNS, and stays serving for the TTL of the routing records, before anything on it stops. The control plane side runs
through `cdnf:edges:lifecycle` on a control node; the host side is the same Fleet actions as the rest of Fleet. A failed step
restores the inventory from before the change, activates it again, and puts the PoP back into DNS when it was serving before.
"""
from __future__ import annotations

import copy
import datetime as dt
import ipaddress
import time
from pathlib import Path
from typing import Any, Callable

from . import application, node_lifecycle as plans
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now
from . import management
from .management import NAMESERVER_LABELS, nameserver_holders
from .object_store import LifecyclePlan

COMPOSE = "docker compose --env-file .env.prod"
READY_SECONDS = 1800
PUBLISH_SECONDS = 900
DNS_SECONDS = 1800
# Requests an application node accepted before it left the gateway finish within the web server's read timeout.
APPLICATION_DRAIN_SECONDS = 60
POLL_SECONDS = 10
# Extra time after the routing TTL before a drained PoP stops, for resolvers that count the TTL from a late answer.
DRAIN_GRACE_SECONDS = 30
# A hub this many entries behind the newest segment still holds the log: one segment is at most 1,000 entries.
HUB_LAG_ENTRIES = 1000

# Services that only one of the two profiles of a dns-edge host runs. Read from the host's own Compose file, so a role
# change stops exactly what the new role no longer runs and keeps the shared services (Vector, the node exporter).
ONLY_IN_PROFILE = (
    "{compose} --profile {drop} config --services | sort > /tmp/cdnf-role-drop && "
    "{compose} --profile {keep} config --services | sort > /tmp/cdnf-role-keep && "
    "comm -23 /tmp/cdnf-role-drop /tmp/cdnf-role-keep | xargs -r {compose} --profile '*' stop; "
    "status=$?; rm -f /tmp/cdnf-role-drop /tmp/cdnf-role-keep; exit $status"
)


def serial(answer: str) -> int | None:
    """The serial of `dig +short SOA` output: `ns1.example. hostmaster.example. 2026122001 3600 600 604800 300`."""
    fields = answer.split()
    return int(fields[2]) if len(fields) >= 7 and fields[2].isdigit() else None


class NodeLifecycleOps:
    def __init__(self, engine: Any, *, say: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.monotonic, clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)) -> None:
        self.e, self.say, self.sleep, self.now, self.clock = engine, say, sleep, now, clock

    @property
    def store(self) -> Any:
        return self.e.store

    @property
    def journal(self) -> Path:
        return Path(self.e.work) / "node-change.json"

    def last_change(self) -> dict[str, Any] | None:
        return load_json(self.journal) if self.journal.exists() else None

    # -- plans -------------------------------------------------------------------------------------------

    def plan(self, action: str, name: str, role: str | None = None) -> LifecyclePlan:
        state = self.store.load()
        journal = self.last_change()
        if action == "add":
            return plans.plan_add(state, name, installed=self.e.installed(), journal=journal)
        if action == "remove":
            return plans.plan_remove(state, name, journal=journal, now=self.clock())
        if action == "change-role":
            if not role:
                raise ValidationError("change-role needs --role, the role the node gets")
            return plans.plan_role(state, name, role, journal=journal, now=self.clock())
        raise ValidationError(f"Unknown change: {action}")

    def _require(self, plan: LifecyclePlan) -> None:
        if plan.refusal:
            raise ValidationError(plan.refusal)
        if self.e.held_rollout():
            raise ValidationError("A rollout in waves is held; resume it or roll it back before a node change")

    def _require_no_delegation(self, name: str) -> None:
        """Refuse to stop the DNS of a node that a platform nameserver or a customer nameserver pair points at.

        Fleet keeps only ns1 and ns2 in its inventory; the customer pairs live in the control plane, so it asks there.
        It refuses when it cannot ask: guessing would risk every domain delegated to that pair.
        """
        node = self.store.load()["nodes"][name]
        mine = {a for a in (node.get("public_ipv4"), node.get("public_ipv6")) if a}
        try:
            answer = self.e.nameserver_addresses()
        except FleetError as exc:
            raise ValidationError(f"Fleet could not read the nameserver addresses from the control plane, so it does not stop the DNS of {name}: {exc}") from exc
        if not answer.get("ok"):
            raise ValidationError(f"The control plane did not list the nameserver addresses, so Fleet does not stop the DNS of {name}")
        recorded = management.shared_addresses(self.store.load())
        used: set[str] = set()
        unrecorded: set[str] = set()
        for entry in answer.get("nameservers", []):
            overlap = mine & set(entry.get("addresses", []))
            if not overlap:
                continue
            if not entry.get("shared"):
                used.add(f"{entry['hostname']} ({entry['use']})")
                continue
            # plan_remove already counted the other nodes Fleet records for an anycast address. An address marked Anycast that
            # Fleet has no record of this node serving is refused: Fleet cannot tell who else answers it.
            unrecorded |= {address for address in overlap if name not in recorded.get(address, [])}
        if unrecorded and not used:
            first = sorted(unrecorded)[0]
            raise ValidationError(f"{', '.join(sorted(unrecorded))} is marked Anycast in the System DNS identity, but Fleet has no record that {name} is one of the DNS nodes "
                                  f"that serve it. Record them with `node nameservers --address {first} --nodes ...`, then remove {name}")
        used = sorted(used)
        if used:
            raise ValidationError(f"{', '.join(used)} point(s) at {name}. Move them to another DNS node under System DNS identity "
                                  f"and at the registrar, wait for the glue TTL, then remove {name}")

    # -- control plane -----------------------------------------------------------------------------------

    def control(self, action: str, name: str) -> dict[str, Any]:
        answer = self.e.edge_lifecycle(action, name)
        if not answer.get("ok"):
            raise FleetError(f"The control plane refused {action} {name}: {answer.get('message') or answer.get('error')}")
        return answer

    def _wait(self, label: str, seconds: int, condition: Callable[[], bool]) -> None:
        deadline = self.now() + seconds
        while True:
            try:
                if condition():
                    return
            except FleetError as exc:  # a control node or host that does not answer yet is retried until the deadline
                self.say(f"  still waiting for {label}: {exc}")
            if self.now() >= deadline:
                raise FleetError(f"Timed out after {seconds}s waiting for {label}")
            self.sleep(POLL_SECONDS)

    def _edge_ready(self, name: str, *, dns: bool) -> bool:
        status = self.control("status", name)
        ready = (status["registered"] and status["heartbeat_fresh"] and status["cells_ready"] >= 1 and status["domains_pending"] == 0)
        if ready and dns:
            report = status.get("dns") or {}
            ready = bool(report) and report.get("cursor") == report.get("latest") and int(report.get("pending") or 0) == 0 and not report.get("error")
        return bool(ready)

    def _published(self, name: str) -> bool:
        status = self.control("status", name)
        unicast = [e for e in status["endpoints"] if not e["anycast"]]
        return bool(status["routing"]["published"] and all(e["published"] for e in unicast))

    def _unpublished(self, name: str) -> dict[str, Any] | None:
        status = self.control("status", name)
        if status["routing"]["published"] and not any(e["published"] for e in status["endpoints"] if not e["anycast"]):
            return status
        return None

    def _drain(self, name: str, drain_seconds: int | None) -> None:
        status = self.control("status", name)
        if any(e["anycast"] and not e["withdrawn"] for e in status["endpoints"]):
            self.say(f"  {name} takes part in a Simple Anycast pool: CDNFoundry does not move BGP routes, so withdraw its route at your network before this step")
        self.control("drain", name)
        seen: list[dict[str, Any]] = []

        def gone() -> bool:
            status = self._unpublished(name)
            if status is not None:
                seen.append(status)
            return status is not None

        self._wait(f"DNS to stop publishing {name}", PUBLISH_SECONDS, gone)
        window = max(int(seen[-1]["routing"]["ttl_seconds"]), drain_seconds or 0) + DRAIN_GRACE_SECONDS
        self.say(f"  waiting {window}s for resolvers to let the cached answer expire; {name} keeps serving meanwhile")
        self.sleep(window)

    # -- host side ---------------------------------------------------------------------------------------

    def _dns_converged(self, name: str) -> bool:
        """The node answers the platform zone with the serial a serving DNS node answers."""
        state = self.store.load()
        zone = state["global"]["platform_domain"]
        references = [n for n in plans._enabled(state, plans.DNS_ROLES, without=name)]
        if not references:
            return serial(self.e.run_on(name, f"dig @127.0.0.1 +short +time=3 +tries=1 SOA {zone}")) is not None
        reference = state["nodes"][references[0]]["public_ipv4"]
        theirs = serial(self.e.run_on(name, f"dig @{reference} +short +time=3 +tries=1 SOA {zone}"))
        ours = serial(self.e.run_on(name, f"dig @127.0.0.1 +short +time=3 +tries=1 SOA {zone}"))
        return theirs is not None and ours == theirs

    def _stop_profile_only(self, name: str, drop: str, keep: str) -> None:
        self.e.run_on(name, ONLY_IN_PROFILE.format(compose=COMPOSE, drop=drop, keep=keep))

    def _activate(self, label: str) -> None:
        self.say(f"  activating: {label}")
        # A node change enrolls a zone agent itself, when the name is free in the control plane (and only then).
        outcome = self.e.apply_config(log=self.say, dns_agents=False)
        if outcome is not None and not getattr(outcome, "ok", True):
            raise FleetError(f"Activation failed at {getattr(outcome, 'failed', None)}: {getattr(outcome, 'detail', '')}")

    def _pin_nameservers(self) -> None:
        """Record which node holds ns1 and ns2 before the set of DNS nodes changes, so the change cannot move them."""
        state = self.store.load()
        if state["global"].get("nameservers"):
            return
        holders = nameserver_holders(state)
        if set(holders) == set(NAMESERVER_LABELS):
            with self.store.transaction() as candidate:
                candidate["global"]["nameservers"] = dict(holders)

    # -- journal and rollback ----------------------------------------------------------------------------

    def _begin(self, action: str, name: str, **extra: Any) -> None:
        atomic_json(self.journal, {"action": action, "node": name, "started_at": utc_now(), "status": "running", "undo": [], **extra}, 0o600)

    def _keep_inventory(self) -> None:
        """Remember the inventory just before the change edits it. Steps before this one (an enrollment) stay as they are."""
        record = load_json(self.journal)
        if "snapshot" not in record:
            record["snapshot"] = copy.deepcopy(self.store.load())
            atomic_json(self.journal, record, 0o600)

    def _undo(self, step: str) -> None:
        record = load_json(self.journal)
        record["undo"].append(step)
        atomic_json(self.journal, record, 0o600)

    def _finish(self, status: str) -> None:
        if self.journal.exists():
            record = load_json(self.journal)
            record.update({"status": status, "finished_at": utc_now()})
            if status in {"done", "rolled-back"}:
                record.pop("snapshot", None)
                record["undo"] = []
            atomic_json(self.journal, record, 0o600)

    def rollback(self) -> dict[str, Any]:
        """Undo the last change: restart what it stopped, restore the inventory, activate it, and put a drained PoP back into DNS."""
        record = self.last_change()
        if not record or record.get("status") not in plans.UNFINISHED:
            raise ValidationError("There is no unfinished node change to roll back")
        name = record["node"]
        self.say(f"rolling back {record['action']} {name}")
        undo = list(record.get("undo", []))
        if record.get("snapshot"):
            if "agent" in undo:
                # The DNS node's row is already gone, so its identity is not restored: it is enrolled again below.
                record["snapshot"]["nodes"][name].get("extra_env", {}).pop("EDGE_ID", None)
            self.store.restore(record["snapshot"])
            self._activate("the inventory from before the change")
        if "stop" in undo:
            # The node was installed by the failed change: its workers must not keep taking jobs.
            self.e.run_on(name, "./stop.sh")
        if "start" in undo:
            self.e.run_on(name, "./start.sh")
        if "undrain" in undo:
            self.control("undrain", name)
        if "drain" in undo:
            self.control("drain", name)
        if "agent" in undo:
            self.control("retire", name)  # the drained PoP row, if the change got as far as enrolling it
            if self.e.enroll_dns_nodes(self.say):
                self._activate(f"the zone agent on {name}")
        self._finish("rolled-back")
        return {"rolled_back": record["action"], "node": name}

    def _guard(self, action: str, name: str, body: Callable[[], dict[str, Any]], **extra: Any) -> dict[str, Any]:
        self._begin(action, name, **extra)
        try:
            result = body()
        except Exception as exc:
            self.say(f"{action} {name} failed: {exc}")
            try:
                self.rollback()
            except Exception as again:
                self._finish("failed")
                raise FleetError(f"{action} {name} failed ({exc}) and the rollback did not finish ({again}). Fix the cause, then run `node rollback`") from exc
            raise FleetError(f"{action} {name} failed ({exc}); the previous state is active again") from exc
        self._finish("done")
        return result

    # -- add ---------------------------------------------------------------------------------------------

    def add(self, name: str, *, country: str | None = None, continent: str | None = None) -> dict[str, Any]:
        plan = self.plan("add", name)
        role = self.store.load()["nodes"][name]["role"]
        if role == "object-store":
            return self.e.object_store_ops().add(name)
        self._require(plan)
        if role == application.ROLE:
            return self._add_application(name, len(plan.steps))
        if role in plans.EDGE_ROLES and not (country and continent):
            raise ValidationError("A PoP needs its country and continent codes (they place it in Geo-DNS): pass --country and --continent")

        def body() -> dict[str, Any]:
            if role in plans.DNS_ROLES:
                self._pin_nameservers()
            self.say(f"1/{len(plan.steps)} installing {name}")
            outcome = self.e.bootstrap(name, country=country, continent=continent, log=self.say, withdrawn=role in plans.EDGE_ROLES)
            if not getattr(outcome, "ok", True):
                raise FleetError(f"Installing {name} stopped at {outcome.failed}: {outcome.detail}")
            if role in plans.EDGE_ROLES:
                # From here a failure takes the new PoP out of DNS again; it is not published yet, so nothing is lost.
                self._undo("drain")
                self._wait(f"{name} to acknowledge its domains", READY_SECONDS, lambda: self._edge_ready(name, dns=role == "dns-edge"))
                self.control("release", name)
                self._wait(f"DNS to publish {name}", PUBLISH_SECONDS, lambda: self._published(name))
            elif role == "dns":
                self._wait(f"{name} to hold the platform zone", DNS_SECONDS, lambda: self._dns_converged(name))
            elif role == "hub":
                self._wait(f"{name} to hold the change log", READY_SECONDS, lambda: self._hub_ready(name))
                self._keep_inventory()
                self.store.update_node(self.store.load(), name, {"draining": False})
                self._activate(f"{name} in the edges' hub lists")
            else:
                self._activate("the other nodes")
            return {"added": name, "role": role}

        return self._guard("add", name, body)

    def _hub_ready(self, name: str) -> bool:
        status = self.control("status", name)
        log = status["change_log"]
        return status["registered"] and log["verified_sequence"] is not None and log["head_sequence"] - log["verified_sequence"] <= HUB_LAG_ENTRIES

    # -- application nodes -------------------------------------------------------------------------------

    def _web_answers(self, host: str, url: str) -> bool:
        self.e.run_on(host, f"curl -fsS --max-time 5 -o /dev/null {url}/api/health")
        return True

    def _set_clustered(self, value: bool) -> None:
        with self.store.transaction() as candidate:
            candidate["features"]["application"] = {"cluster": value}

    def _add_application(self, name: str, total: int) -> dict[str, Any]:
        state = self.store.load()
        control = application.control_node(state)
        url = f"http://{application.bracketed(application.address(state['nodes'][name]))}:{application.WEB_PORT}"
        local = f"http://127.0.0.1:{application.WEB_PORT}"

        def body() -> dict[str, Any]:
            self._keep_inventory()
            self.say(f"1/{total} opening the application listeners on {control['name']}")
            self._activate("the application listeners")
            self._undo("stop")
            self.say(f"2/{total} installing {name}")
            outcome = self.e.bootstrap(name, country=None, continent=None, log=self.say, withdrawn=False)
            if not getattr(outcome, "ok", True):
                raise FleetError(f"Installing {name} stopped at {outcome.failed}: {outcome.detail}")
            self._wait(f"{name} to answer its health check", READY_SECONDS, lambda: self._web_answers(control["name"], url))
            with self.store.transaction() as candidate:
                # A node of the same name may have been left behind by a promotion; this one was just installed.
                if candidate.get("ha", {}).get("application_pending"):
                    candidate["ha"]["application_pending"] = [n for n in candidate["ha"]["application_pending"] if n != name]
            self.store.update_node(self.store.load(), name, {"draining": False})
            self._activate(f"{name} behind the gateway")
            if not application.clustered(self.store.load()):
                self._set_clustered(True)
                self._activate("one elected scheduler across the nodes")
                self._wait(f"{control['name']} to answer its health check", READY_SECONDS, lambda: self._web_answers(control["name"], local))
            return {"added": name, "role": application.ROLE}

        return self._guard("add", name, body)

    def _remove_application(self, name: str, drain_seconds: int | None) -> dict[str, Any]:
        control = application.control_node(self.store.load())["name"]
        local = f"http://127.0.0.1:{application.WEB_PORT}"
        try:
            self._web_answers(control, local)
        except FleetError as exc:
            raise ValidationError(f"{control} does not answer its health check, so {name} stays: removing it could leave nothing serving the panels and the API ({exc})") from exc

        def body() -> dict[str, Any]:
            self._keep_inventory()
            last = not [n for n in application.nodes(self.store.load()) if n["name"] != name]
            if last and application.clustered(self.store.load()):
                self._set_clustered(False)
                self._activate(f"a single scheduler on {control}")
                self._wait(f"{control} to answer its health check", READY_SECONDS, lambda: self._web_answers(control, local))
            self.store.update_node(self.store.load(), name, {"draining": True})
            self._activate(f"the gateway without {name}")
            self.sleep(max(drain_seconds or 0, APPLICATION_DRAIN_SECONDS))
            self.say(f"stopping the services on {name}")
            self._undo("start")
            self.e.run_on(name, "./stop.sh")
            if last:
                # The next bundle no longer names the service, so it is removed while the current one still does.
                self.e.run_on(control, f"{COMPOSE} --profile application-listeners rm -sf application-listeners")
            self.say(f"removing {name} from the inventory")
            self.store.remove_node(self.store.load(), name)
            self._activate(f"the other nodes without {name}")
            self.e.forget_installed(name)
            return {"removed": name, "next": f"{name} is stopped with its volumes kept; wipe the host before you reuse it"}

        return self._guard("remove", name, body)

    # -- remove ------------------------------------------------------------------------------------------

    def remove(self, name: str, *, drain_seconds: int | None = None) -> dict[str, Any]:
        plan = self.plan("remove", name)
        role = self.store.load()["nodes"][name]["role"]
        if role == "object-store":
            return self.e.object_store_ops().remove(name)
        self._require(plan)
        if role == application.ROLE:
            return self._remove_application(name, drain_seconds)
        if role in plans.DNS_ROLES:
            self._require_no_delegation(name)
        # A DNS node that runs the zone agent has a row of its own in the control plane, like a hub.
        enrolled = role in plans.EDGE_ROLES or role == "hub" or (role == "dns" and bool(self.store.load()["nodes"][name].get("extra_env", {}).get("EDGE_ID")))

        def body() -> dict[str, Any]:
            self._keep_inventory()
            if role in plans.DNS_ROLES:
                self._pin_nameservers()
            if role in plans.EDGE_ROLES:
                self.say(f"draining {name}")
                self._undo("undrain")
                self._drain(name, drain_seconds)
            if role == "hub":
                self.store.update_node(self.store.load(), name, {"draining": True})
                self._activate(f"the edges' hub lists without {name}")
                self.sleep(int(self.control("status", name).get("heartbeat_fresh_seconds", 30)))
            self.say(f"stopping the services on {name}")
            self._undo("start")
            self.e.run_on(name, "./stop.sh")
            self.say(f"removing {name} from the inventory")
            self.store.remove_node(self.store.load(), name)
            self._activate(f"the other nodes without {name}")
            if enrolled:
                # Retiring deletes the host's row; there is no way back from here, so it is the last step.
                self.control("retire", name)
            self.e.forget_installed(name)
            return {"removed": name, "next": f"{name} is stopped with its volumes kept; wipe the host before you reuse it"}

        return self._guard("remove", name, body)

    # -- role change -------------------------------------------------------------------------------------

    def change_role(self, name: str, role: str, *, country: str | None = None, continent: str | None = None, drain_seconds: int | None = None) -> dict[str, Any]:
        plan = self.plan("change-role", name, role)
        self._require(plan)
        current = self.store.load()["nodes"][name]["role"]
        if current in plans.DNS_ROLES and role not in plans.DNS_ROLES:
            self._require_no_delegation(name)
        becomes_edge = role in plans.EDGE_ROLES and current not in plans.EDGE_ROLES
        if becomes_edge and not (country and continent):
            raise ValidationError("A PoP needs its country and continent codes (they place it in Geo-DNS): pass --country and --continent")

        def body() -> dict[str, Any]:
            self._keep_inventory()
            self._pin_nameservers()
            if current in plans.EDGE_ROLES:
                self._undo("undrain")
                self._drain(name, drain_seconds)
            changes: dict[str, Any] = {"role": role}
            # A dns host that becomes a PoP gives up its DNS node row first: one name holds one identity.
            agent_row = current == "dns" and bool(self.store.load()["nodes"][name].get("extra_env", {}).get("EDGE_ID"))
            if agent_row:
                self._undo("agent")
                self.control("retire", name)
            if agent_row or current in plans.EDGE_ROLES and role not in plans.EDGE_ROLES:
                extra = dict(self.store.load()["nodes"][name].get("extra_env", {}))
                extra.pop("EDGE_ID", None)
                changes["extra_env"] = extra
            self.store.update_node(self.store.load(), name, changes)
            if becomes_edge:
                ok, detail = self.e.enroll(name, country=country, continent=continent, withdrawn=True)
                if not ok:
                    raise FleetError(f"Enrolling {name} failed: {detail}")
                self._undo("drain")
            # The new bundle starts what the new role adds; what it drops is stopped here, from the bundle still on the host.
            if current == "dns-edge":
                self._undo("start")
                self._stop_profile_only(name, drop="dns" if role == "edge" else "edge", keep="edge" if role == "edge" else "dns")
            self._activate(f"{name} as {role}")
            if role in plans.EDGE_ROLES:
                self._wait(f"{name} to acknowledge its domains", READY_SECONDS, lambda: self._edge_ready(name, dns=role == "dns-edge"))
                self.control("undrain" if current in plans.EDGE_ROLES else "release", name)
                self._wait(f"DNS to publish {name}", PUBLISH_SECONDS, lambda: self._published(name))
            else:
                self.control("retire", name)
                if self.e.enroll_dns_nodes(self.say):
                    self._activate(f"the zone agent on {name}")
                self._wait(f"{name} to hold the platform zone", DNS_SECONDS, lambda: self._dns_converged(name))
            return {"changed": name, "from": current, "to": role}

        return self._guard("change-role", name, body, role=role)

    # -- nameservers -------------------------------------------------------------------------------------

    def set_nameservers(self, ns1: str, ns2: str, *, check: Callable[[str, list[str]], tuple[bool, str]]) -> dict[str, Any]:
        """Record that the operator moved ns1 or ns2 to another DNS node at the registrar and in the System DNS identity.

        Fleet checks that the public resolver already returns the new node's addresses. A node that stops holding a name is
        recorded with the time, and the node lifecycle refuses to remove it until resolvers can no longer hold its glue.
        """
        state = self.store.load()
        platform = state["global"]["platform_domain"]
        before = nameserver_holders(state)
        wanted = {"ns1": ns1, "ns2": ns2}
        for label, holder in wanted.items():
            node = state["nodes"].get(holder)
            if node is None or node["role"] not in plans.DNS_ROLES or not node.get("enabled", True):
                raise ValidationError(f"{holder} is not an enabled DNS node")
            if before.get(label) != holder:
                addresses = [a for a in (node.get("public_ipv4"), node.get("public_ipv6")) if a]
                ok, detail = check(f"{label}.{platform}", addresses)
                if not ok:
                    raise ValidationError(f"{label}.{platform} does not point at {holder} yet ({detail}). Change the glue at your registrar "
                                          "and the nameserver address under System DNS identity in the admin panel first")
        released = dict(state["global"].get("nameserver_released") or {})
        for holder in set(before.values()) - set(wanted.values()):
            released[holder] = utc_now()
        for holder in wanted.values():
            released.pop(holder, None)
        with self.store.transaction() as candidate:
            candidate["global"]["nameservers"] = wanted
            candidate["global"]["nameserver_released"] = released
        return {"nameservers": wanted, "released": sorted(set(before.values()) - set(wanted.values()))}

    def set_shared_address(self, address: str, nodes: list[str] | None, *, forget: bool = False) -> dict[str, Any]:
        """Record which DNS nodes announce an anycast nameserver address, or forget the address.

        The address must be marked Anycast in the System DNS identity, so the control plane and Fleet agree. Fleet records
        what the operator says; it does not announce or withdraw any route.
        """
        try:
            canonical = str(ipaddress.ip_address(address))
        except ValueError as exc:
            raise ValidationError(f"{address!r} is not an IP address") from exc
        try:
            answer = self.e.nameserver_addresses()
        except FleetError as exc:
            raise ValidationError(f"Fleet could not read the nameserver addresses from the control plane: {exc}") from exc
        if not answer.get("ok"):
            raise ValidationError("The control plane did not list the nameserver addresses")
        entries = [entry for entry in answer.get("nameservers", [])
                   if canonical in {str(ipaddress.ip_address(a)) for a in entry.get("addresses", [])}]
        if forget:
            if any(entry.get("shared") for entry in entries):
                raise ValidationError(f"{canonical} is still marked Anycast in the System DNS identity. Take it out of the identity first")
            with self.store.transaction() as candidate:
                recorded = dict(candidate["global"].get("shared_addresses") or {})
                if recorded.pop(canonical, None) is None:
                    raise ValidationError(f"Fleet has no record for the anycast address {canonical}")
                candidate["global"]["shared_addresses"] = recorded
            return {"forgot": canonical}
        if not any(entry.get("shared") for entry in entries):
            raise ValidationError(f"{canonical} is not marked Anycast in the System DNS identity. Set its routing to Anycast in the admin panel first")
        chosen = sorted(set(nodes or []))
        if len(chosen) < 2:
            raise ValidationError("An anycast address is served by at least two DNS nodes: pass them as --nodes a,b")
        state = self.store.load()
        for name in chosen:
            spec = state["nodes"].get(name)
            if spec is None or spec["role"] not in plans.DNS_ROLES or not spec.get("enabled", True):
                raise ValidationError(f"{name} is not an enabled DNS node")
        with self.store.transaction() as candidate:
            recorded = dict(candidate["global"].get("shared_addresses") or {})
            recorded[canonical] = chosen
            candidate["global"]["shared_addresses"] = recorded
        return {"shared_address": canonical, "nodes": chosen}

    def status(self, name: str) -> dict[str, Any]:
        state = self.store.load()
        node = state["nodes"].get(name)
        if node is None:
            raise ValidationError(f"Unknown node: {name}")
        result: dict[str, Any] = {"node": name, "role": node["role"], "installed": name in self.e.installed(),
                                  "nameservers": [label for label, holder in nameserver_holders(state).items() if holder == name],
                                  "shared_addresses": management.shared_addresses_of(state, name),
                                  "glue_wait_seconds": plans.glue_wait_left(state, name, self.clock())}
        if node["role"] in plans.EDGE_ROLES or node["role"] == "hub":
            answer = self.e.edge_lifecycle("status", name)
            result["control_plane"] = answer if answer.get("ok") else {"error": answer.get("message") or answer.get("error")}
        last = self.last_change()
        if last:
            result["last_change"] = {k: last[k] for k in ("action", "node", "status", "started_at", "finished_at") if k in last}
        return result
