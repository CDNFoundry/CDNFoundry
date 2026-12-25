#!/usr/bin/env python3
"""Proxied wildcard names on a real gateway and a real cell, over IPv4 and IPv6.

The gateway is built from the checkout, the cell mounts the checkout's runtime and configuration files over
CDNF_RUNTIME_IMAGE, and the runtime document has the shape the edge agent compiles. It covers routing, exact name
precedence, the one-label reach, certificate selection, the origin's Host and SNI, the cache key and URL purge,
and what a flood of invented hostnames leaves behind. CDNF_RUNTIME_STORE=1 makes the cell read the hostnames from the
runtime store that the edge agent image builds.
"""

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import zlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
from runtime_store_support import RUNTIME_IMAGE, prepare, publish_runtime, store_mount  # noqa: E402

GO_IMAGE = os.environ.get("CDNF_GO_IMAGE", "golang:1.26.12")
CURL_IMAGE = "curlimages/curl:8.16.0"
NGINX_IMAGE = "nginx:1.30.3-alpine"
PREFIX = "cdnf-wildcard-e2e"
NETWORK, CELL, GATEWAY, ORIGIN, CLIENT = (f"{PREFIX}-{name}" for name in ("net", "cell", "gateway", "origin", "client"))
SUBNET4, SUBNET6 = "172.30.233.0/24", "fd00:cd4f:233::/64"
GATEWAY4, GATEWAY6 = "172.30.233.10", "fd00:cd4f:233::10"
CELL4 = "172.30.233.20"
ORIGIN4 = "172.30.233.30"
TOKEN = "wildcard-test-token"
WILDCARD = "*.example.test"


def run(*args: str, check: bool = True, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, cwd=ROOT, check=False, text=True, capture_output=True, input=stdin)
    if check and result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(args)}\n{result.stdout}\n{result.stderr}")
    return result


def cleanup() -> None:
    for container in (CLIENT, GATEWAY, CELL, ORIGIN):
        run("docker", "rm", "-f", "-v", container, check=False)
    run("docker", "network", "rm", NETWORK, check=False)


def certificate(directory: pathlib.Path, name: str, names: list[str]) -> tuple[str, str]:
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}",
        "-addext", "subjectAltName=" + ",".join(f"DNS:{value}" for value in names),
        "-keyout", str(directory / f"{name}.key"), "-out", str(directory / f"{name}.csr"))
    run("openssl", "x509", "-req", "-in", str(directory / f"{name}.csr"), "-CA", str(directory / "ca.crt"),
        "-CAkey", str(directory / "ca.key"), "-CAcreateserial", "-days", "1", "-copy_extensions", "copy",
        "-out", str(directory / f"{name}.crt"))
    for suffix in ("key", "crt"):
        (directory / f"{name}.{suffix}").chmod(0o644)
    return (directory / f"{name}.crt").read_text(), (directory / f"{name}.key").read_text()


def host(domain: str, domain_id: int, host_header: str, certificate_id: str, scheme: str = "http", **extra) -> dict:
    return {"domain": domain, "domain_id": domain_id, "revision": 1, "settings": {"enabled": True},
            "tls": {"mode": "custom", "certificate_id": certificate_id},
            "cache": {"enabled": True, "edge_ttl_seconds": 3600, "browser_ttl_seconds": 300, "maximum_object_bytes": 104857600,
                      "respect_origin_headers": True, "include_query_string": True, "ignore_cookie_names": [],
                      "stale_if_error_seconds": 0, "epoch": 1, "development_mode_until": None},
            "origin": {"host": ORIGIN4, "port": 443 if scheme == "https" else 80, "scheme": scheme, "host_header": host_header,
                       "sni": host_header if scheme == "https" else None, "verify_tls": scheme == "https",
                       "connect_timeout_ms": 1000, "response_timeout_ms": 5000, "retry_count": 0, "websocket": False,
                       "health_check": None, "private_allowlist": ["172.16.0.0/12"], "blocked_networks": [], "blocked_addresses": []},
            **extra}


def curl(*args: str) -> subprocess.CompletedProcess[str]:
    return run("docker", "exec", CLIENT, "curl", "-sS", "--max-time", "10", "--cacert", "/tls/ca.crt", *args, check=False)


