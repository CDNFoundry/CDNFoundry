#!/usr/bin/env python3
"""The part of the private network that runs on a node. Fleet installs it and calls it over SSH as root; it needs only Python 3.

The private key is made here, kept in a root-only file, and only ever passed to `wg` as that file's path. It is never
printed, never sent to Fleet, and never put in an argument.

    host.py facts                                    addresses, routes, and WireGuard interfaces of this host
    host.py key [--next]                             make the key if there is none and print the public key
    host.py apply          < config.json             bring the interface to this configuration, in place, and keep it after a reboot
    host.py up                                       the same from the stored configuration, at boot
    host.py swap-key                                 use the next key that `key --next` made; `swap-key --undo` returns to the earlier one
    host.py remove [--purge]                         take the interface and its rules down; --purge also deletes the key
    host.py status                                   handshake age of every peer
    host.py serve ADDRESS PORT TOKEN SECONDS         answer one path check
    host.py check SOURCE ADDRESS PORT TOKEN          ask the serving host and verify its answer
"""
from __future__ import annotations

import errno
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

DIRECTORY = Path(os.environ.get("CDNF_NETWORK_DIR", "/etc/cdnfoundry/network"))
CONFIG, KEY, NEXT_KEY, PREVIOUS_KEY = (DIRECTORY / n for n in ("config.json", "private.key", "private.key.next", "private.key.previous"))
RULES = DIRECTORY / "rules.sh"
UNIT = Path("/etc/systemd/system/cdnfoundry-network.service")
OPENRC = Path("/etc/init.d/cdnfoundry-network")
# Larger than any MTU, so a path that cannot carry full packets fails the check instead of hanging later.
PAYLOAD = 1 << 20


