#!/usr/bin/env python3
"""HSTS on a real cell: each step, off, a header rule that wins, and plain HTTP that never carries the header.

Domains on one cell, reached over HTTPS and over HTTP. The header is also checked on a cache hit, on a refusal and a redirect that the
edge writes itself, and on a snapshot that says nothing about HSTS, as every domain has after an upgrade.

    python3 tests/e2e/strict_transport.py
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from managed_waf import IMAGE, NETWORK, run  # noqa: E402
from public_response_headers import domain  # noqa: E402
from rate_limit_isolation import address  # noqa: E402
from sni_host_binding import certificate  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
CURL = "curlimages/curl:8.16.0"
HEADER = "strict-transport-security"
ORIGIN_CONF = """server {
    listen 80;
    add_header Cache-Control "public, max-age=60";
    location / { return 200 "ok"; }
    location /own { add_header Strict-Transport-Security "max-age=99"; return 200 "ok"; }
}
"""


def rule(change: dict) -> dict:
    return {"headers": [{"id": "h1", "conditions": [{"field": "path", "operator": "starts_with", "value": "/ruled"}], "action": {"request": [], "response": [change]}}]}


def main() -> None:
    suffix = uuid.uuid4().hex[:8]
    cell, origin = f"cdnf-e2e-hsts-{suffix}", f"cdnf-e2e-hsts-origin-{suffix}"
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-hsts-") as directory:
        tmp = pathlib.Path(directory)
        tmp.chmod(0o755)
        (tmp / "origin.conf").write_text(ORIGIN_CONF)
        (tmp / "origin.conf").chmod(0o644)
        try:
            run("docker", "run", "-d", "--name", origin, "--network", NETWORK, "-v", f"{tmp / 'origin.conf'}:/etc/nginx/conf.d/default.conf:ro", "nginx:1.30.3-alpine")
            block = [{"id": 1, "name": None, "priority": 1, "action": "block", "mode": "enforce", "conditions": [{"field": "path", "operator": "equals", "value": "/blocked"}]}]
            choices: dict[str, dict] = {
                "never": {}, "test": {"hsts": "five_minutes", "hsts_subdomains": False}, "week": {"hsts": "one_week", "hsts_subdomains": True},
                "year": {"hsts": "one_year"}, "off": {"hsts": "off"}, "odd": {"hsts": "two_centuries"}, "wins": {"hsts": "one_year"}, "removes": {"hsts": "one_year"},
            }
            public = {"enabled": True, "prefix": "cdnf-", "pop": "", "diagnostics": False}
            hosts = {}
            for index, (name, settings) in enumerate(choices.items()):
                config = domain(f"{name}.hsts.test", 901 + index, address(origin), public, block)
                config["settings"].update(settings)
                hosts[f"{name}.hsts.test"] = config
            hosts["wins.hsts.test"]["rules"] = rule({"op": "set", "name": "strict-transport-security", "value": "max-age=7"})
            hosts["removes.hsts.test"]["rules"] = rule({"op": "remove", "name": "Strict-Transport-Security"})
            hosts["week.hsts.test"]["rules"] = {"redirects": [{"id": "r1", "conditions": [{"field": "path", "operator": "equals", "value": "/old"}],
                                                              "action": {"target": "url", "url": "https://week.hsts.test/new", "status_code": 301, "preserve_query": False}}]}
            pem, key = certificate(tmp, "wild", ["*.hsts.test"])
            certificates = {"wild": {"id": "wild", "certificate_pem": pem, "chain_pem": "", "private_key_pem": key, "expires_at": int(time.time()) + 3600, "names": ["*.hsts.test"]}}
            for config in hosts.values():
                config["tls"] = {"mode": "custom", "certificate_id": "wild"}
            (tmp / "runtime.json").write_text(json.dumps({"schema_version": 1, "sequence": 9, "generation_id": "e2e-hsts-1", "certificates": certificates, "hosts": hosts}))
            run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=hsts.test", "-keyout", str(tmp / "tls.key"), "-out", str(tmp / "tls.crt"))
            for item in tmp.iterdir():
                item.chmod(0o644)
            mounts = {tmp / "runtime.json": "/var/lib/cdnfoundry/runtime/active.json", ROOT / "docker/openresty/runtime.lua": "/etc/cdnfoundry/runtime.lua",
                      ROOT / "docker/nginx/openresty.conf": "/usr/local/openresty/nginx/conf/nginx.conf", ROOT / "docker/nginx/proxy-cache.conf": "/etc/nginx/proxy-cache.conf",
                      ROOT / "docker/nginx/origin-proxy.conf": "/etc/nginx/origin-proxy.conf", ROOT / "docker/nginx/edge-runtime.conf": "/etc/nginx/conf.d/default.conf",
                      tmp / "tls.crt": "/run/edge/tls.crt", tmp / "tls.key": "/run/edge/tls.key"}
            run("docker", "run", "-d", "--name", cell, "--network", NETWORK, "--add-host", "vector:127.0.0.1", "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json",
                "-e", "EDGE_STATUS_TOKEN=e2e", *[part for source, target in mounts.items() for part in ("-v", f"{source}:{target}:ro")],
                "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", IMAGE)

            def ask(name: str, path: str = "/", scheme: str = "https") -> tuple[str, list[str]]:
                port = 8443 if scheme == "https" else 8080
                out = run("docker", "run", "--rm", "--network", f"container:{cell}", CURL, "-sk", "-D", "-", "-o", "/dev/null", "--max-time", "10",
                          "--resolve", f"{name}.hsts.test:{port}:127.0.0.1", f"{scheme}://{name}.hsts.test:{port}{path}", check=False).stdout
                lines = out.replace("\r", "").splitlines()
                return (lines[0].split()[1] if lines else ""), [line.split(":", 1)[1].strip() for line in lines if line.lower().startswith(HEADER + ":")]

            deadline = time.monotonic() + 60
            while ask("never")[0] != "200":
                assert time.monotonic() < deadline, run("docker", "logs", cell, check=False).stderr[-2000:]
                time.sleep(1)

            expected = {
                ("never", "/"): [], ("odd", "/"): [], ("never", "/own"): ["max-age=99"],
                ("test", "/"): ["max-age=300"], ("week", "/"): ["max-age=604800; includeSubDomains"], ("year", "/"): ["max-age=31536000"],
                ("year", "/own"): ["max-age=31536000"], ("off", "/"): ["max-age=0"], ("off", "/own"): ["max-age=99"],
                ("wins", "/ruled"): ["max-age=7"], ("wins", "/"): ["max-age=31536000"], ("removes", "/ruled"): [],
            }
            for (name, path), value in expected.items():
                for attempt in ("first answer", "cached answer"):
                    status, sent = ask(name, path)
                    assert status == "200" and sent == value, (name, path, attempt, status, sent, value)
            for name, path, status, value in (("year", "/blocked", "403", ["max-age=31536000"]), ("week", "/old", "301", ["max-age=604800; includeSubDomains"]),
                                              ("off", "/blocked", "403", ["max-age=0"]), ("wins", "/blocked", "403", []), ("never", "/blocked", "403", [])):
                assert ask(name, path) == (status, value), (name, path, ask(name, path))
            for name, path in (("year", "/"), ("week", "/"), ("off", "/"), ("year", "/blocked")):
                assert ask(name, path, "http")[1] == [], f"plain HTTP carried the header: {name} {path}"
            logs = run("docker", "logs", cell, check=False)
            broken = [line for line in (logs.stdout + logs.stderr).splitlines() if "attempt to" in line]
            assert broken == [], broken[:3]
        finally:
            run("docker", "rm", "-f", cell, origin, check=False)
    print("strict_transport=passed")


if __name__ == "__main__":
    main()
