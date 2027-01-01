"""Forms for the Fleet commands that have no page of their own.

A form is a list of command-line options. Sending it builds the same argument list an operator would type and runs
it through the command line's own entry point, so the engine actions, plans, refusals and journal are the same.
The coverage test reads the command parser and fails when a command or an option has neither a form field here, a
control named in ``EXISTING``, nor a reason in ``EXCEPTIONS``. A new option therefore needs one line in one of them.
"""
from __future__ import annotations

import argparse
import contextlib
import html
import io
import shutil
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from . import clickhouse_cluster, database_cluster, hub_telemetry, object_store
from .common import ValidationError
from .state import GLOBAL_SECRET_NAMES, NODE_SECRET_NAMES, OPTIONAL_GLOBAL_SECRET_NAMES, ROLES

MAX_LINES = 64
MAX_TEXT = 64 * 1024

# Options every command takes. They describe how the program was started, not what to change.
COMMON_EXCEPTIONS = {
    "--vault": "the vault is chosen when the page is started (web --vault)",
    "--state-dir": "for development and tests only; it replaces the vault",
    "--output-dir": "chosen when the page is started (web --output-dir)",
    "--repo-root": "chosen when the page is started (web --repo-root)",
    "--config": "a file of answers for the terminal questions; the forms are the answers",
    "--non-interactive": "the page never asks questions in a terminal",
    "--yes": "the page asks you to type a confirmation instead",
    "--dry-run": "works only with --state-dir, not with the vault; the plan forms show what would change",
}

# (command, option or action) -> why it has no control. A command name alone covers all of its options.
EXCEPTIONS: dict[tuple[str, str], str] = {
    ("web", ""): "the command that starts this page",
    ("apply-config", "--waves"): "the deploy on Config follows the rollout mode chosen on Rollout",
    ("apply-config", "--no-waves"): "the deploy on Config follows the rollout mode chosen on Rollout",
    ("init", ""): "the first-run page creates the vault and the plan; init is the same without hosts",
    ("setup", "--no-render"): "the page renders the bundles; Render is a separate form on Config",
    ("patches", "run"): "the timer's own entry point; Install does the same thing when you ask",
    ("watch", "--interval"): "the page probes on the interval chosen when it starts (web --monitor-interval)",
    ("configure-edge-registration", "--bootstrap-token-stdin"): "the token field passes the same value",
    ("status", "--json"): "output for scripts; the page shows the same data",
    ("doctor", "--json"): "output for scripts; the page shows the same data",
    ("dns-names", "--json"): "output for scripts; the page shows the same data",
    ("inventory", "--json"): "output for scripts; the page shows the same data",
    ("network", "--json"): "output for scripts; the page shows the same data",
    ("rollout", "--json"): "output for scripts; the page shows the same data",
    ("security", "--json"): "output for scripts; the page shows the same data",
    ("topology", "--json"): "output for scripts; the page shows the same data",
    ("watch", "--json"): "output for scripts; the page shows the same data",
    ("control status", "--json"): "output for scripts; the page shows the same data",
    ("control check", "--json"): "output for scripts; the page shows the same data",
    **{(f"control {name}", "--ssh-command"): "replaces the SSH program in tests; the page uses the vault's login and pinned host key"
       for name in ("status", "check", "add-standby", "promote", "refresh-ingress", "demote", "switchover", "follow", "rejoin", "remove-standby")},
}

# Controls the pages already had: (command, option or action) -> (form action, field name or None for a button).
# An empty form action means the page itself shows it.
_FEATURE = "/config/feature/"
EXISTING: dict[tuple[str, str], tuple[str, str | None]] = {
    ("setup", "--operator-domain"): ("/setup", "operator_domain"),
    ("setup", "--platform-domain"): ("/setup", "platform_domain"),
    ("setup", "--release"): ("/setup", "release"),
    ("setup", "--acme-email"): ("/setup", "acme_email"),
    ("setup", "--preset"): ("/setup", "preset"),
    ("setup", "--control-name"): ("/setup", "control_name"),
    ("setup", "--control-hostname"): ("/setup", "control_hostname"),
    ("setup", "--control-ipv4"): ("/setup", "control_ipv4"),
    ("setup", "--control-region"): ("/setup", "control_region"),
    ("setup", "--control-location"): ("/setup", "control_location"),
    ("setup", "--dual-stack"): ("/setup", "dual_stack"),
    ("list-nodes", ""): ("", None),
    ("status", ""): ("", None),
    ("doctor", ""): ("/check", None),
    ("watch", ""): ("/live/refresh", None),
    ("watch", "--once"): ("/live/refresh", None),
    ("public-key", ""): ("", None),
    ("node-ssh", "--node"): ("/nodes/", None),
    ("node-ssh", "--host"): ("/nodes/", "ssh_host"),
    ("node-ssh", "--ssh-port"): ("/nodes/", "ssh_port"),
    ("node-ssh", "--ssh-user"): ("/nodes/", "ssh_user"),
    ("ssh-defaults", ""): ("/deploy/ssh-defaults", None),
    ("ssh-defaults", "--ssh-user"): ("/deploy/ssh-defaults", "ssh_user"),
    ("ssh-defaults", "--ssh-port"): ("/deploy/ssh-defaults", "ssh_port"),
    ("bootstrap", "--node"): ("/nodes/", None),
    ("bootstrap", "--plan-only"): ("", None),
    ("bootstrap", "--country"): ("/nodes/", "country"),
    ("bootstrap", "--continent"): ("/nodes/", "continent"),
    ("deploy", ""): ("/deploy/run", None),
    ("deploy", "--plan-only"): ("/deploy/review", None),
    ("deploy", "--location"): ("/deploy/review", "country:"),
    ("dns-names", ""): ("", None),
    ("dns-names", "--check"): ("/dns/check", None),
    **{("management-tls", action): ("", None) for action in ("list", "ca")},
    ("management-tls", "set"): ("/tls/set", None),
    ("management-tls", "local"): ("/tls/local", None),
    ("management-tls", "remove"): ("/tls/remove", None),
    ("management-tls", "--name"): ("/tls/set", "name:"),
    ("management-tls", "--cert-file"): ("/tls/set", "certificate"),
    ("management-tls", "--key-file"): ("/tls/set", "key"),
    ("management-networks", ""): ("", None),
    ("management-networks", "--add"): ("/management-networks/add", "networks"),
    ("management-networks", "--remove"): ("/management-networks/remove", "network"),
    ("inventory", ""): ("", None),
    ("inventory", "--refresh"): ("/inventory/refresh", None),
    ("inventory", "--node"): ("/nodes/", None),
    ("trust-release-key", "--key-file"): ("/upgrade/trust", "key"),
    ("set-release", "--manifest"): ("/upgrade/first", "manifest"),
    ("apply-config", ""): ("/config/apply", None),
    ("apply-config", "--plan-only"): ("/config/plan", None),
    ("recover", ""): ("/recover", None),
    ("recover", "--node"): ("/nodes/", None),
    ("rollback", ""): ("/rollback/run", None),
    ("rollout", "resume"): ("/rollout/resume", None),
    ("rollout", "rollback"): ("/rollout/rollback", None),
    **{("configure-rollout", option): ("/rollout/settings", option[2:].replace("-", "_")) for option in (
        "--mode", "--parallel-total", "--pop-share-percent", "--soak-seconds", "--error-rate-percent", "--p95-latency-ms", "--store-lag-seconds")},
    ("configure-rollout", "--drain"): ("/rollout/settings", "drain"),
    ("configure-rollout", "--no-drain"): ("/rollout/settings", "drain"),
    ("configure-monitoring", "--mode"): (_FEATURE, "mode"),
    ("configure-monitoring", "--host"): (_FEATURE, "host"),
    ("configure-logs", "--mode"): (_FEATURE, "mode"),
    ("configure-logs", "--host"): (_FEATURE, "host"),
    ("configure-logs", "--endpoint"): (_FEATURE, "endpoint"),
    ("configure-backups", "--mode"): (_FEATURE, "mode"),
    ("configure-backups", "--repository"): (_FEATURE, "repository"),
    ("configure-backups", "--region"): (_FEATURE, "region"),
    ("configure-origin-probe", "--mode"): (_FEATURE, "mode"),
    ("configure-upload-scanner", "--mode"): (_FEATURE, "mode"),
    ("backup-now", ""): ("/backups/now", None),
    ("backup-list", ""): ("/backups/refresh", None),
    ("vault-backup", ""): ("/backups/vault", None),
    ("restore", "--node"): ("/backups/restore", "node"),
    ("restore", "--snapshot"): ("/backups/restore", "snapshot"),
    ("restore", "--operation"): ("/backups/restore", "operation"),
    ("restore", "--confirm"): ("/backups/restore", "confirm"),
    ("restore", "--overwrite-live"): ("/backups/restore", "overwrite"),
    ("vault-restore", "--snapshot"): ("/restore-vault", "snapshot"),
    ("vault-restore", "--repository"): ("/restore-vault", "repository"),
    ("vault-restore", "--password-file"): ("/restore-vault", "password"),
    ("patches", "check"): ("/patches/check", None),
    ("patches", "install"): ("/patches/install", None),
    ("patches", "auto"): ("", None),
    ("patches", "status"): ("", None),
    ("patches", "on"): ("/patches/auto/on", None),
    ("patches", "off"): ("/patches/auto/off", None),
    ("patches", "resume"): ("/patches/auto/resume", None),
    ("patches", "--window"): ("/patches/auto/on", "window"),
    ("patches", "--passphrase-file"): ("/patches/auto/on", "passphrase_file"),
    ("topology", "review"): ("", None),
    ("topology", "suggest"): ("", None),
    ("topology", "status"): ("", None),
    ("topology", "propose"): ("/design/propose", None),
    ("topology", "choose"): ("/design/choose", None),
    ("topology", "assign"): ("/design/assign", None),
    ("topology", "skip"): ("/design/skip", None),
    ("topology", "--design"): ("/design/choose", "design"),
    **{("topology", f"--{option}"): ("/design/choose", option.replace("-", "_")) for option in ("regions", "survive", "domains", "peak-rps", "waf-share", "dns-qps", "servers-total", "add-hosts")},
    ("topology", "--remove"): ("/design/remove", None),
    ("topology", "--place"): ("/design/assign", "place"),
    ("topology", "--undo"): ("/design/skip", "undo"),
    ("topology", "--node"): ("/design/assign", "name"),
    **{("topology", f"--{option}"): ("/design/propose", option.replace("-", "_")) for option in ("address", "region", "location", "provider", "cores", "memory-gb", "ssh-user", "ssh-port")},
    ("topology", "--public-ipv4"): ("/design/assign", "address"),
    ("topology", "--public-ipv6"): ("/design/assign", "public_ipv6"),
    ("topology", "--private-address"): ("/design/assign", "private_address"),
    ("topology", "--offline"): ("/topology/refresh", None),
    ("node", "add"): ("/nodes/", None),
    ("node", "remove"): ("/nodes/", None),
    ("node", "change-role"): ("/nodes/", None),
    ("node", "rollback"): ("/nodes/lifecycle/rollback", None),
    ("node", "--country"): ("/nodes/", "country"),
    ("node", "--continent"): ("/nodes/", "continent"),
    ("node", "--drain-seconds"): ("/nodes/", "drain_seconds"),
    ("node", "--role"): ("/nodes/", "role"),
}


