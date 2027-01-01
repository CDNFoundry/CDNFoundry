"""The private network on the hosts: read them, prove paths, install WireGuard, check it, switch, rotate, and undo.

The order of a change is fixed. The new path is brought up next to the old one and checked; only then is the inventory
written and the services moved; only then are peers that are no longer needed removed. A failure returns to the earlier
configuration, and an interrupted change is finished by `apply` or undone by `rollback`.
"""
from __future__ import annotations

import copy
import itertools
import json
import secrets
import shlex
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from . import actions, application, clickhouse_cluster, database_cluster, ha, hub_telemetry, network, peer_cache
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now
from .ssh import SshError, Target

HOST_DIRECTORY = "/etc/cdnfoundry/network"
HOST_SCRIPT = Path(__file__).with_name("network_host.py")
PREPARE_SCRIPT = Path(__file__).with_name("network-prepare.sh")
PARALLEL = 8
# A handshake happens at least every two minutes while the persistent keepalive runs.
STALE_HANDSHAKE = 180
# A handshake that was just lost is retried after five seconds, so a new tunnel gets several attempts.
TUNNEL_CHECK_SECONDS = 20
STATUS_FILE = "deploy/network-status.json"  # under a sealed directory, so the vault keeps it


def _proof_port() -> int:
    """A port for one proof listener, away from the ports the roles and the tunnel use."""
    return 20000 + secrets.randbelow(20000)


