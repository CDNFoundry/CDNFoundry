#!/usr/bin/env python3
"""The clients and the origins that TLS must keep working with, through a real gateway and a real cell, over IPv4 and IPv6.

Clients: TLS 1.2 with an ECDSA and an RSA certificate, TLS 1.2 without forward secrecy, TLS 1.3 with each classic group, the hybrid
group, the hybrid group on a link with small packets, every TLS 1.2 suite by itself and which one the edge picks, and a hello that arrives in pieces (several packets, and several TLS records).
Clients that must be refused: TLS 1.1, and a name without a route.

Origins: every current version, TLS 1.2 only, TLS 1.3 only, TLS 1.2 without forward secrecy, no hybrid support, only P-384 (the origin
asks the cell to try again), and a device that drops or resets a hello larger than one packet.

The expected result of every case is written in this file, so a change that cuts somebody off fails here. The two origins that cannot
take a large hello answer with the classic key exchange.

--classic visitors, --classic origins, or both, runs the same cases with that direction set to classic (docs/operations/key-exchange.md):
everybody still connects, and nothing in that direction uses the hybrid key exchange.

    python3 tests/e2e/tls_compatibility.py [--edge-image IMAGE] [--gateway-image IMAGE] [--classic DIRECTION] [--record FILE]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import ipaddress
import json
import pathlib
import re
import subprocess
import tempfile
import time
import uuid

import managed_waf

ROOT = pathlib.Path(__file__).resolve().parents[2]
NGINX, CURL, PYTHON = "nginx:1.30.3-alpine", "curlimages/curl:8.16.0", "python:3.13-alpine"
SMALL_PACKETS = 1280  # The smallest link IPv6 allows.
ONE_PACKET = 1400

# name: (certificate, curl options, protocol, group). A group of None means the key exchange has none.
CLIENTS = {
    "tls12-ecdsa": ("ecdsa", ["--tls-max", "1.2", "--ciphers", "ECDHE-ECDSA-AES128-GCM-SHA256", "--curves", "P-256"], "TLSv1.2", "P-256"),
    "tls12-rsa": ("rsa", ["--tls-max", "1.2", "--ciphers", "ECDHE-RSA-AES128-GCM-SHA256", "--curves", "P-256"], "TLSv1.2", "P-256"),
    "tls12-rsa-cbc": ("rsa", ["--tls-max", "1.2", "--ciphers", "ECDHE-RSA-AES128-SHA", "--curves", "P-256"], "TLSv1.2", "P-256"),
    "tls12-rsa-no-forward-secrecy": ("rsa", ["--tls-max", "1.2", "--ciphers", "AES128-SHA"], "TLSv1.2", None),
    "tls13-x25519": ("rsa", ["--tlsv1.3", "--curves", "X25519"], "TLSv1.3", "X25519"),
    "tls13-p256": ("rsa", ["--tlsv1.3", "--curves", "P-256"], "TLSv1.3", "P-256"),
    "tls13-p384": ("rsa", ["--tlsv1.3", "--curves", "P-384"], "TLSv1.3", "P-384"),
    "tls13-chacha20": ("ecdsa", ["--tlsv1.3", "--tls13-ciphers", "TLS_CHACHA20_POLY1305_SHA256", "--curves", "X25519"], "TLSv1.3", "X25519"),
    "tls13-hybrid": ("rsa", ["--tlsv1.3", "--curves", "X25519MLKEM768"], "TLSv1.3", "X25519MLKEM768"),
    "tls13-hybrid-small-packets": ("rsa", ["--tlsv1.3", "--curves", "X25519MLKEM768:X25519"], "TLSv1.3", "X25519MLKEM768"),
    "default": ("ecdsa", [], "TLSv1.3", "X25519MLKEM768"),
}
# name: (port, listener or None for the device in front, the answer: the status and what the origin sees)
ORIGINS = {
    "current": (443, "", "200 TLSv1.3 X25519MLKEM768"),
    "tls12-only": (8443, "ssl_protocols TLSv1.2;", "200 TLSv1.2 X25519"),
    "tls12-no-forward-secrecy": (2087, "ssl_protocols TLSv1.2; ssl_ciphers AES128-SHA;", "200 TLSv1.2 "),
    "tls13-only": (9443, "ssl_protocols TLSv1.3;", "200 TLSv1.3 X25519MLKEM768"),
    "no-hybrid": (2053, "ssl_ecdh_curve X25519:prime256v1;", "200 TLSv1.3 X25519"),
    "p384-only": (2083, "ssl_ecdh_curve secp384r1;", "200 TLSv1.3 secp384r1"),
    "drops-large-hello": (2096, None, "200 TLSv1.3 X25519"),
    "resets-large-hello": (8444, None, "200 TLSv1.3 X25519"),
}
GROUP_NAMES = {"prime256v1": "P-256", "secp256r1": "P-256", "secp384r1": "P-384", "x25519": "X25519"}

# Every TLS 1.2 suite a visitor may use, by certificate. A change here cuts somebody off or lets somebody in.
ECDHE = ["AES128-GCM-SHA256", "AES256-GCM-SHA384", "CHACHA20-POLY1305", "AES128-SHA256", "AES256-SHA384", "AES128-SHA", "AES256-SHA", "CAMELLIA128-SHA256", "CAMELLIA256-SHA384"]
SUITES = {
    "ecdsa": {f"ECDHE-ECDSA-{suite}" for suite in [*ECDHE, "AES128-CCM", "AES256-CCM", "ARIA128-GCM-SHA256", "ARIA256-GCM-SHA384"]},
    "rsa": {f"ECDHE-RSA-{suite}" for suite in ECDHE} | {"ECDHE-ARIA128-GCM-SHA256", "ECDHE-ARIA256-GCM-SHA384", "AES128-GCM-SHA256", "AES256-GCM-SHA384", "AES128-CCM", "AES256-CCM",
        "ARIA128-GCM-SHA256", "ARIA256-GCM-SHA384", "AES128-SHA256", "AES256-SHA256", "AES128-SHA", "AES256-SHA", "CAMELLIA128-SHA256", "CAMELLIA256-SHA256", "CAMELLIA128-SHA", "CAMELLIA256-SHA"},
}
# Tries every suite alone, and then offers all accepted ones with the oldest first and with ChaCha20 first.
SUITE_CLIENT = r"""
import json, socket, ssl, sys, time
address = sys.argv[1]
def context(suites):
    made = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); made.check_hostname = False; made.verify_mode = ssl.CERT_NONE
    made.maximum_version = ssl.TLSVersion.TLSv1_2; made.set_ciphers(suites + ":@SECLEVEL=0"); return made