def get(name: str, address: str, scheme: str = "https", path: str = "/") -> tuple[int, str, str]:
    """One request through the gateway. Returns the status (0 when the connection was refused), headers and body."""
    pinned = f"[{address}]" if ":" in address else address
    result = curl("-i", "--resolve", f"{name}:{443 if scheme == 'https' else 80}:{pinned}", f"{scheme}://{name}{path}")
    if not result.stdout.startswith("HTTP/"):
        return 0, "", result.stderr
    head, _, body = result.stdout.partition("\n\n")
    return int(head.split()[1]), head, body


def control(payload: dict) -> dict:
    response = run("docker", "exec", CELL, "wget", "-q", "-O-", f"--header=X-Edge-Status-Token: {TOKEN}",
                   "--header=Content-Type: application/json", f"--post-data={json.dumps(payload, separators=(',', ':'))}",
                   "http://127.0.0.1:9080/control")
    time.sleep(0.7)
    return json.loads(response.stdout)["data"]


def status_endpoint(path: str) -> str:
    return run("docker", "exec", CELL, "wget", "-q", "-O-", f"--header=X-Edge-Status-Token: {TOKEN}",
               f"http://127.0.0.1:9080{path}").stdout


def access_rows() -> list[dict]:
    logs = run("docker", "logs", CELL)
    rows = []
    for line in (logs.stdout + logs.stderr).splitlines():
        start = line.find('{"occurred_at"')
        if start >= 0:
            rows.append(json.loads(line[start:]))
    return rows


