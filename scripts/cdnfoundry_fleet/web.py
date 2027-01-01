"""Local fleet web: the Fleet CLI's engine behind server-rendered pages.

Binds to 127.0.0.1 only. It holds no state of its own: every request unlocks the vault, reads or changes fleet state
through the same engine the CLI uses, and seals it again. It never edits CDN state (domains, DNS, pools, TLS, users).
Long actions run in one background job; the job page refreshes itself and needs no JavaScript.
"""
from __future__ import annotations

import getpass
import html
import ipaddress
import http.server
import json
import re
import secrets
import socketserver
import tempfile
import threading
import time
import urllib.parse
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

from . import design
from . import manifest as mf
from . import octane
from .actions import Outcome, order_nodes
from .checks import Check
from .cli import EXIT_EXTERNAL, EXIT_OK
from .common import FleetError, ValidationError
from .engine import FleetEngine, StandbySetup, ha_action, ControlActions
from . import management as mg
from . import rollout as ro
from . import patches as sp
from .render import Renderer
from .security import classify
from .ssh import Target
from . import inventory as inv
from . import web_inventory as wv
from . import web_patches as wp
from . import web_design as wd
from . import web_topology as wt
from . import web_map as wm
from . import web_commands as wc
from . import topology as tp
from . import network
from .monitor import LiveHealth
from .network_ops import last_status
from .progress import Tracker
from .state import FleetState
from .vault import Vault

ASSETS = Path(__file__).parent / "web_assets"
# The seasonal decoration, drawn once for every CDNFoundry page. A Fleet tool copied without the checkout goes without it.
SEASON_ASSETS = Path(__file__).resolve().parents[2] / "core/resources/season"
SEASON_FILES = {"season.css": "text/css", "season.js": "text/javascript", "new-year.svg": "image/svg+xml", "lunar-new-year.svg": "image/svg+xml", "nowruz.svg": "image/svg+xml"}
LOOPBACK = "127.0.0.1"
PAGES = [("/", "Overview"), ("/deploy", "Deploy"), ("/dns", "DNS names"), ("/tls", "Certificates"), ("/nodes", "Nodes"), ("/inventory", "Inventory"), ("/design", "Design"), ("/topology", "Topology"), ("/security", "Security"), ("/upgrade", "Upgrade"), ("/rollout", "Rollout"), ("/config", "Config"),
         ("/rollback", "Rollback"), ("/backups", "Backups"), ("/ha", "HA"), ("/databases", "Databases"), ("/network", "Network"), ("/clusters", "Clusters"), ("/secrets", "Secrets"), ("/history", "History")]
NAV_GROUPS = [
    ("Set up", ["/", "/deploy", "/dns", "/tls"]),
    ("Nodes", ["/nodes", "/inventory", "/design", "/topology", "/network"]),
    ("Operate", ["/upgrade", "/rollout", "/config", "/backups", "/ha", "/rollback", "/history", "/databases", "/clusters"]),
    ("Security", ["/security", "/secrets"]),
]
MAX_KEPT_JOBS = 20
HISTORY_LOG_LINES = 200
# Pages made of command forms: the changes each one can leave unfinished, as (name, engine operations, form that undoes it).
COMMAND_PAGES: dict[str, list[tuple[str, str, str]]] = {
    "/databases": [("database", "database_ops", "database-rollback")],
    "/network": [("private network", "network_ops", "network-rollback")],
    "/clusters": [("object store", "object_store_ops", "object-store-rollback"), ("monitoring", "monitoring_ops", "monitoring-rollback"), ("ClickHouse", "clickhouse_ops", "clickhouse-rollback")],
}
ROTATABLE = ["metrics-token", "telemetry-token", "edge-proxy-secret", "log-auth-token"]

HELP: dict[str, tuple[str, str]] = {
    "/": ("The state of your fleet at a glance.", "Follow the roadmap from top to bottom. Run the check any time to see which host needs attention."),
    "/deploy": ("Get your hosts installed in two steps.", "Step 1: connect the hosts, set the release, and enter locations. Step 2: review exactly what will happen, then confirm. Nothing reaches a server before you confirm."),
    "/dns": ("The DNS names you must create before the install.", "Create these records at the DNS provider of your operator domain, and the glue records at the registrar of your platform domain. Certificates for the control, telemetry, and Grafana names are requested when the control node starts, so the names must already point to it."),
    "/tls": ("Certificates for the control, Grafana, and telemetry names.", "By default Caddy asks Let's Encrypt for them when the control node starts. That fails if the names do not point at the host or ports 80 and 443 are closed. Upload your own certificate to skip that."),
    "/nodes": ("Your hosts and how Fleet logs in to them.", "Add a host here, or open one to change its SSH login or install it alone. Every host must accept the Fleet SSH key shown on the Deploy page."),
    "/inventory": ("The hardware and system of every host.", "Fleet reads each host over SSH: processor, memory, disks, kernel, Docker, time sync, and containers. Findings list what needs attention. Reading is read-only."),
    "/design": ("Which design fits, and where each server goes.", "Answer a few questions, compare designs, and choose one. Fleet then shows its places, proposes where a new server fits, and shows the install command. Nothing is installed, moved, or removed from this page."),
    "/topology": ("Whether the design survives the loss of a host, a location, or a provider.", "Fleet checks the roles, regions, locations, providers, and hardware you recorded against the placement rules in the documentation, lists each rule the design breaks with the change that fixes it, and names the next node to add. It changes nothing."),
    "/security": ("Security patches and known vulnerabilities of the running release.", "Fleet checks each patch itself before it installs it: the tag signer, the CI signature of the release, and that the patch changes only dependencies and image digests. The daily check on GitHub only tells Fleet when to look. A vulnerability without a patch is fixed by upgrading to a newer signed release."),
    "/upgrade": ("Move the whole fleet to a new signed release.", "Trust your CI signing key once, paste the signed release manifest, read the plan, then upgrade. Hosts update one at a time and roll back if a check fails."),
    "/rollout": ("How an upgrade moves through the fleet.", "One host at a time is the default. In waves, Fleet changes several hosts together, waits after each wave, and halts when the changed hosts pass a limit."),
    "/config": ("Push changed configuration to hosts.", "Use after you change hosts or settings. Fleet shows which bundles changed and swaps them in one host at a time, or in waves when the rollout mode is waves."),
    "/rollback": ("Return the whole fleet to the previous release.", "Use only if an upgrade went wrong. It is blocked when the release holds an irreversible database change; restore from backup then."),
    "/backups": ("Back up the fleet and restore a control node.", "Back up before every upgrade. Restoring needs a snapshot ID and typing RESTORE with it."),
    "/ha": ("Add and manage the standby control node.", "A standby lets the control plane survive the loss of one host. First point the DNS names and addresses, prepare the host, then deploy the standby. Add it after the first deploy works."),
    "/databases": ("Where the databases run, automatic failover, and return of the control database to any minute.", "Add a standby and a witness node first, then turn failover on. A change that pauses database writes says so and asks you to type a word. Show the plan before you run a change."),
    "/network": ("The private network between hosts and the options of their public interface.", "Show a plan or a status first. A change that cuts open connections says so and asks you to type a word. Fleet never starts one by itself."),
    "/clusters": ("Optional clusters: object store, monitoring and ClickHouse.", "Add the nodes on the Nodes page first. Show the plan before you run a change."),
    "/secrets": ("Rotate fleet secrets.", "Rotate one secret at a time. Hosts that use it are updated for you."),
    "/history": ("Everything Fleet has done, who did it, and the result.", "Use it to find out what changed before a problem started."),
}


def friendly_error(exc: Exception) -> str:
    """A form that arrives without a field or with a bad number is reported in words, not as a Python error."""
    if isinstance(exc, KeyError):
        return f"The form is missing the field {exc.args[0]!r}. Reload the page and try again."
    if isinstance(exc, ValueError) and str(exc).startswith("invalid literal for int()"):
        return "Enter a whole number."
    return str(exc)


def error_help(message: str) -> str:
    if "No SSH access stored" in message:
        return '<p>Fleet has no SSH login saved for that host. Open <a href="/deploy">Deploy</a> and save a login (user and SSH port), then add the Fleet key to the host.</p>'
    if "permission denied" in message.lower():
        return '<p>The host did not accept the Fleet key. The <a href="/deploy#connect">Deploy page</a> shows the key and the exact command to add it.</p>'
    return ""


def explain_ssh(message: str, node: str, login: str) -> tuple[str, str]:
    """Turn ssh's own words into what is wrong and what to do about it."""
    low = message.lower()
    if "permission denied" in low or "publickey" in low:
        return ("The host did not accept the Fleet key.", f"The key is not in the authorized keys of {login}. Add it with the command in step 1, then test again. If root login is disabled on that host, log in as another user with passwordless sudo and set that user on the host's page.")
    if "refused" in low:
        return ("Nothing is listening for SSH at that address and port.", "Check the port on the host's page, that sshd is running, and that the host firewall allows it.")
    if "timed out" in low or "timeout" in low:
        return ("The host did not answer in time.", "Check the IPv4 address, the cloud firewall or security group, and that the host is powered on.")
    if "could not resolve" in low or "no route" in low or "unreachable" in low:
        return ("This computer cannot reach that address.", "Check the IPv4 address on the Nodes page and your own network or VPN.")
    if "could not read a host key" in low:
        return ("Fleet could not read the host's SSH identity.", "Check the IPv4 address and port, and that sshd is running on the host.")
    if "host key" in low or "identification" in low:
        return ("The host key does not match the one Fleet saved.", "The server may have been reinstalled. If you expected that, a host key change must be reviewed before you continue; do not ignore it if you did not.")
    if "no ssh access stored" in low:
        return ("Fleet has no SSH login saved for this host yet.", "Open Deploy and save a login (user and SSH port) for it, or set it on the host's page.")
    return ("The connection failed.", message[-200:])


def require_loopback(host: str) -> str:
    if host != LOOPBACK:
        raise ValidationError(f"The fleet web binds to {LOOPBACK} only, not {host!r}")
    return host


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def state_word(kind: str, label: str) -> str:
    return f'<span class="state {kind}">{esc(label)}</span>'


def label_attribute(headers: list[str], column: int) -> str:
    """The column name of a value, shown over it when the table is laid out as one card per row. The first value names the row."""
    return f' data-label="{esc(headers[column])}"' if 0 < column < len(headers) and headers[column] else ""


def table(headers: list[str], rows: list[list[str]], numeric: set[int] | None = None, label: str = "Table") -> str:
    numeric = numeric or set()
    head = "".join(f'<th{" class=num" if i in numeric else ""}>{esc(h)}</th>' for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(f'<td{" class=num" if i in numeric else ""}{label_attribute(headers, i)}>{c}</td>' for i, c in enumerate(r)) + "</tr>" for r in rows)
    # fleet.js stacks a table that does not fit. Only without it can the box scroll, and then the keyboard must reach it.
    return f'<div class="tablewrap" role="region" tabindex="0" aria-label="{esc(label)}"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


# Phosphor Icons, regular weight (MIT): the monitor, sun, and moon of the theme button.
THEME_ICONS = {
    "system": "M208,40H48A24,24,0,0,0,24,64V176a24,24,0,0,0,24,24H208a24,24,0,0,0,24-24V64A24,24,0,0,0,208,40Zm8,136a8,8,0,0,1-8,8H48a8,8,0,0,1-8-8V64a8,8,0,0,1,8-8H208a8,8,0,0,1,8,8Zm-48,48a8,8,0,0,1-8,8H96a8,8,0,0,1,0-16h64A8,8,0,0,1,168,224Z",
    "light": "M120,40V16a8,8,0,0,1,16,0V40a8,8,0,0,1-16,0Zm72,88a64,64,0,1,1-64-64A64.07,64.07,0,0,1,192,128Zm-16,0a48,48,0,1,0-48,48A48.05,48.05,0,0,0,176,128ZM58.34,69.66A8,8,0,0,0,69.66,58.34l-16-16A8,8,0,0,0,42.34,53.66Zm0,116.68-16,16a8,8,0,0,0,11.32,11.32l16-16a8,8,0,0,0-11.32-11.32ZM192,72a8,8,0,0,0,5.66-2.34l16-16a8,8,0,0,0-11.32-11.32l-16,16A8,8,0,0,0,192,72Zm5.66,114.34a8,8,0,0,0-11.32,11.32l16,16a8,8,0,0,0,11.32-11.32ZM48,128a8,8,0,0,0-8-8H16a8,8,0,0,0,0,16H40A8,8,0,0,0,48,128Zm80,80a8,8,0,0,0-8,8v24a8,8,0,0,0,16,0V216A8,8,0,0,0,128,208Zm112-88H216a8,8,0,0,0,0,16h24a8,8,0,0,0,0-16Z",
    "dark": "M233.54,142.23a8,8,0,0,0-8-2,88.08,88.08,0,0,1-109.8-109.8,8,8,0,0,0-10-10,104.84,104.84,0,0,0-52.91,37A104,104,0,0,0,136,224a103.09,103.09,0,0,0,62.52-20.88,104.84,104.84,0,0,0,37-52.91A8,8,0,0,0,233.54,142.23ZM188.9,190.34A88,88,0,0,1,65.66,67.11a89,89,0,0,1,31.4-26A106,106,0,0,0,96,56,104.11,104.11,0,0,0,200,160a106,106,0,0,0,14.92-1.06A89,89,0,0,1,188.9,190.34Z",
}


def theme_button() -> str:
    """The icon button that cycles System, Light, and Dark; the style sheet shows the icon of the current choice."""
    icons = "".join(f'<svg data-icon="{choice}" viewBox="0 0 256 256" width="18" height="18" fill="currentColor" aria-hidden="true"><path d="{path}"/></svg>'
                    for choice, path in THEME_ICONS.items())
    return f'<button type="button" class="theme-toggle" data-theme-toggle data-choice="system" aria-label="Theme: System" title="Theme: System">{icons}</button>'


class Job(Tracker):
    def __init__(self, job_id: str, title: str) -> None:
        super().__init__()
        self.id, self.title = job_id, title


def season_head() -> str:
    return '<script type="module" src="/assets/season.js"></script>' if (SEASON_ASSETS / "season.js").is_file() else ""