@dataclass(frozen=True)
class Field:
    """One command option. kind: text, number, select, check, lines (the option repeats), csv (sent even when empty), file (pasted text written to a private temporary file), secret."""

    option: str  # "--node", or a positional argument name such as "host"
    label: str
    kind: str = "text"
    choices: str | tuple[str, ...] = ()  # literal values, "nodes", "nodes:edge,dns-edge", "pops" or "roles"
    required: bool = False
    hint: str = ""
    placeholder: str = ""

    @property
    def name(self) -> str:
        return self.option.lstrip("-").replace("-", "_")


@dataclass(frozen=True)
class Command:
    key: str
    page: str  # "/config", "/databases", or "node" for the page of one host
    title: str
    about: str
    argv: tuple[str, ...]
    fields: tuple[Field, ...] = ()
    confirm: str = ""  # typed before the form is sent; "{node}" is the host of a node page
    button: str = "Run"
    node_option: str = ""  # on a node page, the option that receives the host name
    roles: tuple[str, ...] = ()  # node pages only: the roles it applies to, empty for all
    changed_only: bool = False  # send only the fields that differ from the host's record


def command(key: str, page: str, title: str, about: str, argv: str, *fields: Field, **extra: Any) -> Command:
    return Command(key, page, title, about, tuple(argv.split()), tuple(fields), **extra)


def node_field(label: str = "Node", roles: str = "", option: str = "--node", required: bool = True) -> Field:
    return Field(option, label, "select", f"nodes:{roles}" if roles else "nodes", required)


def node_options() -> tuple[Field, ...]:
    """Every option of add-node and update-node. None is required here: update-node sends only what changed."""
    return (
        Field("--role", "Role", "select", "roles"),
        Field("--region", "Region", placeholder="eu"),
        Field("--location", "Location", placeholder="frankfurt"),
        Field("--pop", "PoP", hint="Hosts of one PoP update together. Empty: the host is its own PoP.", placeholder="fra-1"),
        Field("--provider", "Provider", hint="Who owns the host or its network.", placeholder="example-cloud"),
        Field("--hostname", "Host name", placeholder="edge-1.example.com"),
        Field("--public-ipv4", "Public IPv4", placeholder="203.0.113.21"),
        Field("--public-ipv6", "Public IPv6", placeholder="2001:db8::21"),
        Field("--bind-ipv4", "Bind IPv4", placeholder="0.0.0.0"),
        Field("--bind-ipv6", "Bind IPv6", placeholder="::"),
        Field("--monitor-ipv4", "Monitoring IPv4", hint="The address monitoring reaches this host on.", placeholder="10.20.0.21"),
        Field("--monitor-ipv6", "Monitoring IPv6", placeholder="2001:db8:20::21"),
        Field("--log-ipv4", "Log IPv4", hint="The address the log collector reaches this host on.", placeholder="10.20.0.21"),
        Field("--log-ipv6", "Log IPv6", placeholder="2001:db8:20::21"),
        Field("--private-address", "Private address", placeholder="10.20.0.11"),
        Field("--database-member", "Database member", "select", ("standby", "witness", "replica")),
        Field("--application-server", "Application server", "select", ("fpm", "octane")),
        Field("--release", "Release", placeholder="v1.0.0"),
        Field("--extra-env", "Extra environment settings", "lines", hint="One KEY=VALUE per line.", placeholder="KEY=VALUE"),
        Field("--disabled", "Keep in the plan and deploy nothing to it", "check"),
        Field("--draining", "Draining: no new traffic", "check"),
    )


# Option values that are codes, as the pages say them. Names of hosts, roles and secrets are shown as they are.
CHOICE_WORDS = {
    "axfr": "Catalog zone and transfers", "lightning_stream": "Lightning Stream", "managed_waf": "Managed WAF", "upload_scanner": "Upload scanner",
    "fpm": "PHP-FPM", "octane": "Octane", "4": "IPv4", "6": "IPv6", "prometheus": "Regional Prometheus pair", "central": "Second central Prometheus",
    "alertmanager": "Alertmanager", "loki": "Loki", "grafana": "Grafana", "verify-full": "Certificate and host name", "verify-ca": "Certificate only",
    "enabled": "Enabled", "disabled": "Disabled", "draining": "Draining", "distributed": "Distributed", "external": "External S3 service", "auto": "Automatic",
    "full": "Full backup", "incr": "Only what changed", "classic": "Classic only", "inherit": "Same as the fleet", "visitors": "Visitors to the edges", "origins": "Edges to the origins",
    "internal": "Between edges, hubs and the control plane", "panels": "Panels, API, Grafana and log delivery", "host": "Bucket in the host name", "path": "Bucket in the path",
}