def chosen(suites, name):
    for _ in range(40):
        try:
            with socket.create_connection((address, 443), 5) as plain, context(suites).wrap_socket(plain, server_hostname=name) as secure: return secure.cipher()[0]
        except (ssl.SSLError, OSError) as error:
            if any(word in str(error) for word in ("HANDSHAKE_FAILURE", "NO_CIPHERS")): return None
            last = error
            time.sleep(0.5)  # The gateway limits new connections of one address; only the alert is an answer about the suite.
    raise SystemExit(f"no answer for {suites}: {last}")
every = [suite["name"] for suite in context("ALL:COMPLEMENTOFALL").get_ciphers() if suite["protocol"] != "TLSv1.3" and not any(kind in suite["name"] for kind in ("PSK", "SRP"))]
found = {}
for label in ("rsa", "ecdsa"):
    name = label + ".compat.test"
    accepted = [suite for suite in every if chosen(suite, name)]
    older = accepted[::-1]
    found[label] = [accepted, chosen(":".join(older), name), chosen(":".join(sorted(older, key=lambda suite: "CHACHA" not in suite)), name)]
print(json.dumps(found))
"""

# In front of the working origin: reads the hello and refuses one that does not fit in a packet, the way some old devices do.
DEVICE = r"""
import asyncio, socket, struct, sys
async def relay(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data); await writer.drain()
    except OSError: pass
    finally: writer.close()