class FleetWeb:
    def __init__(self, vault: Vault, repo_root: Path, output_dir: Path | None = None, *, transport_factory: Callable[[Path], Any] | None = None) -> None:
        self.vault, self.repo_root = vault, repo_root
        self.output_dir = output_dir or vault.path.parent / "bundles"
        self.transport_factory = transport_factory
        self.csrf = secrets.token_urlsafe(24)
        self.last_checks: list[Check] = []
        self.jobs: dict[str, Job] = {}
        self.seen_jobs: set[str] = set()
        self.write_lock = threading.Lock()
        self.live = LiveHealth(lambda: self.read(lambda e: e.probe_nodes()), self.write_lock.locked, interval=0)
        self.operator = getpass.getuser()
        self.pending_manifest: dict[str, str] = {}
        self.pending_deploy: dict[str, dict[str, Any]] = {}
        self.connections: dict[str, tuple[bool, str]] = {}
        self.dns_results: dict[str, tuple[bool, str]] = {}
        self.ha_plan: dict[str, str] = {}
        self.ha_results: dict[str, tuple[bool, str]] = {}
        self.backup_history: list[dict[str, Any]] | None = None
        self.backup_history_error = ''
        self.patch_found: sp.PatchCheck | None = None
        self.patch_error = ""
        self.topology_pairs: dict[str, Any] | None = None
        self.topology_pairs_error = ""
        self.topology_pairs_read = ""

    # -- engine access -----------------------------------------------------------------------------------
    def _engine(self, work: Path, log: Callable[[str], None] = lambda _m: None, progress: Tracker | None = None) -> FleetEngine:
        transport = self.transport_factory(work) if self.transport_factory else None
        return FleetEngine(work, self.repo_root, self.output_dir, transport=transport, say=log, progress=progress)

    def read(self, fn: Callable[[FleetEngine], Any]) -> Any:
        with self.vault.read_session() as work:
            return fn(self._engine(work))

    def exclusive(self) -> ExitStack:
        """The page's own lock and the Fleet lock that the CLI and the unattended patch run take too. Close it to release both."""
        if not self.write_lock.acquire(blocking=False):
            raise ValidationError("Another action is running; wait for it to finish")
        stack = ExitStack()
        stack.callback(self.write_lock.release)
        try:
            stack.enter_context(sp.fleet_lock(self.vault.path))
        except sp.LockHeld as exc:
            stack.close()
            raise ValidationError(str(exc)) from exc
        return stack

    def run_job(self, title: str, fn: Callable[[FleetEngine], Any], kind: str) -> Job:
        held = self.exclusive()
        job = Job(secrets.token_hex(6), title)
        self.jobs[job.id] = job
        for old in [j for j in self.jobs.values() if j.state != "running"][:-MAX_KEPT_JOBS]:
            del self.jobs[old.id]

        def work_fn() -> None:
            started = time.time()
            detail: dict[str, Any] = {"operator": self.operator, "title": title}
            state, text = "failed", ""
            try:
                with self.vault.session() as work:
                    engine = self._engine(work, job.line, job)
                    result = fn(engine)
                    ok = getattr(result, "ok", True)
                    if hasattr(result, "ok"):
                        detail |= {"failed": result.failed, "detail": result.detail, "rolled_back": result.rolled_back, "steps_done": len(result.done)}
                    detail["events"] = engine.events
                    text = "" if result is None or hasattr(result, "ok") else str(result)[:2000]
                    if hasattr(result, "ok") and not ok:
                        text = f"Stopped at {result.failed}: {result.detail}"[:2000]
                state = "ok" if ok else "failed"
            except Exception as exc:  # the job page reports it; nothing is sealed
                text = detail["error"] = str(exc)[:1000]
            finally:
                detail["seconds"] = round(time.time() - started, 1)
                detail["log"] = job.lines[-HISTORY_LOG_LINES:]
                detail["steps"] = [{"label": st["label"], "state": st["state"], "seconds": st["seconds"]} for st in job.steps][:200]
                try:
                    self.vault.record(kind, json.dumps(detail, sort_keys=True))
                finally:
                    try:
                        held.close()
                    finally:  # last, so that a finished action is saved, in the history, and does not refuse the next one
                        job.finish(state, text)

        threading.Thread(target=work_fn, daemon=True).start()
        return job

    # -- pages -------------------------------------------------------------------------------------------
    def layout(self, path: str, title: str, body: str, flash: str = "", refresh: bool = False, phase: str = "") -> str:
        titles = dict(PAGES)
        nav = "".join(
            f'<div class="nav-group"><span class="nav-label">{esc(label)}</span>'
            + "".join(f'<a href="{p}"{" aria-current=page" if p == path else ""}>{esc(titles[p])}</a>' for p in paths) + "</div>"
            for label, paths in NAV_GROUPS)
        notice = f'<p class="flash" role="status">{esc(flash)}</p>' if flash else ""
        notice = self._job_banner(path) + notice
        meta = '<noscript><meta http-equiv="refresh" content="2"></noscript>' if refresh else ""
        what, how = HELP.get(path, ("", ""))
        lede = f'<p class="lede">{esc(what)}</p>' if what else ""
        if phase:
            marks = [("plan", "Plan"), ("confirm", "Confirm"), ("progress", "Progress")]
            at = [k for k, _w in marks].index(phase)
            notice += ('<ol class="phases" aria-label="Where this action stands">' + "".join(
                f'<li{" aria-current=step" if i == at else ""} data-state="{"done" if i < at else ("now" if i == at else "next")}">{w}</li>' for i, (_k, w) in enumerate(marks)) + "</ol>")
        guide = f'<details class="help"><summary>About this page</summary><p>{esc(how)}</p></details>' if how else ""
        return (
            '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'{meta}<title>{esc(title)} - CDNFoundry Fleet</title><link rel="icon" href="/assets/favicon.svg" type="image/svg+xml"><link rel="stylesheet" href="/assets/fleet.css"><script src="/assets/fleet.js" defer></script>{season_head()}</head>'
            f'<body><div class="shell"><aside class="side"><div class="brand"><span>CDNFoundry Fleet</span><button type="button" class="menu-button" data-menu-toggle aria-expanded="false" aria-controls="fleet-nav" hidden>Menu</button>{theme_button()}</div><nav id="fleet-nav" aria-label="Fleet">{nav}</nav></aside>'
            f'<main><header class="page-head"><h1>{esc(title)}</h1>{lede}</header>{notice}{guide}{body}</main></div></body></html>'
        )

    # -- live view and inventory --------------------------------------------------------------------------
    def start_monitor(self, interval: int) -> None:
        """Probe the hosts on a timer so the screens stay current. 0 keeps probing manual."""
        self.live.stop()
        self.live = LiveHealth(lambda: self.read(lambda e: e.probe_nodes()), self.write_lock.locked, interval=interval)
        self.live.start()

    def hardware(self) -> dict[str, dict[str, Any]]:
        """The newest inventory of each host: what the live view saw, else what the last recorded read found."""
        stored = self.read(lambda e: e.inventory())
        return {**stored, **self.live.inventory}

    def live_json(self) -> str:
        snap = self.live.snapshot()
        running = next((j for j in self.jobs.values() if j.state == "running"), None)
        snap["job"] = {"id": running.id, "title": running.title, **running.snapshot()} if running else None
        snap["map"] = wm.live_view(self.fleet_map(self.read(lambda e: e.state())))
        return json.dumps(snap)

    def logs_text(self, node: str, container: str) -> str:
        return self.read(lambda e: e.container_log(node, container))

    def fleet_map(self, state: dict[str, Any]) -> dict[str, Any]:
        """The map model: states from the live probe and the last check, hardware from the last read, busy hosts from running actions."""
        results = self.results()
        busy = {st["node"] for job in self.jobs.values() if job.state == "running" for st in job.view()[0] if st["node"] and st["state"] == "running"}
        return wm.build(state, live=self.live.latest, results=results, hardware=self.hardware(), installed=self.installed(), busy=busy, now=time.time(), interval=self.live.interval)

    def _topology(self, state: dict[str, Any]) -> str:
        return wm.render(self.fleet_map(state))

    def _node_hardware(self, name: str, node: dict[str, Any]) -> str:
        i = self.hardware().get(name, {})
        live = self.live.latest.get(name)
        actions = ('<div class="actions">' + self.action_form(f"/nodes/{esc(name)}/check", "Check this host", primary=True, inline=True)
                   + self.action_form(f"/nodes/{esc(name)}/inventory", "Read hardware again", inline=True) + "</div>")
        if not i:
            note = (f'<p class="empty">{esc(live["error"])}</p>' if live and live["state"] == "offline" else '<p class="empty">Fleet has not read this host yet. Read the hardware to see its processor, memory, disks, and containers.</p>')
            return "<h2>Hardware and system</h2>" + note + actions
        history = self.live.history.get(name, [])
        trend = (f'<div class="trends"><div><span>Memory in use</span>{wv.sparkline([h["memory"] for h in history], "Memory in use")}</div>'
                 f'<div><span>Fullest disk</span>{wv.sparkline([h["disk"] for h in history], "Fullest disk")}</div>'
                 f'<div><span>Load per core</span>{wv.sparkline([h["load"] for h in history], "Load per core", 2.0)}</div></div>') if history else ""
        problems = inv.findings(node, i)
        return ("<h2>Hardware and system</h2>" + wv.hardware_card(i) + trend + "<h3>Needs attention</h3>" + wv.findings_list(problems, "Nothing needs attention on this host.")
                + wv.disks_and_nics(i, table) + "<h3>Containers</h3>" + wv.containers_table(name, i, table) + actions)

    def _inventory_page(self, nodes: dict[str, Any]) -> str:
        hardware = self.hardware()
        if not nodes:
            return '<p class="empty">No nodes yet. Add the control node on the Nodes page.</p>'
        results = self.results()
        groups = "<h2>Regions and PoPs</h2>" + wv.groups_table(nodes, table)
        data = [{"name": n, "role": nodes[n]["role"], "location": nodes[n].get("location"), "provider": nodes[n].get("provider"), "inventory": hardware.get(n), "live": self.live.latest.get(n), "check": results.get(n)} for n in sorted(nodes)]
        online = sum(1 for d in data if wv.live_state(d["live"], d["check"]) in {"online", "degraded"})
        found = [{"level": f["level"], "text": f"{n}: {f['text']}"} for n in sorted(nodes) for f in inv.findings(nodes[n], hardware.get(n, {}))] + inv.fleet_findings(hardware)
        head = (wv.summary_strip(inv.totals(hardware), online, len(nodes)) if hardware else "")
        refresh = '<div class="actions">' + self.action_form("/inventory/refresh", "Read hardware of every host", primary=not hardware, inline=True) + "</div>"
        if not hardware:
            return '<p class="empty">Fleet has not read any host yet. Reading is read-only and takes a few seconds per host.</p>' + groups + refresh
        return head + groups + "<h2>Needs attention</h2>" + wv.findings_list(found, "Nothing needs attention across the fleet.") + "<h2>Hosts</h2>" + wv.inventory_table(data, table) + refresh

    def _design_page(self, query: dict[str, list[str]]) -> str:
        asked = {k: v[0] for k, v in query.items() if k in design.DEFAULT_ANSWERS and v and v[0] != ""}
        status = self.read(lambda e: e.design_ops().status())
        answers, problem = None, ""
        parts = []
        if status is not None:
            answers = status["answers"]
            parts.append(f'<h2>{esc(status["title"])}</h2>')
            if status["proposed_counts"]:
                parts.append('<p class="hint">The server counts are proposed and not yet confirmed.</p>')
            parts.append(wd.stages(status))
            parts += [f'<p class="hint">{esc(note)}</p>' for note in status["notes"]]
            parts.append("<h2>Places</h2>" + wd.places_map(status, self.action_form))
            if status["outside"]:
                parts.append('<p class="hint">Nodes outside the design, which keep running: ' + wt.node_links(status["outside"]) + ".</p>")
            if status["review"]:
                parts.append("<h2>The finished design would still break</h2>" + wt.findings_list(status["review"]))
            parts.append("<h2>Place a new server</h2><p>Add the Fleet key to the server first. It is shown on the <a href=\"/nodes\">Nodes</a> page.</p>" + wd.server_form(self.csrf))
        try:
            answers = design.normalize_answers({**(answers or {}), **asked})
        except ValidationError as exc:
            problem, answers = str(exc), design.normalize_answers({})
        compare = status is None or bool(asked)
        parts.append("<h2>Compare designs</h2>" + (f'<p class="empty" role="alert">{esc(problem)}</p>' if problem else ""))
        if status is None:
            parts.append(wd.questions(answers))
        else:
            parts.append(f'<details class="help"{" open" if compare else ""}><summary>Answer the questions again</summary>{wd.questions(answers)}</details>')
        if compare and not problem:
            result = self.read(lambda e: e.design_ops().suggest(answers))
            replaces = status["title"] if status else None

            def choose(column: dict[str, Any]) -> str:
                hidden = "".join(f'<input type="hidden" name="{k}" value="{esc(v)}">' for k, v in result["answers"].items() if k != "goal")
                hidden += f'<input type="hidden" name="design" value="{esc(column["template"])}">'
                return self.action_form("/design/choose", f'Choose {column["title"]}', fields=hidden, confirm="REPLACE" if replaces else None)

            parts.append(wd.comparison(result, table, choose))
        if status is not None:
            parts.append("<h2>Remove the design</h2><p>The design and its free places are forgotten. Installed nodes are not touched.</p>"
                         + self.action_form("/design/remove", "Remove the design", confirm="REMOVE"))
        return "".join(parts)

    def _design_post(self, path: str, form: dict[str, str]) -> tuple[str, str]:
        answers = {k: form[k] for k in design.DEFAULT_ANSWERS if form.get(k, "") != "" and k != "goal"}
        if path == "/design/choose":
            template = form["design"]
            if self.read(lambda e: e.design_ops().load()) is not None and form.get("confirm") != "REPLACE":
                raise ValidationError("Type exactly: REPLACE")
            return self._sync("topology choose", lambda e: e.design_ops().choose(template, answers), "/design", "Design chosen. Nothing was installed, moved, or removed.")
        if path == "/design/remove":
            if form.get("confirm") != "REMOVE":
                raise ValidationError("Type exactly: REMOVE")
            return self._sync("topology choose", lambda e: e.design_ops().remove(), "/design", "Design removed. No node was touched.")
        if path == "/design/skip":
            undo = bool(form.get("undo"))
            return self._sync("topology skip", lambda e: e.design_ops().skip(form["place"], not undo), "/design", "Place taken back" if undo else "Place skipped")
        server = {k: form.get(k, "").strip() for k in ("address", "location", "region", "provider", "ssh_user", "ssh_port", "private_address", "public_ipv6")}
        server = {k: v for k, v in server.items() if v}
        for field, key in (("cores", "cpu_cores"), ("memory_gb", "memory_gb")):
            if form.get(field, "").strip():
                server[key] = int(form[field])
        if path == "/design/propose":
            server["name"] = form.get("name", "")
            read = bool(form.get("read"))
            with self.vault.read_session() as work:
                ops = self._engine(work).design_ops()
                result = ops.propose(server if read else {k: v for k, v in server.items() if k != "address"})
                places = ops.status()["places"]
            raise _Render(self.layout("/design", "Proposed place", wd.proposal(result, places, form, self.action_form), phase="confirm"))
        if path == "/design/assign":
            if "address" in server:
                server["public_ipv4"] = server.pop("address")
            place, name = form["place"], form["name"]
            outcome: dict[str, Any] = {}
            with self.exclusive(), self.vault.session() as work:
                outcome = self._engine(work).design_ops().assign(place, name, server)
            self.vault.record("topology assign", json.dumps({"operator": self.operator, "title": f"Placed {name} in {place}"}))
            warned = f" Warning: {' '.join(outcome['warnings'])}" if outcome["warnings"] else ""
            return "/design", f"{name} fills {place}. Run: {'; '.join(outcome['install'])}.{warned}"
        raise ValidationError("Unknown action")

    def _topology_page(self, state: dict[str, Any]) -> str:
        if not state["nodes"]:
            return '<p class="empty">No nodes yet. Add the control node on the Nodes page, then the roles you plan to run, and this page reviews the design.</p>'
        links = self.read(lambda e: last_status(e.work)) if network.enabled(state) else None
        result = tp.review(state, self.hardware(), self.topology_pairs, nameservers_error=self.topology_pairs_error, links=links)
        parts = [self._topology(state), wt.summary(result)]
        if result["findings"]:
            parts.append("<h2>Findings</h2>" + wt.findings_list(result["findings"]))
        else:
            parts.append('<p class="empty" data-testid="topology-clear">Every rule that ran passes. Nothing in the recorded design needs a change. The rules that did not run are listed below.</p>')
        if result["next_node"]:
            parts.append("<h2>Next node</h2>" + wt.next_node(result["next_node"]))
        if result["skipped"]:
            parts.append("<h2>Not checked</h2>" + wt.skipped_list(result["skipped"]))
        read = f'Nameserver pairs read from the control plane at {esc(self.topology_pairs_read)}.' if self.topology_pairs is not None else "The nameserver pairs live in the control plane and have not been read in this session."
        parts.append('<div class="actions">' + self.action_form("/topology/refresh", "Read the nameserver pairs", inline=True) + '<a class="btn" href="/inventory">Open Inventory to read hardware</a></div>'
                     f'<p class="hint">{read} Reading is read-only.</p>')
        if network.enabled(state):
            parts.append("<h2>Private network links</h2>" + wt.links_section(network.section(state).get("links", {}), network.wanted(state), links, table)
                         + '<div class="actions">' + self.action_form("/topology/links", "Check the links", inline=True) + "</div>")
        if result["addresses"]:
            parts.append("<h2>Anycast nameserver addresses</h2>" + wt.addresses_table(result["addresses"], table))
        parts.append("<h2>How each role is installed</h2>" + wt.install_table(result["install_paths"], table))
        return "".join(parts)

    def _waves_choice(self) -> str:
        on = self.read(lambda e: e.rollout_settings()["mode"] == "waves")
        return f'<label class="check"><input type="checkbox" name="waves" value="1"{" checked" if on else ""}> Roll out in waves and halt on a failure or a limit</label>'

    def _waves_preview(self, plan: Any, *, config: bool = False) -> str:
        """The waves a rollout in waves would use for this plan; nothing when the release needs every host together."""
        try:
            state, settings = self.read(lambda e: (e.state(), e.rollout_settings()))
            waves = self.read(lambda e: e.wave_plan(plan, state))
        except FleetError:
            return ""
        rows = [[esc(str(i)), esc(w.name), esc(len(w.hosts)), esc(", ".join(w.hosts[:6]) + (f" and {len(w.hosts) - 6} more" if len(w.hosts) > 6 else ""))] for i, w in enumerate(waves, 1)]
        return ("<h2>Waves</h2>" + table(["Wave", "Name", "Hosts", "First hosts"], rows, numeric={0, 2}, label="Waves of a rollout")
                + f'<p class="hint">{"The rollout mode is waves, so the deploy runs these" if config else "Used when &quot;Roll out in waves&quot; is checked"}: up to {esc(settings["parallel_total"])} hosts at a time, {esc(settings["pop_share_percent"])} percent of a pool, '
                  f'{esc(settings["soak_seconds"])} seconds of soak after each wave. Change them on <a href="/rollout">Rollout</a>.</p>')

    def _rollout_held(self) -> str:
        record = self.read(lambda e: e.held_rollout())
        if not record:
            return ""
        rows = [[esc(str(i)), esc(w["name"]), esc(w["state"]), esc(len(w["hosts"])), esc(w["detail"] or "-")] for i, w in enumerate(record["waves"], 1)]
        halted = record.get("halted")
        why = f'<p class="empty" role="alert">Halted at the {esc(halted["wave"])} wave: {esc(halted["detail"])}</p>' if halted else '<p class="hint">The rollout stopped before it reached every host.</p>'
        return ("<h2>Rollout in waves</h2>" + why + table(["Wave", "Name", "State", "Hosts", "Detail"], rows, numeric={0, 3}, label="Waves of the held rollout")
                + f'<p class="hint">{len(record["changed"])} host(s) run the new {"configuration" if record.get("kind") == "config" else "release"}; every later host is unchanged.</p>'
                + self.action_form("/rollout/resume", "Resume the rollout", primary=True)
                + self.action_form("/rollout/rollback", "Return the changed hosts", confirm="ROLLBACK"))

    def _rollout_settings_form(self) -> str:
        values = self.read(lambda e: e.rollout_settings())
        labels = {"parallel_total": ("Hosts at the same time", "1 to 64. Hosts of one wave that change together."),
                  "pop_share_percent": ("Share of a pool at the same time (percent)", "1 to 50. A pool of two or more never loses its last host."),
                  "soak_seconds": ("Soak after each wave (seconds)", "0 to 3600. Fleet waits this long before it reads the limits."),
                  "error_rate_percent": ("Halt above this error rate (percent)", "0.1 to 100. Share of 5xx answers of the changed hosts."),
                  "p95_latency_ms": ("Halt above this 95th percentile latency (ms)", "50 to 60000. Request time of the changed hosts."),
                  "store_lag_seconds": ("Halt above this store lag (seconds)", "5 to 3600. Lag of the changed hosts.")}
        fields = ('<label>Rollout mode<select name="mode">' + "".join(f'<option value="{m}"{" selected" if values["mode"] == m else ""}>{"One host at a time" if m == "serial" else "In waves"}</option>' for m in ro.ROLLOUT_MODES)
                  + '</select><span class="tip"><span>In waves runs the waves of the plan for every upgrade; one host at a time is the default.</span></span></label>'
                  + '<label>Take a PoP out of DNS before its restart<select name="drain">' + "".join(f'<option value="{v}"{" selected" if values["drain"] == (v == "on") else ""}>{t}</option>' for v, t in (("on", "Yes"), ("off", "No")))
                  + '</select><span class="tip"><span>Visitors then see no refused connections during an upgrade. It adds about 6 minutes per PoP.</span></span></label>'
                  + "".join(f'<label>{esc(labels[k][0])}<input name="{k}" inputmode="decimal" value="{esc(values[k])}" placeholder="{esc(ro.SETTINGS[k][0])}" required><span class="tip"><span>{esc(labels[k][1])}</span></span></label>' for k in ro.SETTINGS))
        return self.action_form("/rollout/settings", "Save rollout settings", fields=fields)

    def _logs_page(self, path: str, nodes: dict[str, Any], query: dict[str, list[str]]) -> tuple[int, str]:
        name = path.split("/")[2]
        if name not in nodes:
            return 404, self.layout(path, "Not found", '<p class="empty">There is no such node.</p>')
        known = (self.hardware().get(name) or {}).get("containers", [])
        container = (query.get("c") or [""])[0]
        back = f'<p><a href="/nodes/{esc(name)}">Back to {esc(name)}</a></p>'
        if not container:
            links = "".join(f'<li><a href="/nodes/{esc(name)}/logs?c={esc(c["name"])}">{esc(c["name"])}</a> {esc(c["status"])}</li>' for c in known)
            return 200, self.layout(path, f"Logs of {name}", (f"<ul>{links}</ul>" if links else '<p class="empty">Fleet has not seen any container on this host. Read the hardware first.</p>') + back)
        try:
            text = self.logs_text(name, container)
        except (FleetError, KeyError) as exc:
            return 200, self.layout(path, f"Logs of {container}", f'<p class="empty" role="alert">{esc(exc)}</p>' + back)
        tools = ('<div class="log-tools"><label class="inline-field">Filter the log<input type="search" data-log-filter autocomplete="off" placeholder="error"></label>'
                 '<label class="check"><input type="checkbox" data-log-poll>Follow (every 5 seconds)</label></div>')
        return 200, self.layout(path, f"Logs of {container}", f'<div class="job" data-state="logs" data-logs-url="/api/logs?node={esc(name)}&amp;c={esc(container)}">{tools}'
                                f'<pre class="log" id="job-log" tabindex="0" aria-label="Container log">{esc(text) or "The container has written nothing yet."}</pre></div>'
                                f'<p class="hint">Showing the last 300 lines. Values that follow names like token, secret, or password are hidden.</p>' + back)

    def _job_banner(self, path: str) -> str:
        """Every page says when an action is running or finished while the operator was away, with a way back to it."""
        for job in sorted(self.jobs.values(), key=lambda j: j.started, reverse=True):
            if path == f"/jobs/{job.id}":
                self.seen_jobs.add(job.id)
                continue
            if path == "/deploy" and job.title.startswith(("Deploy", "Continue")):
                continue
            if job.state == "running":
                done, total = job.counts()
                progress = f", {done} of {total} steps" if total else ""
                return (f'<p class="banner" role="status" data-testid="running-banner">{state_word("warn", "Running")} <b>{esc(job.title)}</b>{progress}. '
                        f'<a href="/jobs/{esc(job.id)}">Open the live view</a></p>')
            if job.id not in self.seen_jobs and time.time() - (job.finished or 0) < 86400:
                word = state_word("ok", "Finished") if job.state == "ok" else state_word("bad", "Failed")
                return (f'<p class="banner" role="status" data-testid="finished-banner">{word} <b>{esc(job.title)}</b> while you were away. '
                        f'<a href="/jobs/{esc(job.id)}">Open the result</a></p>')
        return ""

    STATE_WORDS = {"pending": "Waiting", "running": "Running", "ok": "Done", "failed": "Failed", "skipped": "Already done"}

    def _task_list(self, steps: list[dict[str, Any]]) -> str:
        """Every step of the action, grouped by host, ticked as it finishes."""
        groups: dict[str, list[dict[str, Any]]] = {}
        for st in steps:
            groups.setdefault(st["node"] or "Steps", []).append(st)

        def item(st: dict[str, Any]) -> str:
            name = st["label"].split(": ", 1)[-1] if st["node"] else st["label"]
            took = f'{st["seconds"]}s' if st.get("seconds") else ""
            return (f'<li data-step="{esc(st["id"])}" data-state="{st["state"]}"><span class="mark" aria-hidden="true"></span>'
                    f'<span class="task-name">{esc(name)}</span><span class="sr">{self.STATE_WORDS[st["state"]]}</span><span class="took">{took}</span></li>')

        return "".join(f'<section class="task-group" data-node="{esc(n)}"><h3>{esc(n)}</h3><ol class="tasks">{"".join(item(st) for st in group)}</ol></section>' for n, group in groups.items())

    def _job_view(self, job: Job) -> str:
        steps, lines, after = job.view()
        snap = job.snapshot()
        running = job.state == "running"
        badge = {"running": state_word("warn", "Running"), "ok": state_word("ok", "Finished"), "failed": state_word("bad", "Failed")}[job.state]
        total, done = len(steps), snap["done"]
        meter = (f'<progress max="{total}" value="{done}" aria-label="Steps done"></progress>' if total
                 else '<progress aria-label="Working, the number of steps is not known"></progress>' if running else "")
        cancel = ""
        if running and total:
            cancel = (f'<form class="inline" method="post" action="/jobs/{esc(job.id)}/cancel">{self.csrf_field()}'
                      '<button data-testid="job-cancel-button">Stop after this step</button></form>')
        # Shown only while the job is failed (see fleet.css), so a host fixed after a failure resumes at the first step not done.
        retry = ""
        if job.title.startswith(("Deploy", "Continue")):
            retry = (f'<form class="inline retry" method="post" action="/deploy/continue">{self.csrf_field()}'
                     '<button class="primary" data-testid="job-retry-button">Retry the installation</button></form>')
        result = f'<p class="job-result" role="status">{esc(job.result)}</p>' if job.result else ""
        return (
            f'<div class="job" data-job="{esc(job.id)}" data-state="{job.state}" data-after="{after}" data-title="{esc(job.title)}">'
            f'<div class="job-head"><span class="job-badge" data-testid="job-state">{badge}</span>'
            f'<span class="job-count" data-testid="job-count">{f"{done} of {total} steps" if total else ""}</span>'
            f'<span class="job-time" data-since="{round(job.started)}" data-end="{round(job.finished) if job.finished else ""}">{snap["elapsed"]}s</span>{cancel}{retry}</div>'
            f'{meter}{result}'
            + (f'<div class="tasks-wrap" data-testid="job-tasks">{self._task_list(steps)}</div>' if total or running else "")
            + '<div class="log-tools"><label class="inline-field">Filter the log<input type="search" data-log-filter autocomplete="off" placeholder="error"></label>'
              '<label class="check"><input type="checkbox" data-log-follow checked>Follow the end</label>'
              f'<a class="btn" href="/jobs/{esc(job.id)}/log.txt" download="fleet-{esc(job.id)}.log">Download log</a></div>'
            f'<pre class="log" id="job-log" tabindex="0" aria-label="Action log" data-testid="job-log">{esc(chr(10).join(lines) or "Waiting for the first step...")}</pre>'
            '<p><a href="/">Back to overview</a> <a href="/history">History</a></p></div>'
        )

    def job_events(self, job_id: str, after: int) -> tuple[list[dict[str, Any]], str] | None:
        """For the event stream: the next events of a job and its state, or None when the job is unknown."""
        job = self.jobs.get(job_id)
        if job is None:
            return None
        return job.wait(after), job.state

    def cancel_job(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if job is None or job.state != "running":
            raise ValidationError("That action is not running")
        job.request_cancel()

    def results(self) -> dict[str, bool]:
        by_node: dict[str, bool] = {}
        for c in self.last_checks:
            by_node[c.node] = by_node.get(c.node, True) and c.ok
        return by_node

    def fleet_public_key(self) -> str:
        """The public half of the one Fleet key. A vault from before the key existed gets it created and sealed here."""
        from .ssh import FLEET_KEY

        with self.vault.read_session() as work:
            have = (work / "ssh" / FLEET_KEY).exists()
            key = self._engine(work).public_key() if have else ""
        if have:
            return key
        with self.exclusive(), self.vault.session() as work:
            return self._engine(work).public_key()

    def local_ca(self) -> str | None:
        return self.read(lambda e: e.local_ca())

    def installed(self) -> set[str]:
        """Hosts Fleet has installed, from the sealed state (shared with the CLI)."""
        return self.read(lambda e: e.installed())

    def _dns_section(self, state: dict[str, Any]) -> str:
        records, glue = mg.dns_records(state)
        own = set(self.read(lambda e: e.management_certificates()))
        operator, platform = state["global"]["operator_domain"], state["global"]["platform_domain"]

        def rows(items: list[dict[str, Any]]) -> list[list[str]]:
            out = []
            for r in items:
                ok, why = self.dns_results.get(r["name"], (None, ""))
                status = state_word("", "Not checked") if ok is None else (state_word("ok", "Correct") if ok else state_word("bad", "Not yet") + f"<br><span class=hint>{esc(why)}</span>")
                if r.get("key") and r["key"] in own:
                    status += "<br>" + state_word("ok", "Own certificate: this name need not be correct to deploy")
                kinds = " and ".join(("A " + a) if ":" not in a else ("AAAA " + a) for a in r["ips"])
                out.append([f"<b>{esc(r['name'])}</b>", esc(kinds), f"{esc(r['node'])}", esc(r["use"]), status])
            return out
        head = ["Name", "Record", "Host", "What it is for", "Status"]
        body = (f"<h3>1. At the DNS provider of <b>{esc(operator)}</b></h3><p>Create these records. They must point to the hosts below before the control node starts, or its certificates cannot be issued.</p>"
                + (table(head, rows(records), label="Operator domain records") if records else '<p class="empty">Add a control node to see these names.</p>')
                + f"<h3>2. At the registrar of <b>{esc(platform)}</b> (nameserver glue)</h3>"
                "<p>Create these nameserver hosts with their addresses (glue), then make them the nameservers of the platform domain. Customer domains are delegated to the names the admin panel assigns later.</p>"
                + (table(head, rows(glue), label="Platform nameserver glue") if glue else '<p class="empty">Add a DNS or combined DNS + edge node to see these names.</p>'))
        if len({g["node"] for g in glue}) < 2 and glue:
            body += '<p class="hint">You have one DNS host, so ns1 and ns2 use the same address. Add a second DNS host for resilience.</p>'
        body += ("<h3>Check</h3><p>Fleet asks the public resolver 1.1.1.1, the way the certificate authority will see your names, and compares the answer. A new record can take a few minutes to appear.</p>"
                 + self.action_form("/dns/check", "Check DNS now", primary=True))
        return body

    def _ha_setup(self, state: dict[str, Any]) -> str:
        """Adding a standby control node, as a road: point the addresses, prepare the host, then deploy it."""
        nodes = state["nodes"]
        controls = [n for n in sorted(nodes) if nodes[n]["role"] == "control"]
        if len(controls) != 1:
            return '<p class="empty">Add exactly one control node and deploy it first. A standby needs a working active control node.</p>'
        if controls[0] not in self.read(lambda e: e.installed()):
            return f'<p class="empty">Deploy <b>{esc(controls[0])}</b> first (see <a href="/deploy">Deploy</a>). The standby copies it, so it must already be running.</p>'
        active = nodes[controls[0]]
        plan = self.ha_plan
        name = plan.get("name") or self.read(lambda e: StandbySetup(e).next_name(state))
        form = (f'<label>Standby name<input name="name" value="{esc(name)}" required pattern="[a-z0-9][a-z0-9\\-]*" autocomplete="off" placeholder="control-b"></label>'
                f'<label>Standby public IPv4<input name="host" value="{esc(plan.get("host", ""))}" required autocomplete="off" placeholder="203.0.113.11"></label>'
                f'<label>SSH user<input name="ssh_user" value="{esc(plan.get("ssh_user", "root"))}" required pattern="[a-z_][a-z0-9_\\-]*" autocomplete="off" placeholder="root"><span class="tip"><span>Any user with passwordless sudo works.</span></span></label>'
                f'<label>SSH port<input name="ssh_port" type="number" min="1" max="65535" value="{esc(plan.get("ssh_port", "22"))}" required placeholder="22"></label>'
                f'<label>Standby private address<input name="replication_address" value="{esc(plan.get("replication_address", ""))}" autocomplete="off" placeholder="10.0.0.12"><span class="tip"><span>Optional. Fleet reads it from the host when there is exactly one private address.</span></span></label>'
                f'<label>Active private address<input name="active_replication_address" value="{esc(plan.get("active_replication_address", ""))}" autocomplete="off" placeholder="10.0.0.11"><span class="tip"><span>Optional, same rule.</span></span></label>')
        out = ["<p>A standby is a second control node that copies the first and takes over when you promote it. DNS and HTTP keep serving while control is down; the standby restores the panel and API.</p>",
               "<h2>Step 1: point the addresses</h2>",
               f"<p>Create or change these records <b>before</b> you add the standby. The two client names point at the <b>active</b> node ({esc(controls[0])}), not the standby. "
               "Set their TTL to <b>60 seconds</b> now so that moving them after a failure is quick. The standby gets its own name.</p>",
               self.action_form("/ha/check", "Save and check DNS with 1.1.1.1", primary=not plan, fields=form)]
        if plan:
            records = mg.ha_records(state, plan["name"], plan["host"])
            rows = []
            for r in records:
                ok, why = self.ha_results.get(r["name"], (None, ""))
                status = state_word("", "Not checked") if ok is None else (state_word("ok", "Correct") if ok else state_word("bad", "Not yet") + f"<br><span class=hint>{esc(why)}</span>")
                rows.append([f"<b>{esc(r['name'])}</b>", esc(" and ".join(("AAAA " if ":" in a else "A ") + a for a in r["ips"])), f"{r['ttl']} s", esc(r["use"]), status])
            out.append(table(["Name", "Record", "TTL", "What it is for", "Status"], rows, label="HA records"))
        out += ["<h2>Step 2: prepare the standby host</h2><ol>",
                f"<li>A server with a fixed public IPv4 address. Fleet installs Docker and everything else.</li>",
                "<li>A <b>private network or VPN</b> between the two control nodes. Database and cache replication use it and Fleet refuses public addresses. Never replicate across the internet.</li>",
                "<li>Allow TCP <b>5432</b>, <b>5433</b>, and <b>6379</b> between the two private addresses only.</li>",
                "<li>Add the Fleet SSH key to the standby (the command is on the <a href=\"/deploy#connect\">Deploy page</a>).</li>",
                "<li>The standby serves the same control certificate as the active node. Fleet copies it: your own or local certificate from the "
                "<a href=\"/tls\">Certificates</a> page, or the one Caddy obtained. It must be valid for at least 14 days.</li></ol>"]
        ready = bool(plan) and all(self.ha_results.get(r["name"], (False, ""))[0] for r in mg.ha_records(state, plan["name"], plan["host"]))
        out.append("<h2>Step 3: deploy the standby</h2>")
        if not plan:
            out.append('<p class="empty">Complete step 1 first.</p>')
        else:
            if not ready:
                out.append('<p class="empty">1.1.1.1 does not yet see every record above. Fix them and check again. Without DNS you can still continue, but a failover will be slow and manual.</p>')
            hidden = "".join(f'<input type="hidden" name="{k}" value="{esc(plan.get(k, ""))}">' for k in ("name", "host", "ssh_user", "ssh_port", "replication_address", "active_replication_address"))
            skip = "" if ready else '<label><span><input type="checkbox" name="skip_dns" value="1"> Continue without correct DNS</span></label>'
            out.append(f"<p>Fleet installs the prerequisites on <b>{esc(plan['host'])}</b>, copies the secrets and the control certificate, sets up replication, and starts the standby. "
                       "Edges learn both control addresses from signed configuration.</p>"
                       + self.action_form("/ha/add-standby", f"Deploy standby {plan['name']}", primary=ready, confirm="ADD STANDBY", fields=hidden + skip))
        return "".join(out)

    def _features_section(self, state: dict[str, Any]) -> str:
        """Monitoring, central logs, and backups. Saving changes the plan; Deploy changes below carries it to the hosts."""
        features = state["features"]
        monitors = [n for n, v in sorted(state["nodes"].items()) if v["role"] == "monitoring"]
        hosts = sorted(state["nodes"])

        def options(values: list[str] | tuple[str, ...], current: str | None, words: dict[str, str] | None = None) -> str:
            return "".join(f'<option value="{esc(v)}"{" selected" if v == current else ""}>{esc((words or {}).get(v, v))}</option>' for v in values)

        mon, logs, backups = features["monitoring"], features["logs"], features["backups"]
        monitoring = self.action_form(
            "/config/feature/monitoring", "Save monitoring", fields=(
                f'<label>Monitoring<select name="mode" data-testid="monitoring-mode">{options(("disabled", "colocated", "dedicated"), mon["mode"], {"disabled": "Off", "colocated": "On the control node", "dedicated": "On its own host"})}</select></label>'
                f'<label>Monitoring host<select name="host" data-testid="monitoring-host"><option value="">None</option>{options(monitors, mon.get("host"))}</select>'
                '<span class="tip"><span>Only for its own host: a host with the monitoring role that can reach the control database.</span></span></label>'))
        central = self.action_form(
            "/config/feature/logs", "Save central logs", fields=(
                f'<label>Central logs<select name="mode" data-testid="logs-mode">{options(("disabled", "centralized"), logs["mode"], {"disabled": "Off", "centralized": "On"})}</select></label>'
                f'<label>Log host<select name="host" data-testid="logs-host"><option value="">None</option>{options(hosts, logs.get("host"))}</select></label>'
                f'<label>Endpoint<input name="endpoint" value="{esc(logs.get("endpoint") or "")}" autocomplete="off" placeholder="https://logs.example.com"><span class="tip"><span>Where logs are sent. Leave empty to keep them on the log host.</span></span></label>'))
        backup = self.action_form(
            "/config/feature/backups", "Save backups", fields=(
                f'<label>Backups<select name="mode" data-testid="backups-mode">{options(("disabled", "control", "all-stateful"), backups["mode"], {"disabled": "Off", "control": "Control plane", "all-stateful": "Every stateful host"})}</select></label>'
                f'<label>Repository<input name="repository" value="{esc(backups.get("repository") or "")}" autocomplete="off" placeholder="s3:https://storage.example/bucket/cdnfoundry"><span class="tip"><span>The restic repository location, for example an S3 bucket URL.</span></span></label>'
                f'<label>Region<input name="region" value="{esc(backups.get("region") or "us-east-1")}" autocomplete="off" placeholder="us-east-1"></label>'
                '<label>Access key ID<input name="access_key" type="password" autocomplete="off" spellcheck="false" placeholder="Leave empty to keep the saved key"><span class="tip"><span>The S3 access key for the repository. It is stored in the Fleet vault and never shown again.</span></span></label>'
                '<label>Secret access key<input name="secret_key" type="password" autocomplete="off" spellcheck="false" placeholder="Leave empty to keep the saved key"><span class="tip"><span>The S3 secret paired with the access key ID. Leave empty to retain the saved secret.</span></span></label>'))
        probe = self.action_form(
            "/config/feature/origin_probe", "Save origin checks", fields=(
                f'<label>Origin health-check worker<select name="mode" data-testid="origin-probe-mode">{options(("disabled", "enabled"), features.get("origin_probe", {}).get("mode", "disabled"), {"disabled": "Off", "enabled": "On every edge host"})}</select>'
                '<span class="tip"><span>Starts one small container beside each edge agent for origin checks and network measurements. It runs only while Platform settings need it: active origin monitoring, manual origin tests, or Internet Intelligence.</span></span></label>'))
        scanner = self.action_form(
            "/config/feature/upload_scanner", "Save upload scanner", fields=(
                f'<label>Upload scanner<select name="mode" data-testid="upload-scanner-mode">{options(("disabled", "enabled"), features.get("upload_scanner", {}).get("mode", "disabled"), {"disabled": "Off", "enabled": "On every edge host"})}</select>'
                '<span class="tip"><span>Runs ClamAV beside the cells and needs about 1 GiB of memory on each edge host. After deploying, offer upload scanning on the service pool in the Admin panel.</span></span></label>'))
        return ('<p class="hint">Saving changes the plan only. Use Deploy changes below to send it to the hosts.</p>' + monitoring + central + backup + probe + scanner)

    def _tls_section(self, state: dict[str, Any]) -> str:
        own = self.read(lambda e: e.management_certificates())
        email = state["global"].get("acme_email") or "not set"
        rows = []
        for name in mg.MANAGEMENT_NAMES:
            host = mg.hostname(state, name)
            if name in own and "error" in own[name]:
                what = state_word("bad", "Own certificate is invalid") + f"<br><span class=hint>{esc(own[name]['error'])}</span>"
            elif name in own:
                c = own[name]
                label = "Local certificate (browsers warn)" if c.get("kind") == "local" else "Own certificate"
                what = state_word("ok" if c["days_left"] > mg.EXPIRY_WARNING_DAYS and c.get("kind") != "local" else "warn", label) + f" expires {esc(c['not_after'])} ({c['days_left']} days)"
            else:
                what = state_word("", "Automatic (Let's Encrypt)") + "<br><span class=hint>Needs the name to point at the host and ports 80 and 443 open.</span>"
            remove = self.action_form("/tls/remove", "Use automatic", fields=f'<input type="hidden" name="name" value="{name}">') if name in own else ""
            rows.append([f"<b>{esc(host)}</b>", what, remove])
        boxes = "".join(f'<label><span><input type="checkbox" name="name:{n}" value="1" checked> {esc(mg.hostname(state, n))}</span></label>' for n in mg.MANAGEMENT_NAMES)
        fields = (boxes + '<label>Certificate chain (PEM, your certificate first)<textarea name="certificate" rows="6" required spellcheck="false" placeholder="-----BEGIN CERTIFICATE-----"></textarea></label>'
                  '<label>Private key (PEM, no password)<textarea name="key" rows="6" required spellcheck="false" placeholder="-----BEGIN PRIVATE KEY-----"></textarea></label>')
        return (f"<p>Let's Encrypt contact email: <b>{esc(email)}</b>. Automatic certificates are requested by Caddy when the node starts.</p>"
                + table(["Name", "Certificate", ""], rows, label="Management certificates")
                + "<h2>Use your own certificate</h2><p>Choose the names it covers. One certificate can cover several names (a SAN or wildcard certificate). "
                  "Fleet checks that the key matches, every chosen name is covered, and it has not expired. The key is kept in the encrypted vault and is never shown again. "
                  "If hosts are already installed, deploy the change from the <a href=\"/config\">Config</a> page.</p>"
                + self.action_form("/tls/set", "Save certificate", primary=True, fields=fields)
                + "<h2>No certificate yet? Generate a local one</h2><p>Fleet makes its own certificate authority and signs a certificate for the chosen names, so the control panel and Grafana "
                  "open over HTTPS even when Let's Encrypt cannot reach them. Deploy does this by itself for names that are not ready. Browsers show a warning until you trust the local CA"
                  + (' (<a href="/tls/ca.crt">download the local CA</a>)' if self.read(lambda e: e.local_ca()) else "") + ", or you replace it with a real certificate later.</p>"
                + self.action_form("/tls/local", "Generate local certificate", fields=boxes))

    def _dns_ok(self, state: dict[str, Any]) -> bool:
        records, glue = mg.dns_records(state)
        names = [r["name"] for r in records]
        own = set(self.read(lambda e: e.management_certificates()))
        return bool(names) and all(self.dns_results.get(r["name"], (False, ""))[0] or r["key"] in own for r in records)

    def _roadmap(self, state: dict[str, Any], current: dict[str, Any] | None) -> str:
        nodes, done = state["nodes"], self.installed()
        have = self.read(lambda e: e.targets(state))
        connected = bool(nodes) and all(self.connections.get(n, (False, ""))[0] for n in nodes)
        checked = bool(self.last_checks) and all(c.ok for c in self.last_checks)
        items = [
            ("Plan created", True, "/nodes", "Your hosts and domains are saved in the encrypted vault."),
            ("SSH login saved for every host", all(n in have for n in nodes), "/deploy#connect", "Fleet needs a user, address, and port for each host."),
            ("Hosts accept the Fleet key", connected, "/deploy#connect", "Add the key to each host, then run the connection test."),
            ("DNS names point to your hosts (or you supply your own certificates)", self._dns_ok(state), "/dns", "Caddy gets its certificates only if 1.1.1.1 sees the names pointing at the hosts."),
            ("Signed release set", current is not None, "/deploy#release", "Fleet installs only signed releases."),
            ("Hosts installed", bool(nodes) and all(n in done for n in nodes), "/deploy#review", "Review the plan, then confirm."),
            ("Health check passed", checked, "/", "Run the check on the Overview page."),
        ]
        first_open = next((i for i, it in enumerate(items) if not it[1]), None)
        rows = []
        for i, (label, ok, link, why) in enumerate(items):
            mark = state_word("ok", "Done") if ok else (state_word("warn", "Next") if i == first_open else state_word("", "Later"))
            rows.append(f'<li>{mark} <a href="{link}">{esc(label)}</a><span class="hint"> {esc(why)}</span></li>')
        road = '<ol class="roadmap">' + "".join(rows) + "</ol>"
        if first_open is None:
            return f'<details class="step" data-state="done"><summary>{state_word("ok", "Done")}<b>Your road to a running CDN</b><span class="step-result">All {len(items)} steps are done</span></summary><div class="step-body">{road}</div></details>'
        return "<h2>Your road to a running CDN</h2>" + road

    def _key_help(self, state: dict[str, Any], key: str, have: dict[str, Any]) -> str:
        first = next(iter(sorted(state["nodes"])), None)
        t = have.get(first)
        sample = (f"-p {t.port} {t.user}@{t.host}" if t and t.port != 22 else f"{t.user}@{t.host}") if t else "root@SERVER_IP"
        command = f"mkdir -p ~/.ssh && chmod 700 ~/.ssh && echo '{key}' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
        return (
            "<p>Fleet logs in to every host with one SSH key, never a password. Put this public key on each host once.</p>"
            f'<pre class="log" tabindex="0" aria-label="Fleet SSH public key">{esc(key)}</pre>'
            '<details class="help"><summary>How do I add the key to a host?</summary><ol>'
            "<li>Open a terminal on the computer where you run Fleet, or the web console of your hosting provider.</li>"
            f"<li>Log in to the host. From your computer: <code>ssh {esc(sample)}</code>. Use the password or key your provider gave you.</li>"
            f"<li>On the host, paste and run this single command:</li></ol><pre class=\"log\" tabindex=\"0\" aria-label=\"Command to run on the host\">{esc(command)}</pre>"
            "<ol start=\"4\"><li>Repeat on every host, then press <b>Test connections</b> below.</li></ol>"
            "<p>Short version from your own computer, per host: <code>ssh root@IP \"&lt;command above&gt;\"</code>. "
            "If the provider disabled root login, use a user with passwordless sudo and set that user on the host's page. "
            "The key gives full control of the host, so keep the Fleet vault passphrase safe.</p></details>"
        )

    def _management_networks_section(self) -> str:
        """Who may open the administrator panel, the administrator API, Horizon, and Grafana. Entries are added and removed one at a time, at any time."""
        networks = self.read(lambda e: e.management_networks())
        if networks:
            rows = [[f"<code>{esc(item)}</code>",
                     self.action_form("/management-networks/remove", "Remove", inline=True,
                                      fields=f'<input type="hidden" name="network" value="{esc(item)}">')
                     .replace("<button>", f'<button data-testid="management-network-remove" aria-label="Remove {esc(item)}">')]
                    for item in networks]
            listing = table(["Network", ""], rows, label="Management networks")
        else:
            listing = '<p class="empty" data-testid="management-networks-open">No restriction. Anyone can reach the administrator panel.</p>'
        add = self.action_form("/management-networks/add", "Add", fields=(
            '<label>Add networks<input name="networks" required autocomplete="off" placeholder="203.0.113.0/24, 2001:db8::/32" data-testid="management-network-input">'
            '<span class="tip"><span>One or more CIDRs or single addresses, separated by spaces or commas. Every fleet node address is allowed automatically.</span></span></label>'))
        return f"{listing}{add}"

    def _resume_panel(self, order: list[str], done: set[str]) -> str:
        """Leaving the page never stops an install. Coming back shows it running, or offers to continue where it stopped."""
        running = next((j for j in self.jobs.values() if j.state == "running" and j.title.startswith(("Deploy", "Continue"))), None)
        if running:
            d, t = running.counts()
            return (f'<div class="resume" data-testid="deploy-running"><h2>Installation in progress</h2><p>{d} of {t} steps are done. You can leave this page; the installation keeps going.</p>'
                    f'<a class="btn primary" href="/jobs/{esc(running.id)}">Open the live view</a></div>')
        session, steps_done = self.read(lambda e: (e.deploy_session(), e.steps_done_in_journal()))
        left = [n for n in order if n not in done]
        if not session or not left:
            return ""
        hosts = ", ".join(left[:6]) + ("..." if len(left) > 6 else "")
        return ('<div class="resume" data-testid="deploy-resume"><h2>Continue the installation</h2>'
                f'<p>An earlier installation did not finish. {len(done)} host(s) are installed; {len(left)} remain ({esc(hosts)}). '
                f'{steps_done} step(s) of the current host are already done and are skipped. Continue picks up at the first step that is not done.</p>'
                + self.action_form("/deploy/continue", f"Continue installing {len(left)} host(s)", primary=True) + "</div>")

    def _deploy_page(self, state: dict[str, Any], current: dict[str, Any] | None) -> str:
        """The road to a first install. Steps 1 and 2 change nothing on a host except the connection test, which only runs `true`."""
        nodes, done = state["nodes"], self.installed()
        order = [n for group in Renderer.start_order(state) for n in group["nodes"]]
        order = [n for i, n in enumerate(order) if n not in order[:i]]
        pending = [n for n in order if n not in done]
        have = self.read(lambda e: e.targets(state))
        out = [self._resume_panel(order, done), self._roadmap(state, current)]
        rows = []
        for n in order:
            login = f"{have[n].user}@{have[n].host}:{have[n].port}" if n in have else None
            ok, why = self.connections.get(n, (None, ""))
            if login is None:
                conn = state_word("bad", "No SSH login saved")
            elif ok is None:
                conn = state_word("", "Not tested")
            elif ok:
                conn = state_word("ok", "Connected")
            else:
                title, advice = explain_ssh(why, n, login)
                conn = state_word("bad", "Failed") + f"<br><b>{esc(title)}</b><br><span class=hint>{esc(advice)}</span>"
            rows.append([f'<a href="/nodes/{esc(n)}">{esc(n)}</a>', esc(nodes[n]["role"]), esc(login or nodes[n]["public_ipv4"]),
                         state_word("ok", "Installed") if n in done else state_word("warn", "Not installed"), conn])
        connect = self._key_help(state, self.fleet_public_key(), have) + table(["Host", "Role", "Login", "Install", "Connection"], rows, label="Hosts")
        if any(n not in have for n in order):
            connect += self.action_form("/deploy/ssh-defaults", "Save this login for hosts without one", primary=True, fields=(
                '<label>SSH user<input name="ssh_user" value="root" required autocomplete="off" placeholder="root"></label>'
                '<label>SSH port<input name="ssh_port" type="number" min="1" max="65535" value="22" required placeholder="22"><span class="tip"><span>Change it if your servers do not use 22. You can set a different port per host on its page.</span></span></label>'))
        connect += self.action_form("/deploy/test", "Test connections", primary=all(n in have for n in order))
        connected = bool(order) and all(self.connections.get(n, (False, ""))[0] for n in order)
        dns = ('<p>Caddy gets Let\'s Encrypt certificates for <b>control</b>, <b>grafana</b>, and <b>telemetry</b> when the control node starts. '
               'That works only if 1.1.1.1 sees those names pointing at the host. See <a href="/dns">DNS names</a> for the exact records and a check, or '
               'put your own certificates on the <a href="/tls">Certificates</a> page to skip it.</p>')
        steps = [("connect", "Step 1 of 2, a: Connect your hosts", connect, connected, f"{len(order)} host(s) connected"),
                 ("dns", "Step 1 of 2, b: DNS names and certificates", dns, self._dns_ok(state), "Names point to your hosts, or your own certificates are used")]
        if current is None:
            target = self.read(lambda e: e.target_release())
            release = (f"<p>Fleet installs release <b>{esc(target)}</b> (the release you chose at setup). It looks up the published images and signs the release for you. Nothing to paste.</p>"
                       + self.action_form("/upgrade/first", f"Use release {target}", primary=True) + self._manual_release('/upgrade/first', "/deploy"))
            steps.append(("release", "Step 1 of 2, d: Release", release, False, ""))
            out.append(self._steps(steps))
            return "".join(out) + '<p class="empty">Step 2 opens when the release is set.</p>'
        steps.append(("release", "Step 1 of 2, d: Release", "", True, f"Release to install: {current['release']}"))
        if not pending:
            out.append(self._steps(steps))
            return "".join(out) + '<p class="attention">Every host is installed. Use <a href="/config">Config</a> to deploy changed configuration or <a href="/upgrade">Upgrade</a> for a new release.</p>'
        fields = ""
        for n in pending:
            if nodes[n]["role"] in {"edge", "dns-edge"} and "EDGE_ID" not in nodes[n].get("extra_env", {}):
                fields += (f'<fieldset><legend>{esc(n)} location (places it in Geo-DNS)</legend>'
                           f'<label>Country code<input name="country:{esc(n)}" maxlength="2" required pattern="[A-Za-z]{{2}}" placeholder="DE" autocomplete="off"></label>'
                           f'<label>Continent code<input name="continent:{esc(n)}" maxlength="2" required pattern="[A-Za-z]{{2}}" placeholder="EU" autocomplete="off"></label></fieldset>')
        ready = all(self.connections.get(n, (False, ""))[0] for n in pending)
        review = '' if ready else '<p class="empty">Run <b>Test connections</b> above and get every host to Connected. Then you can review.</p>'
        review += self.action_form("/deploy/review", f"Step 2: review the deployment of {len(pending)} host(s)", primary=ready, fields=fields)
        steps.append(("review", "Step 2: Review and confirm", review, False, ""))
        out.append(self._steps(steps))
        return "".join(out)

    @staticmethod
    def _steps(steps: list[tuple[str, str, str, bool, str]]) -> str:
        """Setup steps as one list: a step that is done collapses to its title and result, the first step still to do is marked Next and every other open step stays expanded."""
        first = next((i for i, st in enumerate(steps) if not st[3]), None)
        parts = []
        for i, (anchor, title, body, done, result) in enumerate(steps):
            mark = state_word("ok", "Done") if done else (state_word("warn", "Next") if i == first else state_word("", "Later"))
            parts.append(f'<details class="step" id="{anchor}" data-state="{"done" if done else "open"}"{"" if done else " open"}><summary>{mark}<b>{esc(title)}</b>'
                         + (f'<span class="step-result">{esc(result)}</span>' if done and result else "") + f'</summary><div class="step-body">{body}</div></details>')
        return '<div class="steps">' + "".join(parts) + "</div>"

    def csrf_field(self) -> str:
        return f'<input type="hidden" name="csrf" value="{esc(self.csrf)}">'

    def action_form(self, action: str, label: str, *, primary: bool = False, fields: str = "", confirm: str | None = None, inline: bool = False) -> str:
        typed = (f'<label><span>Type <b>{esc(confirm)}</b> to confirm</span><input name="confirm" required autocomplete="off" pattern="{esc(confirm)}" placeholder="{esc(confirm)}"></label>' if confirm else "")
        return (f'<form class="{"inline" if inline else "stack"}" method="post" action="{action}">{self.csrf_field()}{fields}{typed}'
                f'<button{" class=primary" if primary else ""}>{esc(label)}</button></form>')

    def _lifecycle_plan(self, plan: Any) -> str:
        if plan.refusal:
            return f'<p class="hint" data-testid="lifecycle-refusal">Not possible now: {esc(plan.refusal)}</p>'
        return "<ol>" + "".join(f"<li>{esc(s.label)}" + (f' <span class="hint">({esc(s.detail)})</span>' if s.detail else "") + "</li>" for s in plan.steps) + "</ol>"

    def _nameserver_section(self, state: dict[str, Any], name: str, node: dict[str, Any]) -> str:
        """The platform nameserver names this DNS node answers for and the anycast addresses it serves, read from the inventory."""
        if node["role"] not in {"dns", "dns-edge"}:
            return ""
        held = [f"{label}.{state['global']['platform_domain']}" for label, holder in mg.nameserver_holders(state).items() if holder == name]
        shared = mg.shared_addresses(state)
        mine = [address for address, nodes in shared.items() if name in nodes]
        parts = ['<h2 id="nameservers">Nameserver addresses</h2>']
        parts.append(f"<p>Answers for the platform nameserver {', '.join(f'<b>{esc(h)}</b>' for h in held)}.</p>" if held else "<p>Holds no platform nameserver name.</p>")
        if mine:
            rows = [[esc(address), esc(", ".join(n for n in shared[address] if n != name)) or "-", str(len(shared[address]))] for address in mine]
            parts.append(table(["Anycast address", "Also served by", "Nodes"], rows, numeric={2}, label="Anycast addresses this node serves"))
            parts.append('<p class="hint">Fleet records these from you. It never announces or withdraws a route: stop announcing an address from this node yourself before you remove it.</p>')
        else:
            parts.append('<p class="hint" data-testid="no-shared-addresses">This node serves no anycast address. If several DNS nodes announce one address, record them with <code>node nameservers --address ADDRESS --nodes a,b,c</code>.</p>')
        return "".join(parts)

    def _private_address_section(self, name: str, node: dict[str, Any]) -> str:
        """The address other hosts of the fleet reach this one at on the private network."""
        if node["role"] not in {"control", "application", "database", "observability", "monitoring", "hub", "clickhouse", "clickhouse-keeper"}:
            return ""
        return ('<h2 id="private-address">Private network</h2>' + self.action_form(f"/nodes/{esc(name)}/private-address", "Save private address", fields=(
            f'<label>Private address<input name="private_address" value="{esc(node.get("private_address", ""))}" required autocomplete="off" placeholder="10.20.0.10">'
            '<span class="tip"><span>Traffic between this host and the others stays on this network. Not needed when the private network is on.</span></span></label>')))

    def _application_server_section(self, name: str, node: dict[str, Any]) -> str:
        """The optional Octane mode of a control or application node."""
        if node["role"] not in octane.ROLES:
            return ""
        current = node.get(octane.FIELD) or octane.FPM
        options = "".join(f'<option value="{mode}"{" selected" if mode == current else ""}>{label}</option>' for mode, label in ((octane.FPM, "PHP-FPM (default)"), (octane.OCTANE, "Octane (Swoole)")))
        return ('<h2 id="application-server">Application server</h2>' + self.action_form(f"/nodes/{esc(name)}/application-server", "Save application server", fields=(
            f'<label>Serves the panels and the API<select name="application_server">{options}</select>'
            '<span class="tip"><span>Octane answers faster and needs about 0.5 to 1 GB more memory. The edge agents keep using PHP-FPM. Deploy changed configs to apply.</span></span></label>')))

    def _lifecycle_section(self, name: str, node: dict[str, Any]) -> str:
        """Add, remove and re-role this node without interrupting traffic: each change shows its plan, and runs only from here or the CLI."""
        from . import node_lifecycle as nl

        role = node["role"]
        if role == "control":
            return ""  # the HA page runs the control node changes
        ops_plans, installed, last = self.read(lambda e: (
            {change: e.node_lifecycle_ops().plan(change, name, target) for change, target in
             [("add", None), ("remove", None)] + [("change-role", r) for a, r in sorted(nl.ROLE_CHANGES) if a == role]},
            name in e.installed(), e.node_lifecycle_ops().last_change()))
        geo = ('<label>Country code<input name="country" maxlength="2" required autocomplete="off" placeholder="DE"><span class="tip"><span>Places the PoP in Geo-DNS.</span></span></label>'
               '<label>Continent code<input name="continent" maxlength="2" required autocomplete="off" placeholder="EU"></label>')
        parts = ['<h2 id="change">Change without interrupting traffic</h2>']
        if last and last.get("status") in nl.UNFINISHED:
            parts.append(f'<p class="hint" data-testid="lifecycle-unfinished">The last change ({esc(last["action"])} {esc(last["node"])}) is {esc(last["status"])}. Roll it back before another change.</p>'
                         + self.action_form("/nodes/lifecycle/rollback", "Roll back the last change", confirm="ROLLBACK"))
        # An application node stays held until "Add this node" has seen it answer, also after a first deploy installed it.
        if not installed or (role == "application" and node.get("draining")):
            plan = ops_plans["add"]
            parts.append("<h3>Add to the fleet</h3>" + self._lifecycle_plan(plan))
            if not plan.refusal:
                parts.append(self.action_form(f"/nodes/{esc(name)}/lifecycle/add", "Add this node", primary=True, fields=geo if role in nl.EDGE_ROLES else ""))
            return "".join(parts)
        for change, plan in ops_plans.items():
            if change == "add":  # an installed node has nothing to add
                continue
            if change == "remove":
                parts.append("<h3>Remove from the fleet</h3>" + self._lifecycle_plan(plan))
                if not plan.refusal:
                    drain = ('<label>Minimum drain (seconds)<input name="drain_seconds" type="number" min="0" max="86400" placeholder="300">'
                             '<span class="tip"><span>Fleet waits at least the TTL of the routing records.</span></span></label>') if role in nl.EDGE_ROLES else ""
                    parts.append(self.action_form(f"/nodes/{esc(name)}/lifecycle/remove", "Remove this node", fields=drain, confirm=f"REMOVE {name}"))
            else:
                target = plan.replacement
                parts.append(f"<h3>Change the role to {esc(target)}</h3>" + self._lifecycle_plan(plan))
                if not plan.refusal:
                    fields = f'<input type="hidden" name="role" value="{esc(target)}">' + (geo if target in nl.EDGE_ROLES and role not in nl.EDGE_ROLES else "")
                    if role in nl.EDGE_ROLES:
                        fields += '<label>Minimum drain (seconds)<input name="drain_seconds" type="number" min="0" max="86400" placeholder="300"><span class="tip"><span>Only used when the change stops a PoP.</span></span></label>'
                    parts.append(self.action_form(f"/nodes/{esc(name)}/lifecycle/change-role", f"Change the role to {target}", fields=fields, confirm=f"{target.upper()} {name}"))
        return "".join(parts)

    def page(self, path: str, query: dict[str, list[str]]) -> tuple[int, str]:
        code, body = self._page(path, query)
        extra = self._forms(path) if code == 200 else ""
        return code, body.replace("</main>", extra + "</main>", 1) if extra else body

    def _forms(self, path: str) -> str:
        """The forms for the commands of this page; a host's page shows the ones for its role."""
        name = path.removeprefix("/nodes/") if path.startswith("/nodes/") else ""
        if name:
            if "/" in name:
                return ""
            state = self.read(lambda e: e.state())
            node = state["nodes"].get(name)
            forms = wc.on_page("node", node["role"]) if node else []
            heading = "More for this node"
        else:
            forms = wc.on_page(path)
            state = self.read(lambda e: e.state()) if forms else {}
            node, heading = None, "Commands"
        if not forms:
            return ""
        return f'<h2 id="commands">{heading}</h2>' + "".join(
            (f'<h3 class="command-group">{esc(name)}</h3>' if name else "") + "".join(wc.render(c, state, self.csrf, node) for c in found)
            for name, found in wc.under_headings(forms))

    def _unfinished(self, path: str) -> str:
        """A change of this page that did not finish, with the form that undoes it. Running the same change again finishes it."""
        def read(e: FleetEngine) -> list[tuple[str, dict[str, Any] | None, str]]:
            return [(label, getattr(e, ops)().last_change(), key) for label, ops, key in COMMAND_PAGES[path]]

        found = [(label, last, key) for label, last, key in self.read(read) if last and last.get("status") in {"running", "failed"}]
        return "".join(f'<p class="hint" data-testid="unfinished-{esc(key)}">The last {esc(label)} change ({esc(last.get("action", ""))}) is {esc(last["status"])}. '
                       f'Run it again to finish it, or undo it with "{esc(wc.BY_KEY[key].title)}" below.</p>' for label, last, key in found)

    def _command_post(self, path: str, form: dict[str, str]) -> tuple[str, str]:
        parts = path.split("/")
        chosen, name = wc.BY_KEY.get(parts[2]), parts[3] if len(parts) > 3 else ""
        if chosen is None or len(parts) > 4 or (chosen.page == "node") != bool(name):
            raise ValidationError("Unknown action")
        state = self.read(lambda e: e.state())
        node = state["nodes"].get(name) if name else None
        if name and (node is None or (chosen.roles and node["role"] not in chosen.roles)):
            raise ValidationError("That action does not apply to this host")
        word = chosen.confirm.format(node=name)
        if word and form.get("confirm") != word:
            raise ValidationError(f"Type exactly: {word}")
        with tempfile.TemporaryDirectory(prefix="cdnf-check-") as scratch:  # refuse a bad value here, not in the job log
            wc.parse(wc.build_argv(chosen, form, node, Path(scratch)))

        def work(e: FleetEngine) -> Any:
            code = wc.run(chosen, form, node, state_dir=e.work, repo_root=self.repo_root, output_dir=self.output_dir,
                          transport=e.transport, tracker=e.progress, line=e.say)
            if form.get("accept_unverified_release", "").strip():
                self.vault.record("unverified-release", json.dumps({"command": chosen.argv[0], "reason": form["accept_unverified_release"].strip()[:500], "ok": code == EXIT_OK}))
            if code == EXIT_OK:
                return None
            if code == EXIT_EXTERNAL:  # as on the command line: the journal and state are kept
                return Outcome(False, [], failed=chosen.title, detail="it reported a problem; see the log")
            raise ValidationError("Fleet refused this; see the log")

        title = chosen.title + (f" ({name})" if name else "")
        return f"/jobs/{self.run_job(title, work, ' '.join(chosen.argv)).id}", ""

    def _page(self, path: str, query: dict[str, list[str]]) -> tuple[int, str]:
        flash = (query.get("msg") or [""])[0]
        if path.startswith("/jobs/"):
            job = self.jobs.get(path.split("/")[2])
            if job is None:
                return 404, self.layout(path, "Not found", '<p class="empty">That action is not known. Fleet keeps the latest actions only; older ones are in <a href="/history">History</a>.</p>')
            return 200, self.layout(path, job.title, self._job_view(job), refresh=job.state == "running", phase="progress")
        state, current, previous, history = self.read(lambda e: (e.state(), e.release_manifest(), e.release_manifest("previous"), None))
        nodes = state["nodes"]
        if path == "/":
            results = self.results()
            kpis = (
                f'<div class="kpis"><div><b>{len(nodes)}</b><span>Nodes</span></div>'
                f'<div><b>{esc(state["global"]["release"])}</b><span>Release</span></div>'
                f'<div><b>{sum(1 for ok in results.values() if ok)}/{len(results) if results else "-"}</b><span>Healthy at last check</span></div>'
                f'<div><b>{esc(state["features"]["backups"]["mode"])}</b><span>Backups</span></div></div>'
            )
            if not nodes:
                return 200, self.layout(path, "Overview", kpis + '<h2>Needs attention</h2><p class="empty">No nodes yet. Add the control node on the Nodes page.</p>', flash)
            hardware = self.hardware()
            attention = [f"{c.node}: {c.name}" + (f" ({c.detail})" if c.detail else "") for c in self.last_checks if not c.ok]
            attention += [f"{n}: unreachable ({v.get('error', '')})" for n, v in sorted(self.live.latest.items()) if v["state"] == "offline"]
            attention += [f"{n}: {v['containers']['unhealthy']} container(s) not healthy" for n, v in sorted(self.live.latest.items()) if v["state"] == "degraded"]
            found = [(n, f) for n in sorted(nodes) for f in inv.findings(nodes[n], hardware.get(n, {}))]
            attention += [f"{n}: {f['text']}" for n, f in found]
            attention += [f["text"] for f in inv.fleet_findings(hardware)]
            if not self.last_checks and not self.live.updated and not hardware:
                needs = '<p class="empty">Nothing has been checked in this session. Run the check, or probe the hosts, to see the state of every node.</p>'
            elif attention:
                needs = '<ul class="attention">' + "".join(f"<li>{state_word('bad', a)}</li>" for a in attention) + "</ul>"
            else:
                needs = '<p class="attention">Nothing needs attention.</p>'
            live_line = (f'<p class="live-line" data-live-status data-updated="{round(self.live.updated) if self.live.updated else ""}" data-interval="{self.live.interval}">'
                         + (f"Probed {max(0, round(time.time() - self.live.updated))} seconds ago" + (f", every {self.live.interval} seconds." if self.live.interval else ".") if self.live.updated else
                            ("Probing every " + str(self.live.interval) + " seconds. The first reading is on its way." if self.live.interval else "Live probing is off. Probe now reads every host once."))
                         + "</p>")
            probe = self.action_form("/live/refresh", "Probe now", inline=True)
            recent = [wv.history_entry(h) for h in self.vault.history(8)]
            offers = "".join(f'<li>{esc(text)} <a href="{page}#commands" data-testid="next-step-{key}">Open {esc(wc.BY_KEY[key].title)}</a></li>' for text, page, key in wc.next_steps(state))
            body = (self._roadmap(state, current) + (f'<h2>Next steps</h2><ul class="attention">{offers}</ul>' if offers else "") + kpis + '<h2>Fleet map</h2>' + self._topology(state) + '<div class="live-row">' + live_line + probe + "</div>"
                    + "<h2>Needs attention</h2>" + needs + '<div class="actions">' + self.action_form("/check", "Run check of the whole stack", primary=True, inline=True) + "</div>"
                    + '<h2>Recent activity</h2>' + wv.activity(recent) + '<p><a href="/history">All history</a></p>')
            return 200, self.layout(path, "Overview", body, flash)
        if path == "/tls":
            return 200, self.layout(path, "Certificates", self._tls_section(state), flash)
        if path == "/dns":
            return 200, self.layout(path, "DNS names", self._dns_section(state), flash)
        if path == "/deploy":
            return 200, self.layout(path, "Deploy", self._deploy_page(state, current), flash)
        if path == "/nodes":
            hardware = self.hardware()
            rows = []
            for n in (nodes[k] for k in sorted(nodes)):
                i, disk = hardware.get(n["name"], {}), inv.worst_disk(hardware.get(n["name"], {}))
                rows.append([esc(n["name"]), esc(n["role"]), esc(n["hostname"]), esc(n["public_ipv4"]), esc(n["release"]),
                             wv.state_cell(n["name"], self.live.latest.get(n["name"]), self.results().get(n["name"])),
                             esc(i.get("cpu_cores") or "-"), wv.gauge(n["name"], "memory", i.get("mem_used_pct")), wv.gauge(n["name"], "disk", disk["used_pct"] if disk else None),
                             f'<a href="/nodes/{esc(n["name"])}">Open</a>'])
            listing = (table(["Name", "Role", "Host", "IPv4", "Release", "State", "Cores", "Memory", "Disk", ""], rows, numeric={6}, label="Nodes") if rows else '<p class="empty">No nodes yet.</p>')
            fields = (
                '<label>Name<input name="name" required pattern="[a-z0-9\\-]+" autocomplete="off" placeholder="edge-fra-1"></label>'
                '<label>Role<select name="role"><option>control</option><option>dns</option><option>edge</option><option>dns-edge</option><option>monitoring</option><option>usage</option><option>hub</option><option>object-store</option><option>application</option><option>database</option><option>observability</option><option>clickhouse</option><option>clickhouse-keeper</option></select></label>'
                '<label class="check"><input type="checkbox" name="draining" value="1">Hold out of service until added<span class="tip"><span>Needed for a hub or an object-store node of a running cluster: the change on its page activates it. An application node is always held.</span></span></label>'
                '<label>Region<input name="region" value="global" required autocomplete="off" placeholder="eu"><span class="tip"><span>The area the host serves. Hubs are chosen per region.</span></span></label>'
                '<label>Location<input name="location" autocomplete="off" placeholder="frankfurt"><span class="tip"><span>The site or city that holds the host. Leave empty to use the region. The topology review treats hosts in one location as one failure.</span></span></label>'
                '<label>Provider<input name="provider" autocomplete="off" placeholder="example-cloud"><span class="tip"><span>Optional. Who owns the host or its network. The topology review compares it.</span></span></label>'
                '<label>Public IPv4<input name="public_ipv4" required autocomplete="off" placeholder="203.0.113.21"></label>'
                '<label>Private address<input name="private_address" autocomplete="off" placeholder="10.20.0.11"><span class="tip"><span>Application and database nodes. The address on the private network they share with the control node.</span></span></label>'
                '<label>Database member<select name="database_member"><option value="">Not a database node</option><option>standby</option><option>witness</option><option>replica</option></select><span class="tip"><span>Database nodes only. The command <b>database enable</b> installs them.</span></span></label>'
                '<label>SSH port<input name="ssh_port" type="number" min="1" max="65535" value="22" required placeholder="22"></label>'
                '<label>SSH user<input name="ssh_user" value="root" required autocomplete="off" placeholder="root"></label>'
            )
            key_block = ("<h2>Fleet SSH public key</h2><p>One key reaches every node. Add this line to <b>/root/.ssh/authorized_keys</b> on each host "
                         "<b>before</b> you add it here. Fleet logs in with key authentication only.</p>"
                         f'<pre class="log" tabindex="0" aria-label="Fleet SSH public key">{esc(self.fleet_public_key())}</pre>')
            recovery = ('<h2>Recover after a reboot</h2><p>Restore saved runtime keys, enable Docker at boot, and start stopped containers from the installed release. Each host must pass its health check.</p>'
                        + self.action_form("/recover", "Recover all enabled hosts")) if nodes else ""
            return 200, self.layout(path, "Nodes", listing + recovery + key_block + "<h2>Add a node</h2>" + self.action_form("/nodes/add", "Add node and show plan", primary=True, fields=fields), flash)
        if path.startswith("/nodes/") and path.endswith("/logs"):
            return self._logs_page(path, nodes, query)
        if path.startswith("/nodes/"):
            name = path.split("/", 2)[2]
            if name not in nodes:
                return 404, self.layout(path, "Not found", '<p class="empty">There is no such node.</p>')
            node = nodes[name]
            have = self.read(lambda e: e.targets(state))
            login = have.get(name)
            ssh_form = self.action_form(f"/nodes/{esc(name)}/ssh", "Save SSH login", fields=(
                f'<label>SSH user<input name="ssh_user" value="{esc(login.user if login else "root")}" required autocomplete="off" placeholder="root"><span class="tip"><span>root, or a user with passwordless sudo.</span></span></label>'
                f'<label>Address<input name="ssh_host" value="{esc(login.host if login else node["public_ipv4"])}" required autocomplete="off" placeholder="203.0.113.21"></label>'
                f'<label>SSH port<input name="ssh_port" type="number" min="1" max="65535" value="{login.port if login else 22}" required placeholder="22"></label>'))
            facts = (table(["Role", "Host", "IPv4", "Release"], label="Node facts", rows=[[esc(node["role"]), esc(node["hostname"]), esc(node["public_ipv4"]), esc(node["release"])]])
                     + self._nameserver_section(state, name, node))
            if login is None:
                return 200, self.layout(path, name, facts + "<h2>SSH login</h2><p>Fleet has no login saved for this host. Save one, then add the Fleet key on the <a href=\"/deploy#connect\">Deploy page</a>.</p>" + ssh_form, flash)
            plan = self.read(lambda e: e.bootstrap_plan(name))
            enroll = any(s.kind == "enroll" for s in plan.steps)
            geo = ('<label>Country code<input name="country" value="US" maxlength="2" required placeholder="US"><span class="tip"><span>Places this PoP in Geo-DNS.</span></span></label>'
                   '<label>Continent code<input name="continent" value="NA" maxlength="2" required placeholder="NA"></label>') if enroll else ""
            body = (facts + self._lifecycle_section(name, node) + self._private_address_section(name, node) + self._application_server_section(name, node) + self._node_hardware(name, node) + "<h2>SSH login</h2>" + f"<p>Fleet logs in as <b>{esc(login.user)}@{esc(login.host)}:{login.port}</b>. The Fleet key must be on this host (see the <a href=\"/deploy#connect\">Deploy page</a>).</p>" + ssh_form
                    + "<h2>Install only this host</h2><p>Most people use the <a href=\"/deploy\">Deploy page</a> to install everything in order.</p><ol>" + "".join(f"<li>{esc(s.label())}</li>" for s in plan.steps) + "</ol>"
                    + self.action_form(f"/nodes/{esc(name)}/bootstrap", "Install and start this node", primary=node["role"] == "control", fields=geo)
                    + '<h2>Recover after a reboot</h2><p>Restore this host\'s saved runtime keys and start stopped containers from its installed release.</p>'
                    + self.action_form(f"/nodes/{esc(name)}/recover", "Recover this host"))
            return 200, self.layout(path, name, body, flash)
        if path == "/inventory":
            return 200, self.layout(path, "Inventory", self._inventory_page(nodes), flash)
        if path == "/design":
            return 200, self.layout(path, "Design", self._design_page(query), flash)
        if path == "/topology":
            return 200, self.layout(path, "Topology", self._topology_page(state), flash)
        if path == "/security":
            return 200, self.layout(path, "Security", self._patches_page(current) + "<h2>Known vulnerabilities</h2>" + self._vulnerabilities(current), flash)
        if path == "/upgrade":
            target = self.read(lambda e: e.target_release())
            if current is None:
                head = f"<p>No release is recorded yet. Fleet will install <b>{esc(target)}</b>.</p>"
                form_html = self.action_form("/upgrade/first", f"Use release {target} for the first install", primary=True)
            elif current["release"] == target:
                head = f"<p>Running release: <b>{esc(current['release'])}</b>. Your checkout is on the same version.</p>"
                form_html = '<p class="hint">To upgrade, check out the newer release first: <code>git fetch --tags && git checkout vX.Y.Z</code>, then reload this page.</p>'
            else:
                head = f"<p>Running release: <b>{esc(current['release'])}</b>. Your checkout is on <b>{esc(target)}</b>.</p>"
                form_html = self.action_form("/upgrade/plan", f"Show the plan for {target}", primary=True)
            return 200, self.layout(path, "Upgrade", self._rollout_held() + head + form_html + self._manual_release("/upgrade/plan" if current else "/upgrade/first", "/upgrade"), flash)
        if path == "/rollout":
            return 200, self.layout(path, "Rollout", self._rollout_settings_form(), flash)
        if path == "/config":
            body = (self._rollout_held() + "<h2>Features</h2>" + self._features_section(state) + "<h2>Management networks</h2>" + self._management_networks_section() + "<h2>Deploy changes</h2>"
                    "<p>Compares the bundles Fleet would render now with what each node runs, validates them on the node, and swaps them in one node at a time, or in waves when the <a href=\"/rollout\">rollout mode</a> is waves.</p>"
                    + self.action_form("/config/plan", "Show the plan", primary=False)
                    + self.action_form("/config/apply", "Deploy the changes", primary=True))
            return 200, self.layout(path, "Config", body, flash)
        if path == "/rollback":
            if not previous:
                body = '<p class="empty">There is no previous release to return to.</p>'
            else:
                blocked = bool(current and current.get("irreversible_migration"))
                body = (f"<p>Running <b>{esc(current['release'] if current else '?')}</b>; previous <b>{esc(previous['release'])}</b>.</p>"
                        + ('<p class="empty">The running release holds an irreversible migration. Restore from backup instead.</p>' if blocked else
                           self.action_form("/rollback/run", "Roll the whole fleet back", confirm="ROLLBACK")))
            return 200, self.layout(path, "Rollback", body, flash)
        if path == "/backups":
            controls = "".join(f"<option>{esc(n)}</option>" for n, v in sorted(nodes.items()) if v["role"] == "control")
            fields = (f'<label>Control node<select name="node">{controls}</select></label>'
                      '<label>Snapshot ID<input name="snapshot" required pattern="[0-9a-f]{8,64}" autocomplete="off" placeholder="1a2b3c4d"><span class="tip"><span>The backup to restore, from the Backups page. 8 to 64 hexadecimal characters.</span></span></label>'
                      '<label>Preflight operation UUID<input name="operation" autocomplete="off" placeholder="0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"><span class="tip"><span>Only for overwriting a live control node.</span></span></label>'
                      '<label><span><input type="checkbox" name="overwrite" value="1"> Allow overwriting a live control node</span></label>'
                      '<label>Type RESTORE followed by the snapshot ID<input name="confirm" required autocomplete="off" pattern="RESTORE [0-9a-f]{8,64}" placeholder="RESTORE 1a2b3c4d"></label>')
            history = self.action_form('/backups/refresh', 'Refresh backups')
            if self.backup_history_error:
                history += f'<p role="alert">{esc(self.backup_history_error)}</p>'
            if self.backup_history is None:
                history += '<p class="empty">Refresh to read the latest backups from the active control node.</p>'
            elif not self.backup_history:
                history += '<p class="empty">The active control node has no recorded backups.</p>'
            else:
                history += table(['Snapshot ID', 'State', 'Created', 'Bytes'], [
                    [f'<code class="snapshot-id">{esc(row.get("snapshot_id") or "Unavailable")}</code>',
                     esc(str(row['status']).capitalize()), esc(row.get('created_at') or ''),
                     esc(str(row.get('size_bytes') or 0))] for row in self.backup_history
                ], numeric={3}, label='Recent backups')
            body = (history + self.action_form("/backups/now", "Back up now", primary=True)
                    + self.action_form("/backups/vault", "Back up the Fleet vault to the restic repository")
                    + "<h2>Restore</h2><p>Restores into an empty control node by default. The exact confirmation is <b>RESTORE</b> followed by the snapshot ID.</p>"
                    + self.action_form("/backups/restore", "Restore", fields=fields)
                    )
            return 200, self.layout(path, "Backups", body, flash)
        if path == "/ha":
            section = state.get("ha") or {}
            if not section or section.get("mode") == "none" or not section.get("standby"):
                return 200, self.layout(path, "HA", self._ha_setup(state), flash)
            else:
                info = table(["Active", "Standby"], label="Control nodes", rows=[[esc(section.get("active", "?")), esc(section.get("standby", "?"))]])
                actions_html = "".join(self.action_form(f"/ha/{a}", label, confirm=a.upper()) for a, label in
                                       [("switchover", "Planned switchover"), ("demote", "Demote the active node"), ("promote", "Promote the standby"),
                                        ("follow", "Move the application nodes to the active node"), ("rejoin", "Rejoin the former active node"), ("remove-standby", "Remove the standby"), ("refresh-ingress", "Refresh the standby's control certificate")])
            return 200, self.layout(path, "HA", info + actions_html, flash)
        if path in COMMAND_PAGES:
            return 200, self.layout(path, dict(PAGES)[path], self._unfinished(path), flash)
        if path == "/secrets":
            options = "".join(f"<option>{esc(n)}</option>" for n in ROTATABLE)
            body = ("<p>Rotates a fleet secret, then deploys it to the nodes that use it. Application keys, the backup password, and the database passwords rotate only through the "
                    "guided CLI procedures.</p>"
                    + self.action_form("/secrets/rotate", "Rotate and deploy", primary=True, fields=f'<label>Secret<select name="secret">{options}</select></label>', confirm="ROTATE"))
            return 200, self.layout(path, "Secrets", body, flash)
        if path == "/history":
            entries = [wv.history_entry(h) for h in self.vault.history()]
            return 200, self.layout(path, "History", wv.history_details(entries) if entries else '<p class="empty">No actions recorded yet.</p>', flash)
        return 404, self.layout(path, "Not found", '<p class="empty">There is no such page.</p>')

    # -- actions -----------------------------------------------------------------------------------------
    def post(self, path: str, form: dict[str, str]) -> tuple[str, str]:
        """Returns (redirect path, flash message). Long actions redirect to their job page."""
        if not secrets.compare_digest(form.get("csrf", ""), self.csrf):
            raise ValidationError("The form has expired; reload the page")

        def need(text: str) -> None:
            if form.get("confirm") != text:
                raise ValidationError(f"Type exactly: {text}")

        def job(title: str, fn: Callable[[FleetEngine], Any], kind: str) -> tuple[str, str]:
            return f"/jobs/{self.run_job(title, fn, kind).id}", ""

        if path.startswith("/commands/"):
            return self._command_post(path, form)
        if path == "/management-networks/add":
            return self._sync("management-networks", lambda e: e.change_management_networks(add=form.get("networks", "")), "/config", "Management networks updated")
        if path == "/management-networks/remove":
            return self._sync("management-networks", lambda e: e.change_management_networks(remove=form.get("network", "")), "/config", "Management network removed")
        if path == "/live/refresh":
            threading.Thread(target=self.live.refresh, daemon=True).start()
            return "/", "Probing every host now. The numbers update in a few seconds."
        if path.startswith("/design/"):
            return self._design_post(path, form)
        if path == "/topology/refresh":
            def read_pairs(e: FleetEngine) -> str:
                try:
                    answer = e.nameserver_addresses()
                except FleetError as exc:
                    self.topology_pairs_error = str(exc)[:200]
                    raise
                self.topology_pairs, self.topology_pairs_error, self.topology_pairs_read = answer, "", time.strftime("%Y-%m-%d %H:%M")
                return f"{len(answer.get('nameservers', []))} nameserver address entries read"
            return job("Read the nameserver pairs", read_pairs, "topology")
        if path == "/topology/links":
            def check_links(e: FleetEngine) -> str:
                found = e.network_ops().status()["links"]
                return f"{len(found)} links, {sum(1 for row in found if row['problem'])} with a problem"
            return job("Check the private network links", check_links, "topology")
        if path == "/inventory/refresh":
            return job("Read the hardware of every host", lambda e: f"{len(e.collect_inventory())} host(s) read", "inventory")
        if path.startswith("/nodes/") and path.endswith("/inventory"):
            node = path.split("/")[2]
            return job(f"Read the hardware of {node}", lambda e: f"{len(e.collect_inventory([node]))} host(s) read", "inventory")
        if path.startswith("/nodes/") and path.endswith("/check"):
            node = path.split("/")[2]

            def check_one(e: FleetEngine) -> str:
                found = e.doctor([node])
                self.last_checks = [c for c in self.last_checks if c.node != node] + found
                bad = sum(1 for c in found if not c.ok)
                return f"{len(found)} checks, {bad} failing"
            return job(f"Check {node}", check_one, "check")
        if path.startswith("/jobs/") and path.endswith("/cancel"):
            job_id = path.split("/")[2]
            self.cancel_job(job_id)
            return f"/jobs/{job_id}", ""
        if path == "/check":
            def check(e: FleetEngine) -> str:
                self.last_checks = e.doctor()
                bad = sum(1 for c in self.last_checks if not c.ok)
                return f"{len(self.last_checks)} checks, {bad} failing"
            return job("Check of the whole stack", check, "check")
        if path == "/tls/set":
            names = [n for n in mg.MANAGEMENT_NAMES if form.get(f"name:{n}")]
            if not names:
                raise ValidationError("Choose at least one name")
            return self._sync("management-tls", lambda e: e.set_management_certificate(names, form["certificate"], form["key"]), "/tls",
                              f"Certificate saved for {', '.join(names)}. It is used the next time the bundle is deployed.")
        if path == "/tls/local":
            names = [n for n in mg.MANAGEMENT_NAMES if form.get(f"name:{n}")]
            if not names:
                raise ValidationError("Choose at least one name")
            return self._sync("management-tls", lambda e: e.generate_local_certificates(names), "/tls", f"Local certificate generated for {', '.join(names)}. Download the local CA to trust it.")
        if path == "/tls/remove":
            return self._sync("management-tls", lambda e: e.remove_management_certificate(form["name"]), "/tls", f"{form['name']} will use an automatic certificate again.")
        if path == "/dns/check":
            def check_dns(e: FleetEngine) -> str:
                self.dns_results = e.check_dns()
                for name, (ok, why) in sorted(self.dns_results.items()):
                    e.say(f"{name}: {'ok' if ok else 'NOT READY'}: {why}")
                bad = [n for n, (ok, _) in self.dns_results.items() if not ok]
                return "Every name points to the right host." if not bad else f"{len(bad)} name(s) are not correct yet: {', '.join(sorted(bad))}"
            return job("Check DNS names with 1.1.1.1", check_dns, "dns-check")
        if path == "/deploy/ssh-defaults":
            user, port = form.get("ssh_user", "root").strip() or "root", int(form.get("ssh_port", "22"))
            return self._sync("ssh-defaults", lambda e: e.ensure_targets(user=user, port=port), "/deploy", f"Saved {user} on port {port} for the hosts that had no login. Add the Fleet key to them, then test.")
        if path == "/deploy/test":
            def test(e: FleetEngine) -> str:
                state = e.state()
                for name in sorted(state["nodes"]):
                    try:
                        e.test_connection(name)
                        self.connections[name] = (True, "")
                        e.say(f"{name}: connected")
                    except FleetError as exc:
                        self.connections[name] = (False, str(exc))
                        e.say(f"{name}: {explain_ssh(str(exc), name, name)[0]}")
                bad = [n for n in state["nodes"] if not self.connections[n][0]]
                return "All hosts are connected. Go back to Deploy to continue." if not bad else f"{len(bad)} host(s) need attention: {', '.join(sorted(bad))}. The Deploy page says what to fix."
            return job("Test connections", test, "ssh-test")
        if path.startswith("/nodes/") and path.endswith("/ssh"):
            from .ssh import Target, save_target

            name = path.split("/")[2]
            target = Target(name, form["ssh_host"].strip(), int(form["ssh_port"]), form["ssh_user"].strip())
            self.connections.pop(name, None)
            return self._sync("node-ssh", lambda e: save_target(e.work, target), f"/nodes/{name}", f"SSH login for {name} saved. Test it on the Deploy page.")
        if path == "/deploy/review":
            state, current = self.read(lambda e: (e.state(), e.release_manifest()))
            if current is None:
                raise ValidationError("Set a signed release first")
            done = self.installed()
            order = [n for group in Renderer.start_order(state) for n in group["nodes"]]
            pending = [n for i, n in enumerate(order) if n not in order[:i] and n not in done]
            if not pending:
                raise ValidationError("Every host is already installed")
            bad = [n for n in pending if not self.connections.get(n, (False, ""))[0]]
            if bad:
                raise ValidationError(f"Test the connection to {', '.join(bad)} first. Fleet must be able to log in to a host before it can install it.")
            waiting = self.read(lambda e: mg.unready(e.state(), e.work, self.dns_results))
            geo = {n: (form.get(f"country:{n}", "").upper(), form.get(f"continent:{n}", "").upper()) for n in pending}
            plans = self.read(lambda e: {n: e.bootstrap_plan(n) for n in pending})
            token = secrets.token_urlsafe(12)
            self.pending_deploy[token] = {"nodes": pending, "geo": geo, "release": current["release"]}
            sections = "".join(f"<h3>{i}. {esc(n)} ({esc(state['nodes'][n]['role'])}, {esc(state['nodes'][n]['public_ipv4'])})</h3><ol>"
                               + "".join(f"<li>{esc(st.label())}</li>" for st in plans[n].steps) + "</ol>" for i, n in enumerate(pending, 1))
            local_note = ("<h3>Certificates</h3><p>1.1.1.1 does not yet see these names pointing at their host" + ("" if self.dns_results else " (DNS has not been checked)")
                           + ", so Let's Encrypt could not issue for them. Fleet checks again just before deploying; any name still not ready gets a <b>local certificate</b> so the page still opens over HTTPS "
                           "(browsers warn until you trust the local CA on the <a href=\"/tls\">Certificates</a> page):</p><ul>"
                           + "".join(f"<li>{esc(reason)}</li>" for _k, reason in waiting) + "</ul>") if waiting else ""
            body = (f"<h2>Step 2 of 2: confirm</h2><p>Fleet will install release <b>{esc(current['release'])}</b> on {len(pending)} host(s), in this order, "
                    "and stop at the first failure. Nothing has been sent to any host yet.</p>" + local_note + sections
                    + self.action_form("/deploy/run", "Deploy to servers", primary=True, confirm="DEPLOY", fields=f'<input type="hidden" name="token" value="{esc(token)}">')
                    + '<p><a href="/deploy">Go back and change something</a></p>')
            raise _Render(self.layout("/deploy", "Review and confirm", body, phase="confirm"))
        if path == "/deploy/run":
            need("DEPLOY")
            plan = self.pending_deploy.pop(form.get("token", ""), None)
            if plan is None:
                raise ValidationError("The review has expired; review the deployment again")

            def deploy(e: FleetEngine) -> Any:
                geo = {n: tuple(v) for n, v in plan["geo"].items()}
                e.remember_deploy(geo, plan["release"])
                outcome = e.deploy(geo)
                if outcome is None:
                    e.forget_deploy()
                return outcome if outcome is not None else f"Installed {', '.join(plan['nodes'])}"
            return job("Deploy the fleet", deploy, "deploy")
        if path == "/deploy/continue":
            def resume(e: FleetEngine) -> Any:
                session = e.deploy_session()
                if session is None:
                    raise ValidationError("There is no interrupted installation to continue")
                outcome = e.deploy({n: tuple(v) for n, v in session["geo"].items()})
                if outcome is None:
                    e.forget_deploy()
                return outcome if outcome is not None else "Installation finished"
            return job("Continue the installation", resume, "deploy")
        if path.startswith("/nodes/") and path.endswith("/private-address"):
            name = path.split("/")[2]
            with self.exclusive(), self.vault.session() as work:
                engine = self._engine(work)
                engine.store.update_node(engine.state(), name, {"private_address": form["private_address"].strip()})
            self.vault.record("update-node", json.dumps({"operator": self.operator, "title": f"Set the private address of {name}"}))
            return f"/nodes/{name}", "Saved. Deploy the changes to apply it."
        if path.startswith("/nodes/") and path.endswith("/application-server"):
            name = path.split("/")[2]
            mode = form.get("application_server", "")
            if mode not in octane.MODES:
                raise ValidationError("Choose PHP-FPM or Octane")
            with self.exclusive(), self.vault.session() as work:
                engine = self._engine(work)
                engine.store.update_node(engine.state(), name, {octane.FIELD: mode})
            self.vault.record("update-node", json.dumps({"operator": self.operator, "title": f"Set the application server of {name} to {mode}"}))
            return f"/nodes/{name}", "Saved. Run Deploy changed configs to apply it."
        if path == "/nodes/add":
            with self.exclusive(), self.vault.session() as work:
                engine = self._engine(work)
                name = form["name"]
                region = form.get("region", "").strip() or "global"
                extra = {key: form[key].strip() for key in ("location", "provider", "private_address", "database_member") if form.get(key, "").strip()}
                engine.store.add_node(engine.state(), {"name": name, "role": form["role"], "region": region, "public_ipv4": form["public_ipv4"], **extra, **({"draining": True} if form.get("draining") else {})})
                engine.set_node_ssh(name, form["public_ipv4"], int(form["ssh_port"]), form["ssh_user"])
            self.vault.record("add-node", json.dumps({"operator": self.operator, "title": f"Add node {name}"}))
            return f"/nodes/{name}", f"Added {name}. Review the plan, then install."
        if path == "/nodes/lifecycle/rollback":
            need("ROLLBACK")
            return job("Roll back the last node change", lambda e: json.dumps(e.node_lifecycle_ops().rollback()), "node-rollback")
        if path.startswith("/nodes/") and "/lifecycle/" in path:
            name, change = path.split("/")[2], path.rsplit("/", 1)[1]
            if change == "add":
                return job(f"Add {name}", lambda e: json.dumps(e.node_lifecycle_ops().add(name, country=form.get("country"), continent=form.get("continent"))), "node-add")
            if change == "remove":
                need(f"REMOVE {name}")
                seconds = int(form["drain_seconds"]) if form.get("drain_seconds") else None
                if seconds is not None and not 0 <= seconds <= 86400:
                    raise ValidationError("The minimum drain must be between 0 and 86400 seconds")
                return job(f"Remove {name}", lambda e: json.dumps(e.node_lifecycle_ops().remove(name, drain_seconds=seconds)), "node-remove")
            if change == "change-role":
                role = form.get("role", "")
                need(f"{role.upper()} {name}")
                seconds = int(form["drain_seconds"]) if form.get("drain_seconds") else None
                if seconds is not None and not 0 <= seconds <= 86400:
                    raise ValidationError("The minimum drain must be between 0 and 86400 seconds")
                return job(f"Change {name} to {role}", lambda e: json.dumps(e.node_lifecycle_ops().change_role(name, role, country=form.get("country"), continent=form.get("continent"), drain_seconds=seconds)), "node-change-role")
            raise ValidationError("Unknown node change")
        if path.startswith("/nodes/") and path.endswith("/bootstrap"):
            name = path.split("/")[2]
            def install(e: FleetEngine) -> Any:
                return e.bootstrap(name, country=form.get("country"), continent=form.get("continent"))
            return job(f"Install {name}", install, "bootstrap")
        if path.startswith("/patches/"):
            return self._patches_post(path, form, job)
        if path == "/upgrade/trust":
            return self._sync("trust-release-key", lambda e: e.trust_release_key(form["key"]), "/deploy" if form.get("next") == "/deploy" else "/upgrade", "Release key trusted")
        if path == "/upgrade/plan":
            document = self._release_document(form)
            plan, manifest, diff = self.read(lambda e: e.upgrade_plan(document))
            token = secrets.token_urlsafe(12)
            self.pending_manifest[token] = json.dumps(document)
            lines = [f"image {n}: {o or 'new'} -> {w or 'removed'}" for n, (o, w) in diff.images.items()] + [f"config {c} changes" for c in diff.configs]
            body = (f"<p>Release <b>{esc(manifest['release'])}</b>, profile <b>{esc(manifest['profile'])}</b>; irreversible migration: <b>{'yes' if diff.migrations else 'no'}</b>.</p>"
                    "<h2>Changes</h2>" + ("<ul>" + "".join(f"<li>{esc(l)}</li>" for l in lines) + "</ul>" if lines else '<p class="empty">Nothing changes between the running release and the target.</p>')
                    + "<h2>Plan</h2><ol>" + "".join(f"<li>{esc(s.label())}</li>" for s in plan.steps) + "</ol>"
                    + "".join(f"<p class=hint>Unchanged, not restarted: {esc(n)}</p>" for n in plan.skipped)
                    + (self._waves_preview(plan) if plan.steps else "")
                    + (self.action_form("/upgrade/apply", "Upgrade the fleet", primary=True, fields=f'<input type="hidden" name="token" value="{esc(token)}">' + self._waves_choice()) if plan.steps else ""))
            raise _Render(self.layout("/upgrade", "Upgrade plan", body, phase="confirm"))
        if path == "/upgrade/first":
            document = self._release_document(form)
            return self._sync("set-release", lambda e: e.set_release(document), "/deploy", f"Release {document['manifest']['release']} set. Review the deployment below.")
        if path == "/upgrade/apply":
            document = json.loads(self.pending_manifest.pop(form["token"], "null") or "null")
            if document is None:
                raise ValidationError("The plan has expired; show it again")
            waves = form.get("waves") == "1"
            return job("Rollout in waves" if waves else "Rolling upgrade", lambda e: e.upgrade(document, waves=waves), "upgrade")
        if path == "/rollout/resume":
            return job("Resume the rollout", lambda e: e.resume_rollout(), "upgrade")
        if path == "/rollout/rollback":
            return job("Return the hosts of the rollout", lambda e: f"{len(e.abandon_rollout())} host(s) returned", "rollback")
        if path == "/rollout/settings":
            changes = {k: (form.get(k) or "").strip() or None for k in ("mode", *ro.SETTINGS)}
            if form.get("drain") in {"on", "off"}:
                changes["drain"] = form["drain"] == "on"
            return self._sync("configure-rollout", lambda e: e.configure_rollout(changes), "/rollout", "Rollout settings saved")
        if path.startswith("/config/feature/"):
            feature = path.rsplit("/", 1)[1]
            if feature not in {"monitoring", "logs", "backups", "origin_probe", "upload_scanner"}:
                raise ValidationError("Unknown setting")
            config = {k: form.get(k, "").strip() or None for k in ("mode", "host", "endpoint", "repository", "region")}
            if not config["mode"]:
                raise ValidationError("Choose a mode")
            config = {k: v for k, v in config.items() if k in {"monitoring": ("mode", "host"), "logs": ("mode", "host", "endpoint"), "backups": ("mode", "repository", "region"), "origin_probe": ("mode",), "upload_scanner": ("mode",)}[feature]}
            credentials = {name: form.get(field, "").strip() for name, field in (("backup-access-key", "access_key"), ("backup-secret-key", "secret_key")) if feature == "backups" and form.get(field, "").strip()}

            def save_feature(e: FleetEngine) -> None:
                e.configure_feature(feature, config)
                for name, value in credentials.items():
                    e.store.write_secret(name, value)

            return self._sync(f"configure-{feature}", save_feature, "/config", f"{feature.capitalize()} settings saved. Deploy the changes to send them to the hosts.")
        if path == "/config/plan":
            plan, rows = self.read(lambda e: e.config_preview())
            narrow = {"none": "update the files only", "firewall": "firewall step only", "live": "files updated in place, then only the named services reloaded, restarted or recreated"}
            steps = "<ol>" + "".join(f"<li>{esc(s.label())}</li>" for s in plan.steps) + "</ol>" if plan.steps else '<p class="empty">Every host already runs what Fleet would render. Nothing is touched.</p>'
            impact_table = table(["Host", "Service", "Change", "Action", "Availability", "Validation", "Rollback"],
                                 [[esc(r.host), esc(r.service), esc(r.change), esc(r.action), esc(r.availability), esc(r.validation), esc(r.rollback)] for r in rows],
                                 label="Service-level impact") if rows else ""
            body = ("<h2>Plan</h2>" + steps + ("<h2>Service-level impact</h2><p class=\"hint\">The minimum safe action per service. A host whose change is only the firewall, only documentation and scripts, or only files that named services read "
                    "is activated narrowly (" + esc(", ".join(narrow.values())) + "); every other host is still activated as a whole.</p>" + impact_table if rows else "")
                    + (self._waves_preview(plan, config=True) if plan.steps and self.read(lambda e: e.rollout_settings()["mode"] == "waves") else "")
                    + (self.action_form("/config/apply", "Deploy the changes", primary=True) if plan.steps else ""))
            raise _Render(self.layout("/config", "Config plan", body, phase="confirm"))
        if path == "/config/apply":
            return job("Deploy changed configs", lambda e: e.apply_config(waves=None), "config")
        if path == "/recover":
            return job("Recover enabled hosts", lambda e: e.recover(), "recover")
        if path.startswith("/nodes/") and path.endswith("/recover"):
            name = path.split("/")[2]
            return job(f"Recover {name}", lambda e: e.recover([name]), "recover")
        if path == "/rollback/run":
            need("ROLLBACK")
            return job("Roll back the fleet", lambda e: f"returned {e.rollback()}", "rollback")
        if path == "/backups/now":
            return job("Back up now", self._backup_now, "backup")
        if path == '/backups/refresh':
            return job('Refresh backups', self._refresh_backups, 'backup-history')
        if path == "/backups/vault":
            return job("Back up the vault", lambda e: self._vault_backup(e), "vault-backup")
        if path == "/backups/restore":
            snapshot = form["snapshot"]
            need(f"RESTORE {snapshot}")
            return job("Restore", lambda e: ControlActions(e).restore(form["node"], snapshot, form["confirm"], overwrite_live=form.get("overwrite") == "1", operation=form.get("operation") or None), "restore")
        if path == "/ha/check":
            plan = {k: form.get(k, "").strip() for k in ("name", "host", "ssh_user", "ssh_port", "replication_address", "active_replication_address")}
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", plan["name"]):
                raise ValidationError("The standby name may use lowercase letters, digits, and dashes only")
            try:
                ipaddress.ip_address(plan["host"])
            except ValueError as exc:
                raise ValidationError("Enter the standby's public IPv4 address, for example 203.0.113.11") from exc
            if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", plan["ssh_user"] or "root"):
                raise ValidationError("The SSH user may use lowercase letters, digits, dashes, and underscores only")
            if not (plan["ssh_port"].isdigit() and 1 <= int(plan["ssh_port"]) <= 65535):
                raise ValidationError("The SSH port must be a number from 1 to 65535")
            self.ha_plan = plan
            state = self.read(lambda e: e.state())
            records = mg.ha_records(state, plan["name"], plan["host"])

            def check_ha(e: FleetEngine) -> str:
                for r in records:
                    self.ha_results[r["name"]] = mg.check_name(r["name"], r["ips"])
                    e.say(f"{r['name']}: {'ok' if self.ha_results[r['name']][0] else 'NOT READY'}: {self.ha_results[r['name']][1]}")
                bad = [r["name"] for r in records if not self.ha_results[r["name"]][0]]
                return "Every HA name points to the right address. Continue with step 3 on the HA page." if not bad else f"Not correct yet: {', '.join(bad)}"
            return job("Check HA DNS names with 1.1.1.1", check_ha, "ha-dns-check")
        if path.startswith("/ha/"):
            action = path.split("/", 2)[2]
            if action == "add-standby":
                need("ADD STANDBY")
                plan = {k: form.get(k, "").strip() for k in ("name", "host", "ssh_user", "ssh_port", "replication_address", "active_replication_address")}
                if not plan["host"]:
                    raise ValidationError("Enter the standby's public address in step 1")
                if not form.get("skip_dns"):
                    state = self.read(lambda e: e.state())
                    bad = [r["name"] for r in mg.ha_records(state, plan["name"], plan["host"]) if not self.ha_results.get(r["name"], (False, ""))[0]]
                    if bad:
                        raise ValidationError(f"Point these names first (1.1.1.1 does not see them yet): {', '.join(bad)}. Run the DNS check in step 1, or choose to continue without DNS.")
                options = {"host": plan["host"], "name": plan["name"] or None, "ssh_port": int(plan["ssh_port"] or 22), "ssh_user": plan["ssh_user"] or "root",
                           "replication_address": plan["replication_address"] or None, "active_replication_address": plan["active_replication_address"] or None}
                return job("Add standby", lambda e: json.dumps(ha_action(e, "add-standby", **options)), "ha")
            need(action.upper())
            return job(f"HA: {action}", lambda e: json.dumps(ha_action(e, action)), "ha")
        if path == "/secrets/rotate":
            secret = form["secret"]
            if secret not in ROTATABLE:
                raise ValidationError("That secret rotates only through the CLI")
            need("ROTATE")

            def rotate(e: FleetEngine) -> Any:
                e.store.rotate_secret(secret)
                return e.apply_config()
            return job(f"Rotate {secret}", rotate, "rotate-secret")
        raise ValidationError("Unknown action")

    def _manual_release(self, action: str, back: str) -> str:
        """For operators who sign releases themselves: pin their key, then paste the signed manifest. Hidden by default."""
        return ('<details class="help"><summary>I sign releases myself</summary>'
                "<p>Paste your release public key (the whole block, with its BEGIN and END lines) to pin it, then paste the signed manifest. Fleet then accepts only releases signed with your key.</p>"
                + self.action_form("/upgrade/trust", "Pin this key", fields=f'<label>Release public key (PEM)<textarea name="key" rows="4" required placeholder="-----BEGIN PUBLIC KEY-----"></textarea><span class="tip"><span>The key whose signature Fleet requires on every release manifest from now on.</span></span></label><input type="hidden" name="next" value="{back}">')
                + self.action_form(action, "Use this manifest", fields='<label>Signed release manifest (JSON)<textarea name="manifest" rows="6" required spellcheck="false" placeholder="Paste the signed manifest JSON"></textarea><span class="tip"><span>A manifest signed with the pinned key. Fleet checks the signature and every image digest before it deploys.</span></span></label>')
                + "</details>")

    def _release_document(self, form: dict[str, str]) -> dict[str, Any]:
        """The pasted manifest, or the one Fleet builds and signs itself for the release the checkout is on."""
        if form.get("manifest", "").strip():
            return json.loads(form["manifest"])
        with self.exclusive(), self.vault.session() as work:
            return self._engine(work).automatic_release()

    def _sync(self, kind: str, fn: Callable[[FleetEngine], Any], target: str, flash: str) -> tuple[str, str]:
        with self.exclusive(), self.vault.session() as work:
            fn(self._engine(work))
        self.vault.record(kind, json.dumps({"operator": self.operator, "title": flash}))
        return target, flash

    # -- security patches -------------------------------------------------------------------------------------
    def _vulnerabilities(self, current: dict[str, Any] | None) -> str:
        rows = classify(current, self.repo_root)
        if current is None:
            return '<p class="empty">No release is recorded yet. After the first install, this section lists the known vulnerabilities in its images.</p>'
        if not rows:
            return f'<p class="attention">Release {esc(current["release"])} has no known vulnerabilities in its scan.</p>'
        kind = {"fixed": "ok", "classified": "warn", "no-fix": "warn", "fix-upstream": "bad", "expired": "bad"}
        return table(["Severity", "Finding", "Image", "State"], label="Vulnerabilities", rows=[[esc(r["severity"]), esc(r["id"]), esc(r["image"]), state_word(kind[r["state"]], r["detail"])] for r in rows])

    def _patches_page(self, current: dict[str, Any] | None) -> str:
        config, (available, reason) = self.read(lambda e: (sp.load_config(e.work), sp.can_sign(e.work)))
        found = self.patch_found if current and self.patch_found and self.patch_found.running == current["release"] else None
        problems = wp.attention(found, config, available, reason)
        box = ("<h2>Needs attention</h2>" + '<ul class="attention">' + "".join(f"<li>{state_word(k, t)}</li>" for k, t in problems) + "</ul>") if problems else ""
        return (box + wp.patch_section(found, current["release"] if current else None, self.patch_error, self.action_form, table)
                + "<h2>Automatic security patches</h2>" + wp.automatic_section(config, sp.Schedule().state(), available, reason, self.action_form, table))

    def _check_patch(self, e: FleetEngine) -> str:
        try:
            found = e.patch_check()
        except FleetError as exc:
            self.patch_error = str(exc)[:300]
            raise
        self.patch_found, self.patch_error = found, ""
        if found.patch is None:
            return f"No security patch of {found.running} is published."
        return f"{found.patch} passed every check." if found.installable else f"Fleet refused {found.patch}: {found.refused}"

    def _install_patch(self, e: FleetEngine, tag: str) -> Any:
        found = e.patch_check()
        if found.patch != tag or not found.installable:
            raise ValidationError(found.refused or f"{tag} is no longer the verified patch of {found.running}; check again")
        outcome = sp.install(e, found, log=e.say)
        sp.record_run(e.work, {"mode": "manual", **outcome})
        ControlActions(e).report_patch({"mode": "manual", **outcome})
        self.patch_found = None
        if outcome["result"] != "installed":
            # A returned failure keeps the vault session, so the run and the rollback stay recorded.
            rolled = outcome.get("rolled_back") or []
            return Outcome(False, [], failed=tag, detail=f"{outcome['detail']}. Rolled back: {', '.join(rolled) or 'no host'}", rolled_back=rolled)
        return outcome["detail"]

    def _patches_post(self, path: str, form: dict[str, str], job: Callable[..., tuple[str, str]]) -> tuple[str, str]:
        if path == "/patches/check":
            return job("Check for a security patch", self._check_patch, "security-patch-check")
        if path == "/patches/plan":
            found = self.patch_found
            if found is None or found.patch != form.get("patch") or not found.installable:
                raise ValidationError("The check has expired; check for a security patch again")
            current, state = self.read(lambda e: (e.release_manifest() or {}, e.state()))
            order = order_nodes(state["nodes"], ha_standby=(state.get("ha") or {}).get("standby"))
            raise _Render(self.layout("/security", f"Install plan for {found.patch}", wp.plan_body(found, current, order, self.action_form), phase="confirm"))
        if path == "/patches/install":
            tag = form["patch"]
            return job(f"Install security patch {tag}", lambda e: self._install_patch(e, tag), "security-patch")
        schedule = sp.Schedule()
        if path == "/patches/auto/on":
            window, secret = form["window"].strip(), Path(form["passphrase_file"].strip()).expanduser()
            fleet, repo, vault = [str((self.repo_root / "scripts" / "cdnfoundry-fleet").resolve())], self.repo_root.resolve(), self.vault.path.resolve()
            said: list[str] = []

            def turn_on(e: FleetEngine) -> None:
                said.append(sp.turn_on(e.work, window, secret, schedule, lambda w: sp.unit_files(fleet, vault, repo, secret, w),
                                       lambda w: sp.cron_line(fleet, vault, repo, secret, w)))

            self._sync("security-patch", turn_on, "/security", f"Automatic security patches on, window {window}")
            return "/security", said[0]
        if path == "/patches/auto/off":
            return self._sync("security-patch", lambda e: sp.turn_off(e.work, schedule), "/security", "Automatic security patches are off.")
        if path == "/patches/auto/resume":
            return self._sync("security-patch", lambda e: sp.resume(e.work), "/security", "Automatic security patches resume at the next window.")
        raise ValidationError("Unknown action")

    def _refresh_backups(self, e: FleetEngine) -> str:
        try:
            rows = ControlActions(e).backups()
        except Exception:
            self.backup_history_error = 'Cannot refresh backup history. Check the control connection and retry.'
            raise
        self.backup_history = rows
        self.backup_history_error = ''
        return f'Loaded {len(rows)} recent backups.'

    def _backup_now(self, e: FleetEngine) -> str:
        receipt = ControlActions(e).backup_now()
        try:
            self._refresh_backups(e)
        except FleetError:
            return receipt + '\nBackup saved. History refresh failed; use Refresh backups to retry.'
        return receipt

    def _vault_backup(self, e: FleetEngine) -> str:
        from .vault_backup import backup_vault, restic_env

        feature = e.state()["features"]["backups"]
        if feature["mode"] == "disabled" or not feature.get("repository"):
            raise ValidationError("Configure backups first")
        env = restic_env(feature["repository"], e.store.read_secret("backup-password"), e.store.read_secret("backup-access-key"), e.store.read_secret("backup-secret-key"), feature.get("region"))
        return "snapshot " + backup_vault(self.vault.path, env)


class _Render(Exception):
    def __init__(self, html_text: str) -> None:
        self.html = html_text


def make_server(web: FleetWeb, host: str = LOOPBACK, port: int = 8765) -> http.server.HTTPServer:
    require_loopback(host)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:
            pass

        def _host_ok(self) -> bool:
            # Rejects DNS rebinding: only the loopback names this server listens on are served.
            return self.headers.get("Host", "").split(":")[0] in {LOOPBACK, "localhost"}

        def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8") -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self'; form-action 'self'; img-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def _stream(self, inner: Any, job_id: str, query: dict[str, list[str]]) -> None:
            """Server-sent events: every event of one action, from the number the page already shows."""
            try:
                after = max(0, int((query.get("after") or ["0"])[0]))
            except ValueError:
                after = 0
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            try:
                while True:
                    found = inner.job_events(job_id, after)
                    if found is None:
                        return
                    events, state = found
                    if not events:
                        if state != "running":
                            return
                        self.wfile.write(b": keepalive\n\n")
                    for event in events:
                        self.wfile.write(f"id: {event['n']}\ndata: {json.dumps(event)}\n\n".encode())
                        after = event["n"] + 1
                    self.wfile.flush()
                    if events and events[-1]["type"] == "done":
                        return
            except (BrokenPipeError, ConnectionResetError):
                return

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._send(403, "Forbidden", "text/plain")
            url = urllib.parse.urlparse(self.path)
            if url.path == "/assets/fleet.css":
                return self._send(200, (ASSETS / "fleet.css").read_text(), "text/css")
            if url.path == "/assets/fleet.js":
                return self._send(200, (ASSETS / "fleet.js").read_text(), "text/javascript")
            if url.path.startswith("/assets/season/"):
                name = url.path.removeprefix("/assets/season/")
                if name not in SEASON_FILES or not (SEASON_ASSETS / name).is_file():
                    return self._send(404, "Not found", "text/plain")
                return self._send(200, (SEASON_ASSETS / name).read_text(encoding="utf-8"), SEASON_FILES[name] + "; charset=utf-8")
            if url.path == "/assets/season.js":
                return self._send(200, (ASSETS / "season.js").read_text(), "text/javascript")
            if url.path == "/assets/favicon.svg":
                return self._send(200, (ASSETS / "favicon.svg").read_text(), "image/svg+xml")
            parts = url.path.strip("/").split("/")
            inner = getattr(web, "web", web)
            if url.path == "/api/live" and hasattr(inner, "live_json"):
                return self._send(200, inner.live_json(), "application/json")
            if url.path == "/api/logs" and hasattr(inner, "logs_text"):
                query = urllib.parse.parse_qs(url.query)
                try:
                    return self._send(200, inner.logs_text((query.get("node") or [""])[0], (query.get("c") or [""])[0]), "text/plain; charset=utf-8")
                except FleetError as exc:
                    return self._send(400, str(exc), "text/plain")
            if url.path.startswith("/api/"):
                return self._send(404, "Not available", "text/plain")
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] in {"events", "log.txt"} and hasattr(inner, "jobs"):
                job = inner.jobs.get(parts[1])
                if job is None:
                    return self._send(404, "Unknown action", "text/plain")
                if parts[2] == "log.txt":
                    return self._send(200, "\n".join(job.lines) + "\n", "text/plain; charset=utf-8")
                return self._stream(inner, parts[1], urllib.parse.parse_qs(url.query))
            if url.path == "/patches":
                # The page moved into Security; old links and bookmarks still land there.
                self.send_response(301)
                self.send_header("Location", "/security" + ("?" + url.query if url.query else ""))
                self.end_headers()
                return
            if url.path == "/tls/ca.crt":
                inner = getattr(web, "web", web)
                pem = inner.local_ca() if inner is not None and hasattr(inner, "local_ca") else None
                return self._send(200, pem, "application/x-pem-file") if pem else self._send(404, "No local CA has been generated", "text/plain")
            try:
                code, body = web.page(url.path, urllib.parse.parse_qs(url.query))
            except FleetError as exc:
                code, body = 500, web.layout(url.path, "Something needs attention", f'<p class="empty" role="alert">{esc(exc)}</p>{error_help(str(exc))}')
            except Exception as exc:  # noqa: BLE001 - one broken page never takes the server down
                code, body = 500, web.layout(url.path, "Something needs attention", f'<p class="empty" role="alert">Internal error: {esc(type(exc).__name__)}: {esc(str(exc)[:300])}</p>')
            self._send(code, body)

        def do_POST(self) -> None:
            if not self._host_ok():
                return self._send(403, "Forbidden", "text/plain")
            declared = self.headers.get("Content-Length", "0").strip()
            if not declared.isdigit():
                return self._send(400, "Content-Length must be a whole number of bytes", "text/plain")
            length = int(declared)
            if length > 256 * 1024:
                return self._send(413, "Too large", "text/plain")
            try:
                body = self.rfile.read(length).decode()
            except UnicodeDecodeError:
                return self._send(400, "The form is not valid UTF-8", "text/plain")
            form = {k: v[0] for k, v in urllib.parse.parse_qs(body, keep_blank_values=True).items()}
            try:
                target, msg = web.post(urllib.parse.urlparse(self.path).path, form)
            except _Render as page:
                return self._send(200, page.html)
            except (FleetError, ValueError, KeyError) as exc:
                message = friendly_error(exc)
                return self._send(400, web.layout("", "Action failed", f'<p class="empty" role="alert">{esc(message)}</p>{error_help(message)}<p><a href="/deploy">Back to Deploy</a></p>'))
            except Exception as exc:  # noqa: BLE001 - one broken request never takes the page down
                return self._send(500, web.layout("", "Action failed", f'<p class="empty" role="alert">Internal error: {esc(type(exc).__name__)}: {esc(str(exc)[:300])}. Nothing further was changed.</p><p><a href="/deploy">Back to Deploy</a></p>'))
            self.send_response(303)
            self.send_header("Location", target + (("?" + urllib.parse.urlencode({"msg": msg})) if msg else ""))
            self.end_headers()

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    return Server((host, port), Handler)