# Help for a field whose form gives none of its own, by its label. The same label means the same thing on every form.
HINTS = {
    "Node that takes the monitoring stack": "A monitoring node, or the control node to share its host.",
    "Active node private address": "Empty: Fleet reads the active node's only private address over SSH.",
    "Address of the new node": "The IP address or host name Fleet logs in to over SSH.",
    "Application server": "What serves the panels and the API of a control or application node. Not set: PHP-FPM.",
    "Bind IPv4": "The IPv4 address the services listen on. 0.0.0.0 means every IPv4 address of the host.",
    "Bind IPv6": "The IPv6 address the services listen on. :: means every IPv6 address of the host.",
    "Certificate file on this computer": "Empty: Fleet uses the certificate the active node already holds.",
    "Change": "The change to describe. It is only shown, not made.",
    "Component image with digest": "The exact image to run, with its sha256 digest, never a tag alone.",
    "Contents of the .env file": "Paste the whole .env file of the running host. Fleet reads its credentials and stores them in the vault.",
    "DNS node for ns1": "The node whose public address ns1 has at your registrar.",
    "DNS node for ns2": "The node whose public address ns2 has at your registrar.",
    "Database": "Control holds accounts, domains and settings. Usage holds the traffic counters.",
    "Database member": "Only for the database role: the synchronous standby, the etcd witness that votes, or an asynchronous replica.",
    "Database name": "The database on your server. A move needs it to be empty.",
    "Database node": "A node of the plan with the database role.",
    "Days of detail in a region": "How long a regional Prometheus keeps its data. Default: 15.",
    "Deployment directory": "Where CDNFoundry is installed on the control nodes. Default: /opt/cdnfoundry.",
    "Edge ID": "The identifier the Admin panel shows for this node.",
    "Edge host": "An edge node, or a node that serves both edge and DNS.",
    "Edges dial": "The address family edges use to reach both control nodes. Not set: IPv4.",
    "External bucket": "Only for external: the bucket that holds the change log. Default: cdnfoundry-change-log.",
    "External endpoint": "Only for external: the https address of your S3 service.",
    "External region": "Only for external: the S3 region name. Default: us-east-1.",
    "Extra environment settings": "One KEY=VALUE per line.",
    "First UDP port": "The first port the tunnel uses. Default: 51830.",
    "Host name": "The public host name of this node.",
    "IPv4 tunnel range": "Addresses for the tunnels, not in use elsewhere on your hosts. Fixed once nodes have addresses.",
    "IPv6 tunnel range": "Addresses for the tunnels, not in use elsewhere on your hosts. Fixed once nodes have addresses.",
    "Keeper nodes (three)": "Only to turn the cluster on: the names of three nodes with the clickhouse-keeper role.",
    "Key file on this computer": "The private key of the certificate above. Leave both empty, or give both.",
    "Location": "A label for the place of the host, such as its city.",
    "Log IPv6": "The IPv6 address the log collector reaches this host on.",
    "Longest cached answer (seconds)": "DNSdist keeps no answer longer than this, whatever its record TTL. 1 to 30, default 3.",
    "Longest wait for the edges (seconds)": "How long Fleet waits for every edge to report the change. After that the action stops with an error.",
    "Memory (MB)": "The memory limit of each ClickHouse server. Default: 4096.",
    "Memory of a central Prometheus (MB)": "Its memory limit. Default: 2048.",
    "Memory of a regional Prometheus (MB)": "Its memory limit. Default: 4096.",
    "Monitoring IPv6": "The IPv6 address monitoring reaches this host on.",
    "Most disk in a region (GB)": "The most disk space a regional Prometheus uses. Default: 50.",
    "Move data older than (days)": "Older data moves to the S3 service. Default: 30.",
    "Networks (CIDR, space or comma separated)": "Only addresses in these networks can open the panels. Include the network you work from.",
    "New TCP connections per second from one address": "Counted for each IPv4 address or IPv6 /64. Default: 1000.",
    "New role": "Only for a role change: the role the node gets.",
    "Newer signed manifest (JSON)": "Paste the signed manifest of the release you want to compare with the running one.",
    "Node that takes its place": "Only for a replacement: the new node. Add it to the plan first.",
    "Node to replace": "The node that leaves the cluster.",
    "One-time token": "The enrollment token the Admin panel showed once. Fleet stores it in the vault.",
    "Only for this node": "Choose a node only for a secret that each host has for itself.",
    "Only these hosts (space separated)": "Empty: the whole fleet.",
    "Only these nodes (space separated)": "Empty: every node with a tunnel.",
    "Only this edge host first": "Updates this host and stops. Run the form again without it to update the others.",
    "Only this node": "Empty: every node.",
    "PoP": "The hosts of one PoP share the cache.",
    "Pooling": "Enabled: the application shares a small set of database connections.",
    "Port": "The port of your database server. Default: 5432.",
    "Private IPv4": "The address the other hosts of the PoP reach this host on.",
    "Private IPv6": "The address the other hosts of the PoP reach this host on.",
    "Private address": "The address on the private network or VPN that joins the control, application and database nodes.",
    "Public IPv6": "Leave empty when the host has no public IPv6 address.",
    "Reason": "Administrators see this text next to the rejected request.",
    "Reason to accept an unverified release": "Only for releases published before verified releases. The reason is recorded.",
    "Release": "The release this node runs. Empty for a new node: the release of the fleet.",
    "Request": "The ID of the update request, as the list of update requests shows it.",
    "S3 URL with the bucket": "The address of the S3 service with the bucket in its path.",
    "S3 region": "Only when the service needs one.",
    "S3 volume": "Enabled moves old data to S3. Disabled stops using it.",
    "Server host": "The host name or address of your database server.",
    "Service": "The regional Prometheus pair, the second central Prometheus, or an extra copy of Alertmanager, Loki or Grafana.",
    "Shard": "The shard a new server joins. Default: 1. The next number starts a new shard.",
    "Anycast address": "A nameserver address whose routing is Anycast under System DNS identity in the admin panel.",
    "Standby name": "The name the standby will have. Default: control-2.",
    "Standby private address": "Empty: Fleet reads the standby's only private address over SSH.",
    "Standby public IPv4": "The public address of the host you plan to add.",
    "TLS check": "What Fleet and the application check about the server's certificate. Not set: certificate and host name.",
    "UDP packets per second from one address": "Counted for each IPv4 address or IPv6 /64. Default: 10000.",
    "User": "The database user on your server.",
    "Value": "The new value of the secret. Fleet stores it in the vault.",
    "Verify with this public key instead of the trusted one": "Leave empty to use the key you already trust.",
}


def build_argv(command_: Command, form: dict[str, str], node: dict[str, Any] | None, workdir: Path) -> list[str]:
    """The command line for one sent form. Pasted file contents go to private files under workdir."""
    positional: list[str] = []
    options: list[str] = []
    if node is not None and command_.node_option:
        if command_.node_option.startswith("--"):
            options.append(f"{command_.node_option}={node['name']}")
        else:
            positional.append(node["name"])
    for field in command_.fields:
        value = form.get(field.name, "")
        if field.kind == "check":
            if value and not (command_.changed_only and node is not None and _current(field, node) == "1"):
                options.append(field.option)
            continue
        if len(value) > MAX_TEXT:
            raise ValidationError(f"{field.label} is too long")
        value = value.strip()
        if command_.changed_only and node is not None and value == _current(field, node):
            continue
        if field.kind == "csv":  # the empty value is meaningful: it is sent too
            options.append(f"{field.option}={value}")
            continue
        if not value:
            if field.required:
                raise ValidationError(f"{field.label} is required")
            continue
        if field.kind == "lines":
            # Settings hold spaces, so they split on lines only; names and addresses also on spaces and commas.
            items = value.splitlines() if field.option == "--extra-env" else value.replace(",", " ").split()
            items = [item.strip() for item in items if item.strip()]
            if len(items) > MAX_LINES:
                raise ValidationError(f"{field.label}: give at most {MAX_LINES}")
            options.extend(f"{field.option}={item}" for item in items)
            continue
        if field.kind in {"file", "secret"}:
            handle, path = tempfile.mkstemp(dir=workdir)
            with open(handle, "w", encoding="utf-8") as stream:
                stream.write(value.replace("\r\n", "\n") + "\n")
            value = path
        if field.option.startswith("--"):
            options.append(f"{field.option}={value}")
        elif value.startswith("-"):
            raise ValidationError(f"{field.label} cannot start with a dash")
        else:
            positional.append(value)
    return [*command_.argv, *positional, *options]


def _current(field: Field, node: dict[str, Any]) -> str:
    """What the host's record holds for an update-node field, in the form's own spelling."""
    if field.option == "--disabled":
        return "" if node.get("enabled", True) else "1"
    if field.option == "--draining":
        return "1" if node.get("draining") else ""
    if field.option == "--extra-env":
        return "\n".join(f"{k}={v}" for k, v in sorted(node.get("extra_env", {}).items()))
    return str(node.get(field.name) or "")


def parse(argv: list[str]) -> argparse.Namespace:
    """Parse with the command line's own parser; its refusal becomes the page's refusal."""
    from . import cli

    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors):
            return cli.parser().parse_args(argv)
    except SystemExit:
        lines = errors.getvalue().strip().splitlines()
        raise ValidationError(lines[-1].split("error: ", 1)[-1] if lines else "Check the values of the form") from None


class _JobOutput(io.TextIOBase):
    """Sends what the job's own thread prints to the job log; other threads keep the real stream."""

    def __init__(self, original: Any, line: Callable[[str], None]) -> None:
        self.original, self.line, self.owner, self.buffer = original, line, threading.get_ident(), ""

    def write(self, text: str) -> int:
        if threading.get_ident() != self.owner:
            return self.original.write(text)
        self.buffer += text
        *done, self.buffer = self.buffer.split("\n")
        for item in done:
            self.line(item)
        return len(text)

    def done(self) -> None:
        if self.buffer:
            self.line(self.buffer)
            self.buffer = ""


def run(command_: Command, form: dict[str, str], node: dict[str, Any] | None, *, state_dir: Path, repo_root: Path,
        output_dir: Path, transport: Any, tracker: Any, line: Callable[[str], None]) -> int:
    """Run the command line in this process and return its exit code. Errors propagate as they do on the command line."""
    import sys

    from . import cli

    scratch = Path(tempfile.mkdtemp(prefix="cdnf-form-"))
    try:
        argv = build_argv(command_, form, node, scratch)
        args = parse(["--non-interactive", "--yes", f"--repo-root={repo_root}", f"--output-dir={output_dir}", *argv])
        args.state_dir, args.transport, args.tracker = str(state_dir), transport, tracker
        out, err = _JobOutput(sys.stdout, line), _JobOutput(sys.stderr, line)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):  # type: ignore[type-var]
                return cli.execute(args)
        finally:
            out.done()
            err.done()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _options(field: Field, state: dict[str, Any]) -> list[str]:
    if isinstance(field.choices, tuple):
        return list(field.choices)
    if field.choices == "roles":
        return sorted(ROLES)
    if field.choices == "pops":
        return sorted({n.get("pop") or n["name"] for n in state["nodes"].values() if n["role"] in {"edge", "dns-edge"}})
    wanted = set(field.choices.partition(":")[2].split(",")) - {""}
    return sorted(name for name, n in state["nodes"].items() if not wanted or n["role"] in wanted)


def _control(command_: Command, field: Field, state: dict[str, Any], node: dict[str, Any] | None) -> str:
    esc = lambda value: html.escape(str(value))  # noqa: E731
    attributes = f' name="{field.name}" data-testid="command-{command_.key}-{field.name}"'
    if field.required:
        attributes += " required"
    value = _current(field, node) if command_.changed_only and node is not None else ""
    hint = field.hint or HINTS.get(field.label, "")
    tip = f'<span class="tip"><span>{esc(hint)}</span></span>' if hint else ""
    if field.kind == "check":
        return f'<label class="check"><input type="checkbox" value="1"{attributes}{" checked" if value else ""}>{esc(field.label)}{tip}</label>'
    if field.kind == "select":
        # A required choice starts empty, so nothing that changes the fleet is picked without the operator picking it.
        blank = f'<option value="">{"Choose" if field.required else "Not set"}</option>'
        items = "".join(f'<option value="{esc(o)}"{" selected" if o == value else ""}>{esc(CHOICE_WORDS.get(o, o))}</option>' for o in _options(field, state))
        return f'<label>{esc(field.label)}<select{attributes}>{blank}{items}</select>{tip}</label>'
    placeholder = f' placeholder="{esc(field.placeholder)}"' if field.placeholder else ""
    if field.kind in {"lines", "file"}:
        return f'<label>{esc(field.label)}<textarea rows="3" spellcheck="false"{attributes}{placeholder}>{esc(value)}</textarea>{tip}</label>'
    kind = {"number": "number", "secret": "password"}.get(field.kind, "text")
    step = ' step="any"' if field.kind == "number" else ""
    return f'<label>{esc(field.label)}<input type="{kind}"{step} autocomplete="off" value="{esc(value)}"{attributes}{placeholder}>{tip}</label>'