def device(reset):
    async def handle(reader, writer):
        try:
            header = await reader.readexactly(5)
            hello = header + await reader.readexactly(int.from_bytes(header[3:5], "big"))
        except (OSError, asyncio.IncompleteReadError):
            return writer.close()
        print("hello", len(hello), flush=True)
        if len(hello) > ONE_PACKET:
            if reset:
                writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                return writer.transport.abort()
            await asyncio.sleep(30)
            return writer.close()
        upstream, out = await asyncio.open_connection("127.0.0.1", 443)
        out.write(hello)
        await asyncio.gather(relay(reader, out), relay(upstream, writer))
    return handle
async def main():
    await asyncio.start_server(device(False), ["0.0.0.0", "::"], 2096)
    await asyncio.start_server(device(True), ["0.0.0.0", "::"], 8444)
    await asyncio.Event().wait()
asyncio.run(main())
""".replace("ONE_PACKET", str(ONE_PACKET))

# Sends the hello in pieces: as small packets, and as several TLS records.
PIECES = r"""
import json, socket, ssl, sys, time
address, name, how = sys.argv[1:]
context = ssl._create_unverified_context()
incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
session = context.wrap_bio(incoming, outgoing, server_hostname=name)
connection = socket.create_connection((address, 443), timeout=10)
connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
first = True
def flush():
    global first
    data = outgoing.read()
    if data and first:
        first = False
        if how == "records":
            body = data[5:]
            pieces = [data[:3] + len(body[i:i + 300]).to_bytes(2, "big") + body[i:i + 300] for i in range(0, len(body), 300)]
        else:
            pieces = [data[i:i + 300] for i in range(0, len(data), 300)]
        assert len(pieces) > 3, len(data)
        for piece in pieces:
            connection.sendall(piece); time.sleep(0.05)
    elif data:
        connection.sendall(data)
def step(call):
    while True:
        try:
            result = call(); flush(); return result
        except ssl.SSLWantReadError:
            flush()
            data = connection.recv(65536)
            if not data: raise SystemExit("closed during the handshake")
            incoming.write(data)
