#!/usr/bin/env python3
"""The edge API (edge-control) with the hybrid key exchange and with the classic one, in the image and the limits of production.

Fleet starts the container with another main configuration file when `key-exchange set internal classic` is chosen, so the
test uses Fleet's own command. Each container must become healthy, give the expected group to clients that offer the hybrid
one, X25519, or both, refuse a hybrid-only client when it is classic, and still tell a known client certificate from none.

Usage: python3 tests/e2e/edge_control_key_exchange.py [EDGE_CONTROL_IMAGE]
CDNF_TLS_CLIENT_IMAGE is an image with OpenSSL 3.5 or later in /usr/local/openresty/openssl3 (the edge runtime image).
"""

from __future__ import annotations

import os
import pathlib
import secrets
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from cdnfoundry_fleet.key_exchange import EDGE_CONTROL_COMMAND  # noqa: E402

IMAGE = sys.argv[1] if len(sys.argv) > 1 else "cdnfoundry/edge-control:test"
CLIENT = os.environ.get("CDNF_TLS_CLIENT_IMAGE", "cdnfoundry/edge-runtime:test")
OPENSSL = "/usr/local/openresty/openssl3/bin/openssl"
RUN = f"cdnf-e2e-edge-control-{secrets.token_hex(3)}"
HYBRID, CLASSIC = "X25519MLKEM768", "X25519"


def run(*command: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, text=True, capture_output=True, timeout=60, check=False, stdin=subprocess.DEVNULL)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(command)}\n{result.stdout}\n{result.stderr}")
    return result


def certificates(directory: pathlib.Path) -> None:
    def openssl(*arguments: str) -> None:
        run("openssl", *arguments)

    for name, subject in (("server", "/CN=edge-control.test"), ("ca", "/CN=edge identity")):
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", subject,
                "-keyout", str(directory / f"{name}.key"), "-out", str(directory / f"{name}.crt"))
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=edge-1", "-keyout", str(directory / "edge.key"),
            "-out", str(directory / "edge.csr"))
    openssl("x509", "-req", "-in", str(directory / "edge.csr"), "-CA", str(directory / "ca.crt"), "-CAkey", str(directory / "ca.key"),
            "-CAcreateserial", "-days", "2", "-out", str(directory / "edge.crt"))
    (directory / "proxy-secret.conf").write_text("fastcgi_param HTTP_X_EDGE_PROXY_SECRET test;\n")
    for path in directory.iterdir():
        path.chmod(0o644)
    directory.chmod(0o755)


def group(address: str, offered: str) -> str:
    """The group of a handshake, or an empty text when the server refused it."""
    output = run("docker", "run", "--rm", "--network", RUN, "--entrypoint", OPENSSL, CLIENT, "s_client", "-connect", f"{address}:8443",
                 "-groups", offered, check=False).stdout
    for name in (HYBRID, CLASSIC):
        if f"Negotiated TLS1.3 group: {name}\n" in output or f"Peer Temp Key: {name}," in output:
            return name
    return ""


def mtls(directory: pathlib.Path, address: str, *certificate: str) -> str:
    return run("docker", "run", "--rm", "--network", RUN, "-v", f"{directory}:/keys:ro", "--entrypoint", "curl", IMAGE, "-sk", "-o", "/dev/null",
               "-w", "%{http_code}", *certificate, f"https://{address}:8443/mtls-health").stdout


def check(directory: pathlib.Path, name: str, command: list[str], expected: dict[str, str]) -> None:
    container = f"{RUN}-{name}"
    mounts = {"server.crt": "edge-control-server.crt", "server.key": "edge-control-server.key", "ca.crt": "edge-identity-ca.crt",
              "proxy-secret.conf": "edge-proxy-secret.conf"}
    run("docker", "run", "-d", "--name", container, "--network", RUN, "--read-only", "--tmpfs", "/var/cache/nginx", "--tmpfs", "/var/run",
        "--cap-drop", "ALL", *(item for cap in ("CHOWN", "DAC_OVERRIDE", "SETGID", "SETUID") for item in ("--cap-add", cap)),
        "--security-opt", "no-new-privileges",
        *(item for source, target in mounts.items() for item in ("-v", f"{directory / source}:/run/secrets/{target}:ro")), IMAGE, *command)
    for _ in range(20):
        health = run("docker", "exec", container, "wget", "--no-check-certificate", "-qO-", "https://127.0.0.1:8443/healthz", check=False)
        if health.stdout == "ok\n":
            break
        time.sleep(0.5)
    else:
        raise AssertionError(f"{name} did not become healthy:\n{run('docker', 'logs', container, check=False).stderr[-2000:]}")
    address = run("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", container).stdout.strip()
    for offered, wanted in expected.items():
        found = group(address, offered)
        assert found == wanted, f"{name}: a client that offers {offered} got {found or 'no connection'}, expected {wanted or 'no connection'}"
    assert mtls(directory, address) == "401", f"{name}: a client without a certificate was not refused"
    assert mtls(directory, address, "--cert", "/keys/edge.crt", "--key", "/keys/edge.key") == "200", f"{name}: an edge certificate was refused"
    print(f"PASS {name}: healthy, {', '.join(f'{offered} gives {wanted or 'no connection'}' for offered, wanted in expected.items())}, edge certificates checked")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cdnf-edge-control-") as temporary:
        directory = pathlib.Path(temporary)
        certificates(directory)
        run("docker", "network", "create", RUN)
        try:
            check(directory, "auto", [], {HYBRID: HYBRID, CLASSIC: CLASSIC, f"{HYBRID}:{CLASSIC}": HYBRID})
            check(directory, "classic", EDGE_CONTROL_COMMAND, {HYBRID: "", CLASSIC: CLASSIC, f"{HYBRID}:{CLASSIC}": CLASSIC})
        finally:
            for name in ("auto", "classic"):
                run("docker", "rm", "-f", f"{RUN}-{name}", check=False)
            run("docker", "network", "rm", RUN, check=False)


if __name__ == "__main__":
    main()
