#!/usr/bin/env python3
"""A DNS-only node gets its zones by the default zone transfers: real zone transfers to a Fleet-rendered `dns` bundle.

One side is a disposable control plane (PostgreSQL, Valkey, the core application, the real edge control nginx with
client certificates, and the hidden PowerDNS primary). The other side is two `dns` bundles exactly as Fleet renders
them, started with the Compose profiles their `start.sh` names.

- `dns-old` starts without an identity, as a host installed before the zone agent: it gets no zones. Fleet then enrolls it
  and renders it again, and the zones arrive.
- `dns-new` is enrolled before anything starts, as a first installation: the zones arrive.
- A new zone and a change then reach both.

`fleet_quickstart.py` cannot host this here: it needs virtual machines reached over SSH, a signed release published in a
registry and public DNS names. Fleet's own enrollment and rendering are used; only its SSH transport is replaced by
`docker exec`. Host firewall rules, start.sh itself and the release images are not exercised.

Usage: python3 tests/e2e/fleet_dns_node.py
  CDNF_AGENT_IMAGE (default: built from edge-agent/ as cdnf-fleet-dns-agent:e2e), CDNF_CORE_IMAGE (default
  cdnfoundry-dev-core:latest), CDNF_VENDOR_VOLUME (default cdnfoundry-dev_core-vendor), CDNF_MMDB_VOLUME (default
  cdnfoundry-dev_mmdb). Both volumes are mounted read only. Everything else it creates has one random prefix and is removed.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from cdnfoundry_fleet.engine import FleetEngine  # noqa: E402
from cdnfoundry_fleet.render import Renderer  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402

RUN = "cdnf-dnsnode-" + secrets.token_hex(3)
WAN = f"{RUN}-wan"
SUBNET = "172.31.91"
PRIMARY_IP, CONTROL_IP = f"{SUBNET}.10", f"{SUBNET}.11"
OPERATOR, PLATFORM = "ops.example.test", "cdn.example.test"
CORE = os.environ.get("CDNF_CORE_IMAGE", "cdnfoundry-dev-core:latest")
VENDOR = os.environ.get("CDNF_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
MMDB = os.environ.get("CDNF_MMDB_VOLUME", "cdnfoundry-dev_mmdb")
AGENT = os.environ.get("CDNF_AGENT_IMAGE", "cdnf-fleet-dns-agent:e2e")
# The pinned nginx of the development edge control; production runs the same configuration in the release image.
NGINX = yaml.safe_load((ROOT / "compose.dev.yml").read_text())["services"]["edge-control"]["image"]


def image(service: str) -> str:
    return yaml.safe_load((ROOT / "compose.prod.yml").read_text())["services"][service]["image"]


def docker(*args: str, check: bool = True, stdin: str | None = None, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, input=stdin, timeout=timeout, check=False)
    if check and done.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:8])} failed: {(done.stderr or done.stdout).strip()[-800:]}")
    return done


def eventually(label: str, seconds: int, condition):
    deadline, last = time.time() + seconds, None
    while time.time() < deadline:
        try:
            value = condition()
            if value:
                return value
        except (AssertionError, OSError) as exc:
            last = exc
        time.sleep(2)
    raise AssertionError(f"timed out after {seconds}s: {label}" + (f" ({last})" if last else ""))


def query(address: str, name: str, qtype: int) -> tuple[int, list[bytes]]:
    """One UDP question, answered by rcode and the raw data of each answer record."""
    ident = secrets.randbits(16)
    question = b"".join(bytes([len(part)]) + part.encode() for part in name.rstrip(".").split(".")) + b"\0"
    packet = struct.pack(">HHHHHH", ident, 0, 1, 0, 0, 0) + question + struct.pack(">HH", qtype, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(3)
        sock.sendto(packet, (address, 53))
        reply = sock.recv(4096)

    def skip(offset: int) -> int:
        while reply[offset] and reply[offset] < 0xC0:
            offset += reply[offset] + 1
        return offset + (2 if reply[offset] >= 0xC0 else 1)

    _, flags, questions, answers, _, _ = struct.unpack(">HHHHHH", reply[:12])
    offset = 12
    for _ in range(questions):
        offset = skip(offset) + 4
    records = []
    for _ in range(answers):
        offset = skip(offset)
        rtype, _, _, length = struct.unpack(">HHIH", reply[offset:offset + 10])
        offset += 10
        if rtype == qtype:
            records.append(reply[offset:offset + length])
        offset += length
    return flags & 15, records


def soa_serial(address: str, zone: str) -> int | None:
    rcode, records = query(address, zone, 6)
    return struct.unpack(">I", records[0][-20:-16])[0] if rcode == 0 and records else None


def a_records(address: str, name: str) -> list[str]:
    return [socket.inet_ntoa(data) for data in query(address, name, 1)[1]]


class Control:
    """The disposable control plane, and the transport through which Fleet runs commands on it."""

    def __init__(self, work: Path, bundle: Path) -> None:
        self.work, self.bundle = work, bundle
        self.env = dict(line.split("=", 1) for line in (bundle / ".env.prod").read_text().splitlines() if "=" in line and not line.startswith("#"))
        self.env = {key: value.strip('"') for key, value in self.env.items()}
        self.db_password = secrets.token_hex(12)
        self.containers: list[str] = []

    def start(self, part: str, *args: str) -> str:
        name = f"{RUN}-{part}"
        self.containers.append(name)
        docker("run", "-d", "--name", name, "--network", WAN, "--cpus", "2", *args)
        return name

    def up(self) -> None:
        pdns_password, api_key = self.env["PDNS_DB_PASSWORD"], self.env["PDNS_API_KEY"]
        postgres = self.start("postgres", "--memory", "256m", "--network-alias", "control-db", "--network-alias", "pdns-db",
                              "-e", f"POSTGRES_PASSWORD={self.db_password}", "-e", "POSTGRES_DB=cdnf", image("control-db"))
        eventually("PostgreSQL", 90, lambda: docker("exec", postgres, "pg_isready", "-h", "127.0.0.1", "-U", "postgres", check=False).returncode == 0)
        docker("exec", "-i", postgres, "psql", "-U", "postgres", "-q", "-v", "ON_ERROR_STOP=1", stdin=f"CREATE ROLE pdns LOGIN PASSWORD '{pdns_password}';\nCREATE DATABASE pdns OWNER pdns;\n")
        docker("exec", "-i", postgres, "psql", "-U", "pdns", "-d", "pdns", "-q", "-v", "ON_ERROR_STOP=1", stdin=(ROOT / "docker/postgres/pdns-schema.sql").read_text())
        self.start("valkey", "--memory", "64m", "--network-alias", "redis", image("redis"), "valkey-server")
        self.start("primary", "--memory", "256m", "--ip", PRIMARY_IP, "--network-alias", "pdns-primary", "--init",
                   "-e", f"PDNS_DB_PASSWORD={pdns_password}", "-e", f"PDNS_API_KEY={api_key}",
                   "-v", f"{ROOT}/docker/pdns/primary.conf:/etc/powerdns/pdns.conf:ro", "-v", f"{ROOT}/docker/pdns/production-start.sh:/usr/local/bin/pdns-production-start:ro",
                   "--entrypoint", "/usr/local/bin/pdns-production-start", image("pdns-primary"), "--disable-syslog", "--daemon=no", "--guardian=no")

        secrets_dir = self.work / "control-secrets"
        secrets_dir.mkdir(mode=0o755)
        files = {"edge-identity-ca.crt": self.bundle / "pki/edge-identity-ca.crt", "edge-identity-ca.key": self.bundle / "pki/edge-identity-ca.key",
                 "edge-control-server.crt": self.bundle / "pki/node.crt", "edge-control-server.key": self.bundle / "pki/node.key"}
        for target, source in files.items():
            (secrets_dir / target).write_bytes(source.read_bytes())
        proxy_secret = secrets.token_hex(24)
        (secrets_dir / "edge-proxy-secret.conf").write_text(f'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "{proxy_secret}";\n')
        for path in secrets_dir.iterdir():
            path.chmod(0o644)  # disposable material of this run, read by the unprivileged users of the containers

        environment = {
            "APP_ENV": "local", "APP_KEY": self.env["APP_KEY"], "EDGE_ARTIFACT_SIGNING_KEY": self.env["EDGE_ARTIFACT_SIGNING_KEY"],
            "DB_CONNECTION": "pgsql", "DB_HOST": "control-db", "DB_PORT": "5432", "DB_DATABASE": "cdnf", "DB_USERNAME": "postgres", "DB_PASSWORD": self.db_password,
            "CACHE_STORE": "redis", "SESSION_DRIVER": "array", "QUEUE_CONNECTION": "sync", "REDIS_HOST": "redis", "REDIS_CACHE_HOST": "redis", "REDIS_CLIENT": "predis",
            "EDGE_IDENTITY_CA_CERTIFICATE": "/run/secrets/edge-identity-ca.crt", "EDGE_IDENTITY_CA_PRIVATE_KEY": "/run/secrets/edge-identity-ca.key",
            "EDGE_PROXY_SECRET_FILE": "/run/secrets/edge-proxy-secret.conf", "FPM_LISTEN_ALIAS": "core-fpm", "LOG_CHANNEL": "stderr", "LOG_STACK": "stderr",
            "OBJECT_STORE_ENABLED": "false", "DNS_DISTRIBUTION": "axfr", "APP_CONFIG_CACHE": "/tmp/config.php",
        }
        flags = [part for key, value in environment.items() for part in ("-e", f"{key}={value}")]
        self.core = self.start("core", "--memory", "768m", "--network-alias", "core-fpm", *flags,
                               "-v", f"{ROOT}/core:/app:ro", "-v", f"{VENDOR}:/app/vendor:ro", "-v", f"{secrets_dir}:/run/secrets:ro", "-v", f"{ROOT}/VERSION:/VERSION:ro",
                               "--tmpfs", "/tmp", "--tmpfs", "/app/storage:mode=1777", "--tmpfs", "/app/bootstrap/cache:mode=1777", CORE)
        eventually("the application", 120, lambda: self.artisan("migrate", "--force", check=False).returncode == 0)
        self.start("edge-control", "--memory", "64m", "--ip", CONTROL_IP, "--network-alias", f"edge-control.{OPERATOR}",
                   "-v", f"{ROOT}/core:/app:ro", "-v", f"{ROOT}/docker/nginx/edge-control.conf:/etc/nginx/conf.d/default.conf:ro",
                   "-v", f"{secrets_dir}:/run/secrets:ro", NGINX)

    def artisan(self, *args: str, check: bool = True, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        flags = [part for key, value in (extra or {}).items() for part in ("-e", f"{key}={value}")]
        return docker("exec", *flags, self.core, "php", "artisan", *args, check=check)

    def tinker(self, code: str) -> str:
        return self.artisan("tinker", "--execute", code).stdout.strip()

    def run(self, _target, command: str, **_kwargs):
        """Fleet's SSH transport: only the artisan calls it makes on the control node exist here."""
        words = shlex.split(command.split(" php artisan ", 1)[1]) if " php artisan " in command else None
        if words is None:
            raise AssertionError(f"Fleet ran a command this control plane does not have: {command}")
        done = self.artisan(*words, check=False)
        return SimpleNamespace(ok=done.returncode == 0, stdout=done.stdout, stderr=done.stderr, code=done.returncode)

    def down(self) -> None:
        for name in reversed(self.containers):
            docker("rm", "-f", "-v", name, check=False)


