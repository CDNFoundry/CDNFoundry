"""The Fleet engine: the one place that performs infrastructure actions.

The CLI and the local web both call these methods. They hold the unlocked vault
work directory, the transport, and the rendered bundles, and they never contain
screen or argument-parsing logic.
"""
from __future__ import annotations

import copy
import hashlib
import json
import shlex
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

from . import actions, databases, dns_distribution, impact, manifest as mf, provision as tmpfs_material, release_trust as trust, rollout as ro
from .checks import Check, gate_with_retry, node_gate, run_checks
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now
from .actions import sync_script
from .control_cli import Runner, bundle_digest
from . import network
from .database_ops import DatabaseOps
from .database_recovery_ops import RecoveryOps
from .network_ops import NetworkOps, last_status
from .object_store_ops import ObjectStoreOps
from .clickhouse_cluster_ops import ClickHouseOps
from .monitoring_cluster_ops import MonitoringOps
from .node_lifecycle_ops import NodeLifecycleOps
from .inventory import collect as collect_inventory, redact
from .progress import Tracker, plan_steps
from .render import Renderer
from . import management as mg
from .ssh import SshError, SshTransport, Target, load_targets, save_target
from .state import FleetState, validate_management_networks
from .upgrade_drain import UpgradeDrain

RELEASES = "releases"
INVENTORY = "inventory"


def _verify_release_online(repo_root: Path, tag: str, signers: Path | None, **options: Any) -> trust.PublishedRelease:
    from . import release as rel

    return trust.verify_published(repo_root, tag, signers, exists=rel.image_published, **options)


class VaultRunner(Runner):
    """The HA commands' Runner, reaching each node with its stored key, port, and pinned host key."""

    def __init__(self, transport: SshTransport, targets: dict[str, Target], deploy_dir: str = "/opt/cdnfoundry") -> None:
        super().__init__(("ssh",), user="root", deploy_dir=deploy_dir)
        self.transport, self.targets = transport, targets

    def _ssh(self, node: dict[str, Any], remote: str, *, input_bytes: bytes | None = None, timeout: int = 1800):  # type: ignore[override]
        return self.transport.run_raw(self.targets[node["name"]], remote, stdin=input_bytes, timeout=timeout)