def render(command_: Command, state: dict[str, Any], csrf: str, node: dict[str, Any] | None = None) -> str:
    """One collapsed form: the title opens it, one line says what it does, and a change asks for a typed confirmation."""
    esc = lambda value: html.escape(str(value))  # noqa: E731
    action = f"/commands/{command_.key}" + (f"/{node['name']}" if node is not None else "")
    fields = "".join(_control(command_, field, state, node) for field in command_.fields)
    word = command_.confirm.format(node=node["name"] if node is not None else "")
    typed = (f'<label><span>Type <b>{esc(word)}</b> to confirm</span><input name="confirm" required autocomplete="off" pattern="{esc(word)}" placeholder="{esc(word)}" data-testid="command-{command_.key}-confirm"></label>') if word else ""
    return (f'<details class="help" data-testid="command-{command_.key}"><summary>{esc(command_.title)}</summary><p>{esc(command_.about)}</p>'
            f'<form class="stack" method="post" action="{esc(action)}"><input type="hidden" name="csrf" value="{esc(csrf)}">{fields}{typed}'
            f'<button data-testid="command-{command_.key}-submit">{esc(command_.button)}</button></form></details>')


def next_steps(state: dict[str, Any]) -> list[tuple[str, str, str]]:
    """What the added nodes make possible and is still off, as (text, page, form key). The page offers it and never starts it."""
    nodes = [n for n in state["nodes"].values() if n.get("enabled", True)]
    count = lambda role: sum(1 for n in nodes if n["role"] == role)  # noqa: E731
    members = {n.get("database_member") for n in nodes if n["role"] == "database"}
    found: list[tuple[str, str, str]] = []
    if {"standby", "witness"} <= members and not database_cluster.active(state):
        found.append(("A standby and a witness are in the plan: turn on database failover.", "/databases", "database-enable"))
    if count("clickhouse-keeper") >= 3 and not clickhouse_cluster.enabled(state):
        found.append(("Three Keeper nodes are in the plan: turn on the ClickHouse cluster.", "/clusters", "clickhouse-enable"))
    if count("object-store") >= 3 and object_store.kind(state) != "distributed":
        found.append(("Three object-store nodes are in the plan: store the change log on them.", "/config", "configure-object-store"))
    if count("hub") and not hub_telemetry.enabled(state):
        found.append(("Hubs are in the plan: you can send telemetry through them.", "/config", "configure-hub-telemetry"))
    return found


def on_page(page: str, role: str = "") -> list[Command]:
    return [c for c in COMMANDS if c.page == page and (not c.roles or role in c.roles)]


# The Databases and Network pages have the most forms, so they stand under headings. Under each: look first, then change, then undo or turn off.
DATABASE_GROUPS: dict[str, tuple[str, ...]] = {
    "Automatic failover and pooling": ("database-status", "database-plan", "database-enable", "database-disable", "database-switchover", "database-pooler", "database-rollback"),
    "Members of the database cluster": ("database-add-replica", "database-remove-replica", "database-replace"),
    "A database server you run": ("configure-database", "move-control-database"),
    "Return to any minute": ("recovery-status", "recovery-configure-plan", "recovery-configure", "recovery-backup", "recovery-restore-point", "recovery-trial", "recovery-disable"),
    "Restore the whole control database": ("recovery-prepare", "recovery-restore", "recovery-switch", "recovery-finish", "recovery-undo", "recovery-publish", "recovery-remove"),
    "Put one domain back": ("recovery-domain-plan", "recovery-domain"),
}


NETWORK_GROUPS: dict[str, tuple[str, ...]] = {
    "Private network": ("network-status", "network-plan", "network-apply", "network-rotate", "network-rollback", "network-disable"),
    "Host network mode and HTTP/3": ("host-network-status", "host-network-enable", "host-network-disable", "host-network-enable-http3", "host-network-disable-http3"),
    "Packet filter": ("packet-filter-status", "packet-filter-enable", "packet-filter-disable"),
    "One cache per PoP": ("peer-cache-status", "peer-cache-address", "peer-cache-enable", "peer-cache-disable"),
    "Regional cache tier": ("cache-tier-status", "cache-tier-add", "cache-tier-remove"),
    "Post-quantum key exchange": ("key-exchange-status", "key-exchange-set"),
}


def under_headings(commands: list[Command]) -> list[tuple[str, list[Command]]]:
    """The forms of a page as (heading, forms). Forms that no heading names come first, without one."""
    named = {key for keys in (DATABASE_GROUPS | NETWORK_GROUPS).values() for key in keys}
    found = [("", [c for c in commands if c.key not in named])]
    found += [(heading, [c for key in keys for c in commands if c.key == key]) for heading, keys in (DATABASE_GROUPS | NETWORK_GROUPS).items()]
    return [(heading, forms) for heading, forms in found if forms]


def _build() -> tuple[Command, ...]:
    found: list[Command] = []
    for module in _GROUPS:
        found.extend(module)
    keys = [c.key for c in found]
    if len(keys) != len(set(keys)):
        raise RuntimeError("Two Fleet web forms share a key")
    return tuple(found)


# -- hosts ----------------------------------------------------------------------------------------------------
NODES = (
    command("add-node", "/nodes", "Add a node with every option", "Adds the host to the plan. Nothing is installed.", "add-node",
            Field("--node", "Name", required=True, placeholder="edge-fra-1"),
            *(replace(f, required=True) if f.option in {"--role", "--region", "--location", "--public-ipv4"} else f for f in node_options()),
            button="Add node"),
    command("adopt-existing", "/nodes", "Adopt an existing host", "Imports a host that already runs, with the credentials from its .env file.", "adopt-existing",
            Field("--node", "Name", required=True, placeholder="control-1"), Field("--role", "Role", "select", "roles", True),
            Field("--region", "Region", required=True, placeholder="eu"), Field("--location", "Location", required=True, placeholder="frankfurt"),
            Field("--hostname", "Host name", placeholder="control-1.example.com"), Field("--public-ipv4", "Public IPv4", required=True, placeholder="203.0.113.10"),
            Field("--public-ipv6", "Public IPv6", placeholder="2001:db8::10"), Field("--bind-ipv4", "Bind IPv4", placeholder="0.0.0.0"),
            Field("--env-file", "Contents of the .env file", "file", required=True, placeholder="KEY=VALUE"), button="Adopt host"),
    command("show-start-order", "/nodes", "Show the start order", "The order in which hosts are started.", "show-start-order", button="Show"),
    command("nameservers", "/nodes", "Record where ns1 and ns2 point", "Records which DNS nodes answer for the two platform nameserver names, after you moved them at your registrar.", "node nameservers",
            Field("--ns1", "DNS node for ns1", "select", "nodes:dns,dns-edge", True), Field("--ns2", "DNS node for ns2", "select", "nodes:dns,dns-edge", True),
            confirm="RECORD", button="Record"),
    command("shared-address", "/nodes", "Record an anycast nameserver address", "Records which DNS nodes announce one anycast address. Fleet never announces or withdraws a route.", "node nameservers",
            Field("--address", "Anycast address", required=True, placeholder="192.0.2.53"),
            Field("--nodes", "DNS nodes that announce it", placeholder="dns-1,dns-2", hint="Comma separated, at least two."),
            Field("--forget", "Drop the record of this address", "check"), confirm="RECORD", button="Record"),
    command("update-node", "node", "Change the settings of this node", "Changes the plan. Deploy the changes afterwards; only the fields you changed are saved.", "update-node",
            *node_options(), node_option="--node", changed_only=True, button="Save changes"),
    command("remove-node", "node", "Remove from the plan only", "Forgets the host. It is not stopped or cleaned; to take a serving host out without interrupting traffic use the change above.", "remove-node",
            node_option="--node", confirm="REMOVE {node}", button="Remove from the plan"),
    command("edge-registration", "node", "Enter an edge identity by hand", "Stores an identity and one-time token made in the Admin panel. Installation normally does this itself.", "configure-edge-registration",
            Field("--edge-id", "Edge ID", required=True, placeholder="00000000-0000-0000-0000-000000000000"),
            Field("--bootstrap-token-file", "One-time token", "secret", required=True, placeholder="Paste the token"), node_option="--node", roles=("edge", "dns-edge", "dns", "hub"), button="Store"),
    command("clear-edge-token", "node", "Remove the stored one-time token", "Use after the node has enrolled.", "clear-edge-bootstrap-token",
            node_option="--node", roles=("edge", "dns-edge", "dns", "hub"), button="Remove token"),
    command("node-status", "node", "Show this node in Fleet and the control plane", "Reads both records.", "node status", node_option="--node", button="Show"),
    command("node-plan", "node", "Show a change plan", "Shows what adding, removing or re-roling this node would do. Nothing runs.", "node plan",
            Field("--change", "Change", "select", ("add", "remove", "change-role"), True), Field("--role", "New role", "select", ("edge", "dns", "dns-edge")),
            node_option="--node", button="Show plan"),
    command("test-connection", "node", "Test the connection", "Logs in over SSH and changes nothing.", "test-connection", node_option="--node", button="Test"),
)

