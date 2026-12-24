"""The host network start script rewrites the shipped cell configuration: no fixed port survives it, and nothing else changes."""

import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def render(tmp_path: pathlib.Path, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
    resolv = tmp_path / "resolv.conf"
    resolv.write_text("search example.com\nnameserver 127.0.0.53\nnameserver 2001:db8::53\nnameserver bad;value\n")
    environment = {
        "PATH": os.environ["PATH"], "EDGE_CELL_NAME": "cell-02", "EDGE_RUNTIME_FILE": str(tmp_path / "cell-02.json"),
        "EDGE_LOOPBACK_HTTP_PORT": "18082", "EDGE_LOOPBACK_HTTPS_PORT": "18445", "EDGE_LOOPBACK_STATUS_PORT": "19082",
        "EDGE_CELL_SOCKET_DIR": str(tmp_path / "sockets"), "EDGE_HOST_WORK_DIR": str(tmp_path / "work"),
        "EDGE_HOST_SOURCE_CONFIG": str(ROOT / "docker/nginx/openresty.conf"),
        "EDGE_HOST_SOURCE_SERVER": str(ROOT / "docker/nginx/edge-runtime.conf"),
        "EDGE_RESOLV_CONF": str(resolv), "EDGE_HOST_RENDER_ONLY": "true", **extra,
    }
    return subprocess.run(["sh", str(ROOT / "docker/openresty/host-network.sh"), *arguments], env=environment, capture_output=True, text=True, timeout=30)


def test_rewrites_every_fixed_listener(tmp_path: pathlib.Path) -> None:
    result = render(tmp_path, EDGE_TELEMETRY_HOST="172.29.250.254", EDGE_WORKER_CONNECTIONS="16384")
    assert result.returncode == 0, result.stderr
    work = tmp_path / "work"
    server = (work / "conf.d/default.conf").read_text()
    listens = [line.strip() for line in server.splitlines() if line.strip().startswith("listen ")]
    assert listens == [
        "listen 127.0.0.1:18082 proxy_protocol reuseport backlog=4096;",
        "listen 127.0.0.1:18445 ssl proxy_protocol reuseport backlog=4096;",
        f"listen unix:{work}/score.sock;",
        f"listen unix:{work}/origin.sock;",
        f"listen unix:{tmp_path}/sockets/cell-02.sock;",
        "listen 127.0.0.1:19082;",
    ]
    assert f"server unix:{work}/origin.sock;" in server and "lua_shared_dict handshake_limits" in server
    nginx = (work / "nginx.conf").read_text()
    assert "resolver 127.0.0.53 [2001:db8::53] ipv6=off" in nginx
    assert "worker_connections 16384;" in nginx
    assert "access_log syslog:server=172.29.250.254:9000," in nginx
    assert f"include {work}/conf.d/*.conf;" in nginx
    # It starts without service addresses and reports the digest of the empty set, the same the edge agent computes.
    assert (work / "public-listeners.conf").read_text() == ""
    assert "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" in (work / "listen-digest.conf").read_text()


@pytest.mark.parametrize("setting", [
    {"EDGE_LOOPBACK_HTTP_PORT": "80"}, {"EDGE_CELL_NAME": "../x"}, {"EDGE_WORKER_CONNECTIONS": "12"},
    {"EDGE_TELEMETRY_HOST": "vector; rm"},
])
def test_refuses_invalid_settings(tmp_path: pathlib.Path, setting: dict[str, str]) -> None:
    assert render(tmp_path, **setting).returncode == 1


def test_a_configuration_test_leaves_the_running_cells_socket(tmp_path: pathlib.Path) -> None:
    socket = tmp_path / "sockets/cell-02.sock"
    socket.parent.mkdir()
    socket.write_text("")
    assert render(tmp_path, "openresty", "-t").returncode == 0
    assert socket.exists()
    assert render(tmp_path, "openresty", "-g", "daemon off;").returncode == 0
    assert not socket.exists()


def test_without_http3_nothing_about_quic_is_rendered(tmp_path: pathlib.Path) -> None:
    for extra in ({}, {"EDGE_HTTP3": "false"}):
        assert render(tmp_path, **extra).returncode == 0
        written = "".join(path.read_text() for path in (tmp_path / "work").rglob("*") if path.is_file())
        assert "quic" not in written.lower() and "cdn_alt_svc" not in written


def test_http3_adds_a_quic_listener_and_alt_svc_only_with_addresses(tmp_path: pathlib.Path) -> None:
    script = (ROOT / "docker/openresty/host-network.sh").read_text()
    renderer = script[script.index("render_listeners() {"):script.index("wanted_addresses() {")]
    program = f"work={tmp_path}; http3=true; alt_svc_age=300; digest_of() {{ echo x; }}\n{renderer}\nrender_listeners \"$1\""

    def listeners(addresses: str) -> str:
        subprocess.run(["sh", "-c", program, "sh", addresses], check=True, timeout=30)
        return (tmp_path / "public-listeners.conf").read_text()

    written = listeners("192.0.2.10\n2001:db8::10")
    assert "listen 192.0.2.10:443 quic reuseport;" in written and "listen [2001:db8::10]:443 quic ipv6only=on reuseport;" in written
    assert "quic_retry on;" in written and "ssl_early_data off;" in written
    assert "set $cdn_alt_svc 'h3=\":443\"; ma=300';" in written
    assert listeners("") == ""


def test_refuses_an_unknown_http3_value(tmp_path: pathlib.Path) -> None:
    assert render(tmp_path, EDGE_HTTP3="yes").returncode == 1