class NetworkOps:
    def __init__(self, engine: Any, *, say: Callable[[str], None] | None = None, targets: dict[str, Target] | None = None) -> None:
        self.e, self.say = engine, say or engine.say
        self.extra_targets = targets or {}
        self._installed: set[str] = set()

    # -- the hosts --------------------------------------------------------------------------------------
    def _target(self, state: dict[str, Any], name: str) -> Target:
        target = self.extra_targets.get(name) or self.e.targets(state).get(name)
        if target is None:
            raise ValidationError(f"No SSH access is stored for {name}; run node-ssh first")
        return target

    def _run(self, state: dict[str, Any], name: str, command: str, *, stdin: bytes | None = None, timeout: int = 120) -> str:
        return self.e.transport.run(self._target(state, name), command, stdin=stdin, check=True, timeout=timeout).stdout

    def _install(self, state: dict[str, Any], name: str) -> None:
        if name not in self._installed:
            self._run(state, name, f"umask 077 && mkdir -p {HOST_DIRECTORY} && cat > {HOST_DIRECTORY}/host.py", stdin=HOST_SCRIPT.read_bytes())
            self._installed.add(name)

    def _host(self, state: dict[str, Any], name: str, *arguments: Any, stdin: bytes | None = None) -> str:
        self._install(state, name)
        return self._run(state, name, f"python3 {HOST_DIRECTORY}/host.py " + " ".join(shlex.quote(str(a)) for a in arguments), stdin=stdin)

    def _serve(self, state: dict[str, Any], name: str, address: str, port: int, token: str) -> None:
        self._install(state, name)
        self._run(state, name, f"nohup python3 {HOST_DIRECTORY}/host.py serve {shlex.quote(address)} {port} {token} 30 >/dev/null 2>&1 </dev/null &")

    def _answers(self, state: dict[str, Any], source: str, source_address: str, target: str, target_address: str, port: int, token: str,
                 seconds: int = 6) -> bool:
        """Whether `target` itself answers `source` over these two addresses."""
        try:
            self._serve(state, target, target_address, port, token)
            self._host(state, source, "check", source_address, target_address, port, token, seconds)
            return True
        except SshError:
            return False

    def facts(self, state: dict[str, Any], names: list[str]) -> dict[str, dict[str, Any]]:
        for name in names:
            self._target(state, name)
        with ThreadPoolExecutor(PARALLEL) as pool:
            return dict(zip(names, pool.map(lambda name: json.loads(self._host(state, name, "facts").splitlines()[-1]), names)))

    def prove(self, state: dict[str, Any], facts: dict[str, dict[str, Any]]) -> dict[str, tuple[str, str, bool]]:
        """For every pair, the first private addresses over which each host answered the other with a token only it was given."""
        proofs: dict[str, tuple[str, str, bool]] = {}
        for name in network.wanted(state):
            a, b = name.split("|")
            given = {a: network.entered(state, a, b), b: network.entered(state, b, a)}
            if all(given.values()):
                continue
            sides = {node: [(given[node], False)] if given[node] else network.candidates(facts[node]) for node in (a, b)}
            pairs = [(x, y) for x, y in itertools.product(sides[a], sides[b]) if (":" in x[0]) == (":" in y[0])]
            for (first, manual_a), (second, manual_b) in pairs[:8]:
                port = _proof_port()
                if (self._answers(state, a, first, b, second, port, secrets.token_hex(16))
                        and self._answers(state, b, second, a, first, port, secrets.token_hex(16))):
                    proofs[name] = (first, second, manual_a or manual_b)
                    break
            self.say(f"{a} <-> {b}: " + ("private path proven" if name in proofs else "no private path answered"))
        return proofs

    # -- plan -------------------------------------------------------------------------------------------
    def _with_settings(self, state: dict[str, Any], range4: str | None, range6: str | None, port: int | None, encrypt: bool | None = None) -> dict[str, Any]:
        candidate = copy.deepcopy(state)
        current = network.section(candidate)
        chosen = network.settings(candidate)
        requested = {"range4": range4, "range6": range6, "port": port}
        for key, value in requested.items():
            if value is None or value == chosen[key]:
                continue
            if current.get("nodes"):
                raise ValidationError("The tunnel ranges and port are fixed once nodes have addresses. Run `network disable` first to change them.")
            chosen[key] = value
        network.validate_settings(**chosen)
        # Paths are chosen as if the network were on, so entered and tunnel addresses are told apart the same way before and after.
        # A network that is set up for the first time encrypts; one that already runs keeps its paths until the operator chooses.
        if encrypt is None and "encrypt" not in current and not current.get("enabled"):
            encrypt = True
        candidate["features"]["network"] = {**current, **chosen, "enabled": True, **({} if encrypt is None else {"encrypt": encrypt})}
        return candidate

    def plan(self, state: dict[str, Any] | None = None, *, range4: str | None = None, range6: str | None = None, port: int | None = None,
             encrypt: bool | None = None) -> tuple[network.Plan, dict[str, Any]]:
        """Read the hosts and choose a path for every pair. Changes nothing but the copy of the host script on each node."""
        state = self._with_settings(state or self.e.state(), range4, range6, port, encrypt)
        names = sorted({part for name in network.wanted(state) for part in name.split("|")})
        facts = self.facts(state, names)
        return network.choose(state, facts, self.prove(state, facts)), state

    # -- change -----------------------------------------------------------------------------------------
    def apply(self, *, state: dict[str, Any] | None = None, redeploy: bool = True, **options: Any) -> dict[str, Any]:
        """Accept the plan: bring the paths up, check them, record them, and move the services. `state` may hold a node not yet added."""
        plan, state = self.plan(state, **options)
        for line in plan.describe():
            self.say(line)
        if plan.refusals:
            raise ValidationError("The private network cannot be set up: " + " ".join(plan.refusals))
        new = {"enabled": True, **network.settings(state), **network.encryption_choice(state), "links": plan.links, "nodes": plan.nodes, "next_index": plan.next_index}
        self._switch(state, new, redeploy=redeploy)
        return {"status": "applied", "links": {name: link["path"] for name, link in plan.links.items()}}

    def last_change(self) -> dict[str, Any] | None:
        """The change that did not finish moving every host, or None."""
        return {"action": "apply", "status": "failed"} if network.section(self.e.state()).get("incomplete") else None

    def rollback(self) -> dict[str, Any]:
        """Return to the configuration from before the last change, also when that change was interrupted."""
        state = self.e.state()
        previous = network.section(state).get("previous")
        if previous is None:
            raise ValidationError("There is no earlier network configuration to return to")
        current = {k: v for k, v in network.section(state).items() if k not in {"previous", "incomplete"}}
        previous = {**previous, "next_index": max(previous.get("next_index", 1), current.get("next_index", 1))}
        self._require_addresses(state, previous)
        self._switch(state, previous, redeploy=True)
        return {"status": "rolled_back"}

    def disable(self) -> dict[str, Any]:
        state = self.e.state()
        if not network.enabled(state):
            return {"status": "already_off"}
        current = network.section(state)
        off = {"enabled": False, **network.settings(state), **network.encryption_choice(state), "links": {}, "nodes": {}, "next_index": current.get("next_index", 1)}
        self._require_addresses(state, off)
        self._switch(state, off, redeploy=True)
        return {"status": "disabled"}

    def _require_addresses(self, state: dict[str, Any], target: dict[str, Any]) -> None:
        """A service that only the network gives an address cannot be moved back: refuse before anything changes."""
        if target.get("enabled"):
            return
        stuck = [node["name"] for node in (*application.nodes(state), *database_cluster.nodes(state)) if not node.get("private_address")]
        if (application.nodes(state) or database_cluster.nodes(state)) and not database_cluster.control_node(state).get("private_address"):
            stuck.append(database_cluster.control_node(state)["name"])
        tunnel = network.settings(state)["range4"]
        if ha.enabled(state):
            import ipaddress

            stuck += [name for name, value in ha.section(state).get("replication_address", {}).items()
                      if ipaddress.ip_address(value) in ipaddress.ip_network(tunnel)]
        if state["features"]["object_store"].get("network"):
            stuck.append("the object store cluster")
        stuck += sorted({f"the shared cache of PoP {peer_cache.pop_of(state['nodes'][a])}" for a, _ in peer_cache.network_pairs(state)})
        telemetry = [*clickhouse_cluster.member_names(state), *(h["name"] for h in hub_telemetry.hubs(state) if hub_telemetry.present(state))]
        stuck += [name for name in telemetry if not state["nodes"][name].get("private_address")]
        if stuck:
            raise ValidationError(f"These use an address only the private network gives: {', '.join(stuck)}. "
                                  "Enter their private addresses, or remove the feature, before turning the network off.")

    @staticmethod
    def _tunnelled(section: dict[str, Any], state: dict[str, Any]) -> set[str]:
        return {part for name, link in section.get("links", {}).items() if link["path"] == "tunnel" for part in name.split("|") if part in state["nodes"]}

    def _configure(self, state: dict[str, Any], name: str, section: dict[str, Any], keep: list[dict[str, Any]] | None = None) -> None:
        config = network.host_config(state, section["links"], section["nodes"], name, keep or [])
        self._host(state, name, "apply", stdin=json.dumps(config).encode())

    def _restore_hosts(self, state: dict[str, Any], old: dict[str, Any], names: set[str]) -> None:
        for name in sorted(names):
            try:
                if name in self._tunnelled(old, state):
                    self._configure(state, name, old)
                else:
                    self._host(state, name, "remove")
            except FleetError as exc:
                self.say(f"{name}: could not restore the earlier network configuration: {exc}")

    def _prepare(self, state: dict[str, Any], name: str) -> str:
        self._run(state, name, "sh -s", stdin=actions.PREREQUISITES, timeout=actions.LONG_STEP_SECONDS)
        self._run(state, name, "sh -s", stdin=PREPARE_SCRIPT.read_bytes(), timeout=actions.LONG_STEP_SECONDS)
        return self._host(state, name, "key").strip()

    def _verify(self, state: dict[str, Any], new: dict[str, Any], old: dict[str, Any]) -> None:
        for name, link in sorted(new.get("links", {}).items()):
            if link["path"] != "tunnel":
                continue
            probe = new["port"] + 1
            a, b = name.split("|")
            tokens = [secrets.token_hex(16), secrets.token_hex(16)]
            families = [link["family"], *(f for f in link.get("families", []) if f != link["family"])]
            for family in families:
                if family != link["family"]:
                    link["family"] = family
                    for node in (a, b):
                        self._configure(state, node, new, network.peers_of(state, old.get("links", {}), old.get("nodes", {}), node))
                if (self._answers(state, a, link["addresses"][a], b, link["addresses"][b], probe, tokens[0], TUNNEL_CHECK_SECONDS)
                        and self._answers(state, b, link["addresses"][b], a, link["addresses"][a], probe, tokens[1], TUNNEL_CHECK_SECONDS)):
                    self.say(f"{a} <-> {b}: the tunnel over IPv{family} carries traffic both ways")
                    break
            else:
                raise ValidationError(f"The tunnel between {a} and {b} does not carry traffic. Check that UDP {new['nodes'][a]['port']} and "
                                      f"{new['nodes'][b]['port']} are open between their public addresses in the provider's firewall, then run `network apply` again.")

    def _write(self, section: dict[str, Any]) -> None:
        self.e.store.configure_feature(self.e.state(), "network", section)

    def _switch(self, state: dict[str, Any], new: dict[str, Any], *, redeploy: bool) -> None:
        current = copy.deepcopy(network.section(self.e.state()))
        # An interrupted change keeps the configuration from before it as the one to return to.
        old = current.get("previous") if current.get("incomplete") else {k: v for k, v in current.items() if k not in {"previous", "incomplete"}}
        old = old or {"enabled": False, **network.settings(state), "links": {}, "nodes": {}}
        applied = {k: v for k, v in current.items() if k not in {"previous", "incomplete"}}
        after, before = self._tunnelled(new, state), self._tunnelled(old, state) | self._tunnelled(applied, state)
        state = copy.deepcopy(state)
        try:
            for name in sorted(after):
                key = self._prepare(state, name)
                new["nodes"][name]["public_key"] = key
            for name in sorted(after):
                self._configure(state, name, new, network.peers_of(state, old.get("links", {}), old.get("nodes", {}), name))
            self._verify(state, new, old)
        except FleetError:
            self._restore_hosts(state, applied, after)
            raise
        self._write({**new, "previous": old, "incomplete": True})
        if redeploy and self.e.installed():
            self.e.changing_network = True
            try:
                outcome = self.e.apply_config(log=self.say)
                if not outcome.ok:
                    self.say("Moving the services failed; returning to the earlier paths")
                    self._write({**applied, "previous": old} if applied else {"enabled": False, "previous": old})
                    self.e.apply_config(log=self.say)
                    self._restore_hosts(state, applied, after | before)
                    raise ValidationError(f"The services did not activate on the new paths and are back on the earlier ones: {outcome.detail or outcome.failed}")
            finally:
                self.e.changing_network = False
        # Only now are the peers and interfaces of the earlier configuration removed.
        for name in sorted(after | before):
            try:
                if name in after:
                    self._configure(state, name, new)
                else:
                    self._host(state, name, "remove")
            except FleetError as exc:
                raise ValidationError(f"The new paths are in use, but {name} still holds earlier peers: {exc}. Run `network apply` again.") from exc
        self._write({**new, "previous": old})

    def rotate(self, names: list[str] | None = None) -> dict[str, Any]:
        """Give nodes new keys, one node at a time. Connections stay open: its peers switch together with the node."""
        state = self.e.state()
        section = copy.deepcopy(network.section(state))
        tunnelled = self._tunnelled(section, state)
        names = sorted(names or tunnelled)
        if not tunnelled or set(names) - tunnelled:
            raise ValidationError("Only a node with a tunnel has a key to rotate")
        for name in names:
            peers = [p["name"] for p in network.peers_of(state, section["links"], section["nodes"], name)]
            for node in (name, *peers):
                self._run(state, node, "true")  # every host must answer before any key changes
            old_key = section["nodes"][name]["public_key"]
            section["nodes"][name]["public_key"] = self._host(state, name, "key", "--next").strip()
            try:
                with ThreadPoolExecutor(PARALLEL) as pool:
                    jobs = [pool.submit(self._host, state, name, "swap-key"), *(pool.submit(self._configure, state, peer, section) for peer in peers)]
                    for job in jobs:
                        job.result()
                probe = section["port"] + 1
                for peer in peers:
                    link = section["links"][network.pair(name, peer)]
                    if not self._answers(state, name, link["addresses"][name], peer, link["addresses"][peer], probe, secrets.token_hex(16), TUNNEL_CHECK_SECONDS):
                        raise ValidationError(f"The tunnel between {name} and {peer} did not answer with the new key")
            except FleetError:
                section["nodes"][name]["public_key"] = old_key
                self._host(state, name, "swap-key", "--undo")
                for peer in peers:
                    self._configure(state, peer, section)
                raise
            self._write(section)
            self.say(f"{name}: new key in use")
        return {"status": "rotated", "nodes": names}

    # -- look -------------------------------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """Every link with its path, its last handshake, and what is wrong with it. Saved for the topology review and Fleet web."""
        state = self.e.state()
        if not network.enabled(state):
            return {"enabled": False, "links": []}
        section = network.section(state)
        hosts: dict[str, Any] = {}
        for name in sorted(self._tunnelled(section, state)):
            try:
                hosts[name] = json.loads(self._host(state, name, "status").splitlines()[-1])
            except FleetError as exc:
                hosts[name] = {"error": str(exc)[:200]}
        rows = []
        for name, link in sorted(section["links"].items()):
            a, b = name.split("|")
            row = {"nodes": [a, b], "path": link["path"], "addresses": link["addresses"], "handshake": None, "problem": ""}
            if a not in state["nodes"] or b not in state["nodes"]:
                row["problem"] = "a node of this link left the plan; run `network apply`"
            elif link["path"] == "tunnel":
                ages = []
                for node, other in ((a, b), (b, a)):
                    host = hosts.get(node, {})
                    if "error" in host or not host.get("up"):
                        row["problem"] = f"{node}: " + (host.get("error") or "the tunnel interface is down")
                        break
                    ages.append(host["peers"].get(other))
                else:
                    if any(age is None or age > STALE_HANDSHAKE for age in ages):
                        row["problem"] = "no recent handshake: check UDP between the public addresses"
                    else:
                        row["handshake"] = max(ages)
            else:
                port = _proof_port()
                if not self._answers(state, a, link["addresses"][a], b, link["addresses"][b], port, secrets.token_hex(16)):
                    row["problem"] = f"{b} did not answer {a} over this path"
            rows.append(row)
        rows += [{"nodes": name.split("|"), "path": "", "addresses": {}, "handshake": None, "problem": "no path yet; run `network apply`"}
                 for name in network.wanted(state) if name not in section["links"]]
        result = {"enabled": True, "checked_at": utc_now(), "incomplete": bool(section.get("incomplete")), "links": rows}
        atomic_json(self.e.work / STATUS_FILE, result, 0o600)
        return result


def last_status(work: Path) -> dict[str, Any] | None:
    path = work / STATUS_FILE
    return load_json(path) if path.exists() else None
