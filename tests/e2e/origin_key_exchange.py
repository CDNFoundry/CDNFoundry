#!/usr/bin/env python3
"""An origin that cannot take the hybrid key exchange keeps working, and every other origin sees exactly what it saw before.

A device in front of a real origin reads each TLS hello, so the number of connections and their size are counted, not assumed:

- an origin that drops or resets a large hello answers the same request with the classic key exchange, also a POST, which arrives once;
- it is then remembered, so the next request connects once; without an allowed retry the second request works;
- a healthy origin gets one connection, one with a wrong certificate gets one and is refused, and one that is down costs no extra time;
- a verified origin is still verified: the right certificate is accepted, a wrong name and an unknown issuer are not;
- an origin set to classic by hand, and a cell with EDGE_TLS_ORIGINS=classic, never send the large hello;
- a full list of remembered origins takes the next one and forgets the oldest.

    python3 tests/e2e/origin_key_exchange.py [--edge-image IMAGE]
"""
from __future__ import annotations

import argparse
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
# port: what the device does with a hello that does not fit in one packet.
DEVICE = r"""
import asyncio, socket, struct
async def relay(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data); await writer.drain()
    except OSError: pass
    finally: writer.close()
def device(port, behaviour):
    async def handle(reader, writer):
        try:
            header = await reader.readexactly(5)
            hello = header + await reader.readexactly(int.from_bytes(header[3:5], "big"))
        except (OSError, asyncio.IncompleteReadError):
            return writer.close()
        large = len(hello) > 1400
        print("hello", port, "large" if large else "small", flush=True)
        if large and behaviour == "reset":
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return writer.transport.abort()
        if large and behaviour == "drop":
            await asyncio.sleep(20)
            return writer.close()
        upstream, out = await asyncio.open_connection("127.0.0.1", 443)
        out.write(hello)
        await asyncio.gather(relay(reader, out), relay(upstream, writer))
    return handle
async def main():
    for port, behaviour in ((8443, "pass"), (2096, "drop"), (8444, "reset"), (2087, "drop"), (9443, "pass"), (2053, "drop"), (8888, "pass")):
        await asyncio.start_server(device(port, behaviour), "0.0.0.0", port)
    await asyncio.Event().wait()
asyncio.run(main())
"""
# host: (port, retries, verified, a key exchange chosen by hand)
ORIGINS = {
    "healthy": (8443, 1, False, None), "drops": (2096, 1, False, None), "resets": (8444, 1, False, None), "no-retry": (2087, 0, False, None),
    "verified": (8443, 1, True, None), "wrong-name": (9443, 1, True, None), "unknown-issuer": (8888, 1, True, None), "by-hand": (2053, 0, False, "classic"), "down": (2083, 1, False, None), "silent": (443, 1, False, None),
}


