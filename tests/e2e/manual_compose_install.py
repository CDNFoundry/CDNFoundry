#!/usr/bin/env python3
"""Run every command block of the small manual Compose installation page on three disposable hosts.

The page is docs/deployment/manual/small-installation.md. Each bash block in it names its hosts in a comment just before
it (`<!-- on: control -->`, `all`, `dns edge`), with `; not-run: reason` for a block that cannot run here. This script runs
the other blocks, in page order, in one long-lived root shell per host, and checks the results the page promises. A block
without the comment fails the run, so a new command cannot go untested.

Each host is a privileged docker:dind container on a private network of its own. A registry on that network holds locally
built release images, so `pull` works as written. A small DNS server stands in for the operator's DNS provider. Every
container, network, and data directory this script creates carries its own name prefix and is removed at the end.

What differs from a real installation:
  - the documentation addresses become addresses of the private network, because the control plane refuses them;
  - the repository is copied into /opt/cdnfoundry instead of cloned, and the release manifest is written from the local images;
  - the node folders are copied with docker instead of SSH;
  - swap is left alone, so when the machine has swap the cells are told not to require memory-only keys and the agent is shown an empty
    swap table;
  - certificate authorities on the internet are made unreachable, so the public gateway obtains no certificate.

Images: CDNF_MANUAL_IMAGES names the local images, with `{}` for the component, for example `cdnfoundry/manual-{}:test`.
Set CDNF_MANUAL_KEEP=1 to keep the containers after the run, to look at them.
"""

import json
import os
import pathlib
import pty
import re
import select
import shutil
import subprocess
import sys
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs/deployment/manual/small-installation.md"
IMAGES = os.environ.get("CDNF_MANUAL_IMAGES", "cdnfoundry/manual-{}:test")
COMPONENTS = ("core", "web", "edge-control", "edge-runtime", "edge-agent", "edge-gateway", "mmdb-updater")
# Images the manifest must name although no host of this layout pulls them.
UNUSED = ("lightning-stream", "control-db")
PREFIX = "cdnf-manual-" + uuid.uuid4().hex[:8]
# The inner Docker and the registry keep their data here, not in Docker volumes, so the run leaves no volume behind.
DATA = pathlib.Path(os.environ.get("CDNF_MANUAL_DATA", "/var/tmp")) / PREFIX
SUBNET = os.environ.get("CDNF_MANUAL_SUBNET", "11.213.77")
ADDRESSES = {"control": f"{SUBNET}.10", "dns": f"{SUBNET}.20", "edge": f"{SUBNET}.30"}
RESOLVER, REGISTRY = f"{SUBNET}.5", f"{SUBNET}.6"
DOCUMENTED = {"192.0.2.10": "control", "192.0.2.20": "dns", "192.0.2.30": "edge"}
HOSTNAMES = {"control": "control-1", "dns": "dns-1", "edge": "edge-1"}
PASSWORD = "manual-install-test-password"
BLOCK = re.compile(r"^(?:<!-- on: ([a-z ]+?)(?:; not-run: ([^>]+?))? -->\n)?```bash\n(.*?)^```$", re.M | re.S)
EXPECTED = (
    ("openssl verify", ["edge-control-server.crt: OK", "dns-1.crt: OK", "edge-1.crt: OK"]),
    ("api/ready", ['"ready"']),
    ("cdnf:admin:create", ["created."]),
    ("register-primary", ["DNS primary: t|healthy"]),
    ("cdnf:edges:lifecycle status", ["registered True heartbeat True cells ready 8 of 8 published [True]"]),
)