class Node:
    """One rendered `dns` bundle, run as Fleet's start.sh would run its Compose project."""

    def __init__(self, name: str, work: Path, bundles: Path, edge_subnet: str) -> None:
        self.name, self.work, self.bundle, self.edge_subnet = name, work, bundles / name, edge_subnet
        self.project = f"{RUN}-{name}"

    def profiles(self) -> list[str]:
        return sorted(set(re.findall(r"--profile ([a-z-]+)", (self.bundle / "start.sh").read_text())))

    def compose(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        override = self.work / f"{self.name}.override.yml"
        services = yaml.safe_load((self.bundle / "compose.yml").read_text())["services"]
        changes = {
            "pdns-auth": {"mem_limit": "192m"},
            "dnsdist": {"mem_limit": "192m", "ports": "!reset"},
            "node-exporter": {"mem_limit": "64m", "ports": "!reset"},  # two hosts on one machine cannot both publish 9100
            # The geolocation databases come from a local volume instead of a download.
            "mmdb-updater": {"image": "alpine:3.22", "entrypoint": ["sh", "-c", "cp /seed/*.mmdb /mmdb/ && exec sleep 3600"], "command": [], "user": "root",
                             "mem_limit": "32m", "volumes": [f"{MMDB}:/seed:ro"]},
        }
        if "dns-agent" in services:
            changes["dns-agent"] = {"image": AGENT}
        document = yaml.safe_dump({"services": {key: value for key, value in changes.items() if key in services},
                                   "networks": {"egress": {"external": True, "name": WAN}},
                                   "volumes": {MMDB: {"external": True}}}, sort_keys=False)
        override.write_text(document.replace("ports: '!reset'", "ports: !reset []"))
        flags = [part for profile in self.profiles() for part in ("--profile", profile)]
        return docker("compose", "-p", self.project, "--project-directory", str(self.bundle), "--env-file", str(self.bundle / ".env.prod"),
                      "-f", str(self.bundle / "compose.yml"), "-f", str(override), *flags, *args, check=check)

    def up(self) -> None:
        config = self.bundle / "docker/pdns/pdns.conf"  # what start.sh does before it starts the project
        os.chown(config, 0, 82)
        config.chmod(0o640)
        # Two bundles on one machine need two subnets for the network every real host keeps to itself.
        env = self.bundle / ".env.prod"
        env.write_text(re.sub(r"(?m)^EDGE_NETWORK_SUBNET=.*$", f"EDGE_NETWORK_SUBNET={self.edge_subnet}", env.read_text()))
        self.compose("up", "-d", "--quiet-pull")

    def address(self) -> str:
        identifier = self.compose("ps", "-q", "dnsdist").stdout.strip()
        networks = json.loads(docker("inspect", identifier).stdout)[0]["NetworkSettings"]["Networks"]
        return networks[f"{self.project}_ingress"]["IPAddress"]

    def serving(self) -> bool:
        return query(self.address(), PLATFORM, 6)[0] in {0, 5}

    def down(self) -> None:
        if (self.bundle / "compose.yml").exists():
            self.compose("down", "-v", "--timeout", "5", check=False)


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="cdnf-dnsnode-"))
    work.chmod(0o755)
    control = None
    nodes: list[Node] = []
    try:
        if "CDNF_AGENT_IMAGE" not in os.environ:
            docker("build", "-q", "-t", AGENT, str(ROOT / "edge-agent"), timeout=1800)
        fake = "sha256:" + "a" * 64
        references = {f"CDNF_{n}_IMAGE": f"registry.invalid/{n.lower()}@{fake}" for n in ("CORE", "WEB", "EDGE_CONTROL", "EDGE_RUNTIME", "EDGE_AGENT", "EDGE_GATEWAY", "MMDB_UPDATER")}
        store = FleetState(work / "state")
        state = store.init({"operator_domain": OPERATOR, "platform_domain": PLATFORM, "release": "v9.9.9", "acme_email": "acme@example.test"})
        state = store.add_node(state, {"name": "control-1", "role": "control", "public_ipv4": "93.184.216.10", "extra_env": references})
        for index, name in enumerate(("dns-old", "dns-new")):
            state = store.add_node(state, {"name": name, "role": "dns", "public_ipv4": f"93.184.216.{11 + index}", "extra_env": references})
        bundles = work / "bundles"
        Renderer(ROOT, store, bundles).render(store.load())

        docker("network", "create", "--subnet", f"{SUBNET}.0/24", WAN)
        control = Control(work, bundles / "control-1")
        control.up()
        api = {"PDNS_API_KEY": control.env["PDNS_API_KEY"]}
        identity = {"platform_domain": PLATFORM, "proxy_hostname": f"proxy.{PLATFORM}",
                    "nameservers": [{"hostname": f"ns1.{PLATFORM}", "ipv4": "93.184.216.11"}, {"hostname": f"ns2.{PLATFORM}", "ipv4": "93.184.216.12"}],
                    "soa_primary": f"ns1.{PLATFORM}", "soa_mailbox": f"hostmaster.{PLATFORM}", "soa_refresh": 3600, "soa_retry": 600, "soa_expire": 604800,
                    "soa_minimum_ttl": 300, "default_ttl": 300}
        eventually("the DNS primary to be registered", 90, lambda: control.artisan(
            "cdnf:dns:register-primary", f"--transfer-endpoint={PRIMARY_IP}:5300", f"--nameserver=ns1.{PLATFORM}", f"--nameserver=ns2.{PLATFORM}", check=False, extra=api).returncode == 0)
        control.artisan("cdnf:dns:identity:seed", json.dumps(identity))
        eventually("the platform zone on the primary", 60, lambda: control.tinker("echo App\\Models\\DnsZoneChange::query()->count();") not in ("", "0"))

        engine = FleetEngine(work / "state", ROOT, bundles, transport=control, say=print)
        engine.targets = lambda _state=None: {"control-1": "control", "dns-old": "dns-old", "dns-new": "dns-new"}
        old, new = Node("dns-old", work, bundles, "172.31.92.0/24"), Node("dns-new", work, bundles, "172.31.93.0/24")
        nodes = [old, new]

        print("== a dns host without the agent, as installed before this change")
        assert "dns-agent" not in old.profiles()
        old.up()
        eventually("dns-old to answer DNS", 180, old.serving)
        time.sleep(45)
        assert soa_serial(old.address(), PLATFORM) is None, "without the agent the node must not have the zone: the test would prove nothing"
        print("   confirmed: after 45s it holds no platform zone")

        print("== upgrade: Fleet enrolls it and renders it again")
        engine.mark_installed("dns-old")
        assert engine.enroll_dns_nodes() == ["dns-old"]
        assert "dns-agent" in old.profiles(), old.profiles()
        old.up()
        serial = eventually("dns-old to hold the platform zone", 240, lambda: soa_serial(old.address(), PLATFORM))
        assert a_records(old.address(), f"ns1.{PLATFORM}") == ["93.184.216.11"]
        print(f"   dns-old serves {PLATFORM} serial {serial}")

        print("== first installation: enrolled before anything starts")
        ok, detail = engine._enroll("dns-new")
        assert ok, detail
        assert "dns-agent" in new.profiles()
        new.up()
        eventually("dns-new to hold the platform zone", 240, lambda: soa_serial(new.address(), PLATFORM) == serial)
        print("   dns-new serves the same serial")

        print("== a new zone and a change reach both")
        control.tinker("$d = App\\Models\\Domain::query()->create(['name' => 'shop.example.test', 'display_name' => 'shop.example.test', 'lifecycle_state' => 'active', 'revision' => 1]);"
                       "$d->dnsRecords()->create(App\\Support\\DnsRecordData::validate(['type' => 'A', 'name' => 'www', 'content' => '192.0.2.77', 'ttl' => 300], $d->name));"
                       "App\\Jobs\\ReconcileDnsZone::dispatchSync($d->id);")
        for node in nodes:
            eventually(f"{node.name} to hold the new zone", 120, lambda node=node: a_records(node.address(), "www.shop.example.test") == ["192.0.2.77"])
        control.tinker("$d = App\\Models\\Domain::query()->where('name', 'shop.example.test')->firstOrFail();"
                       "$d->dnsRecords()->firstOrFail()->update(['content' => '192.0.2.88']); $d->increment('revision'); App\\Jobs\\ReconcileDnsZone::dispatchSync($d->id);")
        for node in nodes:
            eventually(f"{node.name} to hold the change", 120, lambda node=node: a_records(node.address(), "www.shop.example.test") == ["192.0.2.88"])
        print("   both answer the new record and then the changed one")

        def reported(name: str) -> bool:
            status = json.loads(control.artisan("cdnf:edges:lifecycle", "status", name).stdout.strip().splitlines()[-1])
            report = status.get("dns") or {}
            return status["kind"] == "dns" and status["heartbeat_fresh"] and report.get("cursor") == report.get("latest") and not report.get("error")

        for node in nodes:
            eventually(f"{node.name} to report that it caught up", 120, lambda node=node: reported(node.name))
        assert control.tinker("echo App\\Models\\Edge::query()->count();") == "0", "a DNS node must not count as a PoP"
        print("dns node zone transfer qualification passed")
        return 0
    except BaseException:
        for node in nodes:
            for service in ("pdns-auth", "dns-agent"):
                container = f"{node.project}-{service}-1"
                state = docker("inspect", "--format", "{{json .State}}", container, check=False).stdout.strip()
                logs = docker("logs", "--tail", "40", container, check=False)
                print(f"-- {container}: {state[-600:]}\n{(logs.stdout + logs.stderr)[-3000:]}", file=sys.stderr)
        if control is not None and control.containers:
            print(docker("logs", "--tail", "30", f"{RUN}-core", check=False).stdout[-3000:], file=sys.stderr)
        raise
    finally:
        for node in nodes:
            node.down()
        if control is not None:
            control.down()
        docker("network", "rm", WAN, check=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