# -- settings -------------------------------------------------------------------------------------------------
SETTINGS = (
    command("configure-object-store", "/config", "Change log storage", "Where the change log is stored. Run Deploy the changes afterwards.", "configure-object-store",
            Field("--mode", "Mode", "select", ("auto", "enabled", "disabled", "distributed", "external"), True, "auto runs one service on the control node while a hub node exists. distributed needs three or more object-store nodes. external uses your own S3 service."),
            Field("--endpoint", "External endpoint", placeholder="https://s3.example.com"), Field("--bucket", "External bucket", placeholder="cdnfoundry-change-log"),
            Field("--region", "External region", placeholder="us-east-1"), Field("--virtual-host-style", "Address the bucket as BUCKET.endpoint", "check"), button="Save"),
    command("configure-dns-distribution", "/config", "Zone distribution to DNS nodes", "How zones reach the DNS nodes, and the DNSdist packet cache. Run Deploy the changes afterwards.", "configure-dns-distribution",
            Field("--mode", "Mode", "select", ("axfr", "lightning_stream"), hint="axfr keeps the catalog zone and signed transfers. lightning_stream needs a distributed or external object store."),
            Field("--packet-cache-entries", "Packet cache entries", "number", hint="0 turns the cache off.", placeholder="0"),
            Field("--packet-cache-max-ttl", "Longest cached answer (seconds)", "number", placeholder="3"), button="Save"),
    command("configure-hub-telemetry", "/config", "Telemetry through the hubs", "Sends edge and DNS telemetry through the hubs of its region, or straight to ClickHouse. Run Deploy the changes afterwards.", "configure-hub-telemetry",
            Field("--mode", "Mode", "select", ("enabled", "draining", "disabled"), True, "Choose draining before disabled, so the hubs deliver what they hold."), button="Save"),
    command("management-networks-replace", "/config", "Replace the management networks", "Sets the whole list of networks allowed to reach the panels. An empty field removes the restriction.", "management-networks",
            Field("--networks", "Networks (CIDR, space or comma separated)", "csv", placeholder="203.0.113.0/24"), confirm="REPLACE", button="Replace"),
    command("render", "/config", "Render the bundles", "Writes the host bundles on this computer. Nothing is sent to a host.", "render",
            node_field("Only this node", required=False), button="Render"),
    command("validate", "/config", "Check the bundles", "Renders into a temporary directory to check them, and replaces nothing.", "validate",
            node_field("Only this node", required=False), button="Check"),
    command("reconcile-origin-probe", "/config", "Apply the origin check setting now", "Starts or stops only the origin check workers, without a full deploy.", "reconcile-origin-probe", button="Apply"),
)

# -- databases ------------------------------------------------------------------------------------------------
def _database_server(ca_hint: str) -> tuple[Field, ...]:
    return (
        Field("--port", "Port", "number", placeholder="5432"),
        Field("--database", "Database name", placeholder="cdnfoundry"),
        Field("--username", "User", placeholder="cdnfoundry"),
        Field("--sslmode", "TLS check", "select", ("verify-full", "verify-ca")),
        Field("--ca-file", "CA certificates (PEM)", "file", hint=ca_hint, placeholder="-----BEGIN CERTIFICATE-----"),
    )


def _database_member(label: str = "Database node", option: str = "--node", required: bool = True) -> Field:
    return node_field(label, "database", option, required)


DATABASES = (
    command("database-status", "/databases", "Show failover and pooling", "Which members exist, which one is primary and how far the others lag.", "database status", button="Show"),
    command("database-plan", "/databases", "Show a change plan", "Shows what a change would do. Nothing runs.", "database plan",
            Field("--change", "Change", "select", ("enable", "disable", "switchover", "add-replica", "remove-replica", "replace"), True),
            _database_member(required=False), _database_member("Node that takes its place", "--with-node", False), button="Show plan"),
    command("database-enable", "/databases", "Turn on database failover", "Needs a synchronous standby and an etcd witness in the plan. Database writes pause while the primary moves under failover control.", "database enable",
            confirm="ENABLE", button="Turn on"),
    command("database-disable", "/databases", "Turn off database failover", "Returns to the embedded database on the control node. Database writes pause.", "database disable", confirm="DISABLE", button="Turn off"),
    command("database-switchover", "/databases", "Switch over to the standby", "Makes the standby the primary. Database writes pause for a few seconds.", "database switchover", confirm="SWITCHOVER", button="Switch over"),
    command("database-add-replica", "/databases", "Add a replica", "Installs a replica and starts streaming to it.", "database add-replica", _database_member(), confirm="ADD", button="Add replica"),
    command("database-remove-replica", "/databases", "Remove a replica", "Stops one asynchronous replica and removes it from the cluster.", "database remove-replica", _database_member(), confirm="REMOVE", button="Remove replica"),
    command("database-replace", "/databases", "Replace a database member", "The new node must be in the plan, added as disabled. Database writes can pause.", "database replace",
            _database_member("Node to replace"), _database_member("Node that takes its place", "--with-node"), confirm="REPLACE", button="Replace"),
    command("database-pooler", "/databases", "Connection pooling", "Turns pooling in transaction mode on or off. Open database connections are dropped once.", "database pooler",
            Field("--mode", "Pooling", "select", ("enabled", "disabled"), True), confirm="POOLING", button="Apply"),
    command("database-rollback", "/databases", "Undo an unfinished turn-on", "Undoes an enable that did not finish.", "database rollback", confirm="ROLLBACK", button="Undo"),
    command("configure-database", "/databases", "Use a database server you run", "Chooses where the control or usage database runs. Store the password on Secrets, then deploy.", "configure-database",
            Field("--target", "Database", "select", ("control", "usage"), True), Field("--mode", "Where it runs", "select", ("embedded", "remote", "auto", "colocated", "node"), True, "control: embedded or remote. usage: auto, colocated, node or remote."),
            Field("--host", "Server host", placeholder="db.example.com"), *_database_server("Without it the system roots are used."),
            Field("--clear-ca", "Stop using a stored CA file", "check"), button="Save"),
    command("move-control-database", "/databases", "Move the control database to your server", "Takes a verified backup and restores it into an empty database on your server. The control plane is read-only while it moves.", "move-control-database",
            Field("--host", "Server host", required=True, placeholder="db.example.com"), *_database_server("The CA that signs the server certificate."),
            Field("--confirm", "Type MOVE CONTROL DATABASE to proceed", required=True, placeholder="MOVE CONTROL DATABASE"), button="Move database"),
)

def _moment() -> tuple[Field, ...]:
    return (
        Field("--time", "Moment to return to", hint="With a zone. Empty, with no restore point: the newest stored moment.", placeholder="2026-12-24T14:04:00Z"),
        Field("--point", "Or a restore point", hint="The name of a restore point. Give a moment or a restore point, not both.", placeholder="before-cleanup"),
    )


def _restored_database(required: bool = True) -> Field:
    return Field("--database", "Restored or kept database", required=required, hint="The name that Restore, Prepare or Show recovery printed.",
                 placeholder="cdnf_restore_20261224_140400")


def _deleted_domain() -> Field:
    return Field("--domain", "Domain", required=True, hint="The domain that was deleted or damaged.", placeholder="example.com")


def _repository() -> tuple[Field, ...]:
    return (
        Field("--s3-endpoint", "Repository S3 endpoint", hint="Host name with an optional port. Store its two keys on Secrets first.", placeholder="s3.example.com"),
        Field("--s3-bucket", "Repository S3 bucket", hint="A bucket that only this installation uses.", placeholder="cdn-database"),
        Field("--s3-region", "Repository S3 region", hint="Default: us-east-1.", placeholder="us-east-1"),
        Field("--s3-uri-style", "How the bucket is addressed", "select", ("host", "path"), hint="Not set: in the host name."),
        Field("--repository-directory", "Directory instead of S3", hint="A directory on the database host. It is lost with that host.", placeholder="/srv/database-repository"),
        Field("--repository-path", "Path in the bucket", hint="Default: /control.", placeholder="/control"),
        Field("--keep-days", "Days to keep", "number", hint="How long backups and log are kept. Default: 14.", placeholder="14"),
        Field("--full-days", "Days between full backups", "number", hint="Changes are backed up every hour. Default: 7.", placeholder="7"),
        Field("--queue-max-mib", "Most waiting log (MiB)", "number", hint="Log that may wait while the repository does not answer. Default: 4096.", placeholder="4096"),
        Field("--bandwidth-mib", "Backup speed limit (MiB a second)", "number", hint="0 means no limit. Stored log is not limited.", placeholder="0"),
        Field("--trial-hours", "Hours between trial restores", "number", hint="Default: 24.", placeholder="24"),
    )