def run(*command: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(command, capture_output=True, text=True, **kwargs)
    if check and result.returncode:
        raise SystemExit(f"{' '.join(command[:6])} failed: {result.stderr[-2000:]}")
    return result


def blocks() -> list[tuple[list[str], str | None, str]]:
    text = PAGE.read_text(encoding="utf-8")
    found = BLOCK.findall(text)
    if len(found) != text.count("```bash\n"):
        raise SystemExit("a bash block of the page could not be read")
    result = []
    for hosts, reason, body in found:
        if not hosts:
            raise SystemExit(f"a bash block has no `<!-- on: ... -->` comment:\n{body}")
        names = list(ADDRESSES) if hosts == "all" else hosts.split()
        if set(names) - set(ADDRESSES):
            raise SystemExit(f"unknown host in: {hosts}")
        result.append((names, reason or None, body))
    return result


class Shell:
    """One root shell on one host, kept open like the page asks. It has a terminal, so password prompts work."""

    def __init__(self, host: str) -> None:
        self.host, self.container = host, f"{PREFIX}-{host}"
        master, slave = pty.openpty()
        self.process = subprocess.Popen(["docker", "exec", "-it", self.container, "bash", "--noprofile", "--norc"],
                                        stdin=slave, stdout=slave, stderr=slave, close_fds=True)
        os.close(slave)
        self.master, self.number = master, 0
        self.send("stty -echo cols 250; PS1=''; export TERM=dumb; set -E -o pipefail; trap 'echo __FAIL''ED__ $LINENO: $BASH_COMMAND' ERR")
        self.run_script(":")

    def send(self, line: str) -> None:
        os.write(self.master, (line + "\n").encode())

    def run_script(self, body: str, timeout: int = 1800) -> str:
        self.number += 1
        path = f"/tmp/block-{self.number}.sh"
        run("docker", "exec", "-i", self.container, "sh", "-c", f"cat > {path}", input=body + "\n")
        self.send(f'. {path}; echo "__DO""NE__"')
        output, answered, deadline = "", 0, time.monotonic() + timeout
        while "__DONE__" not in output:
            if time.monotonic() > deadline:
                raise AssertionError(f"{self.host}: block timed out\n{output[-4000:]}")
            if not select.select([self.master], [], [], 5)[0]:
                continue
            output += os.read(self.master, 65536).decode(errors="replace")
            for prompt in ("Password (at least 12 characters)", "Confirm password")[answered:]:
                if prompt not in output:
                    break
                time.sleep(1)
                os.write(self.master, (PASSWORD + "\r").encode())
                answered += 1
        if "__FAILED__" in output:
            raise AssertionError(f"{self.host}: a command failed\n{output[-6000:]}")
        return output


def start_hosts(images: dict[str, str], revision: str = "") -> None:
    """Start the hosts of ADDRESSES with this working tree, or with the tree of a Git revision, in /opt/cdnfoundry."""
    names = [f"{name}.ops.example.com" for name in ("control", "edge-control", "telemetry", "grafana")]
    records = [f"--address=/{name}/{ADDRESSES['control']}" for name in names]
    blocked = [f"--address=/{name}/0.0.0.0" for name in ("letsencrypt.org", "zerossl.com", "pki.goog")]
    run("docker", "run", "-d", "--name", f"{PREFIX}-resolver", "--network", PREFIX, "--ip", RESOLVER, "alpine:3.24", "sh", "-c",
        "apk add --no-cache dnsmasq >/dev/null && exec dnsmasq -k --user=root " + " ".join(records + blocked))
    for host, address in ADDRESSES.items():
        run("docker", "run", "-d", "--privileged", "--name", f"{PREFIX}-{host}", "--hostname", HOSTNAMES[host], "--network", PREFIX,
            "--ip", address, "-e", "DOCKER_TLS_CERTDIR=", "-v", f"{DATA / host}:/var/lib/docker", "docker:29-dind", "dockerd", "--host=unix:///var/run/docker.sock",
            f"--insecure-registry={REGISTRY}:5000", f"--dns={RESOLVER}")
    for host in ADDRESSES:
        container = f"{PREFIX}-{host}"
        for attempt in range(90):
            if run("docker", "exec", container, "docker", "info", check=False).returncode == 0:
                break
            time.sleep(2)
        else:
            raise SystemExit(f"dockerd did not start on {host}")
        run("docker", "exec", container, "sh", "-c",
            "mount --make-rshared / && apk add --no-cache bash python3 openssl curl bind-tools iptables >/dev/null && mkdir -p /opt/cdnfoundry")
    check_out(images, revision)


def check_out(images: dict[str, str], revision: str = "") -> None:
    """Put a release tree and its manifest on every host. On a host that has one, this is the checkout of another release tag."""
    if revision:
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", revision], capture_output=True, check=True).stdout
    else:
        files = run("git", "-C", str(ROOT), "ls-files", "-z").stdout
        archive = subprocess.run(["tar", "-C", str(ROOT), "--null", "-T", "-", "-cf", "-"], input=files.encode(), capture_output=True, check=True).stdout
    manifest = json.dumps({"images": [{"component": name, "image": ref} for name, ref in images.items()]})
    swap = len(pathlib.Path("/proc/swaps").read_text().splitlines()) > 1
    for host in ADDRESSES:
        container = f"{PREFIX}-{host}"
        subprocess.run(["docker", "exec", "-i", container, "tar", "-C", "/opt/cdnfoundry", "-xf", "-"], input=archive, check=True)
        run("docker", "exec", "-i", container, "sh", "-c", "cat > /opt/cdnfoundry/release-manifest.json", input=manifest)
        if swap:
            # The cells have a switch for this. The agent does not: it reads /proc/swaps, so it is given an empty swap table.
            run("docker", "exec", container, "sh", "-c",
                "echo 'Filename Type Size Used Priority' > /etc/cdnf-no-swap && sed -i "
                "-e 's/EDGE_REQUIRE_MEMORY_TLS: \"true\"/EDGE_REQUIRE_MEMORY_TLS: \"false\"/' "
                "-e '/- edge-route-health:/a\\      - /etc/cdnf-no-swap:/proc/swaps:ro' /opt/cdnfoundry/compose.prod.yml "
                "&& grep -q /etc/cdnf-no-swap /opt/cdnfoundry/compose.prod.yml")
    if swap:
        print("this machine has swap: in this run the cells do not require memory-only keys and the agent sees an empty swap table")


def publish_images(pattern: str = IMAGES) -> dict[str, str]:
    if run("docker", "inspect", f"{PREFIX}-registry", check=False).returncode:
        start_registry()
    port = run("docker", "port", f"{PREFIX}-registry", "5000/tcp").stdout.strip().rsplit(":", 1)[1]
    images = {}
    for component in COMPONENTS:
        local = f"127.0.0.1:{port}/{PREFIX}/{component}:test"
        run("docker", "tag", pattern.format(component), local)
        try:
            digest = re.search(r"digest: (sha256:[0-9a-f]{64})", run("docker", "push", local).stdout).group(1)
        finally:
            run("docker", "rmi", local, check=False)
        images[component] = f"{REGISTRY}:5000/{PREFIX}/{component}@{digest}"
    for component in UNUSED:
        images[component] = f"{REGISTRY}:5000/{PREFIX}/{component}@sha256:{'0' * 64}"
    return images


def start_registry() -> None:
    run("docker", "run", "-d", "--name", f"{PREFIX}-registry", "--network", PREFIX, "--ip", REGISTRY, "-p", "127.0.0.1::5000",
        "-v", f"{DATA / 'registry'}:/var/lib/registry", "registry:2")
    time.sleep(3)


def transfer_node_folders(body: str, control: Shell) -> None:
    for host, folder in (("dns", "dns-1"), ("edge", "edge-1")):
        packed = subprocess.run(["docker", "exec", f"{PREFIX}-control", "tar", "-C", f"/root/cdnf-kit/{folder}", "-cf", "-", "."],
                                capture_output=True, check=True).stdout
        subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{host}", "sh", "-c",
                        "umask 077; mkdir -p /root/cdnf-kit && tar -C /root/cdnf-kit -xf -"], input=packed, check=True)
    control.run_script("\n".join(line for line in body.splitlines() if line.startswith("rm ")))


