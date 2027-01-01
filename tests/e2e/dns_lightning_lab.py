"""A disposable lab for the replicated DNS distribution: an object store, a hidden primary with Lightning Stream, and
any number of DNS nodes, each a real PowerDNS with the repository's configuration and a real Lightning Stream.

It owns its own Docker network, containers and volumes (all named with a prefix) and never touches the development stack.
The Lightning Stream image comes from `docker/lightning-stream/Dockerfile`; set CDNF_LIGHTNING_STREAM_IMAGE to use another build.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import pathlib
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2] if len(pathlib.Path(__file__).resolve().parents) > 2 else pathlib.Path("/")
PDNS_IMAGE = "powerdns/pdns-auth-51:5.1.8@sha256:4818a2084b014ac8c2e137a2c16a05ee7e42dc7af062f833ee9d253009bea758"
DNSDIST_IMAGE = "powerdns/dnsdist-21:2.1.4@sha256:ec1347acec79e331b70516ca34a97f19f9f7e193fdd0010431278a9c21817d23"
STORE_IMAGE = "chrislusf/seaweedfs:4.58@sha256:f26673b1a6c7545d8b68f70513ebe07b71d2c5d1173357039e5b679bcb5ea168"
LIGHTNING_STREAM_IMAGE = os.environ.get("CDNF_LIGHTNING_STREAM_IMAGE", "cdnfoundry/lightning-stream:e2e")
API_KEY = "pdns-dev-api-key"
BUCKET = "cdnfoundry-dns-lightning"


def docker(*args: str, timeout: int = 300, check: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=timeout, check=False, input=input_text)
    if check and result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed: {result.stderr.strip()[-600:]}")
    return result


def build_lightning_stream_image() -> None:
    """Build the image from the repository's Dockerfile unless it exists. A host that cannot reach the Go module proxy for one module
    builds it with a copy of the Dockerfile that has the module source downloaded beforehand (see CDNF_LIGHTNING_STREAM_IMAGE)."""
    if docker("image", "inspect", LIGHTNING_STREAM_IMAGE, check=False).returncode == 0:
        return
    docker("build", "-t", LIGHTNING_STREAM_IMAGE, str(ROOT / "docker/lightning-stream"), timeout=1800)


# A small DNS client: the lab queries over UDP and TCP, IPv4 and IPv6, and needs nothing installed.
def _encode_name(name: str) -> bytes:
    return b"".join(bytes([len(label)]) + label.encode() for label in name.rstrip(".").split(".")) + b"\x00"


def _skip_name(data: bytes, offset: int) -> int:
    while True:
        length = data[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        if length == 0:
            return offset + 1
        offset += 1 + length


TYPES = {"A": 1, "NS": 2, "SOA": 6, "TXT": 16, "AAAA": 28}


def query(address: str, name: str, qtype: str = "A", *, tcp: bool = False, port: int = 53, timeout: float = 2.0, edns_subnet: str | None = None) -> dict:
    """Returns {rcode, answers: [rdata text], tc}. A and AAAA rdata are addresses, SOA gives the serial, TXT gives the text."""
    identifier = struct.unpack(">H", os.urandom(2))[0]
    packet = struct.pack(">HHHHHH", identifier, 0x0100, 1, 0, 0, 0) + _encode_name(name) + struct.pack(">HH", TYPES[qtype], 1)
    if edns_subnet:
        network, prefix = edns_subnet.split("/")
        raw = socket.inet_pton(socket.AF_INET6 if ":" in network else socket.AF_INET, network)[: (int(prefix) + 7) // 8]
        option = struct.pack(">HHHBB", 8, 4 + len(raw), 2 if ":" in network else 1, int(prefix), 0) + raw
        packet = packet[:10] + struct.pack(">H", 1) + packet[12:] + b"\x00" + struct.pack(">HHIH", 41, 1232, 0, len(option)) + option
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        if tcp:
            sock.connect((address, port))
            sock.sendall(struct.pack(">H", len(packet)) + packet)
            length = struct.unpack(">H", sock.recv(2))[0]
            data = b""
            while len(data) < length:
                data += sock.recv(length - len(data))
        else:
            sock.sendto(packet, (address, port))
            data = sock.recvfrom(4096)[0]
    flags, questions, answers = struct.unpack(">HHH", data[2:8])
    offset = 12
    for _ in range(questions):
        offset = _skip_name(data, offset) + 4
    texts = []
    for _ in range(answers):
        offset = _skip_name(data, offset)
        rtype, _cls, _ttl, rdlength = struct.unpack(">HHIH", data[offset:offset + 10])
        rdata = data[offset + 10:offset + 10 + rdlength]
        offset += 10 + rdlength
        if rtype == 1:
            texts.append(socket.inet_ntop(socket.AF_INET, rdata))
        elif rtype == 28:
            texts.append(socket.inet_ntop(socket.AF_INET6, rdata))
        elif rtype == 16:
            texts.append(rdata[1:1 + rdata[0]].decode(errors="replace"))
        elif rtype == 6:
            position = _skip_name(data, offset - rdlength)
            position = _skip_name(data, position)
            texts.append(str(struct.unpack(">I", data[position:position + 4])[0]))
    return {"rcode": flags & 0x0F, "answers": texts, "tc": bool(flags & 0x0200)}


class Lab:
    def __init__(self, prefix: str, subnet4: str, subnet6: str) -> None:
        self.prefix, self.subnet4, self.subnet6 = prefix, subnet4, subnet6
        self.directory = pathlib.Path(tempfile.mkdtemp(prefix=f"{prefix}-"))
        self.directory.chmod(0o755)
        self.network = f"{prefix}-net"
        self.nodes: list[str] = []

    # --- helpers -------------------------------------------------------------------------------------------------------
    def name(self, *parts: str) -> str:
        return "-".join((self.prefix, *parts))

    def address(self, container: str, version: int = 4) -> str:
        key = "IPAddress" if version == 4 else "GlobalIPv6Address"
        return docker("inspect", "--format", "{{(index .NetworkSettings.Networks \"%s\").%s}}" % (self.network, key), container).stdout.strip()

    def cleanup(self) -> None:
        names = docker("ps", "-aq", "--filter", f"name=^{self.prefix}-").stdout.split()
        if names:
            docker("rm", "-fv", *names, check=False)
        volumes = docker("volume", "ls", "-q", "--filter", f"name=^{self.prefix}-").stdout.split()
        if volumes:
            docker("volume", "rm", "-f", *volumes, check=False)
        docker("network", "rm", self.network, check=False)

    def up(self) -> None:
        self.cleanup()
        docker("network", "create", "--ipv6", "--subnet", self.subnet4, "--subnet", self.subnet6, self.network)

    def _write(self, filename: str, text: str) -> pathlib.Path:
        path = self.directory / filename
        path.write_text(text)
        path.chmod(0o644)
        return path

    def _pdns_config(self, kind: str, filename: str) -> pathlib.Path:
        text = (ROOT / f"docker/pdns/{'primary' if kind == 'primary' else 'pdns'}-lightning.conf").read_text()
        # A lab node has no GeoIP database.
        text = "\n".join("launch=lmdb" if line.startswith("launch=") else line for line in text.splitlines() if not line.startswith("geoip-")) + "\n"
        return self._write(filename, text)

    # --- the object store ---------------------------------------------------------------------------------------------
    def start_store(self) -> str:
        volume = self.name("store-data")
        docker("volume", "create", volume)
        s3 = self._write("s3.json", (ROOT / "docker/object-store/dev-s3.json").read_text())
        docker("run", "-d", "--name", self.name("store"), "--network", self.network, "-v", f"{volume}:/data", "-v", f"{s3}:/s3.json:ro",
               STORE_IMAGE, "server", "-dir=/data", "-ip.bind=0.0.0.0", "-master.volumeSizeLimitMB=1024", "-volume.max=40", "-filer", "-s3", "-s3.config=/s3.json")
        deadline = time.time() + 90
        while time.time() < deadline:
            probe = docker("run", "--rm", "--network", self.network, "alpine", "wget", "-q", "-O", "/dev/null", f"http://{self.name('store')}:8333/status", check=False)
            if probe.returncode == 0:
                return f"http://{self.name('store')}:8333"
            time.sleep(1)
        raise RuntimeError("the object store did not start")

    # --- one DNS instance: PowerDNS plus Lightning Stream sharing a database volume -------------------------------------
    def start_instance(self, label: str, kind: str, *, pdns_memory: str = "512m", stream_memory: str = "768m", extra_pdns_lines: tuple[str, ...] = (), bucket: str = BUCKET, alias: str | None = None, mounts: tuple[str, ...] = ()) -> str:
        volume = self.name(label, "lmdb")
        docker("volume", "create", volume)
        docker("run", "--rm", "--user", "root", "-v", f"{volume}:/lmdb", "--entrypoint", "chown", PDNS_IMAGE, "-R", "953:953", "/lmdb")
        config = self._pdns_config(kind, f"{label}.conf")
        # The lab queries a node over IPv6 as well; behind DNSdist in production the private listener stays IPv4.
        extra_pdns_lines = ("local-address=0.0.0.0,::", *extra_pdns_lines)
        config.write_text("\n".join(line for line in config.read_text().splitlines() if not line.startswith("local-address=")) + "\n" + "\n".join(extra_pdns_lines) + "\n")
        secrets = self.directory / "secrets"
        secrets.mkdir(exist_ok=True)
        secrets.chmod(0o755)
        (secrets / "access").write_text("cdnf-dev-object-store")
        (secrets / "secret").write_text("cdnf-dev-object-store-secret-only")
        for item in secrets.iterdir():
            item.chmod(0o644)
        pdns = self.name(label, "pdns")
        names = ["--network-alias", alias] if alias else []
        docker("run", "-d", "--name", pdns, "--network", self.network, *names, "--memory", pdns_memory, "-v", f"{volume}:/var/lib/powerdns-lmdb",
               *(part for mount in mounts for part in ("-v", mount)), "-v", f"{config}:/etc/powerdns/pdns.conf:ro", PDNS_IMAGE, "--daemon=no", "--guardian=no", "--disable-syslog")
        self.wait_api(pdns)
        stream = self.name(label, "stream")
        environment = {
            "LIGHTNING_STREAM_INSTANCE": label.replace("_", "-"), "LIGHTNING_STREAM_ACCESS_KEY_FILE": "/run/secrets/access",
            "LIGHTNING_STREAM_SECRET_KEY_FILE": "/run/secrets/secret", "LIGHTNING_STREAM_ENDPOINT": f"http://{self.name('store')}:8333",
            "LIGHTNING_STREAM_BUCKET": bucket, "LIGHTNING_STREAM_REGION": "us-east-1",
            "LIGHTNING_STREAM_CREATE_BUCKET": "true" if kind == "primary" else "false",
            "LIGHTNING_STREAM_CLEANUP": "true" if kind == "primary" else "false",
        }
        args = ["run", "-d", "--read-only", "--tmpfs", "/tmp", "--name", stream, "--network", self.network, "--memory", stream_memory, "-v", f"{volume}:/var/lib/powerdns-lmdb",
                "-v", f"{ROOT / 'docker/lightning-stream/lightningstream.yaml'}:/etc/lightningstream.yaml:ro", "-v", f"{secrets}:/run/secrets:ro"]
        for key, value in environment.items():
            args += ["-e", f"{key}={value}"]
        args += [LIGHTNING_STREAM_IMAGE, "--config", "/etc/lightningstream.yaml", "--minimum-pid", "50", "sync" if kind == "primary" else "receive"]
        docker(*args)
        return pdns

    def start_primary(self, **options: object) -> str:
        return self.start_instance("primary", "primary", **options)  # type: ignore[arg-type]

    def start_node(self, index: int, **options: object) -> str:
        pdns = self.start_instance(f"node{index}", "node", **options)  # type: ignore[arg-type]
        self.nodes.append(pdns)
        return pdns

    def wait_api(self, container: str, timeout: int = 90) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.api(container, "GET", "")[0] == 200:
                    return
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(0.5)
        raise RuntimeError(f"{container} did not answer its API:\n{docker('logs', container, check=False).stderr[-1500:]}")

    def api(self, container: str, method: str, path: str, body: object | None = None, *, timeout: int = 60) -> tuple[int, object | None]:
        request = urllib.request.Request(f"http://{self.address(container)}:8081/api/v1/servers/localhost{path}", method=method,
                                         data=json.dumps(body).encode() if body is not None else None, headers={"X-API-Key": API_KEY, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = response.read()
                return response.status, json.loads(data) if data else None
        except urllib.error.HTTPError as error:
            return error.code, None

    # --- zones ---------------------------------------------------------------------------------------------------------
    @staticmethod
    def zone_body(zone: str, address_octet: int, records: int = 4, *, ipv6: bool = True) -> dict:
        rrsets = [
            {"name": zone, "type": "SOA", "ttl": 300, "records": [{"content": f"ns1.{zone} hostmaster.{zone} 1 3600 600 1209600 300", "disabled": False}]},
            {"name": zone, "type": "NS", "ttl": 3600, "records": [{"content": f"ns1.{zone}", "disabled": False}, {"content": f"ns2.{zone}", "disabled": False}]},
        ]
        for index in range(max(0, records - 3)):
            rrsets.append({"name": f"h{index}.{zone}", "type": "A", "ttl": 60, "records": [{"content": f"10.{(address_octet >> 8) & 255}.{address_octet & 255}.{index + 1}", "disabled": False}]})
        if ipv6:
            rrsets.append({"name": f"www.{zone}", "type": "AAAA", "ttl": 60, "records": [{"content": f"2001:db8::{address_octet & 0xFFFF:x}", "disabled": False}]})
        return {"name": zone, "kind": "Native", "soa_edit_api": "INCREASE", "rrsets": rrsets}

    def create_zones(self, primary: str, start: int, count: int, records: int, workers: int = 8) -> dict:
        address = self.address(primary)
        started = time.time()

        def post(index: int) -> None:
            body = json.dumps(self.zone_body(f"z{index}.example.test.", index, records)).encode()
            request = urllib.request.Request(f"http://{address}:8081/api/v1/servers/localhost/zones", data=body, method="POST", headers={"X-API-Key": API_KEY})
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    response.read()
            except urllib.error.HTTPError as error:
                raise RuntimeError(f"zone {index}: {error.code} {error.read().decode(errors='replace')[:300]}") from error

        with concurrent.futures.ThreadPoolExecutor(workers) as pool:
            list(pool.map(post, range(start, start + count)))
        seconds = time.time() - started
        return {"zones": count, "records": count * (records + 1), "seconds": round(seconds, 1), "zones_per_second": round(count / seconds, 1)}

    def set_record(self, primary: str, zone: str, name: str, content: str, rtype: str = "A", ttl: int = 60) -> None:
        status, _ = self.api(primary, "PATCH", f"/zones/{zone}", {"rrsets": [{"name": name, "type": rtype, "ttl": ttl, "changetype": "REPLACE", "records": [{"content": content, "disabled": False}]}]})
        assert status == 204, f"record change returned {status}"

    # --- observation ---------------------------------------------------------------------------------------------------
    def answer(self, container: str, name: str, qtype: str = "A") -> list[str]:
        try:
            return query(self.address(container), name, qtype, timeout=1.0)["answers"]
        except OSError:
            return []

    def time_to_answer(self, containers: list[str], name: str, expected: str, started: float, qtype: str = "A", limit: float = 60.0) -> dict[str, float | None]:
        """Seconds from `started` until each container answers `expected`, polled every 50 ms in parallel; None if it never did."""
        addresses = {container: self.address(container) for container in containers}

        def watch(container: str) -> float | None:
            while time.time() - started < limit:
                try:
                    if expected in query(addresses[container], name, qtype, timeout=0.5)["answers"]:
                        return time.time() - started
                except OSError:
                    pass
                time.sleep(0.05)
            return None

        with concurrent.futures.ThreadPoolExecutor(min(64, len(containers))) as pool:
            return dict(zip(containers, pool.map(watch, containers), strict=True))

    def metric(self, container: str, name: str) -> list[tuple[dict, float]]:
        with urllib.request.urlopen(f"http://{self.address(container)}:8500/metrics", timeout=10) as response:
            text = response.read().decode()
        rows = []
        for line in text.splitlines():
            if line.startswith(name + "{") or line.startswith(name + " "):
                head, value = line.rsplit(" ", 1)
                labels = {}
                if "{" in head:
                    for pair in head[head.index("{") + 1:-1].split(","):
                        key, _, raw = pair.partition("=")
                        labels[key] = raw.strip('"')
                rows.append((labels, float(value)))
        return rows


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]