step(session.do_handshake)
step(lambda: session.write(f"GET /pieces HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n".encode()))
print(session.version(), step(lambda: session.read(4096)).decode().split("\r\n")[0])
"""


def run(*command: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(command)[:300]} failed ({result.returncode}): {result.stderr[-1500:]}")
    return result


def certificate(directory: pathlib.Path, label: str, names: list[str], algorithm: list[str]) -> tuple[str, str]:
    key, crt = directory / f"{label}.key", directory / f"{label}.crt"
    run("openssl", "req", "-x509", "-newkey", *algorithm, "-nodes", "-days", "1", "-subj", f"/CN={names[0]}",
        "-addext", "subjectAltName=" + ",".join("DNS:" + name for name in names), "-keyout", str(key), "-out", str(crt))
    return crt.read_text(), key.read_text()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--edge-image", default="cdnfoundry/edge-runtime:test")
    parser.add_argument("--gateway-image", default="cdnfoundry/edge-gateway:qualification")
    parser.add_argument("--classic", action="append", default=[], choices=("visitors", "origins"), help="set this direction to classic")
    parser.add_argument("--record", type=pathlib.Path, help="write every result as JSON")
    options = parser.parse_args()
    suffix = uuid.uuid4().hex[:8]
    network = f"cdnf-e2e-compat-{suffix}"
    names = {key: f"cdnf-e2e-compat-{key}-{suffix}" for key in ("origin", "device", "cell", "gateway", "client", "small")}
    results: dict[str, str] = {}
    failures: list[str] = []

    def addresses(container: str) -> tuple[str, str]:
        found = json.loads(run("docker", "inspect", container).stdout)[0]["NetworkSettings"]["Networks"][network]
        return found["IPAddress"], found["GlobalIPv6Address"]

    def expect(case: str, actual: str, expected: str) -> None:
        if "visitors" in options.classic and case.startswith("client tls13-hybrid "):
            expected = "refused, 000"  # This client offers nothing else.
        elif {"client": "visitors", "origin": "origins"}.get(case.split(" ")[0]) in options.classic:
            expected = expected.replace("X25519MLKEM768", "X25519")
        results[case] = actual
        if actual != expected:
            failures.append(f"{case}: expected '{expected}', got '{actual}'")

    def request(client: str, address: str, host: str, *arguments: str) -> tuple[str, str]:
        """One request on a new connection: what TLS negotiated, and the status with the body."""
        target = f"[{address}]" if ":" in address else address
        result = run("docker", "exec", names[client], "curl", "-skv", "--max-time", "12", "-w", "\n%{http_code}", "--resolve", f"{host}:443:{target}",
                     *arguments, f"https://{host}/{uuid.uuid4().hex}", check=False)
        line = re.search(r"SSL connection using (\S+) / (\S+) / (\S+) /", result.stderr)
        negotiated = "refused"
        if line:
            group = line[3].removesuffix(",")
            negotiated = f"{line[1]} {'none' if group in ('[blank]', 'UNDEF') else GROUP_NAMES.get(group, group)}"
        body, _, status = result.stdout.rpartition("\n")
        return negotiated, f"{status} {body.strip()}"

    try:
        block = int(suffix[:2], 16)
        for attempt in range(20):
            # One address pool per run, so two runs at the same time do not meet.
            subnet = f"172.29.{(block + attempt) % 256}"
            prefix = f"fd00:cd0f:{suffix[:4]}:{attempt:x}"
            if run("docker", "network", "create", "--ipv6", "--subnet", f"{subnet}.0/24", "--subnet", f"{prefix}::/64", network, check=False).returncode == 0:
                break
        else:
            raise RuntimeError("no free subnet for the test network")
        listeners = (f"{subnet}.10", str(ipaddress.ip_address(f"{prefix}::10")))
        with tempfile.TemporaryDirectory(prefix="cdnf-e2e-compat-") as directory:
            tmp = pathlib.Path(directory)
            tmp.chmod(0o755)
            hosts = {f"{label}.compat.test": label for label in ("rsa", "ecdsa")}
            for name in ORIGINS:
                hosts[f"{name}-v4.compat.test"] = hosts[f"{name}-v6.compat.test"] = "rsa"
            pairs = {
                "rsa": certificate(tmp, "rsa", [host for host, label in hosts.items() if label == "rsa"], ["rsa:2048"]),
                "ecdsa": certificate(tmp, "ecdsa", ["ecdsa.compat.test"], ["ec", "-pkeyopt", "ec_paramgen_curve:prime256v1"]),
            }
            (tmp / "origin.conf").write_text("".join(
                f"server {{ listen {port} ssl; listen [::]:{port} ssl; {settings} ssl_certificate /tls.crt; ssl_certificate_key /tls.key;"
                f" location / {{ return 200 '$ssl_protocol $ssl_curve'; }} }}\n"
                for port, settings, _ in ORIGINS.values() if settings is not None))
            (tmp / "gateway-state").mkdir()
            (tmp / "gateway-state").chmod(0o777)
            (tmp / "gateway").mkdir()
            (tmp / "gateway" / "gateway.json").write_text(json.dumps({
                "schema_version": 1, "revision": 1, "generation_id": "e2e-generation-0000000001",
                "listeners": [f"[{address}]:{port}" if ":" in address else f"{address}:{port}" for address in listeners for port in (80, 443)],
                "routes": [{"address": address, "hostname": host, "http": f"{names['cell']}:8081", "https": f"{names['cell']}:8444"}
                           for address in listeners for host in hosts],
            }))
            for item in tmp.rglob("*"):
                if item.is_file():
                    item.chmod(0o644)

            run("docker", "run", "-d", "--name", names["origin"], "--network", network, "-v", f"{tmp / 'origin.conf'}:/etc/nginx/conf.d/default.conf:ro",
                "-v", f"{tmp / 'rsa.crt'}:/tls.crt:ro", "-v", f"{tmp / 'rsa.key'}:/tls.key:ro", NGINX)
            run("docker", "run", "-d", "--name", names["device"], "--network", f"container:{names['origin']}", PYTHON, "python", "-c", DEVICE)
            origin = addresses(names["origin"])
            served = {}
            for index, host in enumerate(hosts):
                label = host.split(".")[0]
                config = managed_waf.host("off", False, 0, origin[1] if label.endswith("-v6") else origin[0])
                name = label.rsplit("-v", 1)[0] if label not in ("rsa", "ecdsa") else "current"
                config.update({"domain": host, "domain_id": 100 + index, "tls": {"mode": "custom", "certificate_id": hosts[host]}})
                config["origin"].update({"port": ORIGINS[name][0], "scheme": "https", "sni": host, "retry_count": 1, "private_allowlist": ["172.16.0.0/12", "fc00::/7"]})
                config["security"]["limits"]["origin_retry_limit"] = 1
                served[host] = config
            (tmp / "runtime.json").write_text(json.dumps({
                "schema_version": 1, "sequence": 1, "generation_id": "e2e-compat", "hosts": served,
                "certificates": {label: {"id": label, "certificate_pem": pem, "chain_pem": "", "private_key_pem": key, "expires_at": int(time.time()) + 3600,
                                         "names": [host for host, used in hosts.items() if used == label]} for label, (pem, key) in pairs.items()},
            }))
            (tmp / "runtime.json").chmod(0o644)
            run("docker", "run", "-d", "--name", names["cell"], "--network", network, "--add-host", "vector:127.0.0.1",
                "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", "EDGE_STATUS_TOKEN=compatibility", "-e", "EDGE_CELL_NAME=cell-compat",
                *(part for direction in options.classic for part in ("-e", f"EDGE_TLS_{direction.upper()}=classic")),
                "-v", f"{tmp / 'runtime.json'}:/var/lib/cdnfoundry/runtime/active.json:ro",
                "-v", f"{tmp / 'rsa.crt'}:/run/edge/tls.crt:ro", "-v", f"{tmp / 'rsa.key'}:/run/edge/tls.key:ro",
                "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", options.edge_image)
            run("docker", "run", "-d", "--name", names["gateway"], "--network", network, "--ip", listeners[0], "--ip6", listeners[1],
                "--cap-drop", "ALL", "--cap-add", "NET_BIND_SERVICE", "-v", f"{tmp / 'gateway'}:/config:ro", "-v", f"{tmp / 'gateway-state'}:/state",
                "-e", "GATEWAY_CONFIG_FILE=/config/gateway.json", "-e", "GATEWAY_STATE_DIR=/state", "-e", "GATEWAY_METRICS_ADDRESS=127.0.0.1:9105", options.gateway_image)
            run("docker", "run", "-d", "--name", names["client"], "--network", network, "--entrypoint", "sleep", CURL, "600")
            run("docker", "run", "-d", "--name", names["small"], "--network", network, "--user", "0", "--cap-add", "NET_ADMIN", "--entrypoint", "sh", CURL,
                "-c", f"ip link set dev eth0 mtu {SMALL_PACKETS} && exec sleep 600")
            for _ in range(60):
                if run("docker", "inspect", "-f", "{{.State.Running}}", names["gateway"]).stdout.strip() != "true":
                    raise RuntimeError("the gateway stopped")
                if request("client", listeners[0], "rsa.compat.test", "--max-time", "2")[1].startswith("200"):
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError("the gateway and the cell did not start serving")
            assert run("docker", "exec", names["small"], "cat", "/sys/class/net/eth0/mtu").stdout.strip() == str(SMALL_PACKETS)

            work = []
            with concurrent.futures.ThreadPoolExecutor(6) as pool:
                for family, address in (("ipv4", listeners[0]), ("ipv6", listeners[1])):
                    for name, (label, arguments, version, group) in CLIENTS.items():
                        client = "small" if name.endswith("small-packets") else "client"
                        work.append((f"client {name} {family}", f"{version} {group or 'none'}, 200",
                                     pool.submit(lambda c, a, h, o: (lambda r: f"{r[0]}, {r[1].split(' ')[0]}")(request(c, a, h, *o)), client, address, f"{label}.compat.test", arguments)))
                    for name, host, arguments in (("tls11", "rsa.compat.test", ["--tlsv1.0", "--tls-max", "1.1", "--ciphers", "DEFAULT@SECLEVEL=0"]), ("unknown-name", "unknown.compat.test", [])):
                        work.append((f"client {name} {family}", "refused", pool.submit(lambda a, h, o: request("client", a, h, *o)[0], address, host, arguments)))
                    for how in ("packets", "records"):
                        work.append((f"client hello-in-{how} {family}", "TLSv1.3 HTTP/1.1 200 OK",
                                     pool.submit(lambda a, w: run("docker", "run", "--rm", "--network", network, PYTHON, "python", "-c", PIECES, a, "rsa.compat.test", w, check=False).stdout.strip(), address, how)))
                    for name, (_, _, answer) in ORIGINS.items():
                        host = f"{name}-v{family[-1]}.compat.test"
                        # An error carries the edge's own page, so only its status is compared.
                        work.append((f"origin {name} {family}", answer.strip(),
                                     pool.submit(lambda a, h: (lambda found: found if found.startswith("200") else found[:3])(request("client", a, h)[1]), address, host)))
                suites = {family: pool.submit(lambda a: json.loads(run("docker", "run", "--rm", "--network", network, PYTHON, "python", "-c", SUITE_CLIENT, a).stdout), address)
                          for family, address in (("ipv4", listeners[0]), ("ipv6", listeners[1]))}
                for family, found in suites.items():
                    for label, (accepted, older_first, chacha_first) in found.result().items():
                        expect(f"suites {label} {family}", ", ".join(sorted(accepted)), ", ".join(sorted(SUITES[label])))
                        expect(f"suites {label} older-first {family}", older_first, f"ECDHE-{label.upper()}-AES128-GCM-SHA256")
                        expect(f"suites {label} chacha-first {family}", chacha_first, f"ECDHE-{label.upper()}-CHACHA20-POLY1305")
                for case, expected, future in work:
                    expect(case, future.result(), expected)
            hellos = [int(line.split()[1]) for line in run("docker", "logs", names["device"]).stdout.splitlines() if line.startswith("hello")]
            assert hellos and ("origins" in options.classic) == (max(hellos) <= ONE_PACKET), f"the cell did not offer what it should: {hellos}"
            width = max(map(len, results))
            for case, result in results.items():
                print(f"{case:<{width}}  {result}")
            if options.record:
                options.record.write_text(json.dumps(results, indent=2) + "\n")
            if failures:
                raise RuntimeError("\n".join(failures))
    except Exception:
        for key in ("cell", "gateway", "origin", "device"):
            logs = run("docker", "logs", "--tail", "10", names[key], check=False)
            print(f"--- {key} ---\n{logs.stdout[-1000:]}{logs.stderr[-2500:]}")
        raise
    finally:
        run("docker", "rm", "-fv", *names.values(), check=False)
        run("docker", "network", "rm", network, check=False)
    print("e2e tls compatibility passed")


if __name__ == "__main__":
    main()