def install_page(shells: dict[str, Shell], page: list[tuple[list[str], str | None, str]]) -> None:
    """Run the blocks of the page in order and check what the page promises after each."""
    skipped = []
    for number, (hosts, reason, body) in enumerate(page, start=1):
        first = body.strip().splitlines()[0]
        if reason:
            skipped.append(f"block {number} ({reason})")
            if "ssh " in body:
                transfer_node_folders(body, shells["control"])
            continue
        for documented, host in DOCUMENTED.items():
            if body.startswith("export CONTROL_IP"):
                body = body.replace(documented, ADDRESSES[host])
        for host in hosts:
            began = time.monotonic()
            output = shells[host].run_script(body)
            print(f"block {number} on {host}: passed in {time.monotonic() - began:.0f} s  [{first[:60]}]", flush=True)
            for marker, expected in EXPECTED:
                if marker in body:
                    missing = [text for text in expected if text not in output]
                    assert not missing, f"block {number} on {host} did not show {missing}\n{output[-4000:]}"
            if "proxy.$PLATFORM_ZONE\" A\ncurl" in body:
                lines = [line.strip() for line in output.splitlines() if line.strip()]
                assert any(line.startswith("ns1.example.net.") for line in lines), output[-2000:]
                assert ADDRESSES["edge"] in lines, output[-2000:]
                assert any(re.fullmatch(r"[2-5]\d\d", line) for line in lines), output[-2000:]
                print("answers:", [line for line in lines if not line.startswith("__")][-3:])
    print("not run: " + "; ".join(skipped))