RECOVERY = (
    command("recovery-status", "/databases", "Show return to any minute", "Whether it is on, the backups held, and the newest stored log.", "database-recovery status", button="Show"),
    command("recovery-configure-plan", "/databases", "Show the plan to turn on return to any minute", "Shows what would be stored and where. Nothing changes.",
            "database-recovery configure --plan-only", *_repository(), button="Show plan"),
    command("recovery-configure", "/databases", "Turn on or change return to any minute", "Stores the database log and backups, encrypted, and takes the first backup. Turning it on restarts PostgreSQL once.",
            "database-recovery configure", *_repository(), confirm="RESTART", button="Save"),
    command("recovery-backup", "/databases", "Take a backup now", "Adds a backup to the repository.", "database-recovery backup",
            Field("--type", "Kind of backup", "select", ("full", "incr"), hint="Not set: what is due."), button="Back up"),
    command("recovery-restore-point", "/databases", "Store a restore point", "A named moment you can return to.", "database-recovery restore-point",
            Field("--name", "Restore point name", required=True, hint="Letters, digits, dot, dash and underscore.", placeholder="before-cleanup"), button="Store"),
    command("recovery-trial", "/databases", "Try a restore now", "Restores into a throwaway database. The live database is not touched.", "database-recovery trial", button="Try"),
    command("recovery-prepare", "/databases", "Show what a restore would lose", "Restores the moment into a new database beside the live one and lists what switching to it would lose. Nothing live changes.",
            "database-recovery prepare", *_moment(), button="Prepare"),
    command("recovery-restore", "/databases", "Restore a chosen minute and switch to it", "Restores and switches at once; use the form above first to see what would be lost. The panels stop while the databases are exchanged, and the replaced one is kept.",
            "database-recovery restore", *_moment(), confirm="RESTORE", button="Restore"),
    command("recovery-switch", "/databases", "Switch to a restored or kept database", "Makes it the live database and keeps the current one.", "database-recovery switch",
            _restored_database(), Field("--without-live", "The live database is damaged: take nothing from it", "check"), confirm="SWITCH", button="Switch"),
    command("recovery-finish", "/databases", "Finish a switch that was cut off", "Completes the exchange of the databases at the step where it stopped, applies the schema, starts the services and publishes.",
            "database-recovery finish", confirm="RESTORE", button="Finish"),
    command("recovery-undo", "/databases", "Undo a switch that was cut off", "Gives the live database its name back, as it was, and starts the services. Refused when the new database had already taken the live name.",
            "database-recovery undo", confirm="RESTORE", button="Undo"),
    command("recovery-publish", "/databases", "Publish to DNS and the edges again", "Use when a step after a switch failed.", "database-recovery publish", button="Publish"),
    command("recovery-remove", "/databases", "Remove a restored or kept database", "Frees its disk. The live database cannot be removed here.", "database-recovery remove",
            _restored_database(), confirm="REMOVE", button="Remove"),
    command("recovery-domain-plan", "/databases", "Show what putting one domain back would do", "Lists the rows that would return. Nothing changes.", "database-recovery domain --plan-only",
            _deleted_domain(), *_moment(), _restored_database(required=False), button="Show plan"),
    command("recovery-domain", "/databases", "Put one domain back", "Returns one deleted or damaged domain. Nothing else changes.", "database-recovery domain",
            _deleted_domain(), *_moment(), _restored_database(required=False), confirm="PUT BACK", button="Put back"),
    command("recovery-disable", "/databases", "Turn off return to any minute", "Stops storing the log. The repository is left as it is. PostgreSQL restarts once.", "database-recovery disable",
            confirm="DISABLE", button="Turn off"),
)

# -- networks of the hosts ------------------------------------------------------------------------------------
def _edge_host(action: str) -> Field:
    return node_field("Edge host", "edge,dns-edge", "node")


def _filter_host() -> Field:
    return node_field("Host", "edge,dns,dns-edge", "node")


def _pop() -> Field:
    return Field("target", "PoP", "select", "pops", True)


_ENCRYPT = Field("--encrypt", "Encrypt data between hosts", "select", ("on", "off"),
                 hint="Databases, caches, queues and application servers use the tunnel even where a private path exists. Empty keeps the current choice.")

NETWORKS = (
    command("network-status", "/network", "Check every link", "Reads each private link and says which have a problem.", "network status", button="Check"),
    command("network-plan", "/network", "Show the private network plan", "Shows the path of every pair of nodes. Nothing changes.", "network plan",
            Field("--range4", "IPv4 tunnel range", placeholder="10.213.0.0/16"), Field("--range6", "IPv6 tunnel range", placeholder="fd4e:c3f1:9a20::/64"), Field("--port", "First UDP port", "number", placeholder="51830"),
            _ENCRYPT, button="Show plan"),
    command("network-apply", "/network", "Set up the private network", "Accepts the plan and moves the services onto the private paths. Connections between hosts restart.", "network apply",
            Field("--range4", "IPv4 tunnel range", hint="Fixed once nodes have addresses.", placeholder="10.213.0.0/16"), Field("--range6", "IPv6 tunnel range", placeholder="fd4e:c3f1:9a20::/64"), Field("--port", "First UDP port", "number", placeholder="51830"),
            _ENCRYPT, confirm="APPLY", button="Apply"),
    command("network-rotate", "/network", "Renew the keys", "Makes new tunnel keys. Links reconnect.", "network rotate", Field("--node", "Only these nodes (space separated)", "lines", placeholder="edge-1 edge-2"), confirm="ROTATE", button="Renew keys"),
    command("network-rollback", "/network", "Undo the last network change", "Restores the previous paths.", "network rollback", confirm="ROLLBACK", button="Undo"),
    command("network-disable", "/network", "Turn the private network off", "Services return to the public addresses. Connections between hosts restart.", "network disable", confirm="DISABLE", button="Turn off"),
    command("host-network-status", "/network", "Show the host network mode", "Which edge hosts have the mode, or the state of one.", "host-network status", node_field("Edge host", "edge,dns-edge", "node", False), button="Show"),
    command("host-network-enable", "/network", "Turn on host network mode", "Cells listen on the pool addresses and the gateway holds no listener. Every step is checked; open connections on the host are cut.", "host-network enable", _edge_host("enable"), confirm="ENABLE", button="Turn on"),
    command("host-network-disable", "/network", "Turn off host network mode", "Returns the host to the gateway. Open connections on the host are cut.", "host-network disable", _edge_host("disable"), confirm="DISABLE", button="Turn off"),
    command("host-network-enable-http3", "/network", "Add HTTP/3 to a host in the mode", "Adds HTTP/3 to a host that is in host network mode.", "host-network enable-http3", _edge_host("enable-http3"), confirm="ENABLE", button="Add HTTP/3"),
    command("host-network-disable-http3", "/network", "Remove HTTP/3 from a host", "New HTTP/3 connections can fail until the old workers finish.", "host-network disable-http3", _edge_host("disable-http3"), confirm="DISABLE", button="Remove HTTP/3"),
    command("packet-filter-status", "/network", "Show the packet filter", "Which hosts have the XDP filter and what it does.", "packet-filter status", node_field("Host", "edge,dns,dns-edge", "node", False), button="Show"),
    command("packet-filter-enable", "/network", "Turn on the packet filter", "Attaches the XDP filter and keeps it only if the host still answers.", "packet-filter enable", _filter_host(),
            Field("--syn-per-second", "New TCP connections per second from one address", "number", placeholder="1000"), Field("--udp-per-second", "UDP packets per second from one address", "number", placeholder="10000"),
            Field("--interface", "Interfaces (space separated)", "lines", hint="Empty: the interfaces of the default routes.", placeholder="eth0"), confirm="ENABLE", button="Turn on"),
    command("packet-filter-disable", "/network", "Turn off the packet filter", "Detaches the filter at once.", "packet-filter disable", _filter_host(), confirm="DISABLE", button="Turn off"),
    command("peer-cache-status", "/network", "Show the PoP caches", "What each PoP has for one shared cache.", "peer-cache status", button="Show"),
    command("peer-cache-enable", "/network", "Turn on one cache for a PoP", "The hosts of the PoP share one cache. Deploy the changes afterwards.", "peer-cache enable", _pop(), button="Turn on"),
    command("peer-cache-disable", "/network", "Turn off the PoP cache", "Each host caches for itself again. Deploy the changes afterwards.", "peer-cache disable", _pop(), button="Turn off"),
    command("cache-tier-status", "/network", "Show the regional cache tier", "Which hosts fetch from the origin for the PoPs of each region.", "cache-tier status", button="Show"),
    command("cache-tier-add", "/network", "Add a host to the regional cache tier", "PoPs of its region ask this host before the origin. Deploy the changes afterwards.", "cache-tier add", node_field("Edge host", "edge,dns-edge", "node"), button="Add"),
    command("cache-tier-remove", "/network", "Remove a host from the regional cache tier", "PoPs ask the other tier hosts of the region, or the origin. Deploy the changes afterwards.", "cache-tier remove", node_field("Edge host", "edge,dns-edge", "node"), button="Remove"),
    command("key-exchange-status", "/network", "Show the key exchange choices", "Which connections offer the post-quantum key exchange beside the classic ones.", "key-exchange status", button="Show"),
    command("key-exchange-set", "/network", "Change the key exchange of a direction", "Automatic offers both, and a peer that only knows the classic one still connects. Deploy the changes afterwards.", "key-exchange set",
            Field("direction", "Connections", "select", ("visitors", "origins", "internal", "panels"), True, hint="One direction at a time."), Field("value", "Key exchange", "select", ("auto", "classic", "inherit"), True, hint="Automatic is the default and suits almost everybody."),
            replace(node_field("Only this host", required=False), hint="Empty changes the whole fleet. “Same as the fleet” needs a host."), button="Change"),
    command("peer-cache-address", "/network", "Enter a host's private address for PoP caches", "Only when the private network does not choose it. Empty fields remove both.", "peer-cache address",
            node_field("Edge host", "edge,dns-edge", "target"), Field("--ipv4", "Private IPv4", placeholder="10.20.0.21"), Field("--ipv6", "Private IPv6", placeholder="2001:db8:20::21"), button="Save"),
)