def run(*args: str, check: bool = True, stdin: str | None = None) -> str:
    done = subprocess.run(args, input=stdin, capture_output=True, text=True, check=False)
    if check and done.returncode != 0:
        raise SystemExit(f"{args[0]} {args[1] if len(args) > 1 else ''} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def stored() -> dict:
    return json.loads(CONFIG.read_text()) if CONFIG.exists() else {}


def secret(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)


def public_key(path: Path) -> str:
    return run("wg", "pubkey", stdin=path.read_text()).strip()


def key(next_key: bool) -> None:
    DIRECTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
    DIRECTORY.chmod(0o700)
    path = NEXT_KEY if next_key else KEY
    if next_key or not path.exists():
        secret(path, run("wg", "genkey"))
    path.chmod(0o600)
    print(public_key(path))


def facts() -> dict:
    ours = stored().get("interface")
    kinds = {link["ifname"]: link.get("linkinfo", {}).get("info_kind", "") for link in json.loads(run("ip", "-d", "-j", "link", "show"))}
    mtus = {link["ifname"]: link.get("mtu") for link in json.loads(run("ip", "-j", "link", "show"))}
    addresses, routes, default_interface = [], [], ""
    for item in json.loads(run("ip", "-j", "addr", "show")):
        for address in item.get("addr_info", []):
            if address.get("scope") == "global" and address.get("local"):
                addresses.append({"interface": item["ifname"], "kind": kinds.get(item["ifname"], ""), "address": address["local"],
                                  "prefix": address["prefixlen"], "ours": item["ifname"] == ours})
    for family in ("-4", "-6"):
        for route in json.loads(run("ip", "-j", family, "route", "show") or "[]"):
            if route.get("dev") == ours:
                continue
            if route.get("dst") == "default":
                default_interface = default_interface or route.get("dev", "")
            elif route.get("dst") and not route["dst"].startswith(("fe80", "ff00")):
                routes.append(route["dst"])
    wireguard = {}
    for name, kind in kinds.items():
        if kind == "wireguard":
            port = run("wg", "show", name, "listen-port", check=False).strip()
            wireguard[name] = {"port": int(port) if port.isdigit() else 0, "ours": name == ours}
    # Interfaces that are configured but down count too: their name and port stay theirs.
    for path in Path("/etc/wireguard").glob("*.conf") if Path("/etc/wireguard").is_dir() else []:
        entry = wireguard.setdefault(path.stem, {"port": 0, "ours": False})
        for line in path.read_text(errors="replace").splitlines():
            name, _, value = line.partition("=")
            if name.strip().lower() == "listenport" and value.strip().isdigit():
                entry["port"] = entry["port"] or int(value.strip())
    ports = set()
    for name in ("/proc/net/udp", "/proc/net/udp6"):
        if Path(name).exists():
            ports.update(int(line.split()[1].rsplit(":", 1)[1], 16) for line in Path(name).read_text().splitlines()[1:])
    ports.discard(stored().get("port"))
    return {"addresses": addresses, "routes": routes, "wireguard": wireguard, "udp_ports": sorted(ports), "mtu": mtus.get(default_interface) or 1500}


def allowed(peer: dict) -> str:
    return f"{peer['address4']}/32,{peer['address6']}/128"


def up() -> None:
    config = stored()
    if not config:
        return
    interface = config["interface"]
    if not Path(f"/sys/class/net/{interface}").exists():
        run("ip", "link", "add", interface, "type", "wireguard")
    # The rules come first, so a new interface is never open.
    run("sh", str(RULES))
    run("wg", "set", interface, "private-key", str(KEY), "listen-port", str(config["port"]))
    run("ip", "addr", "replace", f"{config['address4']}/32", "dev", interface)
    run("ip", "-6", "addr", "replace", f"{config['address6']}/128", "dev", interface, "nodad", check=False)
    run("ip", "link", "set", interface, "mtu", str(config["mtu"]), "up")
    # Peers are added or updated first, which moves an address to its new key in one step; only then are the others removed.
    held = set()
    for peer in config["peers"]:
        arguments = ["wg", "set", interface, "peer", peer["key"], "allowed-ips", allowed(peer), "persistent-keepalive", "25"]
        if peer["endpoint"]:
            arguments += ["endpoint", peer["endpoint"]]
        run(*arguments)
        run("ip", "route", "replace", f"{peer['address4']}/32", "dev", interface)
        run("ip", "-6", "route", "replace", f"{peer['address6']}/128", "dev", interface, check=False)
        held.update(allowed(peer).split(","))
    wanted = {peer["key"] for peer in config["peers"]}
    for public in run("wg", "show", interface, "peers").split():
        if public not in wanted:
            run("wg", "set", interface, "peer", public, "remove")
    for family in ("-4", "-6"):
        for route in json.loads(run("ip", "-j", family, "route", "show", "dev", interface) or "[]"):
            value = route.get("dst", "")
            value = value if "/" in value else f"{value}/{128 if family == '-6' else 32}"
            if not value.startswith("fe80") and value not in held:
                run("ip", family, "route", "del", value, "dev", interface, check=False)


def persist() -> bool:
    """Bring the interface up again at boot, before Docker starts the services that listen on its address."""
    script = DIRECTORY / "host.py"
    if Path("/run/systemd/system").is_dir():
        UNIT.write_text(f"""[Unit]
Description=CDNFoundry private network
After=network-online.target
Wants=network-online.target
Before=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/env python3 {script} up

[Install]
WantedBy=multi-user.target
""")
        run("systemctl", "daemon-reload")
        run("systemctl", "enable", UNIT.name)
        return True
    if Path("/sbin/openrc-run").exists():
        OPENRC.write_text(f"""#!/sbin/openrc-run
description="CDNFoundry private network"
depend() {{ need net; before docker; }}
start() {{ python3 {script} up; }}
""")
        OPENRC.chmod(0o755)
        run("rc-update", "add", "cdnfoundry-network", "default")
        return True
    return False


def apply(config: dict) -> None:
    DIRECTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
    previous = stored()
    if previous and previous["interface"] != config["interface"]:
        remove(False)
    secret(RULES, config.pop("rules"))
    secret(CONFIG, json.dumps(config, indent=1, sort_keys=True))
    up()
    if not persist():
        print("warning: no supported service manager; the interface does not return after a reboot")


def remove(purge: bool) -> None:
    config = stored()
    if config:
        interface = config["interface"]
        run("ip", "link", "del", interface, check=False)
        for tool in ("iptables", "ip6tables"):
            for direction in ("-i", "-o"):
                rule = ["-w", "-t", "mangle", "-D", "FORWARD", direction, interface, "-p", "tcp", "--tcp-flags", "SYN,RST", "SYN", "-j", "TCPMSS", "--clamp-mss-to-pmtu"]
                subprocess.run([tool, *rule], capture_output=True, check=False)
            for parent, base in (("INPUT", "CDNF-NET-INPUT"), ("DOCKER-USER", "CDNF-NET-FORWARD"), ("FORWARD", "CDNF-NET-FORWARD")):
                for slot in ("A", "B"):
                    while subprocess.run([tool, "-w", "-D", parent, "-j", f"{base}-{slot}"], capture_output=True, check=False).returncode == 0:
                        pass
            for base in ("CDNF-NET-INPUT", "CDNF-NET-FORWARD"):
                for slot in ("A", "B"):
                    subprocess.run([tool, "-w", "-F", f"{base}-{slot}"], capture_output=True, check=False)
                    subprocess.run([tool, "-w", "-X", f"{base}-{slot}"], capture_output=True, check=False)
    if UNIT.exists():
        run("systemctl", "disable", UNIT.name, check=False)
        UNIT.unlink()
    if OPENRC.exists():
        run("rc-update", "del", "cdnfoundry-network", check=False)
        OPENRC.unlink()
    for path in (CONFIG, RULES, *((KEY, NEXT_KEY, PREVIOUS_KEY) if purge else ())):
        path.unlink(missing_ok=True)


def swap_key(undo: bool) -> None:
    source = PREVIOUS_KEY if undo else NEXT_KEY
    if not source.exists():
        raise SystemExit("There is no key to switch to")
    if not undo:
        secret(PREVIOUS_KEY, KEY.read_text())
    os.replace(source, KEY)
    config = stored()
    if config:
        run("wg", "set", config["interface"], "private-key", str(KEY))
    print(public_key(KEY))


def status() -> dict:
    config = stored()
    if not config:
        return {"configured": False}
    interface = config["interface"]
    if not Path(f"/sys/class/net/{interface}").exists():
        return {"configured": True, "up": False, "peers": {}}
    handshakes = dict(line.split("\t") for line in run("wg", "show", interface, "latest-handshakes").splitlines())
    now = int(time.time())
    peers = {}
    for peer in config["peers"]:
        last = int(handshakes.get(peer["key"], "0"))
        peers[peer["name"]] = now - last if last else None
    return {"configured": True, "up": True, "public_key": public_key(KEY), "peers": peers}


def replace_listener(address: str, port: int) -> None:
    """Stop the listener an earlier attempt left on this address and port: it waits for another token and would answer instead."""
    record = DIRECTORY / f"listener-{address.replace(':', '_')}-{port}.pid"
    try:
        previous = int(record.read_text())
        command = Path(f"/proc/{previous}/cmdline").read_bytes().split(b"\0")
        if previous != os.getpid() and b"serve" in command and address.encode() in command and str(port).encode() in command:
            os.kill(previous, signal.SIGTERM)
    except (OSError, ValueError):
        pass
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    record.write_text(str(os.getpid()))


def serve(address: str, port: int, token: str, seconds: int) -> None:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        deadline = time.monotonic() + seconds
        replace_listener(address, port)
        while True:
            try:
                server.bind((address, port))
                break
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE or time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        server.listen(4)
        print("listening", flush=True)
        while time.monotonic() < deadline:
            server.settimeout(max(0.1, deadline - time.monotonic()))
            try:
                connection, peer = server.accept()
            except TimeoutError:
                return
            with connection:
                connection.settimeout(10)
                try:
                    if connection.recv(256).decode(errors="replace") != token:
                        continue
                    connection.sendall(f"{token} {peer[0]}\n".encode() + b"\0" * PAYLOAD)
                    return
                except OSError:
                    continue


def check(source: str, address: str, port: int, token: str, seconds: int = 6) -> None:
    """The named host, and only it, knows the token. It also reports the address it saw: a translated source would break its firewall."""
    failure: Exception | str = "no answer"
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            with socket.socket(family, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.bind((source, 0))
                client.connect((address, port))
                client.sendall(token.encode())
                received = bytearray()
                while chunk := client.recv(65536):
                    received += chunk
            line, _, payload = bytes(received).partition(b"\n")
            if line.decode(errors="replace").split(" ") == [token, source] and len(payload) == PAYLOAD:
                return
            failure = "a different host or a translated address answered"
            break
        except OSError as exc:
            failure = exc
        time.sleep(0.5)
    raise SystemExit(f"{address} did not answer from {source}: {failure}")


def main(arguments: list[str]) -> None:
    command, rest = arguments[0], arguments[1:]
    if command == "facts":
        print(json.dumps(facts()))
    elif command == "key":
        key("--next" in rest)
    elif command == "apply":
        apply(json.load(sys.stdin))
    elif command == "up":
        up()
    elif command == "swap-key":
        swap_key("--undo" in rest)
    elif command == "remove":
        remove("--purge" in rest)
    elif command == "status":
        print(json.dumps(status()))
    elif command == "serve":
        serve(rest[0], int(rest[1]), rest[2], int(rest[3]))
    elif command == "check":
        check(rest[0], rest[1], int(rest[2]), rest[3], *map(int, rest[4:5]))
    else:
        raise SystemExit(f"Unknown command: {command}")


if __name__ == "__main__":
    main(sys.argv[1:])