def shared_cache(edge: Shell) -> None:
    """Turn the shared cache on as docs/deployment/manual/optional-features.md says; a cell then answers its neighbours, and nobody else."""
    from manual_compose_backup import fenced, section

    commands = fenced(section(ROOT / "docs/deployment/manual/optional-features.md", "peer-cache"), "bash")
    edge.run_script("cd /opt/cdnfoundry\n" + "\n".join(commands).replace("10.213.0.11", ADDRESSES["edge"]))
    edge.run_script('dc() { docker compose --env-file .env.prod -f compose.prod.yml -f compose.override.yml "$@"; }\ndc --profile edge up -d --wait --wait-timeout 600')
    for cell in (1, 8):
        connect = f"openssl s_client -connect {ADDRESSES['edge']}:{18600 + cell} -servername peer.cdnfoundry.internal -CAfile peer-ca.crt -verify_return_error -brief"
        output = edge.run_script(f"printf 'GET /peer-health HTTP/1.1\\r\\nHost: x\\r\\nConnection: close\\r\\n\\r\\n' | timeout 10 {connect} -ign_eof -cert sin-1.crt -key sin-1.key 2>&1 || true")
        assert "Verification: OK" in output and "HTTP/1.1 200" in output, output[-2000:]
        refused = edge.run_script(f"printf 'GET /peer-health HTTP/1.1\\r\\nHost: x\\r\\nConnection: close\\r\\n\\r\\n' | timeout 10 {connect} -ign_eof 2>&1 || true")
        assert "HTTP/1.1" not in refused, refused[-2000:]
    print("shared cache: the cells answer a neighbour with a certificate of the PoP; one edge only, so no object was exchanged")


def container_limits(shells: dict[str, Shell]) -> None:
    """Read from the running containers that the limits of compose.prod.yml hold: the user of the first process, a read-only root, and
    a process limit at least twice the highest number this run reached."""
    sys.path.insert(0, str(ROOT / "scripts/ci"))
    from check_compose_policy import ROOT as MAY_BE_ROOT, WRITABLE

    script = r"""for id in $(docker ps -q --no-trunc); do
  set -- $(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}} {{.State.Pid}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.PidsLimit}} {{.RestartCount}}' "$id")
  # A container that is between two restarts has neither a process nor a control group.
  peak=$(find /sys/fs/cgroup -path "*$id*" -name pids.peak -exec cat {} + | head -n 1)
  echo "LIMITS $1 uid=$(stat -c %u /proc/$2 2>/dev/null || echo 0) readonly=$3 limit=$4 restarts=$5 peak=${peak:-0}"
done"""
    wrong, seen = [], 0
    for host, shell in shells.items():
        for found in re.finditer(r"LIMITS (\S+) uid=(\d+) readonly=(\w+) limit=(\S+) restarts=(\d+) peak=(\d+)", shell.run_script(script)):
            service, uid, readonly, limit, restarts, peak = found.groups()
            seen += 1
            print(f"  {host} {service}: user {uid}, {peak} of {limit} processes")
            if uid == "0" and service not in MAY_BE_ROOT:
                wrong.append(f"{service} runs as root without a written reason")
            if readonly != "true" and service not in WRITABLE:
                wrong.append(f"{service} may write to its root file system")
            if not limit.isdigit() or int(limit) < 2 * int(peak):
                wrong.append(f"{service} reached {peak} processes of {limit}")
            if restarts != "0":
                wrong.append(f"{service} restarted {restarts} times")
    assert seen and not wrong, wrong
    print(f"limits: {seen} containers, each with a read-only root and room in its process limit")


def main() -> int:
    page = blocks()
    try:
        run("docker", "network", "create", "--subnet", f"{SUBNET}.0/24", PREFIX)
        start_hosts(publish_images())
        shells = {host: Shell(host) for host in ADDRESSES}
        install_page(shells, page)
        shared_cache(shells["edge"])
        container_limits(shells)
        print("manual_compose_install=passed")
        return 0
    finally:
        if os.environ.get("CDNF_MANUAL_KEEP"):
            print(f"kept: containers and network {PREFIX}")
        else:
            cleanup()


def cleanup() -> None:
    for name in (*ADDRESSES, "resolver", "registry"):
        run("docker", "rm", "-f", f"{PREFIX}-{name}", check=False)
    run("docker", "network", "rm", PREFIX, check=False)
    shutil.rmtree(DATA, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