def run(*command: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, text=True, capture_output=True, timeout=120)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(command)[:300]} failed ({result.returncode}): {result.stderr[-1500:]}")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--edge-image", default="cdnfoundry/edge-runtime:test")
    options = parser.parse_args()
    suffix = uuid.uuid4().hex[:8]
    network = f"cdnf-e2e-kex-{suffix}"
    names = {key: f"cdnf-e2e-kex-{key}-{suffix}" for key in ("origin", "device", "cell", "classic", "client")}

    def address(container: str) -> str:
        return json.loads(run("docker", "inspect", container).stdout)[0]["NetworkSettings"]["Networks"][network]["IPAddress"]

    def request(host: str, *arguments: str, cell: str = "cell") -> tuple[str, str, float]:
        out = run("docker", "exec", names["client"], "curl", "-sS", "--max-time", "15", "-w", "\n%{http_code} %{time_total}", "-H", f"Host: {host}.kex.test", *arguments,
                  f"http://{names[cell]}:8080/{uuid.uuid4().hex}", check=False).stdout
        body, _, last = out.rpartition("\n")
        status, seconds = last.split()
        return status, body.strip(), float(seconds)

    def hellos(port: int) -> list[str]:
        return [line.split()[2] for line in run("docker", "logs", names["device"]).stdout.splitlines() if line.startswith(f"hello {port} ")]

    def expect(what: str, actual: object, wanted: object) -> None:
        print(f"{what}: {actual}")
        if actual != wanted:
            raise AssertionError(f"{what}: expected {wanted}, got {actual}")

    try:
        run("docker", "network", "create", network)
        with tempfile.TemporaryDirectory(prefix="cdnf-e2e-kex-") as directory:
            tmp = pathlib.Path(directory)
            tmp.chmod(0o755)
            for file, name in (("tls", "origin.kex.test"), ("unknown", "unknown.kex.test")):
                run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", f"/CN={name}", "-addext", f"subjectAltName=DNS:{name}",
                    "-keyout", str(tmp / f"{file}.key"), "-out", str(tmp / f"{file}.crt"))
            (tmp / "origin.conf").write_text("log_format body '$request_method $uri $request_body';\n" + "".join(
                f"server {{ listen 443 ssl; server_name {name}; ssl_certificate /{file}.crt; ssl_certificate_key /{file}.key; access_log /dev/stdout body;"
                " location / { proxy_pass http://127.0.0.1:81; } }\n" for file, name in (("tls", "origin.kex.test"), ("unknown", "unknown.kex.test")))
                + "server { listen 81; access_log off; location / { return 200 'ok'; } }\n")
            for item in tmp.iterdir():
                item.chmod(0o644)
            run("docker", "run", "-d", "--name", names["origin"], "--network", network, "-v", f"{tmp / 'origin.conf'}:/etc/nginx/conf.d/default.conf:ro",
                *(part for file in ("tls.crt", "tls.key", "unknown.crt", "unknown.key") for part in ("-v", f"{tmp / file}:/{file}:ro")), NGINX)
            run("docker", "run", "-d", "--name", names["device"], "--network", f"container:{names['origin']}", PYTHON, "python", "-c", DEVICE)
            origin = address(names["origin"])
            silent = origin.rsplit(".", 1)[0] + ".250"
            hosts = {}
            for index, (name, (port, retries, verified, key_exchange)) in enumerate(ORIGINS.items()):
                config = managed_waf.host("off", False, 0, silent if name == "silent" else origin)
                config.update({"domain": f"{name}.kex.test", "domain_id": 500 + index})
                config["security"]["limits"].update({"origin_retry_limit": retries, "origin_failure_threshold": 100})
                config["origin"].update({"port": port, "scheme": "https", "sni": {"wrong-name": "other.kex.test", "unknown-issuer": "unknown.kex.test"}.get(name, "origin.kex.test"), "host_header": "origin.kex.test", "retry_count": retries, "verify_tls": verified,
                                         "private_allowlist": ["172.16.0.0/12", "192.168.0.0/16", "10.0.0.0/8"], **({"key_exchange": key_exchange} if key_exchange else {})})
                hosts[f"{name}.kex.test"] = config
            (tmp / "runtime.json").write_text(json.dumps({"schema_version": 1, "sequence": 1, "generation_id": "e2e-kex", "hosts": hosts, "certificates": {}}))
            (tmp / "runtime.json").chmod(0o644)
            for key, extra in (("cell", []), ("classic", ["-e", "EDGE_TLS_ORIGINS=classic"])):
                run("docker", "run", "-d", "--name", names[key], "--network", network, "--add-host", "vector:127.0.0.1", "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json",
                    "-e", "EDGE_STATUS_TOKEN=key-exchange", "-e", "EDGE_CELL_NAME=cell-kex", *extra, "-v", f"{tmp / 'runtime.json'}:/var/lib/cdnfoundry/runtime/active.json:ro",
                    "-v", f"{tmp / 'tls.crt'}:/etc/ssl/certs/ca-certificates.crt:ro", "-v", f"{tmp / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{tmp / 'tls.key'}:/run/edge/tls.key:ro", "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", options.edge_image)
            run("docker", "run", "-d", "--name", names["client"], "--network", network, "--entrypoint", "sleep", CURL, "600")
            for cell, probe in (("cell", "healthy"), ("classic", "by-hand")):
                for _ in range(60):
                    if request(probe, "--max-time", "2", cell=cell)[0] == "200":
                        break
                    time.sleep(0.5)
                else:
                    raise RuntimeError(f"{cell} did not start serving: {run('docker', 'logs', names[cell], check=False).stderr[-2000:]}")

            expect("a healthy origin: connections for the first request", hellos(8443), ["large"])

            expect("drops a large hello: POST", request("drops", "-d", "body-of-drops")[:2], ("200", "ok"))
            expect("drops a large hello: connections of the request", hellos(2096)[:2], ["large", "small"])
            time.sleep(2)  # The check after the request has to run into its timeout.
            expect("the POST reached the origin", [line for line in run("docker", "logs", names["origin"]).stdout.splitlines() if "body-of-drops" in line].__len__(), 1)
            before = len(hellos(2096))
            status, _, seconds = request("drops")
            expect("drops a large hello: the next request", status, "200")
            # The classic connection is kept open, so the next request needs none or a small one.
            expect("the next request sends no large hello", "large" in hellos(2096)[before:], False)
            assert seconds < 0.4, f"the next request waited {seconds} s"
            expect("resets a large hello", request("resets")[0], "200")

            expect("no retry allowed: the first request", request("no-retry")[0], "504")
            time.sleep(2)
            expect("no retry allowed: the second request", request("no-retry")[0], "200")

            expect("the right certificate", request("verified")[0], "200")
            expect("a certificate for another name", request("wrong-name")[0], "502")
            expect("a certificate of an unknown issuer", request("unknown-issuer")[0], "502")
            time.sleep(1)
            expect("connections for a wrong certificate", hellos(9443) + hellos(8888), ["large", "large"])

            status, _, seconds = request("down")
            expect("nothing listens", status, "502")
            assert seconds < 0.4, f"an origin that refuses connections took {seconds} s"
            status, _, seconds = request("silent")
            expect("no answer at all", status[0], "5")
            # Two attempts of 500 ms each, as the origin allows.
            assert seconds < 1.5, f"an origin that does not answer took {seconds} s"

            expect("set to classic by hand", (request("by-hand")[0], set(hellos(2053))), ("200", {"small"}))
            before = len(hellos(8443))
            expect("a classic cell", request("healthy", cell="classic")[0], "200")
            expect("a classic cell sends the small hello", hellos(8443)[before:], ["small"])
            expect("the healthy origin again", request("healthy")[0], "200")

            filled = ("events {} http { lua_shared_dict known 1m; init_by_lua_block { local known = ngx.shared.known "
                      "for i = 1, 50000 do if not known:set('192.0.2.1:443 host-' .. i, 1, 3600) then os.exit(1) end end "
                      "os.exit(known:get('192.0.2.1:443 host-1') == nil and known:get('192.0.2.1:443 host-50000') == 1 and 0 or 2) } }")
            full = run("docker", "exec", names["cell"], "sh", "-c", f'echo "{filled}" > /tmp/full.conf && /usr/local/openresty/bin/openresty -t -c /tmp/full.conf', check=False)
            expect("a full list forgets the oldest and keeps the newest", full.returncode, 0)

            log = run("docker", "logs", names["cell"]).stderr
            assert not re.search(r"\[(error|alert|crit)\].*lua", log), log[-3000:]
    except Exception:
        for key in ("cell", "device"):
            logs = run("docker", "logs", "--tail", "40", names[key], check=False)
            print(f"--- {key} ---\n{logs.stdout[-1000:]}{logs.stderr[-4000:]}")
        raise
    finally:
        run("docker", "rm", "-fv", *names.values(), check=False)
        run("docker", "network", "rm", network, check=False)
    print("origin_key_exchange=passed")


if __name__ == "__main__":
    main()