# -- clusters -------------------------------------------------------------------------------------------------
def _store_node(label: str, option: str = "--node", required: bool = True) -> Field:
    return node_field(label, "object-store", option, required)


def _monitoring_fields(member: bool = True, required: bool = True) -> tuple[Field, ...]:
    found = [Field("--service", "Service", "select", ("prometheus", "central", "alertmanager", "loki", "grafana"), True)]
    if member:
        found.append(node_field("Node", "observability,monitoring", "--member", required))
    found.append(Field("--region", "Region of the Prometheus pair", hint="Empty: the node's region.", placeholder="eu"))
    return tuple(found)


def _ch_member(label: str, option: str = "--member", required: bool = True) -> Field:
    return node_field(label, "clickhouse,clickhouse-keeper", option, required)


CLUSTERS = (
    command("object-store-status", "/clusters", "Object store: show", "Masters, nodes and replication.", "object-store status", button="Show"),
    command("object-store-plan", "/clusters", "Object store: show a change plan", "Nothing runs.", "object-store plan", Field("--change", "Change", "select", ("add", "remove", "replace"), True),
            _store_node("Node"), _store_node("Node that takes its place", "--with-node", False), button="Show plan"),
    command("object-store-add", "/clusters", "Object store: add a node", "Data is copied to the new node while the store keeps serving.", "object-store add", _store_node("Node"), confirm="ADD", button="Add"),
    command("object-store-remove", "/clusters", "Object store: remove a node", "Its copies move to the other nodes first.", "object-store remove", _store_node("Node"), confirm="REMOVE", button="Remove"),
    command("object-store-replace", "/clusters", "Object store: replace a node", "The new node must already be in the plan.", "object-store replace", _store_node("Node to replace"), _store_node("Node that takes its place", "--with-node"),
            Field("--failed", "The old node is dead: do not contact it", "check"), confirm="REPLACE", button="Replace"),
    command("object-store-rollback", "/clusters", "Object store: undo the last change", "Restores the inventory from before the last change and activates it.", "object-store rollback", confirm="ROLLBACK", button="Undo"),
    command("monitoring-status", "/clusters", "Monitoring: show the members", "Which members each monitoring service has.", "monitoring status", button="Show"),
    command("monitoring-plan", "/clusters", "Monitoring: show a change plan", "Nothing runs.", "monitoring plan", Field("--change", "Change", "select", ("add", "remove", "replace", "disable"), True),
            *_monitoring_fields(required=False), node_field("Node that takes its place", "observability,monitoring", "--with-node", False), button="Show plan"),
    command("monitoring-add", "/clusters", "Monitoring: add a member", "Adds a regional Prometheus pair member, a second central Prometheus, or a copy of Alertmanager, Loki or Grafana.", "monitoring add", *_monitoring_fields(), confirm="ADD", button="Add"),
    command("monitoring-remove", "/clusters", "Monitoring: remove a member", "Stops one monitoring member.", "monitoring remove", *_monitoring_fields(), confirm="REMOVE", button="Remove"),
    command("monitoring-replace", "/clusters", "Monitoring: replace a member", "The new node must be installed.", "monitoring replace", *_monitoring_fields(),
            node_field("Node that takes its place", "observability,monitoring", "--with-node"), confirm="REPLACE", button="Replace"),
    command("monitoring-disable", "/clusters", "Monitoring: back to one instance", "Turns a service back into one instance.", "monitoring disable", *_monitoring_fields(member=False), confirm="DISABLE", button="Back to one"),
    command("monitoring-move-plan", "/clusters", "Monitoring: show the plan to move the monitoring host", "Nothing runs. Lists what moves and which history does not.", "monitoring plan --change move",
            node_field("Node that takes the monitoring stack", "monitoring,control", "--member"), Field("--failed", "The old monitoring host is dead", "check"), button="Show plan"),
    command("monitoring-move", "/clusters", "Monitoring: move the monitoring host", "Moves Prometheus, Alertmanager, Grafana, Loki and ClickHouse. History is not copied. Run it again after you change the DNS records.", "monitoring move",
            node_field("Node that takes the monitoring stack", "monitoring,control", "--member"), Field("--failed", "The old monitoring host is dead: do not contact it", "check"),
            Field("--dns-ready", "The DNS records already point at the new node: do not check public DNS", "check"), confirm="MOVE", button="Move"),
    command("monitoring-configure", "/clusters", "Monitoring: size the Prometheus members", "Run Deploy the changes afterwards.", "monitoring configure",
            Field("--retention-days", "Days of detail in a region", "number", placeholder="15"), Field("--retention-gb", "Most disk in a region (GB)", "number", placeholder="50"),
            Field("--regional-memory-mb", "Memory of a regional Prometheus (MB)", "number", placeholder="4096"), Field("--central-memory-mb", "Memory of a central Prometheus (MB)", "number", placeholder="2048"), button="Save"),
    command("monitoring-rollback", "/clusters", "Monitoring: undo the last change", "Undoes a change that did not finish.", "monitoring rollback", confirm="ROLLBACK", button="Undo"),
    command("clickhouse-status", "/clusters", "ClickHouse: show servers and Keeper", "The servers, shards and Keeper members.", "clickhouse status", button="Show"),
    command("clickhouse-plan", "/clusters", "ClickHouse: show a change plan", "Nothing runs.", "clickhouse plan", Field("--change", "Change", "select", ("enable", "disable", "add", "remove", "replace"), True),
            _ch_member("Node", required=False), _ch_member("Node that takes its place", "--with-node", False), Field("--shard", "Shard", "number", placeholder="1"),
            Field("--keeper", "Keeper nodes (three)", "lines", placeholder="keeper-1 keeper-2 keeper-3"), Field("--failed", "The old node is dead", "check"), button="Show plan"),
    command("clickhouse-enable", "/clusters", "ClickHouse: turn on the cluster", "Converts the single server in place. Telemetry is buffered at the sources while it restarts.", "clickhouse enable",
            Field("--keeper", "Keeper nodes (three)", "lines", placeholder="keeper-1 keeper-2 keeper-3"), confirm="ENABLE", button="Turn on"),
    command("clickhouse-disable", "/clusters", "ClickHouse: return to one server", "Possible while there is one shard.", "clickhouse disable", confirm="DISABLE", button="Return"),
    command("clickhouse-add", "/clusters", "ClickHouse: add a server or Keeper member", "A new shard number starts a new shard, after which one server cannot be restored.", "clickhouse add", _ch_member("Node"),
            Field("--shard", "Shard", "number", placeholder="1"), confirm="ADD", button="Add"),
    command("clickhouse-remove", "/clusters", "ClickHouse: remove a member", "Removes a server or a Keeper member.", "clickhouse remove", _ch_member("Node"), Field("--failed", "The node is dead: do not contact it", "check"), confirm="REMOVE", button="Remove"),
    command("clickhouse-replace", "/clusters", "ClickHouse: replace a member", "The new node must be installed.", "clickhouse replace", _ch_member("Node to replace"), _ch_member("Node that takes its place", "--with-node"),
            Field("--failed", "The old node is dead: do not contact it", "check"), confirm="REPLACE", button="Replace"),
    command("clickhouse-cold-storage", "/clusters", "ClickHouse: move old data to S3", "Turns the S3 volume on or off.", "clickhouse cold-storage", Field("--cold-mode", "S3 volume", "select", ("enabled", "disabled"), True),
            Field("--endpoint", "S3 URL with the bucket", placeholder="https://s3.example.test/telemetry"), Field("--region", "S3 region", placeholder="us-east-1"),
            Field("--after-days", "Move data older than (days)", "number", placeholder="30"), confirm="STORAGE", button="Apply"),
    command("clickhouse-configure", "/clusters", "ClickHouse: server memory", "The memory limit of each server. Run Deploy the changes afterwards.", "clickhouse configure", Field("--memory-mb", "Memory (MB)", "number", required=True, placeholder="4096"), button="Save"),
    command("clickhouse-rollback", "/clusters", "ClickHouse: undo the last change", "Undoes a change that did not finish.", "clickhouse rollback", confirm="ROLLBACK", button="Undo"),
)

# -- releases, secrets, updates -------------------------------------------------------------------------------
def _upgrade_fields() -> tuple[Field, ...]:
    return (
        Field("--manifest", "Signed release manifest (JSON)", "file", hint="Empty: Fleet builds it for the release your checkout is on.", placeholder="Paste the signed manifest JSON"),
        Field("--key-file", "Verify with this public key instead of the trusted one", "file", placeholder="-----BEGIN PUBLIC KEY-----"),
        Field("--accept-unverified-release", "Reason to accept an unverified release", placeholder="Released before signed tags"),
        Field("--request", "Update request this answers", hint="Needs the image below.", placeholder="00000000-0000-0000-0000-000000000000"),
        Field("--component", "Only this component", "select", ("managed_waf", "upload_scanner"), hint="Needs the image below."),
        Field("--image", "Component image with digest", placeholder="registry.example.com/waf@sha256:..."),
        Field("--canary", "Only this edge host first", "select", "nodes:edge,dns-edge"),
        Field("--waves", "Roll out in waves", "check"), Field("--no-waves", "Update one host at a time", "check"),
        Field("--drain", "Take each PoP out of DNS before its restart", "check"), Field("--no-drain", "Restart PoPs while DNS still publishes them", "check"),
        Field("--image-archive", "Image archives on this computer", "lines", hint="Paths of docker save archives, for hosts without a registry.", placeholder="/srv/images/release.tar"),
    )