def main() -> None:
    cleanup()
    with tempfile.TemporaryDirectory(prefix="cdnf-wildcard-") as temporary:
        directory = pathlib.Path(temporary)
        directory.chmod(0o755)
        run("docker", "run", "--rm", "--memory", "2g", "-e", "CGO_ENABLED=0", "-e", "GOFLAGS=-buildvcs=false",
            "-v", f"{ROOT / 'edge-gateway'}:/src:ro", "-v", "/root/go/pkg/mod:/go/pkg/mod", "-v", f"{directory}:/out",
            "-w", "/src", GO_IMAGE, "go", "build", "-o", "/out/edge-gateway", ".")
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=CDNFoundry Test CA",
            "-keyout", str(directory / "ca.key"), "-out", str(directory / "ca.crt"))
        (directory / "ca.crt").chmod(0o644)
        certificates = {
            "wildcard": (certificate(directory, "wildcard", [WILDCARD]), [WILDCARD]),
            "exact": (certificate(directory, "exact", ["api.example.test"]), ["api.example.test"]),
        }
        certificate(directory, "origin", [WILDCARD, "api.example.test", "*.secure.test"])
        certificates["secure"] = (certificate(directory, "secure", ["*.secure.test"]), ["*.secure.test"])
        (directory / "origin.conf").write_text(
            "server { listen 80; listen 443 ssl; ssl_certificate /tls/origin.crt; ssl_certificate_key /tls/origin.key;\n"
            "  location / { add_header Cache-Control 'public, max-age=600'; add_header X-Origin-Host $host always;\n"
            "    add_header X-Origin-Sni $ssl_server_name always; return 200 \"$host $request_uri $msec\\n\"; } }\n")
        hosts = {
            WILDCARD: host("example.test", 8801, WILDCARD, "wildcard", wildcard_excluded=["sub.example.test"]),
            "api.example.test": host("example.test", 8801, "exact-origin.test", "exact"),
            "*.secure.test": host("secure.test", 8802, "*.secure.test", "secure", scheme="https"),
            "*.limited.test": host("limited.test", 8803, "limited-origin.test", "wildcard",
                                   security={"limits": {"requests_per_second": 5, "request_burst": 5}}),
        }
        document = {"schema_version": 1, "sequence": 1, "generation_id": "wildcard-generation-1", "hosts": hosts,
                    "certificates": {key: {"id": key, "certificate_pem": pair[0], "chain_pem": "", "private_key_pem": pair[1],
                                           "expires_at": int(time.time()) + 3600, "names": names}
                                     for key, (pair, names) in certificates.items()}}
        prepare(directory)
        publish_runtime(directory, "active", json.dumps(document))
        (directory / "gateway.json").write_text(json.dumps({
            "schema_version": 1, "revision": 1, "generation_id": "wildcard-gateway-0000000001",
            "listeners": [f"{GATEWAY4}:80", f"{GATEWAY4}:443", f"[{GATEWAY6}]:80", f"[{GATEWAY6}]:443"],
            "routes": [{"address": address, "hostname": name, "http": f"{CELL4}:8081", "https": f"{CELL4}:8444",
                        "tls_handshakes_per_second": 1000}
                       for address in (GATEWAY4, GATEWAY6) for name in hosts],
        }))
        for path in ("gateway.json", "origin.conf"):
            (directory / path).chmod(0o644)

        try:
            run("docker", "network", "create", "--ipv6", "--subnet", SUBNET4, "--subnet", SUBNET6, NETWORK)
            run("docker", "run", "-d", "--name", ORIGIN, "--memory", "128m", "--network", NETWORK, "--ip", ORIGIN4,
                "-v", f"{directory / 'origin.conf'}:/etc/nginx/conf.d/default.conf:ro", "-v", f"{directory}:/tls:ro", NGINX_IMAGE)
            mounts = ["-v", f"{ROOT / 'docker/nginx/openresty.conf'}:/usr/local/openresty/nginx/conf/nginx.conf:ro",
                      "-v", f"{ROOT / 'docker/nginx/edge-runtime.conf'}:/etc/nginx/conf.d/default.conf:ro"]
            for name in ("proxy-cache.conf", "cache-upstream.conf", "origin-proxy.conf"):
                mounts += ["-v", f"{ROOT / 'docker/nginx' / name}:/etc/nginx/{name}:ro"]
            for module in sorted((ROOT / "docker/openresty").glob("*.lua")):
                mounts += ["-v", f"{module}:/etc/cdnfoundry/{module.name}:ro"]
            run("docker", "run", "-d", "--name", CELL, "--memory", "1g", "--network", NETWORK, "--ip", CELL4,
                "--add-host", "vector:127.0.0.1", "--tmpfs", "/var/cache/nginx:rw,size=128m,mode=1777",
                "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", f"EDGE_STATUS_TOKEN={TOKEN}",
                "-e", "EDGE_ACCESS_LOG_STDOUT=true", *mounts,
                "-v", f"{directory / 'ca.crt'}:/etc/ssl/certs/ca-certificates.crt:ro",
                "-v", f"{directory / 'exact.crt'}:/run/edge/tls.crt:ro", "-v", f"{directory / 'exact.key'}:/run/edge/tls.key:ro",
                "-v", f"{directory}:/var/lib/cdnfoundry/runtime:ro", *store_mount(directory), RUNTIME_IMAGE)
            run("docker", "run", "-d", "--name", GATEWAY, "--memory", "256m", "--network", NETWORK, "--ip", GATEWAY4, "--ip6", GATEWAY6,
                "-v", f"{directory}:/gateway:ro", "--tmpfs", "/state", "-e", "GATEWAY_CONFIG_FILE=/gateway/gateway.json",
                "-e", "GATEWAY_STATE_DIR=/state", "--entrypoint", "/gateway/edge-gateway", NGINX_IMAGE)
            run("docker", "run", "-d", "--name", CLIENT, "--memory", "128m", "--network", NETWORK, "-v", f"{directory}:/tls:ro",
                "--entrypoint", "sleep", CURL_IMAGE, "600")
            run("docker", "exec", CELL, "openresty", "-t")
            for _ in range(60):
                if get("www.example.test", GATEWAY4, "http")[0] == 200:
                    break
                time.sleep(0.5)

            for family, address in (("ipv4", GATEWAY4), ("ipv6", GATEWAY6)):
                for scheme in ("http", "https"):
                    status, _, body = get(f"{family}-{scheme}.example.test", address, scheme)
                    assert status == 200 and body.startswith(f"{family}-{scheme}.example.test "), (family, scheme, status, body)
                    status, _, body = get("api.example.test", address, scheme)
                    assert status == 200 and body.startswith("exact-origin.test "), ("an exact name wins", status, body)
                    for name in ("a.b.example.test", "example.test", "sub.example.test"):
                        status = get(name, address, scheme)[0]
                        assert status in ((0, 421) if scheme == "https" else (421,)), (name, scheme, status)

            # Certificate selection: the wildcard certificate for an invented name, the exact one for the exact name.
            for name, subject in (("cert.example.test", "CN=wildcard"), ("api.example.test", "CN=exact")):
                verbose = curl("-v", "-o", "/dev/null", "--resolve", f"{name}:443:{GATEWAY4}", f"https://{name}/").stderr
                assert re.search(rf"subject: {subject}\b", verbose), (name, verbose)
            # Another SNI than the Host is allowed only within the certificate.
            mismatched = curl("-o", "/dev/null", "-w", "%{http_code}", "--resolve", f"one.example.test:443:{GATEWAY4}",
                              "-H", "Host: tenant.secure.test", "https://one.example.test/").stdout
            assert mismatched == "421", mismatched

            status, head, _ = get("tenant.secure.test", GATEWAY4)
            assert status == 200 and "x-origin-sni: tenant.secure.test" in head.lower() and "x-origin-host: tenant.secure.test" in head.lower(), (status, head)

            # The cache is keyed on the requested name, and a URL purge of one name leaves the others.
            first = {name: get(f"{name}.example.test", GATEWAY4, path="/page")[2] for name in ("alpha", "beta")}
            assert first["alpha"].startswith("alpha.") and first["beta"].startswith("beta."), first
            for name in first:
                status, head, body = get(f"{name}.example.test", GATEWAY4, path="/page")
                assert "x-cdnf-cache: hit" in head.lower() and body == first[name], (name, head)
            control({"task_id": "purge-alpha", "action": "cache_purge", "domain": "example.test", "type": "urls", "cache_epoch": 1,
                     "cache_keys": ["https|alpha.example.test|/page"], "purge_id": zlib.crc32(b"purge-alpha")})
            status, head, body = get("alpha.example.test", GATEWAY4, path="/page")
            assert status == 200 and "x-cdnf-cache: hit" not in head.lower() and body != first["alpha"], (head, body)
            status, head, body = get("beta.example.test", GATEWAY4, path="/page")
            assert "x-cdnf-cache: hit" in head.lower() and body == first["beta"], (head, body)

            # A flood of invented names: each is answered, one client's allowance covers them all, and nothing per name is kept.
            flood = curl("-Z", "--parallel-max", "40", "--resolve", f"*:80:{GATEWAY4}", "-o", "/dev/null", "-w", "%{http_code}\n", "http://flood[1-400].example.test/").stdout.split()
            # The cell's own limiter for one client (100 a second, burst 200) answers 503 across all the names.
            assert len(flood) == 400 and set(flood) <= {"200", "503"} and flood.count("200") > 50 and "503" in flood, {code: flood.count(code) for code in set(flood)}
            time.sleep(3)
            limited = curl("--resolve", f"*:80:{GATEWAY4}", "-o", "/dev/null", "-w", "%{http_code}\n", "http://shop[1-60].limited.test/").stdout.split()
            assert len(limited) == 60 and limited.count("429") > 30, {code: limited.count(code) for code in set(limited)}
            time.sleep(2)
            for path in ("/usage", "/health-state", "/passive-failures"):
                body = status_endpoint(path)
                assert "flood" not in body and "shop" not in body, (path, body[:2000])

            rows = access_rows()
            flooded = [row for row in rows if row["requested_hostname"].startswith("flood")]
            assert len(flooded) >= 400 and {row["hostname"] for row in flooded} == {WILDCARD}, (len(flooded), {row["hostname"] for row in flooded})
            exact = [row for row in rows if row["hostname"] == "api.example.test"]
            assert exact and all(row["requested_hostname"] == "" for row in exact), exact[:2]
        except BaseException:
            for container in (CELL, GATEWAY):
                logs = run("docker", "logs", "--tail", "30", container, check=False)
                print(f"--- {container} ---\n{(logs.stdout + logs.stderr)[-4000:]}")
            raise
        finally:
            cleanup()
    print("proxied wildcard gateway and cell qualification passed over IPv4 and IPv6")


if __name__ == "__main__":
    main()