class FleetEngine:
    def __init__(self, work: Path, repo_root: Path, output_dir: Path, *, transport: Any = None, say: Callable[[str], None] = print, progress: Tracker | None = None) -> None:
        self.work, self.repo_root, self.output_dir, self.say = work, repo_root, output_dir, say
        self.progress = progress
        self.store = FleetState(work)
        self.transport = transport or SshTransport(work)
        self.events: list[dict[str, Any]] = []
        self._prepared: set[str] = set()
        self._deployed_lock = threading.Lock()
        self._geo: tuple[str | None, str | None] = (None, None)
        self._enroll_withdrawn = False
        self.release_verifier: Callable[..., trust.PublishedRelease] = _verify_release_online
        self.changing_network = False

    # -- state ------------------------------------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        return self.store.load()

    def targets(self, state: dict[str, Any] | None = None) -> dict[str, Target]:
        state = state or self.state()
        return load_targets(self.work, set(state["nodes"]))

    def _release_file(self, name: str) -> Path:
        return self.work / RELEASES / name

    def release_manifest(self, which: str = "current") -> dict[str, Any] | None:
        path = self._release_file(f"{which}.json")
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def trusted_key(self) -> str:
        path = self._release_file("trusted.pub")
        if not path.exists():
            raise ValidationError("No release signing key is trusted yet; run `cdnfoundry-fleet trust-release-key --key-file ...`")
        return path.read_text(encoding="utf-8")

    def trust_release_key(self, pem: str) -> None:
        mf.public_key_from_pem(pem)
        self._release_file("signing.key").unlink(missing_ok=True)
        path = self._release_file("trusted.pub")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(pem.strip() + "\n", encoding="utf-8")

    # -- nodes ------------------------------------------------------------------------------------------
    def public_key(self) -> str:
        """The one public key every node must authorise before it is added."""
        return self.transport.ensure_fleet_key() if hasattr(self.transport, "ensure_fleet_key") else ""

    def set_node_ssh(self, name: str, host: str, port: int, user: str) -> str:
        state = self.state()
        if name not in state["nodes"]:
            raise ValidationError(f"Unknown node: {name}")
        target = Target(name, host, port, user)
        self.public_key()
        save_target(self.work, target)
        return self.transport.pin_host_key(target)

    def ensure_targets(self, *, user: str = "root", port: int = 22) -> list[str]:
        """Give every host without SSH details the default login (root on port 22) and return the hosts changed."""
        state = self.state()
        have = self.targets(state)
        added = [n for n in sorted(state["nodes"]) if n not in have]
        for name in added:
            save_target(self.work, Target(name, state["nodes"][name]["public_ipv4"], port, user))
        if added:
            self.public_key()
        return added

    def test_connection(self, name: str) -> None:
        """Pin the host key on first use, then run a no-op as the stored SSH user. Raises SshError with ssh's own reason."""
        state = self.state()
        self._missing_access(state, [name])
        target = self.targets(state)[name]
        self.public_key()
        self.transport.pin_host_key(target)
        result = self.transport.run(target, "true")
        if not result.ok:
            raise SshError(f"{name}: the login worked but the test command failed: {(result.stderr or result.stdout).strip()[:200]}")

    # -- install tracking, DNS, certificates, and the guided deploy ------------------------------------------------
    def installed(self) -> set[str]:
        path = self.work / "deploy" / "installed.json"
        return set(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else set()

    def mark_installed(self, name: str) -> None:
        atomic_json(self.work / "deploy" / "installed.json", sorted(self.installed() | {name}))

    def forget_installed(self, name: str) -> None:
        atomic_json(self.work / "deploy" / "installed.json", sorted(self.installed() - {name}))

    def deploy_session(self) -> dict[str, Any] | None:
        """What the last install was asked to do, kept until it succeeds so an interrupted install can continue."""
        path = self.work / "deploy" / "session.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def remember_deploy(self, locations: dict[str, tuple[str | None, str | None]], release: str) -> None:
        atomic_json(self.work / "deploy" / "session.json", {"geo": {n: list(v) for n, v in locations.items()}, "release": release, "started": utc_now()}, 0o600)

    def forget_deploy(self) -> None:
        (self.work / "deploy" / "session.json").unlink(missing_ok=True)

    def steps_done_in_journal(self) -> int:
        path = self.work / "journal" / "current.json"
        return len(json.loads(path.read_text(encoding="utf-8")).get("done", [])) if path.exists() else 0

    def pending_nodes(self, state: dict[str, Any] | None = None) -> list[str]:
        """Hosts not installed yet, in the order they must start."""
        state = state or self.state()
        order: list[str] = []
        for group in Renderer.start_order(state):
            order += [n for n in group["nodes"] if n not in order]
        done = self.installed()
        return [n for n in order if n not in done]

    def dns_names(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return mg.dns_records(self.state())

    def check_dns(self) -> dict[str, tuple[bool, str]]:
        """Asks the public resolver 1.1.1.1, the way the certificate authority will see the names."""
        records, glue = mg.dns_records(self.state())
        return {r["name"]: mg.check_name(r["name"], r["ips"]) for r in records + glue}

    def management_certificates(self) -> dict[str, dict[str, Any]]:
        return mg.stored(self.work, self.state())

    def set_management_certificate(self, names: list[str], certificate_pem: str, key_pem: str) -> dict[str, Any]:
        state = self.state()
        hosts = [mg.hostname(state, n) for n in names]
        info = mg.validate_certificate(certificate_pem, key_pem, hosts)
        for name in names:
            mg.save_certificate(self.work, name, certificate_pem, key_pem)
        self.events.append({"kind": "management-certificate", "names": names})
        return info

    def remove_management_certificate(self, name: str) -> bool:
        mg.hostname(self.state(), name)
        return mg.remove_certificate(self.work, name)

    def generate_local_certificates(self, names: list[str]) -> None:
        """Local-CA certificates for names that have no operator certificate and cannot get an automatic one."""
        state = self.state()
        for name in names:
            mg.hostname(state, name)
        mg.generate_local(self.work, state, names)
        self.events.append({"kind": "local-certificate", "names": names})

    def local_ca(self) -> str | None:
        return mg.local_ca_certificate(self.work)

    def management_networks(self) -> list[str]:
        return list(self.state()["global"].get("management_networks", []))

    def set_management_networks(self, networks: str) -> None:
        """Replace the whole list. Empty removes the restriction. The next config run carries a change to the hosts."""
        state = self.state()
        state["global"]["management_networks"] = validate_management_networks(networks)
        self.store._write(state)

    def change_management_networks(self, add: str = "", remove: str = "") -> list[str]:
        """Add and remove networks at any time without retyping the rest. Each argument holds one or more CIDRs or addresses.

        A bare address means one host (/32 or /128). Removing a network that is not listed is an error, so a typo is
        never silently accepted. Removing the last network lifts the restriction, which is reported to the caller.
        """
        state = self.state()
        current = list(state["global"].get("management_networks", []))
        wanted_remove = validate_management_networks(remove)
        missing = [item for item in wanted_remove if item not in current]
        if missing:
            raise ValidationError(f"Not in the management networks: {', '.join(missing)}")
        updated = validate_management_networks([*[item for item in current if item not in wanted_remove], *validate_management_networks(add)])
        state["global"]["management_networks"] = updated
        self.store._write(state)
        return updated

    def features(self) -> dict[str, dict[str, Any]]:
        """The monitoring, central log, and backup settings of the plan."""
        return copy.deepcopy(self.state()["features"])

    def configure_feature(self, feature: str, config: dict[str, Any]) -> None:
        """Set monitoring, central logs, or backups. The next config run carries the change to the hosts."""
        self.store.configure_feature(self.state(), feature, config)
        self.events.append({"kind": f"configure-{feature}", "mode": config.get("mode")})

    def deploy_blockers(self, pending: list[str]) -> list[str]:
        problems = []
        if self.release_manifest() is None:
            problems.append("No signed release is set")
        if not pending:
            problems.append("Every host is already installed")
        return problems

    def deploy(self, locations: dict[str, tuple[str | None, str | None]] | None = None, *, log: Callable[[str], None] | None = None) -> actions.Outcome | None:
        """Install every pending host in start order. Returns the failed outcome, or None when all succeeded.

        A management name that has no operator certificate and does not resolve to its host in 1.1.1.1 cannot get a Let's Encrypt
        certificate. It gets a local one instead, so the control plane still opens over HTTPS.
        """
        say = log or self.say
        locations = locations or {}
        state = self.state()
        pending = self.pending_nodes(state)
        blockers = self.deploy_blockers(pending)
        if blockers:
            raise ValidationError("Cannot deploy yet: " + "; ".join(blockers))
        self.sync_network(say)
        state = self.state()
        waiting = mg.unready(state, self.work, self.check_dns())
        if waiting:
            for _key, reason in waiting:
                say(f"DNS not ready, {reason}")
            say("Let's Encrypt cannot validate these names yet, so Fleet generates local certificates for them. Browsers warn until you trust the local CA or replace them.")
            self.generate_local_certificates([key for key, _ in waiting])
        if self.progress:
            self.progress.plan([{"id": f"{n}:connect", "node": n, "kind": "connect", "label": f"{n}: connect"} for n in pending]
                               + [step for n in pending for step in plan_steps(self.bootstrap_plan(n))])
        for name in pending:
            say(f"{name}: testing the SSH connection")
            if self.progress:
                self.progress.step(f"{name}:connect", "running")
            try:
                self.test_connection(name)
            except FleetError as exc:
                if self.progress:
                    self.progress.step(f"{name}:connect", "failed", str(exc))
                raise
            if self.progress:
                self.progress.step(f"{name}:connect", "ok")
        release = self.release_manifest()
        if len(pending) > 1 and release is not None:
            # Connect, install prerequisites, and pull images on every host at once; the host-by-host installs below skip what is done.
            combined = actions.Plan("deploy", state["global"]["release"], steps=[step for n in pending for step in self.bootstrap_plan(n).steps])
            failed = self._engine(state).prepare(combined, release, log=say)
            if failed is not None:
                return failed
        for name in pending:
            country, continent = locations.get(name, (None, None))
            outcome = self.bootstrap(name, country=country, continent=continent, log=say)
            if not outcome.ok:
                return outcome
        if any(state["nodes"][n]["role"] == "control" for n in pending):
            if not ControlActions(self).ensure_recovery_point(say):
                say("Backups are disabled: this install has no recovery point. Run configure-backups, then backup-now.")
        return None

    def _origin_probe_running(self, state: dict[str, Any]) -> bool:
        """Whether an installed edge host runs the worker now, from the services Fleet recorded at its last deploy."""
        for name, node in state["nodes"].items():
            path = self._profile_file(name)
            if node["role"] in {"edge", "dns-edge"} and path.exists() and "origin-probe" in (load_json(path).get("services") or {}):
                return True
        return False

    def _origin_probe_allowed(self, state: dict[str, Any], *, required: bool = False) -> bool:
        """Whether a platform setting needs the worker. While the control plane does not answer, the workers stay as they are,
        so a broken control node never blocks the deploy that repairs it. `required` refuses instead."""
        if state["features"].get("origin_probe", {}).get("mode") != "enabled":
            return False
        if not any(node["role"] in {"edge", "dns-edge"} and node.get("enabled", True)
                   for node in state["nodes"].values()):
            return False
        standby = (state.get("ha") or {}).get("standby")
        installed = self.installed()
        control = next((name for name, node in sorted(state["nodes"].items())
                        if node["role"] == "control" and name != standby and name in installed
                        and node.get("enabled", True)), None)
        if control is None:
            return False
        target = self.targets(state).get(control)
        if target is None:
            raise ValidationError(f"{control}: store SSH access before checking origin probe policy")
        # A control plane of an earlier release has no workerNeeded(), and is asked in the middle of its own upgrade too.
        expression = ('$policy = App\\Support\\OriginMonitoring::class; '
                      'echo (method_exists($policy, "workerNeeded") ? $policy::workerNeeded() : $policy::manualAllowed()) ? "allowed\\n" : "disabled\\n";')
        read_answer = ""

        def read() -> tuple[bool, str]:
            nonlocal read_answer
            result = self.transport.run(
                target, f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T "
                # The core container runs as a user without a home directory; tinker exits 1 unless it has a writable one.
                f"-e HOME=/tmp -e XDG_CONFIG_HOME=/tmp core php artisan tinker --no-ansi --execute={shlex.quote(expression)}", timeout=20,
            )
            read_answer = result.stdout.strip()
            detail = read_answer if result.ok else ((getattr(result, "stderr", "") or "").strip().splitlines() or ["the command failed"])[-1][:200]
            return result.ok and read_answer in {"allowed", "disabled"}, detail or "empty answer"

        # The control node's core container can be mid-restart during its own upgrade, including the time its own
        # image pull and migration take, so the question is repeated for a minute before the present state is kept.
        attempts = 18 if required else 6
        self.say(f"{control}: reading the origin probe policy from the control plane (up to {attempts * 10} seconds of retries)")
        if not gate_with_retry(read, attempts=attempts, report=lambda text: self.say(f"{control}: origin probe policy, {text}"))[0]:
            if not required:
                running = self._origin_probe_running(state)
                self.say(f"{control}: could not read the origin probe policy. The origin check workers stay {'on' if running else 'off'}. "
                         "Run reconcile-origin-probe when the control plane answers again.")
                return running
            raise ValidationError(f"{control}: could not read origin probe policy. Check the control plane, then try again.")
        return read_answer == "allowed"

    def _render(self, state: dict[str, Any], *, origin_probe_allowed: bool | None = None) -> dict[str, tuple[str, str]]:
        if origin_probe_allowed is None:
            origin_probe_allowed = self._origin_probe_allowed(state)
        for node in state["nodes"].values():
            self.store._ensure_node_secrets(node)  # a vault from an older release may lack a secret the compose file needs
        before = {n: bundle_digest(self.output_dir / n) for n in state["nodes"]}
        Renderer(self.repo_root, self.store, self.output_dir, origin_probe_allowed=origin_probe_allowed).render(state)
        return {n: (before[n], bundle_digest(self.output_dir / n)) for n in state["nodes"] if state["nodes"][n].get("enabled", True)}

    def _preflight(self, state: dict[str, Any], node: str, manifest: dict[str, Any]) -> tuple[bool, str]:
        from . import components

        target = self.targets(state)[node]
        return components.preflight(lambda command: self.transport.run(target, command, timeout=actions.LONG_STEP_SECONDS), manifest, components.catalogue_rules(self.repo_root))

    def _engine(self, state: dict[str, Any], plan_nodes: dict[str, dict[str, Any]] | None = None, *, mixed_versions_ok: bool = True,
                archives: list[Path] | None = None) -> actions.Engine:
        targets = self.targets(state)
        journal = actions.Journal(self.work / "journal" / "current.json")
        services = {}
        for name in state["nodes"]:
            compose = self.output_dir / name / "compose.yml"
            if compose.exists():
                import yaml

                services[name] = set((yaml.safe_load(compose.read_text(encoding="utf-8")) or {}).get("services", {}))
        built = actions.Engine(
            self.transport, targets, state["nodes"], self.output_dir, journal,
            gate=lambda n: self._gate_and_record(n, lambda: gate_with_retry(lambda: node_gate(self.transport, targets[n], state["nodes"][n], state), report=self._report_gate)),
            switchover=self._switchover,
            mixed_versions_ok=mixed_versions_ok, services=services, provision=self._provision, progress=self.progress,
            preflight=lambda n, m: self._preflight(state, n, m), archives=archives,
            verify=lambda n: gate_with_retry(lambda: node_gate(self.transport, targets[n], state["nodes"][n], state), report=self._report_gate),
            refresh=self._refresh_items, returned=self._forget_deployed,
            drain=self._upgrade_drain(),
        )
        built.prepared = self._prepared
        return built

    def _upgrade_drain(self) -> UpgradeDrain:
        return UpgradeDrain(self.edge_lifecycle, self.work / "deploy" / "drained.json")

    def _deployed_file(self) -> Path:
        return self.work / "deploy" / "deployed.json"

    def deployed_digests(self) -> dict[str, str]:
        """The digest of the bundle each host last ran successfully. Config changes are measured against it, not against the last render."""
        path = self._deployed_file()
        return {k: str(v) for k, v in load_json(path).items()} if path.exists() else {}

    def _report_gate(self, text: str) -> None:
        if self.progress:
            self.progress.line(text)

    def _gate_and_record(self, name: str, gate: Callable[[], tuple[bool, str]]) -> tuple[bool, str]:
        ok, detail = gate()
        if ok:
            with self._deployed_lock:  # hosts of one wave pass their gates side by side
                recorded = self.deployed_digests()
                recorded[name] = bundle_digest(self.output_dir / name)
                atomic_json(self._deployed_file(), recorded, 0o600)
                self._record_profile(name)
        return ok, detail

    def _forget_deployed(self, name: str) -> None:
        """A host put back on its previous bundle runs nothing this Fleet has rendered: the next config run deploys it in full."""
        with self._deployed_lock:
            recorded = self.deployed_digests()
            recorded[name] = ""
            atomic_json(self._deployed_file(), recorded, 0o600)
            self._profile_file(name).unlink(missing_ok=True)

    def _profile_file(self, name: str) -> Path:
        return self.work / "deploy" / "profiles" / f"{name}.json"

    def _record_profile(self, name: str) -> None:
        """Remember what a host last ran as digests only (files, environment keys, service hashes), never values."""
        (self.work / "deploy" / "profiles").mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(self._profile_file(name), impact.profile(self.output_dir / name), 0o600)

    def _refresh_items(self, name: str) -> list[tuple[str, str, tuple[str, ...]]]:
        """The services of a host that read bundle files only when they start or reload; the host decides which of them are behind."""
        bundle = self.output_dir / name
        return impact.loaded_inputs([str(path.relative_to(bundle)) for path in bundle.rglob("*") if path.is_file()])

    def service_plan(self, changed: set[str]) -> list[impact.Change]:
        """The service-level rows of a configuration change, against what each changed host last ran."""
        rows: list[impact.Change] = []
        for name in sorted(changed):
            path = self._profile_file(name)
            before = load_json(path) if path.exists() else None
            rows += impact.plan_node(name, before, impact.profile(self.output_dir / name))
        return rows

    def _provision(self, name: str) -> tuple[bool, str]:
        """Issue the node's in-memory key material from the vault's PKI and write it to the host's tmpfs."""
        state = self.state()
        node = state["nodes"][name]
        files = tmpfs_material.issue(self.work, self.repo_root, node)
        return tmpfs_material.install(self.transport, self.targets(state)[name], files)

    def recover(self, names: list[str] | None = None) -> actions.Outcome:
        """Restore boot prerequisites and start existing containers without deploying a bundle."""
        state = self.state()
        selected = names or [n for n, node in state["nodes"].items() if node["enabled"]]
        unknown = set(selected) - state["nodes"].keys()
        if unknown:
            raise ValidationError(f"Unknown nodes: {', '.join(sorted(unknown))}")
        disabled = [n for n in selected if not state["nodes"][n]["enabled"]]
        if disabled:
            raise ValidationError(f"Enable nodes before recovery: {', '.join(disabled)}")
        self._missing_access(state, selected)
        targets, done = self.targets(state), []
        material: dict[str, dict[str, bytes]] = {}
        # Recovery must never mint a replacement encryption key. Check every node before changing hosts.
        for name in selected:
            if tmpfs_material.needs_material(state["nodes"][name]["role"]):
                folder = self.work / "secrets" / "nodes" / name / "listener"
                paths = {n: folder / n for n in ("edge-runtime.crt", "edge-runtime.key", "edge-state-encryption.key")}
                if state["nodes"][name]["role"] == "dns-edge":
                    paths["node.key"] = self.work / "pki" / "nodes" / name / "node.key"
                if any(not p.is_file() for p in paths.values()):
                    raise ValidationError(f"{name}: existing runtime material is missing from the vault; restore its backup before recovery")
                material[name] = {n: p.read_bytes() for n, p in paths.items()}
        for name in actions.order_nodes(state["nodes"], ha_standby=(state.get("ha") or {}).get("standby")):
            if name not in selected:
                continue
            self.say(f"{name}: restore boot prerequisites and start existing containers")
            release = shlex.quote(state["nodes"][name].get("release") or state["global"]["release"])
            checked = self.transport.run(targets[name], f"test \"$(cat /opt/cdnfoundry/RELEASE)\" = {release}")
            if not checked.ok:
                return actions.Outcome(False, done, name, "installed release does not match the vault; recovery stopped")
            if name in material:
                ok, detail = tmpfs_material.install(self.transport, targets[name], material[name])
                if not ok:
                    return actions.Outcome(False, done, name, detail)
            started = self.transport.run(targets[name], tmpfs_material.recovery_command(), timeout=300)
            if not started.ok:
                return actions.Outcome(False, done, name, (started.stderr or started.stdout).strip()[-300:])
            ok, detail = gate_with_retry(lambda: node_gate(self.transport, targets[name], state["nodes"][name], state), report=self._report_gate)
            if not ok:
                return actions.Outcome(False, done, name, detail)
            done.append(name)
        return actions.Outcome(True, done)

    def _switchover(self, node: str) -> None:
        from .control_cli import Control

        runner = VaultRunner(self.transport, self.targets())
        Control(self.store, self.repo_root, self.output_dir, runner, say=self.say).switchover()

    def _missing_access(self, state: dict[str, Any], names: list[str]) -> None:
        missing = [n for n in names if n not in self.targets(state)]
        if missing:
            raise ValidationError(f"No SSH access stored for: {', '.join(missing)}; run `node-ssh` first")

    # -- actions ----------------------------------------------------------------------------------------
    def _needs_enrollment(self, state: dict[str, Any], name: str) -> bool:
        node = state["nodes"][name]
        return (node["role"] in {"edge", "dns-edge", "hub"} or dns_distribution.needs_agent(state, node)) and "EDGE_ID" not in node.get("extra_env", {})

    def bootstrap_plan(self, name: str) -> actions.Plan:
        state = self.state()
        self._missing_access(state, [name])
        return actions.plan_bootstrap(name, state["global"]["release"], enroll=self._needs_enrollment(state, name), prepull=self.release_manifest() is not None,
                                      provision=tmpfs_material.needs_material(state["nodes"][name]["role"]))

    def bootstrap(self, name: str, *, country: str | None = None, continent: str | None = None, log: Callable[[str], None] | None = None,
                  withdrawn: bool = False) -> actions.Outcome:
        """Install one host. With `withdrawn`, a PoP is enrolled with its service endpoint withdrawn: the node lifecycle releases it."""
        self.sync_network(log)
        plan = self.bootstrap_plan(name)
        state = self.state()
        if any(s.kind == "enroll" for s in plan.steps) and state["nodes"][name]["role"] != "dns" and not (country and continent):
            raise ValidationError("A PoP needs its country and continent codes (they place it in Geo-DNS): pass --country and --continent")
        release = self.release_manifest()
        if release is None:
            raise ValidationError("No signed release is set. Run `cdnfoundry-fleet set-release --manifest release.json` first: Fleet installs only signed releases.")
        self._geo = (country, continent)
        self._enroll_withdrawn = withdrawn
        self._render(state)
        engine = self._engine(state)
        engine.enroll = self._enroll
        self.events.append({"kind": "bootstrap", "node": name})
        outcome = engine.apply(plan, release, log=log or self.say)
        if outcome.ok:
            self.mark_installed(name)
            if state["nodes"][name]["role"] == "control":
                ok, detail = self._seed_dns_identity(name)
                (log or self.say)(f"{name}: " + ("platform DNS identity stored in the panel" if ok else f"platform DNS identity not stored ({detail}); enter it under System DNS identity"))
                ok, detail = self._register_dns_primary(name)
                (log or self.say)(f"{name}: " + ("PowerDNS primary registered in the panel" if ok else f"could not register the PowerDNS primary ({detail}); add it under DNS clusters"))
        return outcome

    def _seed_dns_identity(self, name: str) -> tuple[bool, str]:
        """Store the platform DNS identity Fleet already knows: the platform domain, the ns1 and ns2 glue, and standard SOA values.

        Only IPv4 glue is sent. An IPv6 glue address is accepted only after an enrolled edge has seen it answer, which cannot be true yet.
        The control plane keeps an identity that already exists unchanged.
        """
        state = self.state()
        platform = state["global"]["platform_domain"]
        _records, glue = mg.dns_records(state)
        nameservers = [{"hostname": g["name"], "ipv4": next((a for a in g["ips"] if ":" not in a), None)} for g in glue]
        if len(nameservers) < 2 or not all(n["ipv4"] for n in nameservers):
            return False, "needs two DNS nodes with a public IPv4 address"
        identity = {
            "platform_domain": platform, "proxy_hostname": f"proxy.{platform}", "nameservers": nameservers,
            "soa_primary": f"ns1.{platform}", "soa_mailbox": f"hostmaster.{platform}",
            "soa_refresh": 3600, "soa_retry": 600, "soa_expire": 604800, "soa_minimum_ttl": 300, "default_ttl": 300,
        }
        r = self.transport.run(
            self.targets(state)[name],
            f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T core php artisan cdnf:dns:identity:seed {shlex.quote(json.dumps(identity))}",
        )
        return r.ok, "" if r.ok else (r.stderr or r.stdout).strip()[-200:]

    def _register_dns_primary(self, name: str) -> tuple[bool, str]:
        """Register the private PowerDNS primary as a DNS cluster. The control plane tests it and enables it once healthy."""
        state = self.state()
        node = state["nodes"][name]
        endpoint = node.get("bind_ipv4") if node.get("bind_ipv4") not in (None, "", "0.0.0.0") else node["public_ipv4"]
        platform = state["global"]["platform_domain"]
        names = "".join(f" --nameserver={shlex.quote(f'{label}.{platform}')}" for label in ("ns1", "ns2"))
        key = "$(sed -n 's/^PDNS_API_KEY=//p' .env.prod)"
        r = self.transport.run(
            self.targets(state)[name],
            f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T -e PDNS_API_KEY=\"{key}\" core php artisan cdnf:dns:register-primary"
            f" --transfer-endpoint={shlex.quote(f'{endpoint}:5300')}{names}",
        )
        return r.ok, "" if r.ok else (r.stderr or r.stdout).strip()[-200:]

    def _enroll(self, name: str) -> tuple[bool, str]:
        """Register the PoP, hub or DNS node in the control plane (a PoP's cells join the shared pool) and give the node its identity."""
        state = self.state()
        control = next((n for n, v in sorted(state["nodes"].items()) if v["role"] == "control"), None)
        targets = self.targets(state)
        if control is None or control not in targets:
            return False, "no control node with stored SSH access to enroll against"
        country, continent = self._geo
        command = (f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T core php artisan cdnf:edges:enroll {shlex.quote(name)} --country={shlex.quote(country or '')} --continent={shlex.quote(continent or '')}")
        if state["nodes"][name].get("region"):
            # The same region label decides which hubs Fleet offers the PoP, so the panel can count a hub's region.
            command += f" --region={shlex.quote(state['nodes'][name]['region'])}"
        if state["nodes"][name]["role"] == "dns":
            # A DNS node only pulls zones: no cells, pool, service address, or location.
            command += " --dns"
        elif state["nodes"][name]["role"] == "hub":
            # A hub relays the change log. It has no cells, no pool, and no service address.
            command += " --hub"
        else:
            if self._enroll_withdrawn:
                command += " --withdrawn"
            command += f" --ipv4={shlex.quote(state['nodes'][name]['public_ipv4'])}" + (f" --ipv6={shlex.quote(state['nodes'][name]['public_ipv6'])}" if state['nodes'][name].get('public_ipv6') else "")
        r = self.transport.run(targets[control], command)
        if not r.ok:
            return False, (r.stderr or r.stdout).strip()[-300:]
        try:
            data = json.loads(r.stdout.strip().splitlines()[-1])
            edge_id, token = data["edge_id"], data["bootstrap_token"]
        except (ValueError, KeyError, IndexError):
            return False, "the control plane returned no enrollment"
        extra = dict(state["nodes"][name].get("extra_env", {}))
        extra["EDGE_ID"] = edge_id
        state = self.store.update_node(state, name, {"extra_env": extra})
        self.store.write_secret("edge-bootstrap-token", token, node=name)
        self._render(state)
        return True, f"enrolled as {edge_id}"

    def enroll_dns_nodes(self, log: Callable[[str], None] | None = None) -> list[str]:
        """Give an identity to every installed DNS-only host that has none, so its agent can start: the upgrade of a host
        installed before the agent. A control plane that cannot enroll it yet is reported and nothing else changes."""
        if self.store.dry_run:
            return []
        state, say = self.state(), log or self.say
        installed, done = self.installed(), []
        for name, node in sorted(state["nodes"].items()):
            if name in installed and node.get("enabled", True) and dns_distribution.needs_agent(state, node) and "EDGE_ID" not in node.get("extra_env", {}):
                self._geo = (None, None)
                ok, detail = self._enroll(name)
                say(f"{name}: " + (f"{detail}; its agent starts with the next activation" if ok else f"not enrolled, so it gets no new zones yet ({detail})"))
                if ok:
                    done.append(name)
        return done

    def config_plan(self) -> tuple[actions.Plan, dict[str, tuple[str, str]]]:
        state = self.state()
        digests = self._render(state)
        deployed = self.deployed_digests()
        changed = {n for n, (old, new) in digests.items() if deployed.get(n, old) != new}
        ha_standby = (state.get("ha") or {}).get("standby")
        # A node whose change needs no more than a firewall step, a file update, a reload, a restart or a recreation of named services
        # is activated narrowly. A node without a recorded profile, with unknown inputs, or where Compose cannot name the affected
        # services keeps the full activation.
        narrow, live = {}, {}
        for node in changed:
            rows = self.service_plan({node})
            widest = impact.widest(rows)
            if widest in impact.NARROW:
                narrow[node] = widest
                live[node] = impact.live_items(rows)
        return actions.plan_config_change(state["nodes"], changed, state["global"]["release"], ha_standby=ha_standby, narrow=narrow, live=live), digests

    def config_preview(self) -> tuple[actions.Plan, list[impact.Change]]:
        """The node plan and the service-level rows of what `apply_config` would deploy now. It changes no host."""
        plan, digests = self.config_plan()
        deployed = self.deployed_digests()
        changed = {n for n, (old, new) in digests.items() if deployed.get(n, old) != new} | {s.node for s in plan.steps}
        return plan, self.service_plan(changed)

    def apply_config(self, *, log: Callable[[str], None] | None = None, dns_agents: bool = True, waves: bool | None = False,
                     resume: bool = False) -> actions.Outcome:
        """Deploy the bundles that changed. `waves` None follows the rollout mode; the lifecycles that activate their own changes keep one host at a time."""
        held = self.held_rollout()
        if held and not (resume and held.get("kind") == "config"):
            raise ValidationError("A rollout in waves is held; resume it with `rollout resume`, or return its hosts with `rollout rollback`, before a config change")
        if waves is None:
            waves = self.rollout_settings()["mode"] == "waves"
        self.sync_network(log)
        if dns_agents:
            self.enroll_dns_nodes(log)
        plan, _ = self.config_plan()
        state = self.state()
        self._missing_access(state, [s.node for s in plan.steps])
        current = self.release_manifest() or {"release": state["global"]["release"], "roles": {}, "images": {}}
        say = log or self.say
        if not (waves or resume):
            return self._engine(state).apply(plan, current, log=say)
        return self._apply_config_waves(state, plan, current, resume=resume, log=say)

    def _apply_config_waves(self, state: dict[str, Any], plan: actions.Plan, current: dict[str, Any], *, resume: bool,
                            log: Callable[[str], None]) -> actions.Outcome:
        """The same waves, bounds, soak, and limits as a release. One release runs on every host, so mixed versions are not a concern."""
        record = self.rollout_record()
        names = list(dict.fromkeys(step.node for step in plan.steps))
        if not names:
            record.clear()
            return actions.Outcome(True, [])
        wave_list = (ro.remaining_waves(record.load(), names) if resume else None) or self.wave_plan(plan, state)
        record.start("config", wave_list, kind="config")
        for line in ro.describe_waves(wave_list, state["nodes"], ro.settings_of(state)):
            log(line)
        outcome = self._engine(state).apply_waves(plan, {**current, "mixed_versions_ok": True}, wave_list, ro.settings_of(state), record,
                                                  health=self._wave_health(state, log), log=log)
        if outcome.ok:
            record.clear()
            (self.work / "journal" / "current.json").unlink(missing_ok=True)
        return outcome

    def enroll(self, name: str, *, country: str, continent: str, withdrawn: bool = False) -> tuple[bool, str]:
        """Enroll an installed host that becomes a PoP (a DNS node that gets the edge role), and render its bundle."""
        self._geo, self._enroll_withdrawn = (country, continent), withdrawn
        return self._enroll(name)

    def _control_node(self, state: dict[str, Any]) -> str:
        control = next((n for n, v in sorted(state["nodes"].items()) if v["role"] == "control" and v.get("enabled", True)
                        and (state.get("ha") or {}).get("standby") != n), None)
        if control is None or control not in self.targets(state):
            raise FleetError("No enabled control node with stored SSH access")
        return control

    def edge_lifecycle(self, action: str, name: str) -> dict[str, Any]:
        """Run `cdnf:edges:lifecycle` on the active control node and return the JSON line it printed."""
        state = self.state()
        target = self.targets(state)[self._control_node(state)]
        r = self.transport.run(target, f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T core php artisan cdnf:edges:lifecycle {shlex.quote(action)} {shlex.quote(name)}", timeout=120)
        try:
            return json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise FleetError(f"The control plane did not answer {action} {name}: {(r.stderr or r.stdout).strip()[-200:]}") from exc

    def nameserver_addresses(self) -> dict[str, Any]:
        """Run `cdnf:dns:nameserver-addresses` on the active control node: every platform and customer pair nameserver."""
        state = self.state()
        target = self.targets(state)[self._control_node(state)]
        r = self.transport.run(target, f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T core php artisan cdnf:dns:nameserver-addresses", timeout=120)
        try:
            return json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise FleetError(f"The control plane did not list the nameserver addresses: {(r.stderr or r.stdout).strip()[-200:]}") from exc

    def topology_review(self, *, control_plane: bool = True) -> dict[str, Any]:
        """The topology review of the inventory, the hardware Fleet last read, and the nameserver addresses of the control plane.

        Reads only. When the control plane cannot be read, or `control_plane` is False, the rules that need it are skipped and say so.
        """
        from . import topology

        answer: dict[str, Any] | None = None
        problem = "not read, as asked" if not control_plane else ""
        if control_plane:
            try:
                answer = self.nameserver_addresses()
            except (FleetError, KeyError, OSError) as exc:
                problem = str(exc)[:200]
        from .design import not_wanted

        chosen = self.design_ops().load()
        return topology.review(self.state(), self.inventory(), answer, nameservers_error=problem, links=last_status(self.work),
                               not_wanted=not_wanted(chosen, self.state()) if chosen else None)

    def design_ops(self) -> "DesignOps":
        """The chosen design and its places (`topology suggest|choose|status|propose|assign|skip`)."""
        from .design_ops import DesignOps

        return DesignOps(self)

    def run_on(self, name: str, command: str) -> str:
        """Run a command in a node's deploy directory; raise FleetError on a non-zero exit."""
        target = self.targets().get(name)
        if target is None:
            raise FleetError(f"No SSH login saved for {name}")
        r = self.transport.run(target, f"cd {actions.REMOTE_ROOT} && {command}", timeout=900)
        if not r.ok:
            raise FleetError(f"{name}: `{command[:80]}` failed ({r.code}): {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def node_lifecycle_ops(self) -> "NodeLifecycleOps":
        """Add, remove and re-role nodes without interrupting traffic, wired to this engine."""
        return NodeLifecycleOps(self, say=self.say)

    def object_store_ops(self) -> "ObjectStoreOps":
        """The node lifecycle of the distributed object store, wired to this engine's deploys and SSH logins."""
        def run(node: dict[str, Any], command: str, stdin: str | None) -> str:
            target = self.targets().get(node["name"])
            if target is None:
                raise FleetError(f"No SSH login saved for {node['name']}")
            result = self.transport.run(target, f"cd {actions.REMOTE_ROOT} && {command}", stdin=stdin.encode() if stdin is not None else None, timeout=3600)
            if not result.ok:
                raise FleetError(f"{node['name']}: `{command.split(' exec ')[-1][:80]}` failed ({result.code}): {(result.stderr or result.stdout).strip()[-300:]}")
            return result.stdout

        return ObjectStoreOps(self.store, self.work, run, self.apply_config, say=self.say)

    def push_bundle(self, name: str) -> None:
        """Replace one installed node's deployment directory with its current bundle, in place, without starting anything."""
        state = self.state()
        target = self.targets(state)[name]
        self._render(state)
        release = (self.release_manifest() or {}).get("release") or state["global"]["release"]
        with tempfile.TemporaryDirectory(prefix="cdnf-push-") as staged:
            bundle = Path(staged) / "bundle"
            shutil.copytree(self.output_dir / name, bundle)
            (bundle / "RELEASE").write_text(f"{release}\n", encoding="utf-8")
            self.transport.upload_tree(target, bundle, f"{actions.REMOTE_ROOT}.next", keep_previous=False)
        r = self.transport.run(target, sync_script(f"{actions.REMOTE_ROOT}.next", actions.REMOTE_ROOT, keep_good_copy=True)
                               + f"; rm -rf {actions.REMOTE_ROOT}.next")
        if not r.ok:
            raise FleetError(f"{name}: updating the bundle failed: {(r.stderr or r.stdout).strip()[-300:]}")

    def network_ops(self) -> NetworkOps:
        """The private network between nodes: plan, apply, status, rotate, rollback, and disable."""
        return NetworkOps(self, say=self.say)

    def sync_network(self, log: Callable[[str], None] | None = None) -> None:
        """Once the network is on, a node or a role that was added or removed gets its paths before anything is rendered."""
        if self.changing_network:
            return
        reasons = network.pending(self.state())
        if reasons:
            (log or self.say)("private network: " + "; ".join(reasons[:5]) + (" and more" if len(reasons) > 5 else ""))
            NetworkOps(self, say=log or self.say).apply(redeploy=False)

    def monitoring_ops(self) -> "MonitoringOps":
        """The members of the monitoring cluster, wired to this engine's deploys and SSH logins."""
        def install(name: str) -> None:
            outcome = self.bootstrap(name, log=self.say)
            if not outcome.ok:
                raise FleetError(f"Installing {name} stopped at {outcome.failed}: {outcome.detail}")

        def check_render(candidate: dict[str, Any]) -> None:
            for node in candidate["nodes"].values():
                self.store._ensure_node_secrets(node)
            Renderer(self.repo_root, self.store, self.output_dir, dry_run=True,
                     origin_probe_allowed=self._origin_probe_allowed(candidate)).render(candidate)

        return MonitoringOps(self.store, self.work, run=self.run_on, push=self.push_bundle, apply_config=self.apply_config, installed=self.installed,
                             say=self.say, install=install, reachable=lambda: set(self.targets()), check_render=check_render,
                             check_dns=self.check_dns, held=lambda: bool(self.held_rollout()))

    def clickhouse_ops(self) -> "ClickHouseOps":
        """The ClickHouse cluster, wired to this engine's deploys and SSH logins."""
        return ClickHouseOps(self.store, self.work, run=self.run_on, push=self.push_bundle, apply_config=self.apply_config, installed=self.installed, say=self.say,
                             sync_network=self.sync_network)

    def database_ops(self) -> "DatabaseOps":
        """Automatic database failover, wired to this engine's deploys and SSH logins."""
        def run(node: dict[str, Any], command: str, stdin: str | None) -> str:
            target = self.targets().get(node["name"])
            if target is None:
                raise FleetError(f"No SSH login saved for {node['name']}")
            result = self.transport.run(target, f"cd {actions.REMOTE_ROOT} && {command}", stdin=stdin.encode() if stdin is not None else None, timeout=3600)
            if not result.ok:
                raise FleetError(f"{node['name']}: a database step failed ({result.code}): {(result.stderr or result.stdout).strip()[-300:]}")
            return result.stdout

        def install(name: str) -> None:
            outcome = self.bootstrap(name, log=self.say)
            if not outcome.ok:
                raise FleetError(f"Installing {name} stopped at {outcome.failed}: {outcome.detail}")

        return DatabaseOps(self.store, self.work, run=run, push=self.push_bundle, install=install, apply_config=self.apply_config, say=self.say)

    def recovery_ops(self) -> "RecoveryOps":
        """Return of the control database to any minute, wired to this engine's deploys and SSH logins."""
        database = self.database_ops()
        return RecoveryOps(self.store, run=database.run, apply_config=self.apply_config, leader=database.leader, say=self.say)

    def reconcile_origin_probe(self) -> actions.Outcome:
        """Apply changes to the optional worker using the installed release and recorded service hashes."""
        state = self.state()
        allowed = self._origin_probe_allowed(state, required=True)
        installed = self.installed()
        changed = set()
        for name, node in state["nodes"].items():
            if name not in installed or node["role"] not in {"edge", "dns-edge"} or not node.get("enabled", True):
                continue
            path = self._profile_file(name)
            services = load_json(path).get("services") if path.exists() else None
            if services is None:
                return actions.Outcome(False, [], name, "Record the running bundle with Fleet before reconciling its probe worker.")
            if ("origin-probe" in services) != allowed:
                changed.add(name)
        if not changed:
            return actions.Outcome(True, [])

        current = self.release_manifest()
        if not current or current["release"] != state["global"]["release"]:
            return actions.Outcome(False, [], detail="The installed release must match the Fleet checkout before probe reconciliation.")
        self._render(state, origin_probe_allowed=allowed)
        worker_action = [("origin-probe", "reconcile")]
        for name in sorted(changed):
            rows = self.service_plan({name})
            if [(row.service, row.action) for row in rows] != worker_action:
                return actions.Outcome(False, [], name, "Review the other pending configuration changes before reconciling this worker.")
        self._missing_access(state, sorted(changed))
        plan = actions.plan_config_change(
            state["nodes"], changed, current["release"],
            narrow=dict.fromkeys(changed, "reconcile"), live=dict.fromkeys(changed, worker_action),
        )
        return self._engine(state).apply(plan, current, log=self.say)

    def target_release(self) -> str:
        """The release to install or upgrade to.

        A first install uses the release chosen at setup. An upgrade uses the tag the checkout is on, else the release chosen at setup.
        """
        import subprocess

        if self.release_manifest() is None:
            return self.state()["global"]["release"]

        tag = subprocess.run(["git", "-C", str(self.repo_root), "describe", "--tags", "--exact-match"], capture_output=True, text=True, check=False)
        return tag.stdout.strip() if tag.returncode == 0 and tag.stdout.strip() else self.state()["global"]["release"]

    def signers_file(self) -> Path | None:
        """The allowed release signers Fleet trusts: pinned in the vault, else the checkout's file on first use."""
        pinned = self._release_file("allowed_signers")
        if pinned.exists():
            return pinned
        checkout = self.repo_root / trust.SIGNERS_PATH
        return checkout if checkout.is_file() else None

    def verify_published(self, release: str | None = None, *, accept_unverified: str | None = None) -> trust.PublishedRelease:
        """Check the tag signer and the CI-signed manifest of a published release; the checkout must be on its tag.

        A verified tag's own signers file becomes the pinned one, so a key rotation reaches Fleet only through a release
        that the keys it already trusts signed.
        """
        published = self.release_verifier(self.repo_root, release or self.target_release(), self.signers_file(), accept_unverified=accept_unverified)
        if published.verified and published.signers_text:
            pinned = self._release_file("allowed_signers")
            if not pinned.exists() or pinned.read_text(encoding="utf-8") != published.signers_text:
                pinned.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                pinned.write_text(published.signers_text, encoding="utf-8")
                pinned.chmod(0o600)
        if not published.verified:
            self.say(f"Release {published.tag} is accepted WITHOUT: {'; '.join(published.missing)}. Reason given: {accept_unverified}")
            self.events.append({"kind": "unverified-release", "release": published.tag, "missing": published.missing, "reason": accept_unverified})
        return published

    def automatic_release(self, release: str | None = None, *, accept_unverified: str | None = None) -> dict[str, Any]:
        """Verify the published target release, then build and sign its manifest, creating Fleet's own signing key on first use.

        The image digests come from the CI-signed release manifest. The key lives only in the encrypted vault; its signature
        proves the manifest came from this Fleet and this checkout after both release proofs passed.
        """
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from . import release as rel

        private_file, public_file = self._release_file("signing.key"), self._release_file("trusted.pub")
        if not private_file.exists() and public_file.exists():
            raise ValidationError("You pinned your own release key, so Fleet cannot sign for you. Give it the signed manifest (--manifest FILE)")
        published = self.verify_published(release, accept_unverified=accept_unverified)
        if not private_file.exists():
            key = Ed25519PrivateKey.generate()
            self.trust_release_key(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode())
            private_file.touch(mode=0o600)
            private_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        manifest = rel.build(self.repo_root, release=published.tag, env_images=published.env_images)
        manifest["verification"] = published.summary()
        return rel.sign_file(manifest, private_file.read_bytes())

    def component_release(self, component: str, image: str) -> dict[str, Any]:
        """Sign a release that changes only one component of the running one."""
        from . import release as rel

        current = self.release_manifest()
        if current is None:
            raise ValidationError("No release is running yet; install the platform first")
        if component == "upload_scanner" and self.state()["features"].get("upload_scanner", {}).get("mode") != "enabled":
            raise ValidationError("The upload scanner is not enabled on this fleet")
        private_file = self._release_file("signing.key")
        if not private_file.exists():
            raise ValidationError("Fleet has no signing key of its own, so it cannot sign a component update")
        return rel.sign_file(rel.component_manifest(self.repo_root, current, component, image), private_file.read_bytes())

    def verify_release(self, document: dict[str, Any], *, key_pem: str | None = None) -> dict[str, Any]:
        manifest = mf.verify(document, mf.public_key_from_pem(key_pem or self.trusted_key()))
        mf.verify_checkout(manifest, self.repo_root)
        return manifest

    def set_release(self, document: dict[str, Any] | None = None, *, key_pem: str | None = None) -> dict[str, Any]:
        """Adopt a signed release for the first install: sets the release and image references, deploys nothing."""
        if self.release_manifest() is not None:
            raise ValidationError("A release is already running; use `upgrade` to move to another")
        manifest = self.verify_release(document or self.automatic_release(), key_pem=key_pem)
        state = self.state()
        candidate = copy.deepcopy(state)
        old = candidate["global"]["release"]
        candidate["global"]["release"] = manifest["release"]
        for node in candidate["nodes"].values():
            if node.get("release") == old:
                node["release"] = manifest["release"]
            node["extra_env"] = {**node.get("extra_env", {}), **manifest["env_images"]}
        self.store.validate(candidate, require_secrets=False)
        self.store._write(candidate)
        releases = self.work / RELEASES
        releases.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(releases / "current.json", manifest, 0o600)
        self.events.append({"kind": "set-release", "release": manifest["release"]})
        return manifest

    # -- security patches -------------------------------------------------------------------------------------
    def patch_check(self, *, fetch: bool = True) -> Any:
        """A security patch of the running release, checked by this Fleet: signer, CI signature, and patch content."""
        import datetime as dt

        from . import patches

        current = self.release_manifest()
        if current is None:
            raise ValidationError("No release is running yet; install the platform first")
        return patches.check(self.repo_root, current["release"], verify=self.release_verifier, signers=self.signers_file(),
                             status=self.status_reader(), now=dt.datetime.now(dt.timezone.utc), fetch=fetch)

    def status_reader(self) -> dict[str, Any]:
        from . import patches

        return patches.read_status()

    def held_canary(self) -> dict[str, str] | None:
        """The host that alone runs an unfinished component update, and the digest of that update's manifest."""
        path = self._release_file("canary.json")
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    # -- rollout in waves ---------------------------------------------------------------------------------
    def rollout_record(self) -> ro.Record:
        return ro.Record(self._release_file("rollout.json"))

    def held_rollout(self) -> dict[str, Any] | None:
        """The rollout in waves that stopped before it reached every host, with what it has done so far."""
        return self.rollout_record().load()

    def rollout_settings(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        return ro.settings_of(state or self.state())

    def configure_rollout(self, changes: dict[str, Any]) -> dict[str, Any]:
        """Set the rollout mode and limits. Only the keys given change; every value is checked against its bounds."""
        state = self.state()
        merged = {**state["features"].get("rollout", {}), **{k: v for k, v in changes.items() if v is not None}}
        self.store.configure_feature(state, "rollout", merged)
        self.events.append({"kind": "configure-rollout"})
        return ro.normalize_settings(merged)

    def wave_plan(self, plan: actions.Plan, state: dict[str, Any] | None = None, canary: str | None = None) -> list[ro.Wave]:
        state = state or self.state()
        names = list(dict.fromkeys(step.node for step in plan.steps))
        return ro.plan_waves(state["nodes"], names, self.rollout_settings(state), canary=canary)

    def _rollout_manifest_file(self) -> Path:
        return self._release_file("rollout-manifest.json")

    def _wave_health(self, state: dict[str, Any], log: Callable[[str], None]) -> Callable[[list[str]], tuple[bool, str]]:
        """The reading between waves: error rate, latency and lag of the hosts that changed, from the Prometheus of the monitoring host."""
        settings = ro.settings_of(state)
        host = ro.monitoring_host(state)
        targets = self.targets(state)

        def query(promql: str) -> float | None:
            from urllib.parse import quote

            url = f"http://127.0.0.1:9090/api/v1/query?query={quote(promql, safe='')}"
            r = self.transport.run(targets[host], f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T prometheus wget -qO- '{url}'", timeout=60)
            if not r.ok:
                raise ro.RolloutError("Prometheus on the monitoring host did not answer")
            try:
                result = json.loads(r.stdout)["data"]["result"]
                return float(result[0]["value"][1]) if result else None
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise ro.RolloutError("Prometheus returned a result Fleet cannot read") from exc

        def check(hosts: list[str]) -> tuple[bool, str]:
            if host is None or host not in targets:
                log("Monitoring is off: the waves are gated by the per-host checks only")
                return True, ""
            reading = ro.read_wave(hosts, settings, query)
            ok, detail = ro.judge(reading, settings)
            log(f"Wave reading: error rate {reading.error_rate_percent if reading.error_rate_percent is not None else 'no traffic'}, "
                f"95th percentile {reading.p95_latency_ms if reading.p95_latency_ms is not None else 'no data'}, "
                f"store lag {reading.store_lag_seconds if reading.store_lag_seconds is not None else 'no data'}: {'within limits' if ok else 'OVER A LIMIT'}")
            return ok, detail

        return check

    def abandon_rollout(self, *, log: Callable[[str], None] | None = None) -> list[str]:
        """Return every host a halted rollout changed to the previous release, side by side within the rollout bounds, and end the rollout."""
        record = self.rollout_record()
        data = record.load()
        if not data:
            raise ValidationError("No rollout in waves is held")
        state = self.state()
        hosts = list(data.get("changed", []))
        self._missing_access(state, hosts)
        say = log or self.say
        back = self._engine(state).return_hosts(hosts, self.rollout_settings(state), record, log=say) if hosts else []
        if back:
            say(f"Could not return {', '.join(back)}; run the rollback again")
            return [h for h in hosts if h not in back]
        record.clear()
        self._rollout_manifest_file().unlink(missing_ok=True)
        (self.work / "journal" / "current.json").unlink(missing_ok=True)
        return hosts

    def resume_rollout(self, *, log: Callable[[str], None] | None = None) -> actions.Outcome:
        """Continue a held rollout with the same verified release. Finished hosts and passed waves are skipped."""
        path = self._rollout_manifest_file()
        held = self.held_rollout()
        if held and held.get("kind") == "config":
            return self.apply_config(log=log, waves=True, resume=True)
        if not held or not path.exists():
            raise ValidationError("No rollout in waves is held")
        return self.upgrade(json.loads(path.read_text(encoding="utf-8")), waves=True, log=log)

    def upgrade_plan(self, document: dict[str, Any] | None = None, *, key_pem: str | None = None, canary: str | None = None,
                     archives: list[Path] | None = None, waves: bool = False, drain: bool | None = None) -> tuple[actions.Plan, dict[str, Any], mf.Diff]:
        manifest = self.verify_release(document or self.automatic_release(), key_pem=key_pem)
        state = self.state()
        current = self.release_manifest()
        ha_standby = (state.get("ha") or {}).get("standby")
        held = self.held_canary()
        if held and held["manifest"] != hashlib.sha256(mf.canonical(manifest)).hexdigest():
            raise ValidationError(f"{held['node']} runs a canary that is not finished. Run that update again to promote it, or abandon it with rollback --canary")
        rolling = self.held_rollout()
        if rolling and rolling["manifest"] != hashlib.sha256(mf.canonical(manifest)).hexdigest():
            raise ValidationError("A rollout in waves is held. Resume it with `rollout resume`, or return its hosts with `rollout rollback`, before another release")
        if waves and not manifest.get("mixed_versions_ok", True):
            raise ValidationError("This release needs every host to change together; leave out --waves")
        if waves and held:
            raise ValidationError("A canary is held; promote it, or abandon it with rollback --canary, before a rollout in waves")
        if canary and not waves and not manifest.get("component"):
            raise ValidationError("--canary applies to a component update; a platform upgrade already goes one host at a time")
        for archive in archives or []:
            if not archive.is_file():
                raise ValidationError(f"{archive} is not a file")
        # A promotion keeps the canary's place in the order, so the finished steps are recognised.
        if drain is None:
            drain = self.rollout_settings(state)["drain"]
        # The upload scanner restarts on its own; the PoP keeps answering visitors.
        drain = drain and manifest.get("component") != "upload_scanner"
        plan = actions.plan_upgrade(state["nodes"], current, manifest, ha_standby=ha_standby, canary=None if waves else canary or (held or {}).get("node"),
                                    imports=bool(archives), drain=drain)
        if waves:
            self.wave_plan(plan, state, canary)  # a canary that this update does not change is refused here, before anything runs
        return plan, manifest, mf.diff(current, manifest)

    def upgrade(self, document: dict[str, Any] | None = None, *, key_pem: str | None = None, log: Callable[[str], None] | None = None,
                canary: str | None = None, archives: list[Path] | None = None, waves: bool | None = None, drain: bool | None = None) -> actions.Outcome:
        document = document or self.automatic_release()
        if waves is None:
            waves = self.rollout_settings()["mode"] == "waves" and canary is None
        plan, manifest, _diff = self.upgrade_plan(document, key_pem=key_pem, canary=canary, archives=archives, waves=waves, drain=drain)
        state = self.state()
        self._missing_access(state, [s.node for s in plan.steps])
        if any(state["nodes"].get(s.node, {}).get("role") in {"control", "application", "database"} for s in plan.steps):
            # Before the control plane changes, so the database can be returned to this moment.
            self.recovery_ops().restore_point_before("upgrade")
        candidate = copy.deepcopy(state)
        old_release = candidate["global"]["release"]
        candidate["global"]["release"] = manifest["release"]
        # An image only the running release set (a component update) goes back to the new release's own choice.
        running = self.release_manifest() or {}
        dropped = set(running.get("env_images", {})) - set(manifest["env_images"])
        for node in candidate["nodes"].values():
            if node.get("release") == old_release:
                node["release"] = manifest["release"]
            kept = {key: value for key, value in node.get("extra_env", {}).items() if key not in dropped}
            node["extra_env"] = {**kept, **manifest["env_images"]}
        origin_probe_allowed = self._origin_probe_allowed(candidate)
        self.store.validate(candidate, require_secrets=False)
        self.store._write(candidate)
        self._render(candidate, origin_probe_allowed=origin_probe_allowed)
        built = self._engine(candidate, mixed_versions_ok=bool(manifest.get("mixed_versions_ok", True)), archives=archives)
        say = log or self.say
        if waves:
            digest = hashlib.sha256(mf.canonical(manifest)).hexdigest()
            wave_list = self.wave_plan(plan, candidate, canary)
            record = self.rollout_record()
            record.start(digest, wave_list)
            atomic_json(self._rollout_manifest_file(), document, 0o600)
            for line in ro.describe_waves(wave_list, candidate["nodes"], ro.settings_of(candidate)):
                say(line)
            outcome = built.apply_waves(plan, manifest, wave_list, ro.settings_of(candidate), record, health=self._wave_health(candidate, say), log=say)
        else:
            outcome = built.apply(plan, manifest, log=say, hold_after=canary)
        if outcome.halted:
            # The hosts the rollout did not reach keep the previous release, so the recorded release stays as it was until the rollout finishes.
            self.store._write(state)
        elif outcome.held:
            # Only the canary changed. The recorded release stays as it was until the update is promoted.
            self.store._write(state)
            self._release_file("canary.json").parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_json(self._release_file("canary.json"), {"node": canary, "manifest": hashlib.sha256(mf.canonical(manifest)).hexdigest()}, 0o600)
        elif outcome.ok:
            current = self.release_manifest()
            releases = self.work / RELEASES
            releases.mkdir(parents=True, exist_ok=True, mode=0o700)
            if current:
                atomic_json(releases / "previous.json", current, 0o600)
            atomic_json(releases / "current.json", manifest, 0o600)
            (self.work / "journal" / "current.json").unlink(missing_ok=True)
            self._release_file("canary.json").unlink(missing_ok=True)
            if waves:
                self.rollout_record().clear()
                self._rollout_manifest_file().unlink(missing_ok=True)
            # A PoP that an interrupted run left out of DNS, when this run had no step to put it back.
            drainer = self._upgrade_drain()
            for name in drainer.drained():
                if name in state["nodes"]:
                    returned, why = drainer.back(name, say)
                    say(f"{name}: {why}" if returned else f"{name}: NOT back in DNS: {why}")
            # The control plane now runs the new release, so it can enroll a DNS node that predates the agent.
            if self.enroll_dns_nodes(say):
                followed = self.apply_config(log=say, dns_agents=False)
                if not followed.ok:
                    say(f"The DNS agent was not started on {followed.failed}: {followed.detail}. Run apply-config after you fix it")
        elif manifest["release"] == old_release:
            # A failed component update leaves the recorded images as they were.
            self.store._write(state)
        else:
            # The fleet stays on the previous release: restore the recorded release in state.
            reverted = copy.deepcopy(candidate)
            reverted["global"]["release"] = old_release
            for node in reverted["nodes"].values():
                if node.get("release") == manifest["release"]:
                    node["release"] = old_release
            self.store._write(reverted)
        return outcome

    def abandon_canary(self, *, log: Callable[[str], None] | None = None) -> list[str]:
        """Return the one host a held update changed to what the rest of the fleet runs."""
        held = self.held_canary()
        if not held:
            raise ValidationError("No canary is held")
        state = self.state()
        self._missing_access(state, [held["node"]])
        rolled = self._engine(state)._rollback([held["node"]], [], log or self.say)
        if rolled == [held["node"]]:
            self._release_file("canary.json").unlink(missing_ok=True)
            (self.work / "journal" / "current.json").unlink(missing_ok=True)
        return rolled

    def rollback(self, scope: list[str] | None = None, *, log: Callable[[str], None] | None = None) -> list[str]:
        if self.held_canary():
            raise ValidationError("A canary is held; promote it, or abandon it with rollback --canary")
        if self.held_rollout():
            raise ValidationError("A rollout in waves is held; resume it with `rollout resume`, or return its hosts with `rollout rollback`")
        current, previous = self.release_manifest(), self.release_manifest("previous")
        if not current or not previous:
            raise ValidationError("There is no previous release to return to")
        mf.rollback_allowed(current, previous)
        state = self.state()
        component_only = current["release"] == previous["release"]
        names = scope or actions.order_nodes(state["nodes"])
        if component_only and not scope:
            # Only these hosts changed; the others hold an older previous bundle that must not be restored.
            changed = mf.diff(previous, current)
            names = [n for n in names if mf.node_needs_restart(state["nodes"][n]["role"], changed, current)]
        self._missing_access(state, names)
        engine = self._engine(state)
        say = log or self.say
        targets = self.targets(state)
        already = []
        for n in names:
            running = self.transport.run(targets[n], f"cat {actions.REMOTE_ROOT}/RELEASE 2>/dev/null").stdout.strip()
            if running == previous["release"] and not component_only:
                say(f"{n}: already runs {running}")
                already.append(n)
        rolled = already + engine._rollback([n for n in names if n not in already], [], say)
        if not scope and set(rolled) == set(names):
            candidate = copy.deepcopy(state)
            was = candidate["global"]["release"]
            candidate["global"]["release"] = previous["release"]
            for node in candidate["nodes"].values():
                if node.get("release") == was:
                    node["release"] = previous["release"]
                added = set(current.get("env_images", {})) - set(previous.get("env_images", {}))
                kept = {key: value for key, value in node.get("extra_env", {}).items() if key not in added}
                node["extra_env"] = {**kept, **previous.get("env_images", {})}
            self.store.validate(candidate, require_secrets=False)
            self.store._write(candidate)
            releases = self.work / RELEASES
            atomic_json(releases / "current.json", previous, 0o600)
            (releases / "previous.json").unlink(missing_ok=True)
        return rolled

    # -- inventory --------------------------------------------------------------------------------------
    def inventory(self) -> dict[str, dict[str, Any]]:
        """The last hardware and system inventory of each host, as recorded by `collect_inventory`."""
        out: dict[str, dict[str, Any]] = {}
        for name in self.state()["nodes"]:
            path = self.work / INVENTORY / f"{name}.json"
            if path.exists():
                try:
                    out[name] = json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    continue
        return out

    def collect_inventory(self, names: list[str] | None = None, *, workers: int = 6) -> dict[str, dict[str, Any]]:
        """Read the inventory of the given hosts (all when none are named) in parallel and record each one that answered."""
        from concurrent.futures import ThreadPoolExecutor

        state = self.state()
        targets = self.targets(state)
        chosen = [n for n in (names or sorted(state["nodes"])) if n in state["nodes"]]
        if self.progress:
            self.progress.plan([{"id": f"{n}:inventory", "node": n, "kind": "inventory", "label": f"{n}: read hardware"} for n in chosen])

        def one(name: str) -> tuple[str, dict[str, Any] | None, str]:
            if name not in targets:
                return name, None, "no SSH login saved"
            if self.progress:
                self.progress.step(f"{name}:inventory", "running")
            try:
                inv = collect_inventory(self.transport, targets[name])
            except SshError as exc:
                return name, None, str(exc)
            return name, inv or None, "" if inv else "the host answered, but not with an inventory"

        out: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(chosen) or 1))) as pool:
            for name, inv, problem in pool.map(one, chosen):
                if inv:
                    atomic_json(self.work / INVENTORY / f"{name}.json", inv, 0o600)
                    out[name] = inv
                    self.say(f"{name}: {inv.get('cpu_cores') or '?'} cores, {round((inv.get('mem_total_mb') or 0) / 1024, 1)} GB memory, {inv.get('kernel')}")
                else:
                    self.say(f"{name}: no inventory ({problem})")
                if self.progress:
                    self.progress.step(f"{name}:inventory", "ok" if inv else "failed", problem)
        return out

    def probe_nodes(self, *, workers: int = 6) -> dict[str, dict[str, Any]]:
        """A read-only look at every host right now, for the live view. Nothing is recorded; an unreachable host is a result, not an error."""
        from concurrent.futures import ThreadPoolExecutor

        state = self.state()
        targets = self.targets(state)

        def one(name: str) -> tuple[str, dict[str, Any]]:
            if name not in targets:
                return name, {"ok": False, "error": "No SSH login saved"}
            try:
                inv = collect_inventory(self.transport, targets[name])
            except SshError as exc:
                return name, {"ok": False, "error": str(exc)[:200]}
            return name, ({"ok": True, "inventory": inv} if inv else {"ok": False, "error": "The host answered without an inventory"})

        names = sorted(state["nodes"])
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(names) or 1))) as pool:
            return dict(pool.map(one, names))

    def container_log(self, name: str, container: str, lines: int = 300) -> str:
        """The tail of one container's log, read-only. The container must be one the host reported, so the name never reaches a shell unchecked."""
        import re as _re

        if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", container):
            raise ValidationError("That is not a container name")
        known = {c["name"] for c in (self.inventory().get(name) or {}).get("containers", [])}
        if container not in known:
            raise ValidationError("Fleet has not seen that container on this host. Refresh the hardware inventory first.")
        target = self.targets().get(name)
        if target is None:
            raise ValidationError("No SSH login saved for this host")
        result = self.transport.run(target, f"docker logs --tail {int(max(1, min(lines, 1000)))} --timestamps {container} 2>&1", timeout=30)
        return redact((result.stdout or result.stderr)[-200_000:])

    # -- checks and security ----------------------------------------------------------------------------
    def doctor(self, only: list[str] | None = None) -> list[Check]:
        state = self.state()
        targets = {n: t for n, t in self.targets(state).items() if only is None or n in only}
        roles = {n: v["role"] for n, v in state["nodes"].items()}
        mon = state["features"]["monitoring"]
        hosts = {n for n, v in state["nodes"].items() if v["role"] == "monitoring"} | ({n for n, v in state["nodes"].items() if v["role"] == "control"} if mon["mode"] == "colocated" else set())
        checks = run_checks(self.transport, targets, state["global"]["release"], roles, hosts, self.progress, state=state)
        missing = [n for n in state["nodes"] if n not in targets and (only is None or n in only)]
        extra = [Check(n, "SSH access stored", False, "run node-ssh") for n in missing]
        ingress = self.work / "ha" / "ingress.crt"
        if (state.get("ha") or {}).get("standby") and ingress.exists():
            import subprocess

            ok = subprocess.run(["openssl", "x509", "-noout", "-checkend", str(30 * 86400)], input=ingress.read_bytes(), capture_output=True, check=False).returncode == 0
            extra.append(Check("fleet", "Standby control certificate valid for 30 days", ok, "" if ok else "run `control refresh-ingress`"))
        if state["features"]["backups"]["mode"] != "disabled" and any(v["role"] == "control" for v in state["nodes"].values()):
            try:
                verified = ControlActions(self).verified_backup_count()
            except FleetError:
                verified = -1
            if verified == 0:
                extra.append(Check("fleet", "A verified backup exists", False, "the recovery point is nothing; run `backup-now`"))
        if network.enabled(state):
            for link in NetworkOps(self).status()["links"]:
                extra.append(Check(" <-> ".join(link["nodes"]), f"Private network link ({link['path'] or 'missing'})", not link["problem"], link["problem"]))
        return checks + extra

    def security_status(self) -> list[dict[str, Any]]:
        from .security import classify

        return classify(self.release_manifest(), self.repo_root)


class ControlActions:
    """Backups, restores and update requests of the control plane, run on a control node through its own artisan commands."""

    def __init__(self, engine: FleetEngine) -> None:
        self.e = engine

    def _read_control(self, state: dict[str, Any], node: str | None, expression: str) -> Any:
        _, target = self._control(state, node)
        php = ('require "vendor/autoload.php"; $app=require "bootstrap/app.php"; '
               '$app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); '
               f'echo json_encode({expression}, JSON_THROW_ON_ERROR);')
        command = f'cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T core php -r {shlex.quote(php)}'
        result = self.e.transport.run(target, command, check=True)
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise ValidationError('Cannot read control backup state from the control node.') from exc

    def _control(self, state: dict[str, Any], name: str | None) -> tuple[str, Target]:
        if name is None:
            section = state.get("ha") or {}
            name = section.get("active") or next((n for n, v in sorted(state["nodes"].items()) if v["role"] == "control"), None)
        if name is None or name not in state["nodes"] or state["nodes"][name]["role"] != "control":
            raise ValidationError("A control node is required")
        targets = self.e.targets(state)
        if name not in targets:
            raise ValidationError(f"No SSH access stored for {name}; run node-ssh first")
        return name, targets[name]

    # -- update requests ----------------------------------------------------------------------------------
    # The Admin panel only records that an update is wanted. Fleet reads that over its own SSH access, deploys a signed
    # release as it always does, and reports the outcome. The panel gets no way to reach Fleet or any host.
    def _updates(self, arguments: str) -> str:
        _, target = self._control(self.e.state(), None)
        result = self.e.transport.run(target, f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T core php artisan cdnf:updates {arguments}", check=True)
        lines = result.stdout.strip().splitlines()
        return lines[-1] if lines else ""

    def update_requests(self) -> list[dict[str, Any]]:
        try:
            rows = json.loads(self._updates("list"))
        except ValueError as exc:
            raise ValidationError("Cannot read the update requests from the control node.") from exc
        if not isinstance(rows, list):
            raise ValidationError("Cannot read the update requests from the control node.")
        return rows

    def report_update(self, request: str, status: str, *, release: str | None = None, manifest: str | None = None, detail: str | None = None,
                      ruleset: str | None = None, image: str | None = None, hosts: str | None = None) -> None:
        options = {"status": status, "release": release, "manifest": manifest, "detail": detail, "ruleset": ruleset, "image": image, "hosts": hosts}
        given = " ".join(f"--{name}={shlex.quote(value)}" for name, value in options.items() if value)
        self._updates(f"report {shlex.quote(request)} {given}")

    def _report_outcome(self, request: str, status: str, detail: str | None = None, *, ruleset: str | None = None, hosts: str | None = None) -> None:
        """A report that cannot be delivered never changes what happened to the fleet; the operator is told instead."""
        try:
            self.report_update(request, status, detail=detail, ruleset=ruleset, hosts=hosts)
        except FleetError as exc:
            self.e.say(f"The panel was not told that request {request} is {status}: {exc}")

    def request_component(self, request: str) -> str:
        row = next((row for row in self.update_requests() if row.get("id") == request), None)
        if row is None:
            raise ValidationError(f"There is no unfinished update request {request}")
        return str(row.get("component"))

    def _ruleset_of(self, image: str) -> str | None:
        """The rule engine and rule set commits an edge image was built from, read on a host that has pulled it."""
        state = self.e.state()
        name = next((n for n, node in state["nodes"].items() if node["role"] in {"edge", "dns-edge"}), None)
        if name is None:
            return None
        try:
            result = self.e.transport.run(self.e.targets(state)[name], f"docker run --rm --network none --entrypoint cat {shlex.quote(image)} /etc/cdnfoundry/ruleset-versions.json")
            versions = json.loads(result.stdout)
        except (SshError, ValueError, KeyError):
            return None
        return json.dumps({key: versions[key] for key in ("crs", "modsecurity")}) if result.ok and {"crs", "modsecurity"} <= set(versions) else None

    @staticmethod
    def host_results(plan: actions.Plan, outcome: actions.Outcome) -> str:
        """What each host the update touches ended on, as reported by its own health gate."""
        hosts = {}
        for node in dict.fromkeys(step.node for step in plan.steps):
            if node in outcome.rolled_back:
                hosts[node] = "rolled_back"
            elif (outcome.failed or "").split(":", 1)[0] == node:
                hosts[node] = "failed"
            else:
                hosts[node] = "updated" if f"{node}:gate" in outcome.done else "unchanged"
        return json.dumps(hosts)

    def upgrade_for_request(self, request: str, document: dict[str, Any], *, key_pem: str | None = None, canary: str | None = None,
                            archives: list[Path] | None = None, waves: bool | None = None, drain: bool | None = None) -> actions.Outcome:
        from . import release as rel

        if waves is None:
            waves = self.e.rollout_settings()["mode"] == "waves" and canary is None
        held = self.e.held_canary() or self.e.held_rollout()
        # A plain upgrade keeps the call it always made.
        extra = ({"waves": True} if waves else {}) | ({} if drain is None else {"drain": drain})
        plan, manifest, _diff = self.e.upgrade_plan(document, key_pem=key_pem, canary=canary, archives=archives, **extra)
        # Reported before anything changes, so an unknown or already finished request stops the upgrade here. A promoted canary is already deploying.
        if not held:
            image = manifest.get("env_images", {}).get(rel.COMPONENT_IMAGES.get(manifest.get("component", ""), ""))
            self.report_update(request, "deploying", release=manifest["release"], manifest=hashlib.sha256(mf.canonical(manifest)).hexdigest(), image=image)
        if not plan.steps:
            self._report_outcome(request, "succeeded", "Every host already runs this release")
            return actions.Outcome(True, [])
        try:
            outcome = self.e.upgrade(document, key_pem=key_pem, canary=canary, archives=archives, **extra)
        except BaseException:
            self._report_outcome(request, "failed", "Fleet stopped before the upgrade finished; see its log")
            raise
        hosts = self.host_results(plan, outcome)
        if outcome.held and not outcome.halted:
            self._report_outcome(request, "deploying", f"Canary on {canary}; waiting for the operator to promote it", hosts=hosts)
            return outcome
        image = manifest.get("env_images", {}).get("CDNF_EDGE_RUNTIME_IMAGE")
        ruleset = self._ruleset_of(image) if outcome.ok and image else None
        self._report_outcome(request, "succeeded" if outcome.ok else "failed", None if outcome.ok else f"{outcome.failed or 'The upgrade'} failed; see the Fleet log",
                             ruleset=ruleset, hosts=hosts)
        return outcome

    def rollback_for_request(self, request: str, *, canary: bool = False) -> list[str]:
        rolled = self.e.abandon_canary() if canary else self.e.rollback(None)
        self._report_outcome(request, "rolled_back", hosts=json.dumps({node: "rolled_back" for node in rolled}))
        return rolled

    def report_patch(self, outcome: dict[str, Any]) -> None:
        """Tell the Admin panel what a security patch run did. An undeliverable report never changes what happened."""
        data = {k: outcome.get(k) for k in ("release", "result", "detail", "mode") if outcome.get(k) is not None}
        data["at"] = outcome.get("at") or utc_now()
        try:
            self._updates(f"patched --data={shlex.quote(json.dumps(data))}")
        except FleetError as exc:
            self.e.say(f"The panel was not told about the security patch run: {exc}")

    def report_upstream(self, releases: list[dict[str, Any]]) -> None:
        self._updates(f"available --data={shlex.quote(json.dumps(releases))}")

    def backup_now(self) -> str:
        state = self.e.state()
        if state["features"]["backups"]["mode"] == "disabled":
            raise ValidationError("Backups are disabled; run configure-backups first")
        name, target = self._control(state, None)
        r = self.e.transport.run(target, f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T core php artisan cdnf:backups:create --wait", check=True)
        try:
            receipt = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise ValidationError('The backup command returned no readable receipt. Refresh backup history before retrying.') from exc
        if not isinstance(receipt, dict) or receipt.get('status') != 'succeeded' or not receipt.get('snapshot_id') or not receipt.get('verified_at'):
            raise ValidationError('The backup did not return a verified snapshot. Refresh backup history and check the control node.')
        return json.dumps(receipt)

    def backups(self) -> list[dict[str, Any]]:
        """Read the latest 25 durable receipts, including backups started outside Fleet."""
        expression = ('Illuminate\\Support\\Facades\\DB::table("backups")'
               '->orderByDesc("created_at")->orderByDesc("id")->limit(25)'
               '->get(["id","status","snapshot_id","size_bytes","created_at","verified_at"])')
        try:
            rows = self._read_control(self.e.state(), None, expression)
        except ValidationError as exc:
            raise ValidationError('Cannot read backup history from the control node.') from exc
        if not isinstance(rows, list) or len(rows) > 25 or any(not isinstance(row, dict) or 'status' not in row for row in rows):
            raise ValidationError('The control node returned an invalid backup history.')
        return rows

    def verified_backup_count(self) -> int:
        """How many backups the control database records as succeeded and verified against the repository."""
        state = self.e.state()
        try:
            return int(self._read_control(state, None, 'Illuminate\\Support\\Facades\\DB::table("backups")->where("status", "succeeded")->whereNotNull("verified_at")->count()'))
        except (ValueError, TypeError, ValidationError, SshError):
            return -1

    def ensure_recovery_point(self, log: Callable[[str], None] | None = None) -> bool:
        """Take the first backup and confirm it is recorded as verified. A fleet whose only recovery point is "nothing" is not ready.

        Returns False when backups are disabled by choice, which the caller reports as a warning rather than success. Raises when
        a backup was expected and did not verify.
        """
        say = log or self.e.say
        if self.e.state()["features"]["backups"]["mode"] == "disabled":
            return False
        if self.verified_backup_count() > 0:
            return True
        say("No verified backup exists yet; taking the first one before reporting the install ready")
        self.backup_now()
        if self.verified_backup_count() < 1:
            raise ValidationError("The first backup finished but is not recorded as verified. The install is not ready: fix the backup repository, then run `backup-now`")
        return True

    def restore_plan(self, node: str, snapshot: str, overwrite_live: bool) -> dict[str, Any]:
        state = self.e.state()
        name, target = self._control(state, node)
        count = int(self._read_control(state, name, 'Illuminate\\Support\\Facades\\Schema::hasTable("users") ? Illuminate\\Support\\Facades\\DB::table("users")->count() : 0'))
        if count < 0:
            raise ValidationError(f"Could not read the state of {name}; is the control node running?")
        if count > 0 and not overwrite_live:
            raise ValidationError(f"{name} holds {count} user(s). Restore into a fresh control node, or pass --overwrite-live with the preflight --operation.")
        return {"node": name, "snapshot": snapshot, "replaces": f"{count} user(s) and all control data on {name}" if count else f"nothing: {name} is empty", "confirm": f"RESTORE {snapshot}"}

    def restore(self, node: str, snapshot: str, confirm: str | None, *, overwrite_live: bool = False, operation: str | None = None) -> str:
        plan = self.restore_plan(node, snapshot, overwrite_live)
        if confirm != plan["confirm"]:
            raise ValidationError(f"Type exactly: {plan['confirm']}")
        if overwrite_live and not operation:
            raise ValidationError("Overwriting a live control node needs the preflight operation UUID (--operation)")
        state = self.e.state()
        _, target = self._control(state, node)
        arg = operation if (overwrite_live and operation) else f"--snapshot={snapshot}"
        r = self.e.transport.run(
            target, f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod run --rm --no-deps -e BACKUP_RESTORE_ALLOWED=true core php artisan cdnf:backups:restore {arg}", check=True,
        )
        return r.stdout.strip()[-300:]


MOVE_CONFIRMATION = "MOVE CONTROL DATABASE"
# Writers that stop while the data moves. DNS and HTTP traffic never pass through them, so serving continues from the last published state.
MOVE_WRITERS = ("web", "horizon", "scheduler", "notifier", "edge-control")
# Tables whose rows the backup and the restore themselves change, which a before-and-after comparison must leave out.
MOVE_VOLATILE_TABLES = ("cache", "cache_locks", "jobs", "failed_jobs", "job_batches", "sessions", "audit_logs", "backups", "operations")


class ControlDatabaseMove:
    """Move the control database from the control node's embedded PostgreSQL to a server the operator runs.

    The data travels through a verified backup and the control plane's own restore. The embedded volume is never touched, so a failed move
    returns to it. Writers stop while the data moves; DNS and HTTP traffic do not pass through them.
    """

    def __init__(self, engine: FleetEngine) -> None:
        self.e = engine
        self.control = ControlActions(engine)

    def plan(self, config: dict[str, Any]) -> dict[str, Any]:
        state = self.e.state()
        entry = databases.normalize("control", {**config, "mode": "remote"})
        if databases.settings(state, "control")["mode"] != "embedded":
            raise ValidationError("The control database is already remote. Move between servers with a backup and `restore`, or set it back with configure-database")
        if state["features"]["backups"]["mode"] == "disabled":
            raise ValidationError("The move goes through a verified backup; run configure-backups first")
        name, _ = self.control._control(state, None)
        path = self.e.store.secret_path("control-db-password")
        if not path.exists():
            raise ValidationError("Store the remote database password first: set-secret --secret control-db-password --from-file <file>")
        return {"node": name, "target": entry, "confirm": MOVE_CONFIRMATION,
                "steps": ["check the remote database from the control node", "stop the writers", "take a verified backup", "switch the control node to the remote database",
                          "restore the backup into it", "compare the rows", "start the writers"]}

    def _compose(self, command: str) -> str:
        return f"cd {actions.REMOTE_ROOT} && {actions.COMPOSE} {command}"

    def probe(self, target: Target, entry: dict[str, Any], password: str, ca_text: str | None) -> int:
        """Connect from the control node exactly as the application will, and count the tables. Secrets travel on standard input only."""
        quote = shlex.quote
        lines = ["set -eu", "CA=$(mktemp)"]
        if ca_text:
            lines += ["cat > \"$CA\" <<'CDNF_CA_END'", ca_text.strip(), "CDNF_CA_END"]
        trust = '"$CA"' if ca_text else "system"
        lines += [f"export PGPASSWORD={quote(password)} PGHOST={quote(entry['host'])} PGPORT={entry['port']} PGDATABASE={quote(entry['database'])} "
                  f"PGUSER={quote(entry['username'])} PGSSLMODE={entry['sslmode']} PGSSLROOTCERT={trust}",
                  "psql -Atc \"select 'tables=' || count(*) from information_schema.tables where table_schema='public'\""]
        script = "\n".join(lines) + "\n"
        result = self.e.transport.run(target, self._compose("run --rm --no-deps -T --entrypoint sh core -s"), stdin=script.encode(), timeout=180)
        if not result.ok:
            detail = (result.stderr or result.stdout or "no output").strip().splitlines()[-1][:240]
            raise ValidationError(f"The control node cannot use the remote database: {detail}")
        for line in result.stdout.splitlines():
            if line.startswith("tables="):
                return int(line.split("=", 1)[1])
        raise ValidationError("The remote database check returned no table count")

    def counts(self, state: dict[str, Any], node: str) -> dict[str, int]:
        skipped = ",".join(f'"{t}"' for t in MOVE_VOLATILE_TABLES)
        expression = ('collect(Illuminate\\Support\\Facades\\DB::select("select table_name from information_schema.tables where table_schema = \'public\' and table_type = \'BASE TABLE\'"))'
                      f'->pluck("table_name")->reject(fn ($t) => in_array($t, [{skipped}], true))'
                      '->mapWithKeys(fn ($t) => [$t => Illuminate\\Support\\Facades\\DB::table($t)->count()])->all()')
        rows = self.control._read_control(state, node, expression)
        if not isinstance(rows, dict) or not rows:
            raise ValidationError("The control node returned no table counts")
        return {str(k): int(v) for k, v in rows.items()}

    def move(self, config: dict[str, Any], confirm: str | None, *, log: Callable[[str], None] | None = None) -> dict[str, Any]:
        say = log or self.e.say
        plan = self.plan(config)
        if confirm != plan["confirm"]:
            raise ValidationError(f"Type exactly: {plan['confirm']}")
        state = self.e.state()
        name, target = self.control._control(state, None)
        password = self.e.store.read_secret("control-db-password")
        ca_file = config.get("ca_file")
        stored = databases.ca_path(self.e.store.state_dir, "control")
        ca_text = Path(str(ca_file)).read_text(encoding="utf-8") if ca_file else (stored.read_text(encoding="utf-8") if stored.exists() and not config.get("clear_ca") else None)
        say("Checking the remote database from the control node")
        tables = self.probe(target, plan["target"], password, ca_text)
        if tables:
            raise ValidationError(f"The remote database already holds {tables} table(s). Give the move an empty database")
        previous = state["features"].get("databases", {}).get("control")
        recovery = state["features"].get("database_recovery")
        stopped = False
        switched = False

        def writers(verb: str) -> None:
            names = " ".join(MOVE_WRITERS)
            self.e.transport.run(target, self._compose(f"{verb} {'--no-deps ' if verb == 'up -d' else ''}{names}"), check=True, timeout=600)

        def revert(reason: str) -> None:
            say(f"Returning to the embedded database: {reason}")
            if switched:
                restored = {"target": "control", "mode": "embedded"} if previous is None else {**previous, "target": "control"}
                self.e.store.configure_feature(self.e.state(), "databases", restored)
                if recovery:
                    self.e.store.configure_feature(self.e.state(), "database_recovery", recovery)
                self.e.apply_config(log=say)
            if stopped:
                writers("up -d")

        try:
            say("Stopping the writers")
            writers("stop")
            stopped = True
            self.e.recovery_ops().restore_point_before("database-move")
            before = self.counts(state, name)
            say("Taking a verified backup")
            receipt = json.loads(self.control.backup_now())
            snapshot = receipt["snapshot_id"]
            say("Switching the control node to the remote database")
            if recovery:
                say("Turning database recovery off: the remote server's provider keeps its log and backups")
                self.e.store.configure_feature(self.e.state(), "database_recovery", {"enabled": False})
                self.e.recovery_ops().stop_service()
            self.e.store.configure_feature(self.e.state(), "databases", {**config, "target": "control", "mode": "remote"})
            switched = True
            outcome = self.e.apply_config(log=say)
            if not outcome.ok:
                raise ValidationError(f"The control node did not activate on the remote database: {outcome.detail or outcome.failed}")
            say("Restoring the backup into the remote database")
            self.control.restore(name, snapshot, f"RESTORE {snapshot}")
            after = self.counts(self.e.state(), name)
            differing = {t: (before[t], after.get(t)) for t in before if before[t] != after.get(t)}
            if differing:
                raise ValidationError(f"The remote database holds different rows after the restore: {differing}")
            writers("up -d")
            stopped = False
        except Exception as exc:
            revert(str(exc))
            raise ValidationError(f"The move stopped and the control node is back on the embedded database. The embedded volume was not changed. Cause: {exc}") from exc
        return {"status": "moved", "node": name, "snapshot_id": snapshot, "tables_compared": len(before),
                "next": "The embedded control-db volume is still on the host and is no longer used. Keep it until you trust the remote server, then remove it by hand."}


class StandbySetup:
    """Everything Fleet already knows about a fleet, used to add the standby control node from a host address alone."""

    def __init__(self, engine: FleetEngine) -> None:
        self.e = engine

    def _run(self, target: Target, command: str) -> str:
        return self.e.transport.run(target, command, check=True).stdout

    def private_address(self, target: Target) -> str:
        """The node's one private (VPN or LAN) address. Replication must not cross the public internet, so Fleet will not guess."""
        from . import ha

        found: list[str] = []
        for line in self._run(target, "ip -o -4 addr show scope global").splitlines():
            parts = line.split()
            if len(parts) >= 4:
                address = parts[3].split("/")[0]
                try:
                    found.append(ha.validate_replication_address(address))
                except ValidationError:
                    continue
        found = sorted(set(found))
        if len(found) != 1:
            raise ValidationError(
                f"{target.name} has {'no private address' if not found else 'several private addresses: ' + ', '.join(found)}. "
                "Put both control nodes on a private network or VPN, or pass the address explicitly."
            )
        return found[0]

    def network_addresses(self, active: str, name: str, target: Target, host: str, options: dict[str, Any]) -> tuple[str, str]:
        """Give the pair a path before the standby is added: (standby address, active address). A proven private path, else a tunnel."""
        candidate = self.e.state()
        candidate["nodes"][name] = {"name": name, "role": "control", "public_ipv4": host, "public_ipv6": options.get("public_ipv6"),
                                    "enabled": True, "region": options.get("region") or "global"}
        candidate["ha"] = {"mode": "two-node", "active": active, "standby": name, "replication_address": {}}
        NetworkOps(self.e, targets={name: target}).apply(state=candidate, redeploy=False)
        state = self.e.state()
        return network.reach(state, active, name) or "", network.reach(state, name, active) or ""

    def ingress_certificate(self, state: dict[str, Any], active: Target) -> tuple[str, str]:
        """The certificate Caddy on the active node already holds for the control hostname, so nobody supplies one."""
        host = f"control.{state['global']['operator_domain']}"
        own = mg.tls_dir(self.e.work)
        if (own / "control.crt").exists() and (own / "control.key").exists():
            # An operator or Fleet-local certificate is what the active node serves, so the standby serves the same one.
            return (own / "control.crt").read_text(encoding="utf-8"), (own / "control.key").read_text(encoding="utf-8")
        base = f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T caddy"
        path = self._run(active, f"{base} find /data/caddy/certificates -type f -name {shlex.quote(host + '.crt')}").strip().splitlines()
        if not path:
            raise ValidationError(f"The active node's Caddy holds no certificate for {host} yet. Wait for it to be issued, then try again.")
        crt = path[0].strip()
        key = crt[:-4] + ".key"
        return self._run(active, f"{base} cat {shlex.quote(crt)}"), self._run(active, f"{base} cat {shlex.quote(key)}")

    def next_name(self, state: dict[str, Any]) -> str:
        n = 2
        while f"control-{n}" in state["nodes"]:
            n += 1
        return f"control-{n}"

    def add(self, host: str, *, name: str | None = None, ssh_port: int = 22, ssh_user: str = "root", replication_address: str | None = None,
            active_replication_address: str | None = None, certificate: Path | None = None, key: Path | None = None, **options: Any) -> dict[str, Any]:
        from .control_cli import Control

        e = self.e
        state = e.state()
        controls = [n for n, v in sorted(state["nodes"].items()) if v["role"] == "control"]
        if len(controls) != 1:
            raise ValidationError("add-standby needs exactly one existing control node")
        active_name = controls[0]
        targets = e.targets(state)
        if active_name not in targets:
            raise ValidationError(f"No SSH access stored for {active_name}; run node-ssh first")
        name = name or self.next_name(state)
        target = Target(name, host, ssh_port, ssh_user)
        e.public_key()
        save_target(e.work, target)
        e.transport.pin_host_key(target)
        e.say(f"{name}: installing prerequisites")
        e.transport.run(target, 'sh -s', stdin=actions.PREREQUISITES, check=True, timeout=actions.LONG_STEP_SECONDS)
        e.say("reading the private replication addresses and the control certificate from the nodes")
        if network.enabled(e.state()) and not replication_address and not active_replication_address:
            standby_address, active_address = self.network_addresses(active_name, name, target, host, options)
        else:
            standby_address = replication_address or self.private_address(target)
            active_address = active_replication_address or self.private_address(targets[active_name])
        if certificate and key:
            cert_text, key_text = certificate.read_text(encoding="utf-8"), key.read_text(encoding="utf-8")
        else:
            cert_text, key_text = self.ingress_certificate(state, targets[active_name])
        stage = e.work / "ha-incoming"
        stage.mkdir(mode=0o700, exist_ok=True)
        (stage / "ingress.crt").write_text(cert_text, encoding="utf-8")
        (stage / "ingress.key").write_text(key_text, encoding="utf-8")
        (stage / "ingress.key").chmod(0o600)
        manifest = e.release_manifest()
        if manifest:  # a node that may be promoted must run the same digest-pinned images as the active node
            options["extra_env"] = {**manifest["env_images"], **(options.get("extra_env") or {})}
        reachable = {**e.targets(e.state()), name: target}  # the standby is not in the plan yet, but Fleet must already reach it
        runner = VaultRunner(e.transport, reachable)
        control = Control(e.store, e.repo_root, e.output_dir, runner, say=e.say)
        try:
            result = control.add_standby(host, name=name, replication_address=standby_address, active_replication_address=active_address,
                                         certificate=stage / "ingress.crt", key=stage / "ingress.key", public_ipv4=host, **options)
        finally:
            (stage / "ingress.key").unlink(missing_ok=True)
        e.events.append({"kind": "add-standby", "node": name})
        return result

    def refresh(self) -> dict[str, Any]:
        """Re-read the control certificate from the active node (it renews there) and redeploy it to the standby."""
        e = self.e
        state = e.state()
        section = state.get("ha") or {}
        if not section.get("standby"):
            raise ValidationError("This fleet has no standby control node")
        active = e.targets(state)[section["active"]]
        cert_text, key_text = self.ingress_certificate(state, active)
        from .control_cli import Control

        stage = e.work / "ha-incoming"
        stage.mkdir(mode=0o700, exist_ok=True)
        (stage / "ingress.crt").write_text(cert_text, encoding="utf-8")
        (stage / "ingress.key").write_text(key_text, encoding="utf-8")
        (stage / "ingress.key").chmod(0o600)
        try:
            Control._validate_ingress_certificate(state, stage / "ingress.crt", stage / "ingress.key")
            ha_dir = e.work / "ha"
            (ha_dir / "ingress.crt").write_text(cert_text, encoding="utf-8")
            (ha_dir / "ingress.key").write_text(key_text, encoding="utf-8")
            (ha_dir / "ingress.key").chmod(0o600)
        finally:
            (stage / "ingress.key").unlink(missing_ok=True)
        outcome = e.apply_config()
        return {"ok": outcome.ok, "detail": outcome.detail}


def ha_action(engine: FleetEngine, action: str, **options: Any) -> dict[str, Any]:
    """The Phase 6 control commands, run with each node's stored key and pinned host key."""
    import argparse

    from . import control_cli

    if action == "add-standby":
        keep = {k: options[k] for k in ("name", "ssh_port", "ssh_user", "replication_address", "active_replication_address") if options.get(k) is not None}
        for k in ("certificate", "key"):
            if options.get(f"ingress_{k if k == 'key' else 'certificate'}"):
                keep[k] = Path(options["ingress_certificate" if k == "certificate" else "ingress_key"])
        extra = {k: options[k] for k in ("public_ipv6", "region", "bind_ipv4", "bind_ipv6", "edge_wait") if options.get(k) is not None}
        return StandbySetup(engine).add(options["host"], **keep, **extra)
    if action == "refresh-ingress":
        return StandbySetup(engine).refresh()
    state = engine.state()
    runner = VaultRunner(engine.transport, engine.targets(state))
    defaults = dict(
        control_action=action, repo_root=str(engine.repo_root), ssh_user="root", deploy_dir=actions.REMOTE_ROOT, ssh_command="ssh",
        edge_timeout=300, extra_env=[], control_address_family="ipv4", bind_ipv4="0.0.0.0", bind_ipv6=None, public_ipv6=None, region="global",
        old_active_is_powered_off=False, replication_address=None, active_replication_address=None, name="control-2",
    )
    args = argparse.Namespace(**{**defaults, **options})
    return control_cli.execute(args, engine.store, engine.output_dir, runner=runner, say=engine.say)