_SECRETS = tuple(sorted(GLOBAL_SECRET_NAMES | OPTIONAL_GLOBAL_SECRET_NAMES | NODE_SECRET_NAMES))

_LEFT_BEHIND = Field("--leave-behind", "Leave hosts behind that have not followed", "check", hint="They have to be enrolled again.")

RELEASES = (
    command("set-release", "/upgrade", "Set the first release with options", "Adopts a signed manifest for the first install. Deploys nothing.", "set-release",
            Field("--manifest", "Signed release manifest (JSON)", "file", hint="Empty: Fleet builds it for the release your checkout is on.", placeholder="Paste the signed manifest JSON"),
            Field("--key-file", "Verify with this public key instead of the trusted one", "file", placeholder="-----BEGIN PUBLIC KEY-----"),
            Field("--accept-unverified-release", "Reason to accept an unverified release", placeholder="Released before signed tags"), button="Set release"),
    command("upgrade-plan", "/upgrade", "Show an upgrade plan with options", "Lists what would change. Nothing runs.", "upgrade --plan-only", *_upgrade_fields(), button="Show plan"),
    command("upgrade", "/upgrade", "Upgrade with options", "Updates the fleet. A host that fails its check is rolled back. Show the plan first.", "upgrade", *_upgrade_fields(), confirm="UPGRADE", button="Upgrade"),
    command("rollout-status", "/rollout", "Show the rollout", "The waves and why a rollout halted.", "rollout status", button="Show"),
    command("rollout-groups", "/rollout", "Show the groups of hosts", "Enabled hosts by region and PoP.", "rollout groups", button="Show"),
    command("rollback", "/rollback", "Roll back with options", "Returns chosen hosts to the previous release, or abandons a held canary.", "rollback",
            Field("--node", "Only these hosts (space separated)", "lines", placeholder="edge-1"), Field("--request", "Update request to mark rolled back", hint="Whole fleet only.", placeholder="00000000-0000-0000-0000-000000000000"),
            Field("--canary", "Abandon the held canary", "check"), confirm="ROLLBACK", button="Roll back"),
    command("security", "/security", "Check fixes in a newer manifest", "Lists known vulnerabilities and which ones a newer signed manifest fixes.", "security",
            Field("--available-manifest", "Newer signed manifest (JSON)", "file", placeholder="Paste the signed manifest JSON"), button="Check"),
    command("patch-check-local", "/security", "Check for patches without fetching", "Uses the tags already in the checkout.", "patches check", Field("--no-fetch", "Do not fetch from origin", "check"), button="Check"),
    command("updates-list", "/security", "Update requests from the Admin panel", "Lists the requests recorded there.", "updates list", button="Show"),
    command("updates-check", "/security", "Report newer component releases", "Reads upstream releases and shows them in the Admin panel.", "updates check", button="Check"),
    command("updates-reject", "/security", "Reject an update request", "The reason is shown to administrators.", "updates reject", Field("request", "Request", required=True, placeholder="00000000-0000-0000-0000-000000000000"),
            Field("--reason", "Reason", required=True, placeholder="Waiting for the maintenance window"), confirm="REJECT", button="Reject"),
    command("set-secret", "/secrets", "Store a secret you have", "Replaces one secret with the value you give. It is not shown again. Deploy the changes afterwards.", "set-secret",
            Field("--secret", "Secret", "select", _SECRETS, True), node_field("Only for this node", required=False), Field("--from-file", "Value", "secret", required=True, placeholder="Paste the value"), confirm="STORE", button="Store"),
    command("rotate-secret", "/secrets", "Rotate any supported secret", "Makes a new value in the vault. It does not deploy. The PowerDNS database password on the control node has three phases.", "rotate-secret",
            Field("--secret", "Secret", "select", _SECRETS, True), node_field("Only for this node", required=False),
            Field("--phase", "Phase", "select", ("prepare", "commit", "abort"), hint="Only for pdns-db-password."), confirm="ROTATE", button="Rotate"),
    command("identity-authority-status", "/secrets", "Show the edge identity authority", "Which hosts hold an identity from which authority, and the next step of a replacement.", "identity-authority status", button="Show"),
    command("identity-authority-start", "/secrets", "Trust a next identity authority", "Step 1 of a replacement. Creates the authority; nothing is issued from it yet. Deploy the changes afterwards.", "identity-authority start", confirm="START", button="Start"),
    command("identity-authority-issue", "/secrets", "Issue from the next identity authority", "Step 2. Refused until every host trusts both. Hosts renew by themselves after you deploy the changes.", "identity-authority issue",
            _LEFT_BEHIND, confirm="ISSUE", button="Issue"),
    command("identity-authority-finish", "/secrets", "Remove the old identity authority", "Step 3. Refused until every host has a new identity. It cannot be undone after you deploy the changes.", "identity-authority finish",
            _LEFT_BEHIND, confirm="FINISH", button="Finish"),
    command("identity-authority-back", "/secrets", "Undo the last identity authority step", "Returns to the step before. Deploy the changes afterwards.", "identity-authority back", confirm="BACK", button="Go back"),
    command("dns-names-standby", "/ha", "Records to set before adding a standby", "Lists the DNS names for a planned standby and checks them.", "dns-names",
            Field("--standby-address", "Standby public IPv4", required=True, placeholder="203.0.113.11"), Field("--standby-name", "Standby name", placeholder="control-2"),
            Field("--check", "Ask 1.1.1.1", "check"), button="List"),
)


# -- control node high availability ---------------------------------------------------------------------------
def _ha_command(action: str, title: str, about: str, *fields: Field, confirm: str = "", button: str = "Run") -> Command:
    return command(f"control-{action}", "/ha", title, about, f"control {action}", *fields,
                   Field("--ssh-user", "SSH user", placeholder="root"), Field("--deploy-dir", "Deployment directory", placeholder="/opt/cdnfoundry"), confirm=confirm, button=button)


_EDGE_TIMEOUT = Field("--edge-timeout", "Longest wait for the edges (seconds)", "number", placeholder="300")
_LONG_EDGE_TIMEOUT = replace(_EDGE_TIMEOUT, placeholder="900")

CONTROL = (
    _ha_command("status", "Show high availability state", "The state of both control nodes.", button="Show"),
    _ha_command("check", "Compare both control nodes", "Compares secrets and replication and records the result.", button="Check"),
    _ha_command("add-standby", "Add a standby with every option", "Copies the control node to a new host and keeps it warm.",
             Field("host", "Address of the new node", required=True, placeholder="203.0.113.11"), Field("--name", "Name", placeholder="control-2"),
             Field("--public-ipv4", "Public IPv4", placeholder="203.0.113.11"), Field("--public-ipv6", "Public IPv6", placeholder="2001:db8::11"),
             Field("--region", "Region", placeholder="eu"), Field("--bind-ipv4", "Bind IPv4", placeholder="0.0.0.0"), Field("--bind-ipv6", "Bind IPv6", placeholder="::"),
             Field("--control-address-family", "Edges dial", "select", ("4", "6")), Field("--extra-env", "Extra environment settings", "lines", placeholder="KEY=VALUE"),
             Field("--replication-address", "Standby private address", placeholder="10.20.0.12"), Field("--active-replication-address", "Active node private address", placeholder="10.20.0.11"),
             Field("--ingress-certificate", "Certificate file on this computer", placeholder="/etc/cdnf/control.crt"), Field("--ingress-key", "Key file on this computer", placeholder="/etc/cdnf/control.key"),
             Field("--ssh-port", "SSH port", "number", placeholder="22"), _LONG_EDGE_TIMEOUT, confirm="ADD STANDBY", button="Add standby"),
    _ha_command("promote", "Promote the standby", "Makes the standby active after the active node is lost or demoted.",
             Field("--old-active-is-powered-off", "I have powered off the old active node", "check"), _EDGE_TIMEOUT, confirm="PROMOTE", button="Promote"),
    _ha_command("refresh-ingress", "Copy the control certificate again", "Reads the certificate from the active node and deploys it to the standby.", confirm="REFRESH", button="Refresh"),
    _ha_command("demote", "Demote the active node", "Stops the application services and makes its databases read-only. Changes are paused.", confirm="DEMOTE", button="Demote"),
    _ha_command("switchover", "Switch over to the standby", "Demotes the active node and promotes the standby without losing a committed write. Changes pause.", _EDGE_TIMEOUT, confirm="SWITCHOVER", button="Switch over"),
    _ha_command("follow", "Move the application nodes to the active node", "Deploys each application node against the active control node, then lets the gateway use it.", confirm="FOLLOW", button="Move"),
    _ha_command("rejoin", "Rejoin the former active node", "Rebuilds it as the new standby.", confirm="REJOIN", button="Rejoin"),
    _ha_command("remove-standby", "Remove the standby", "Returns to a single control node.", _LONG_EDGE_TIMEOUT, confirm="REMOVE", button="Remove"),
)

_GROUPS: list[tuple[Command, ...]] = [NODES, SETTINGS, DATABASES, RECOVERY, NETWORKS, CLUSTERS, RELEASES, CONTROL]
COMMANDS = _build()
BY_KEY = {c.key: c for c in COMMANDS}
