"""Real containers from Fleet rendered bundles: two regions with Prometheus pairs, a central pair, and three Alertmanagers.

Proves that one alert is notified once, that a killed member of each pair changes nothing, that a regional alert still
notifies while the control region is stopped, and that a request log never reaches Loki or its copy.

Each "host" is one container that holds the host's private address and serves synthetic exporters; the services Fleet
rendered for the host join its network namespace, with the volumes, commands, and entrypoints of the bundle. Only the
scrape and evaluation intervals are shortened, and the receiver addresses point at local sinks.
Needs root (bundle secrets are chowned as start.sh does) and Docker. It removes only what it created.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import monitoring_cluster as cluster  # noqa: E402
from cdnfoundry_fleet.cli import parse_env  # noqa: E402
from cdnfoundry_fleet.render import Renderer  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402

RUN = f"cdnf-mon-{uuid.uuid4().hex[:8]}"
SUBNET = "10.231.77"
PYTHON = "python:3.13-alpine"
SINK = f"{SUBNET}.200"
# name: (role, region, location, last octet)
HOSTS = {
    "control-1": ("control", "global", "Singapore", 10),
    "obs-1": ("observability", "global", "Singapore", 20),
    "obs-2": ("observability", "eu", "Frankfurt", 21),
    "hub-eu": ("hub", "eu", "Frankfurt", 30),
    "obs-eu": ("observability", "eu", "Frankfurt", 31),
    "edge-eu": ("edge", "eu", "Frankfurt", 40),
    "hub-ap": ("hub", "ap", "Singapore", 50),
    "obs-ap": ("observability", "ap", "Singapore", 51),
    "edge-ap": ("edge", "ap", "Singapore", 60),
}
MEMBERS = {"central": ["obs-1"], "alertmanager": ["obs-1", "obs-2"], "loki": ["obs-2"], "regions": {"eu": ["hub-eu", "obs-eu"], "ap": ["hub-ap", "obs-ap"]}}
HOST_SCRIPT = r'''
import http.server, json, sys, threading, time
from pathlib import Path
name = sys.argv[1]
ctl = Path("/ctl")

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        port = self.server.server_address[1]
        if port == 9100:
            values = ctl / f"node-{name}"
            body = values.read_text() if values.exists() else "node_timex_sync_status 1\nnode_timex_offset_seconds 0\n"
        else:
            body = "# nothing\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        payload = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with (ctl / f"received-{name}").open("a") as handle:
            handle.write(json.dumps(json.loads(payload)) + "\n")
        self.send_response(200)
        self.end_headers()

for port in (9100, 9598, 9599, 8080):
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
while True:
    time.sleep(3600)
'''
containers: list[str] = []


def docker(*arguments: str, check: bool = True, timeout: int = 300) -> str:
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"docker {' '.join(arguments[:4])}: {result.stderr.strip()}")
    return result.stdout


def address(name: str) -> str:
    return f"{SUBNET}.{HOSTS[name][3]}"


def render(work: Path) -> Path:
    store = FleetState(work / "state")
    with store.locked():
        store.init({"operator_domain": "ops.example.com", "platform_domain": "example.net", "release": "v1.2.1", "acme_email": "ops@example.com"})
        for index, (name, (role, region, location, _)) in enumerate(HOSTS.items()):
            store.add_node(store.load(), {"name": name, "role": role, "region": region, "location": location, "public_ipv4": f"192.0.2.{index + 1}",
                                          "bind_ipv4": "0.0.0.0", "private_address": address(name), "monitor_ipv4": address(name)})
    store.configure_feature(store.load(), "monitoring", {"mode": "colocated"})
    store.configure_feature(store.load(), "logs", {"mode": "centralized", "host": "control-1"})
    store.configure_feature(store.load(), cluster.FEATURE, MEMBERS)
    with store.locked():
        store.write_secret(cluster.FALLBACK_SECRET, f"http://{SINK}:8080/independent")
    bundles = work / "bundles"
    Renderer(ROOT, store, bundles).render(store.load())
    for bundle in bundles.iterdir():
        for config in bundle.glob("generated/monitoring/prometheus.yml"):
            config.write_text(re.sub(r"(scrape_interval|evaluation_interval|scrape_timeout): \w+",
                                     lambda m: f"{m[1]}: {'4s' if m[1] == 'scrape_timeout' else '5s'}", config.read_text()))
        for path in (bundle / "generated").rglob("*"):  # start.sh opens the configuration directories to the container users
            path.chmod(path.stat().st_mode | (0o555 if path.is_dir() else 0o444))
        if (bundle / "generated").is_dir():
            (bundle / "generated").chmod(0o755)
        for secret in ("metrics-token", "alert-fallback-url"):
            path = bundle / "secrets" / secret
            if path.exists():  # as start.sh leaves them
                os.chown(path, 0, 82)
                path.chmod(0o640)
    return bundles


def compose(bundles: Path, host: str) -> tuple[dict, dict[str, str]]:
    return yaml.safe_load((bundles / host / "compose.yml").read_text())["services"], parse_env(bundles / host / ".env.prod")


def mounts(bundles: Path, host: str, service: dict, env: dict[str, str]) -> list[str]:
    out: list[str] = []
    for volume in service.get("volumes", []):
        if not isinstance(volume, str):
            continue
        source = re.sub(r"\$\{(\w+)[^}]*\}", lambda m: env[m[1]], volume)
        if source.startswith("./"):
            out += ["-v", f"{bundles / host}/{source[2:]}"]
    return out


def start(bundles: Path, host: str, service: str, *extra: str, command: list[str] | None = None, environment: dict[str, str] | None = None) -> str:
    services, env = compose(bundles, host)
    definition = services[service]
    name = f"{RUN}-{host}-{service}"
    arguments = ["run", "-d", "--name", name, "--network", f"container:{RUN}-{host}", *mounts(bundles, host, definition, env), *extra]
    for group in definition.get("group_add", []):
        arguments += ["--group-add", str(group)]
    rendered = {key: re.sub(r"\$\{(\w+)[^}]*\}", lambda m: env.get(m[1], ""), str(value)) for key, value in (definition.get("environment") or {}).items()}
    for key, value in {**rendered, **(environment or {})}.items():
        arguments += ["-e", f"{key}={value}"]
    entrypoint = definition.get("entrypoint")
    words = command if command is not None else [str(w) for w in definition.get("command") or []]
    if entrypoint:
        arguments += ["--entrypoint", entrypoint[0]]
        words = [*entrypoint[1:], *words]
    containers.append(name)
    docker(*arguments, definition["image"], *words)
    return name


def host_container(work: Path, name: str, ip: str, names: dict[str, str]) -> None:
    hosts = [f"--add-host={key}:{value}" for key, value in names.items()]
    containers.append(f"{RUN}-{name}")
    docker("run", "-d", "--name", f"{RUN}-{name}", "--network", RUN, "--ip", ip, *hosts, "-v", f"{work}/ctl:/ctl", PYTHON, "python", "/ctl/host.py", name)


def received(work: Path, sink: str, alert: str, instance: str) -> int:
    """Notifications in which this alert of this instance is firing."""
    path = work / "ctl" / f"received-{sink}"
    if not path.exists():
        return 0
    total = 0
    for line in path.read_text().splitlines():
        total += any(a["labels"].get("alertname") == alert and a["labels"].get("instance") == instance and a["status"] == "firing"
                     for a in json.loads(line)["alerts"])
    return total


def wait(label: str, condition, seconds: int = 360) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting for {label}")
        time.sleep(3)
    print(f"ok: {label}", flush=True)


def query(host: str, expression: str) -> list:
    from urllib.parse import quote
    out = docker("exec", f"{RUN}-{host}", "python", "-c",
                 f"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:9090/api/v1/query?query={quote(expression)}', timeout=10).read().decode())", check=False)
    return json.loads(out)["data"]["result"] if out else []


def once(work: Path, sinks: tuple[str, ...], alert: str, instance: str, label: str) -> None:
    wait(f"{label}: notified", lambda: all(received(work, sink, alert, instance) for sink in sinks))
    time.sleep(45)  # longer than the delay the other cluster members wait before they would send it themselves
    counts = {sink: received(work, sink, alert, instance) for sink in sinks}
    assert all(count == 1 for count in counts.values()), f"{label}: {counts} notifications, expected one at each"
    print(f"ok: {label}: one notification at each of {', '.join(sinks)}", flush=True)


def set_clock(work: Path, host: str, synchronized: int = 1, offset: int = 0) -> None:
    (work / "ctl" / f"node-{host}").write_text(f"node_timex_sync_status {synchronized}\nnode_timex_offset_seconds {offset}\n")


def prometheus(bundles: Path, host: str) -> None:
    start(bundles, host, "prometheus")


def alerting(work: Path, bundles: Path) -> None:
    control_url = f"http://{address('control-1')}:8080/internal/alertmanager"
    for host in HOSTS:
        services, _ = compose(bundles, host)
        if "alertmanager" in services and host in cluster_members("alertmanager"):
            rendered = services["alertmanager"]["environment"]["ALERT_RECEIVER_URL"]
            expected = "http://web:8080/internal/alertmanager" if host == "control-1" else "https://control.ops.example.com/internal/alertmanager"
            assert rendered == expected, f"{host}: {rendered}"
            start(bundles, host, "alertmanager", environment={"ALERT_RECEIVER_URL": control_url})
    for host in ["control-1", "obs-1", *MEMBERS["regions"]["eu"], *MEMBERS["regions"]["ap"]]:
        prometheus(bundles, host)
    for host in cluster_members("alertmanager"):
        wait(f"{host}: Alertmanager sees three members", lambda h=host: "alertmanager_cluster_members 3" in docker(
            "exec", f"{RUN}-{h}-alertmanager", "wget", "-qO-", "http://127.0.0.1:9093/metrics", check=False), 90)
    wait("the centre reads both regions", lambda: {r["metric"]["node"] for r in query("control-1", 'up{job="node"}') if r["value"][1] == "1"} >= {"edge-eu", "edge-ap", "hub-eu", "hub-ap"}, 120)
    held = query("control-1", 'count(up{job="node",node="edge-eu"})')
    assert held and held[0]["value"][1] == "1", f"one series per host, not one per member: {held}"

    both = ("control-1", "sink")
    set_clock(work, "edge-eu", synchronized=0)
    once(work, both, "HostClockUnsynchronized", "edge-eu:9100", "a regional alert from a pair")
    set_clock(work, "control-1", offset=9)
    once(work, both, "HostClockDrift", "control-1:9100", "a central alert from the central pair")

    for name in (f"{RUN}-hub-eu-prometheus", f"{RUN}-obs-1-prometheus", f"{RUN}-obs-1-alertmanager"):
        docker("kill", name)
    set_clock(work, "edge-eu", synchronized=0, offset=9)
    once(work, both, "HostClockDrift", "edge-eu:9100", "with one member of each pair killed")
    assert received(work, "control-1", "HostClockUnsynchronized", "edge-eu:9100") == 1, "the open alert was not notified again"
    assert query("control-1", 'up{job="node",node="edge-eu"}'), "the centre still reads the region from the member that is left"

    for name in [c for c in containers if c.startswith((f"{RUN}-control-1", f"{RUN}-obs-1"))]:
        docker("kill", name, check=False)
    set_clock(work, "edge-ap", synchronized=0)
    once(work, ("sink",), "HostClockUnsynchronized", "edge-ap:9100", "with the control region stopped, the independent address")


def cluster_members(service: str) -> list[str]:
    return ["control-1", *MEMBERS[service]]


def logs(work: Path, bundles: Path) -> None:
    for host in cluster_members("loki"):
        # loki-data is a named volume in the bundle; a tmpfs stands in for it.
        start(bundles, host, "loki", "--tmpfs", "/loki:mode=1777")
    start(bundles, "obs-2", "loki-gateway", environment={"XDG_CONFIG_HOME": "/tmp", "XDG_DATA_HOME": "/tmp"})

    pipeline = yaml.safe_load((bundles / "edge-eu/docker/vector/operational.yaml").read_text())
    pipeline["sources"]["docker_operational"] = {"type": "file", "include": ["/var/log/input.log"], "read_from": "beginning"}
    pipeline.pop("tests")
    (bundles / "edge-eu/docker/vector/operational.yaml").write_text(yaml.safe_dump(pipeline, sort_keys=False, width=1000))
    marker = uuid.uuid4().hex
    lines = [json.dumps({"level": "error", "message": f"service failure {marker}"}),
             json.dumps({"event_type": "request", "hostname": "www.example.com", "status": 200, "path": f"/request-{marker}"}),
             f'192.0.2.9 - - [01/Dec/2026:00:00:00 +0000] "GET /access-{marker} HTTP/1.1" 200 10']
    (work / "input.log").write_text("\n".join(lines) + "\n")
    extra = ["-v", f"{work}/input.log:/var/log/input.log:ro", "--tmpfs", "/vector-data-dir"]
    collector = start(bundles, "edge-eu", "log-collector", *extra,
                      environment={"LOG_METRICS_ADDRESS": "0.0.0.0:9699", "LOKI_ENDPOINT": f"http://{address('control-1')}:3100"})

    def stored(host: str) -> str:
        url = f"http://127.0.0.1:3100/loki/api/v1/query_range?query=%7Benvironment%3D~%22.%2B%22%7D%20%7C%3D%20%22{marker}%22&limit=50"
        return docker("exec", f"{RUN}-{host}", "python", "-c", f"import urllib.request;print(urllib.request.urlopen('{url}', timeout=10).read().decode())", check=False)

    for host in cluster_members("loki"):
        try:
            wait(f"{host}: the service error reaches Loki", lambda h=host: "service failure" in stored(h), 120)
        except AssertionError:
            print(docker("logs", "--tail", "30", collector, check=False))
            print(subprocess.run(["docker", "logs", "--tail", "30", collector], capture_output=True, text=True).stderr)
            raise
    time.sleep(10)
    for host in cluster_members("loki"):
        found = stored(host)
        assert f"/request-{marker}" not in found and f"/access-{marker}" not in found, f"a request log reached Loki on {host}"
        print(f"ok: {host}: no request log", flush=True)


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix=RUN))
    work.chmod(0o755)
    (work / "ctl").mkdir(mode=0o755)
    (work / "ctl/host.py").write_text(HOST_SCRIPT)
    try:
        bundles = render(work)
        hostname = yaml.safe_load((bundles / "edge-eu/generated/monitoring/loki-copies.yaml").read_text())["sinks"]["loki_obs_2"]["endpoint"].split("//")[1].split(":")[0]
        docker("network", "create", "--internal", "--subnet", f"{SUBNET}.0/24", RUN)
        local = {name: "127.0.0.1" for name in ("prometheus", "alertmanager", "blackbox", "node-exporter", "log-collector", "web", "loki")}
        for name in HOSTS:
            host_container(work, name, address(name), {**local, **({hostname: address("obs-2")} if name != "obs-2" else {hostname: "127.0.0.1"})})
        host_container(work, "sink", SINK, {})
        logs(work, bundles)
        alerting(work, bundles)
        print("passed")
        return 0
    finally:
        if os.environ.get("CDNF_KEEP") != "1":
            for name in containers:
                docker("rm", "-f", "-v", name, check=False)
            docker("network", "rm", RUN, check=False)
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
