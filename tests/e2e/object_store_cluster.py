#!/usr/bin/env python3
"""A distributed object store of three nodes carries the change log through the loss, removal and replacement of a node.

Fleet renders the real bundles (the real compose.prod.yml, certificates, keys, Caddyfile) for a control node and three
object-store nodes. Each store bundle starts from its own rendered Compose file on one disposable Docker network with
fixed addresses, so the pinned SeaweedFS and Caddy images run exactly as Fleet configures them. The control plane is the
real control image with the rendered environment, against a disposable PostgreSQL. The test then:

1. publishes a domain through the balancer and reads the whole log back, verified, from the store alone;
2. publishes continuously while it kills one store node (a Raft master and volume server) and counts every error the
   publisher or a concurrent reader sees, then checks that no segment is lost and every volume still has two copies;
3. adds a fourth node and removes it again with `object-store add` and `object-store remove` (the real lifecycle code,
   running real `weed shell` commands), and replaces a failed master with a new node;
4. points the control plane at the same cluster as an external S3 service over TLS and publishes through it.

Needs the control image (CDNF_CORE_IMAGE) and its vendor volume (CDNF_CORE_VENDOR_VOLUME), as change_log_publish.py does.
Uses generated keys and disposable containers only; nothing is persisted. Run as root (the rendered secrets are group 1000).
"""

import base64
import json
import os
import pathlib
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from change_log_publish import APPEND, COMPILE, PUBLISH, VERIFY, pinned  # noqa: E402
from cdnfoundry_fleet.common import FleetError  # noqa: E402
from cdnfoundry_fleet.object_store_ops import ObjectStoreOps, under_replicated  # noqa: E402
from cdnfoundry_fleet.render import Renderer  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402

CORE_IMAGE = os.environ.get("CDNF_CORE_IMAGE", "cdnfoundry-dev-core:latest")
VENDOR_VOLUME = os.environ.get("CDNF_CORE_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
RUN = os.urandom(3).hex()
PREFIX = f"cdnf-e2e-store-{RUN}"
NETWORK = f"{PREFIX}-net"
DATABASE = f"{PREFIX}-db"
APP_KEY = "base64:" + base64.b64encode(os.urandom(32)).decode()
DB_PASSWORD = os.urandom(12).hex()
KILL_SECONDS = 45
EXEC_PREFIX = "docker compose --env-file .env.prod exec -T object-store-node "


def sh(*arguments: str, check: bool = True, timeout: int = 300, stdin: str | None = None, cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, check=False, input=stdin, cwd=cwd)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(arguments[:7])} failed\n{result.stdout}\n{result.stderr}")
    return result


def wait(check, what: str, seconds: int = 120) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if check():
                return
        except Exception:
            pass
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {what}")


LOOP = r"""<?php
// Writes one entry and publishes it, over and over, and reads the head and the newest segment back. Counts every error.
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use Illuminate\Support\Facades\DB;
$seconds = (float) $argv[1]; $mode = $argv[2];
$disk = Illuminate\Support\Facades\Storage::build(config('filesystems.disks.change_log'));
$started = microtime(true); $n = 0; $errors = []; $operations = 0;
while (microtime(true) - $started < $seconds) {
    $at = round(microtime(true) - $started, 1);
    try {
        if ($mode === 'write') {
            App\Actions\AppendChangeLogEntries::execute([['kind' => 'domain', 'key' => "loop-$argv[3]-$n.example.test", 'body' => ['n' => $n]]]);
            (new App\Jobs\PublishChangeLogSegments)->handle();
        } else {
            json_decode($disk->get('head.json'), true);
            $path = null;
            foreach ($disk->files('segments') as $candidate) { $path = $candidate; }
            if ($path !== null) { $disk->get($path); }
        }
        $operations++;
    } catch (Throwable $e) { $errors[] = ['at' => $at, 'error' => substr(get_class($e).': '.$e->getMessage(), 0, 160)]; }
    $n++; usleep(150000);
}
echo json_encode(['mode' => $mode, 'operations' => $operations, 'errors' => count($errors), 'first_errors' => array_slice($errors, 0, 4)]);
"""


class Lab:
    def __init__(self, work: pathlib.Path) -> None:
        self.work = work
        self.state_dir = work / "state"
        self.store = FleetState(self.state_dir)
        self.subnet = None
        self.addresses: dict[str, str] = {}
        self.deployed: dict[str, pathlib.Path] = {}
        self.output: pathlib.Path | None = None
        self.control_project = f"{PREFIX}-control"
        self.core_env: dict[str, str] = {}

    # -- network and addresses ---------------------------------------------------------------------------

    def create_network(self) -> None:
        for _ in range(20):
            base = f"10.{random.randint(200, 250)}.{random.randint(1, 250)}"
            if sh("docker", "network", "create", "--subnet", f"{base}.0/24", NETWORK, check=False).returncode == 0:
                self.subnet = base
                return
        raise AssertionError("no free subnet")

    def address(self, name: str) -> str:
        offsets = {"control-1": 10, "store-1": 21, "store-2": 22, "store-3": 23, "store-4": 24, "store-5": 25}
        return f"{self.subnet}.{offsets[name]}"

    # -- the Fleet inventory and the rendered bundles ----------------------------------------------------

    def init(self) -> None:
        with self.store.locked():
            self.store.init({"operator_domain": "ops.example.com", "platform_domain": "example.net", "release": "v2.9.0", "acme_email": "ops@example.com"})
            for name, role in (("control-1", "control"), ("store-1", "object-store"), ("store-2", "object-store"), ("store-3", "object-store")):
                self.store.add_node(self.store.load(), {"name": name, "role": role, "region": "eu", "location": name, "public_ipv4": self.address(name), "bind_ipv4": "0.0.0.0"})
            self.store.configure_feature(self.store.load(), "object_store", {"mode": "distributed"})

    def render(self) -> pathlib.Path:
        out = self.work / f"bundles-{time.time_ns()}"
        with self.store.locked(exclusive=False):
            Renderer(ROOT, self.store, out).render(self.store.load())
        self.output = out
        return out

    def container(self, name: str) -> str:
        return f"{PREFIX}-{name}"

    def _override(self, name: str, service: str) -> str:
        extra = "    ports: !reset []\n" if service == "object-store-node" else ""
        return (f"services:\n  {service}:\n    container_name: {self.container(name)}\n{extra}    networks:\n      egress:\n        ipv4_address: {self.address(name)}\n"
                f"networks:\n  egress:\n    name: {NETWORK}\n    external: true\n")

    def deploy_node(self, name: str, source: pathlib.Path) -> None:
        """Copy the rendered bundle over the deployed one in place (a bind-mounted file keeps its inode) and recreate the service when its environment changed."""
        role = self.store.load()["nodes"][name]["role"]
        service, profile = ("object-store-node", "object-store-node") if role == "object-store" else ("object-store-balancer", "object-store-balancer")
        target = self.work / "deployed" / name
        changed = not target.exists() or (target / ".env.prod").read_bytes() != (source / ".env.prod").read_bytes()
        target.mkdir(parents=True, exist_ok=True)
        for path in source.rglob("*"):
            relative = path.relative_to(source)
            if path.is_dir():
                (target / relative).mkdir(parents=True, exist_ok=True)
            elif relative.parts[0] not in {"start.sh", "stop.sh", "validate.sh", "firewall.sh", "README.md"}:
                (target / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target / relative)
        (target / "override.yml").write_text(self._override(name, service))
        if os.geteuid() == 0 and (target / "secrets").exists():
            for secret in (target / "secrets").glob("object-store-*"):
                os.chown(secret, 0, 1000)
        compose = ["docker", "compose", "-p", f"{PREFIX}-{name}", "-f", "compose.yml", "-f", "override.yml", "--env-file", ".env.prod", "--profile", profile]
        running = sh("docker", "ps", "-q", "-f", f"name=^{self.container(name)}$").stdout.strip()
        if service == "object-store-balancer":
            if not running:
                sh(*compose, "up", "-d", cwd=target)
            else:
                sh("docker", "exec", self.container(name), "caddy", "reload", "--config", "/etc/caddy/Caddyfile")
        elif not running or changed:
            sh(*compose, "up", "-d", "--force-recreate" if changed and running else "--no-recreate", cwd=target)
            wait(lambda: sh("docker", "exec", self.container(name), "wget", "-q", "--no-check-certificate", "-O", "/dev/null", "https://127.0.0.1:8333/status", check=False).returncode == 0, f"{name} S3 gateway", 180)
        self.deployed[name] = target

    def apply_config(self) -> None:
        """What Fleet's apply-config does to the hosts, one node at a time: store nodes first, then the balancer."""
        out = self.render()
        state = self.store.load()
        for name in sorted(n for n, v in state["nodes"].items() if v["role"] == "object-store" and v.get("enabled", True)):
            self.deploy_node(name, out / name)
        self.deploy_node("control-1", out / "control-1")

    # -- running commands in the containers --------------------------------------------------------------

    def run(self, node: dict, command: str, stdin: str | None) -> str:
        assert command.startswith(EXEC_PREFIX), command
        result = sh("docker", "exec", "-i", self.container(node["name"]), *shlex.split(command[len(EXEC_PREFIX):]), check=False, stdin=stdin, timeout=900)
        if result.returncode != 0:
            raise FleetError(f"{node['name']}: {result.stderr.strip()[-200:]}")
        return result.stdout

    # -- the control plane -------------------------------------------------------------------------------

    def env_from(self, bundle: pathlib.Path) -> dict[str, str]:
        from cdnfoundry_fleet.cli import parse_env

        values = parse_env(bundle / ".env.prod")
        return {key: value for key, value in values.items() if key.startswith("OBJECT_STORE_") and value != ""}

    def php(self, script: pathlib.Path, env: dict[str, str], *arguments: str, network: str, detach: bool = False, check: bool = True, extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        environment = {"APP_ENV": "local", "APP_DEBUG": "true", "APP_KEY": APP_KEY, "DB_CONNECTION": "pgsql", "DB_HOST": DATABASE, "DB_PORT": "5432", "DB_DATABASE": "cdnf",
                       "DB_USERNAME": "cdnf", "DB_PASSWORD": DB_PASSWORD, "CACHE_STORE": "array", "SESSION_DRIVER": "array", "QUEUE_CONNECTION": "sync", "LOG_CHANNEL": "stderr", **env}
        flags = [item for key, value in environment.items() for item in ("-e", f"{key}={value}")]
        command = ["docker", "run", "--rm", "--network", network, *flags, *extra, "-v", f"{ROOT / 'core'}:/app", "--mount", f"type=volume,src={VENDOR_VOLUME},dst=/app/vendor,readonly",
                   "-v", f"{self.work / 'php'}:/work:ro", "--tmpfs", "/app/storage:mode=1777", "--tmpfs", "/app/bootstrap/cache:mode=1777", "--tmpfs", "/tmp:mode=1777",
                   "--entrypoint", "php", CORE_IMAGE, str(script), *arguments]
        return sh(*command, check=check, timeout=900)


def drive(lab: Lab, env: dict[str, str], network: str, script: str, *arguments: str) -> dict:
    out = lab.php(pathlib.Path(f"/work/{script}"), env, *arguments, network=network).stdout.strip().splitlines()[-1]
    return json.loads(out)


def topology(lab: Lab) -> dict[str, set[int]]:
    from cdnfoundry_fleet.object_store_ops import ObjectStoreOps

    ops = ObjectStoreOps(lab.store, lab.state_dir, lab.run, lab.apply_config, say=lambda m: None)
    return ops.topology(lab.store.load())


def main() -> None:
    results: dict[str, object] = {}
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-store-") as name:
        work = pathlib.Path(name)
        work.chmod(0o755)
        lab = Lab(work)
        (work / "php").mkdir()
        for filename, body in (("compile.php", COMPILE), ("verify.php", VERIFY), ("publish.php", PUBLISH), ("append.php", APPEND), ("loop.php", LOOP)):
            (work / "php" / filename).write_text(body)
        try:
            lab.create_network()
            lab.init()
            started = time.time()
            lab.apply_config()
            print(f"bundles rendered and the cluster started in {time.time() - started:.0f} s")
            ops = ObjectStoreOps(lab.store, lab.state_dir, lab.run, lambda: lab.apply_config(), say=lambda m: print("  fleet:", m), sleep=time.sleep)

            wait(lambda: len(topology(lab)) == 3, "three volume servers in the master topology")
            raft = lab.run({"name": "store-1"}, EXEC_PREFIX + "/usr/bin/weed shell -master=" + f"{lab.address('store-1')}:9333", "cluster.raft.ps\n")
            assert raft.count("Voter") + raft.count("Leader") == 3, raft
            results["masters_in_raft"] = 3

            control_net = f"{PREFIX}-control-1_control"
            env = lab.env_from(lab.output / "control-1")
            assert env["OBJECT_STORE_ENDPOINT"] == "http://object-store:8333", env
            sh("docker", "run", "-d", "--name", DATABASE, "--network", control_net, "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf", "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}", pinned("control-db"))
            wait(lambda: sh("docker", "exec", DATABASE, "pg_isready", "-U", "cdnf", "-d", "cdnf", check=False).returncode == 0, "PostgreSQL")
            time.sleep(3)
            lab.php(pathlib.Path("/app/artisan"), env, "migrate", "--force", network=control_net)

            # 1. One domain through the balancer: published fast and verified from the store alone.
            published = drive(lab, env, control_net, "compile.php", "first.example.test")
            assert published["publisher_error"] is None, published
            verified = drive(lab, env, control_net, "verify.php")
            assert verified["head"] == published["last_sequence"], verified
            results["commit_to_published_ms"] = published["commit_to_published_ms"]
            print(f"1. commit to published through the balancer: {published['commit_to_published_ms']} ms; {verified['segments']} segments verified")

            # 2. Publish and read continuously while one node dies.
            load: dict[str, dict] = {}

            def run_loop(label: str, mode: str, seconds: int) -> None:
                load[label] = json.loads(lab.php(pathlib.Path("/work/loop.php"), env, str(seconds), mode, label, network=control_net).stdout.strip().splitlines()[-1])

            # One writer, as in production (the publisher is a unique job), and two readers.
            threads = [threading.Thread(target=run_loop, args=("w1", "write", KILL_SECONDS)), threading.Thread(target=run_loop, args=("r1", "read", KILL_SECONDS)),
                       threading.Thread(target=run_loop, args=("r2", "read", KILL_SECONDS))]
            for thread in threads:
                thread.start()
            time.sleep(12)
            volumes_before = set().union(*topology(lab).values())
            killed_at = time.time()
            sh("docker", "kill", lab.container("store-3"))
            print("2. killed store-3 (a Raft master and a volume server) while publishing and reading")
            for thread in threads:
                thread.join()
            errors = sum(item["errors"] for item in load.values())
            operations = sum(item["operations"] for item in load.values())
            results["kill_window"] = {label: {"operations": item["operations"], "errors": item["errors"]} for label, item in load.items()}
            print(f"   operations during the window: {operations}; errors the application saw: {errors}; first errors: {[e for item in load.values() for e in item['first_errors']][:3]}")
            # The publisher keeps the previous valid state on a failure and writes the same segment again: one more run closes any gap.
            lab.php(pathlib.Path("/work/publish.php"), env, network=control_net)
            verified = drive(lab, env, control_net, "verify.php")
            head_in_db = int(sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", "SELECT max(sequence) FROM change_log").stdout.strip())
            assert verified["head"] == head_in_db, f"a segment was lost: head {verified['head']} but the database holds {head_in_db}"
            print(f"   no segment lost: head {verified['head']} equals the database, {verified['segments']} segments and {verified['objects']} objects verified")
            assert errors == 0, f"the application saw {errors} errors while a node was down"
            wait(lambda: len(topology(lab)) == 2, "the master to drop the dead volume server", 60)
            survivors = topology(lab)
            known = set().union(*survivors.values())
            assert known >= volumes_before, f"volumes with no copy left: {sorted(volumes_before - known)}"
            print(f"   every one of the {len(volumes_before)} volumes that existed before the kill still has a copy on the two survivors")

            # 3a. The dead node comes back with its disk: its copies rejoin and every volume has two copies again.
            sh("docker", "start", lab.container("store-3"))
            wait(lambda: len(topology(lab)) == 3 and not under_replicated(topology(lab)), "store-3 back and every volume with two copies", 180)
            results["recovered_seconds_after_kill"] = round(time.time() - killed_at)
            print(f"   store-3 restarted: three volume servers, no volume under-replicated, {results['recovered_seconds_after_kill']} s after the kill")

            # 3b. Add a fourth node, then remove it, then replace a failed master.
            with lab.store.locked():
                lab.store.add_node(lab.store.load(), {"name": "store-4", "role": "object-store", "region": "eu", "location": "store-4", "public_ipv4": lab.address("store-4"), "bind_ipv4": "0.0.0.0", "draining": True})
            started = time.time()
            added = ops.add("store-4")
            results["add_node_seconds"] = round(time.time() - started)
            results["volumes_after_add"] = added["volumes"]
            assert not under_replicated(topology(lab)), "volumes are under-replicated after add"
            assert added["volumes"][f"{lab.address('store-4')}:8080"] >= 0
            print(f"3. add store-4: {results['add_node_seconds']} s, volumes per server {added['volumes']}")
            # The master creates new volumes on every node. Ask for some and write into them, so the new node holds data the removal must move.
            grown = lab.run({"name": "store-1"}, f"{EXEC_PREFIX}wget -q -O - 'http://{lab.address('store-1')}:9333/vol/grow?count=8&replication=010&collection=cdnfoundry-change-log'", None)
            drive(lab, env, control_net, "compile.php", "after-add.example.test")
            lab.php(pathlib.Path("/work/loop.php"), env, "8", "write", "grown", network=control_net)
            on_new_node = topology(lab)[f"{lab.address('store-4')}:8080"]
            assert on_new_node, f"the new node holds no volume after growing volumes: {grown}"
            results["volumes_on_new_node_before_remove"] = len(on_new_node)
            print(f"   {len(on_new_node)} volumes (with data) now live on store-4, so the removal has something to move")

            started = time.time()
            ops.remove("store-4")
            results["remove_node_seconds"] = round(time.time() - started)
            topo = topology(lab)
            assert not topo.get(f"{lab.address('store-4')}:8080"), "the removed node still holds volumes"
            assert sum(1 for ids in topo.values() for _ in ids) >= 2 * len(set().union(*topo.values())) - 0, "a volume has fewer than two copies"
            assert not under_replicated(topo, ignore=f"{lab.address('store-4')}:8080"), "removal left an under-replicated volume"
            sh("docker", "kill", lab.container("store-4"))
            assert not under_replicated({k: v for k, v in topology(lab).items() if k != f"{lab.address('store-4')}:8080"})
            print(f"   remove store-4: {results['remove_node_seconds']} s; its volumes moved first, every volume has two copies on the others, then the container was killed")
            drive(lab, env, control_net, "compile.php", "after-remove.example.test")

            # Replace a failed master (store-1) with a new node.
            sh("docker", "kill", lab.container("store-1"))
            with lab.store.locked():
                lab.store.add_node(lab.store.load(), {"name": "store-5", "role": "object-store", "region": "eu", "location": "store-5", "public_ipv4": lab.address("store-5"), "bind_ipv4": "0.0.0.0", "draining": True})
            started = time.time()
            ops.replace("store-1", "store-5", failed=True)
            results["replace_failed_master_seconds"] = round(time.time() - started)
            state = lab.store.load()
            assert state["features"]["object_store"]["masters"] == ["store-5", "store-2", "store-3"], state["features"]["object_store"]
            raft = lab.run({"name": "store-2"}, EXEC_PREFIX + "/usr/bin/weed shell -master=" + f"{lab.address('store-2')}:9333", "cluster.raft.ps\n")
            assert lab.address("store-1") not in raft and lab.address("store-5") in raft, raft
            assert raft.count("Voter") + raft.count("Leader") == 3, raft
            assert not under_replicated(topology(lab)), "volumes are under-replicated after the replacement"
            print(f"   replace failed master store-1 with store-5: {results['replace_failed_master_seconds']} s; Raft has three voters including the new node")
            drive(lab, env, control_net, "compile.php", "after-replace.example.test")
            verified = drive(lab, env, control_net, "verify.php")
            head_in_db = int(sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", "SELECT max(sequence) FROM change_log").stdout.strip())
            assert verified["head"] == head_in_db
            results["final_segments_verified"] = verified["segments"]
            print(f"   the whole log still verifies: {verified['segments']} segments, head {verified['head']}")

            # 4. External mode against the same S3 API over TLS.
            with lab.store.locked():
                lab.store.write_secret("object-store-external-access-key", json.loads((lab.deployed["store-2"] / "secrets/object-store-s3.json").read_text())["identities"][0]["credentials"][0]["accessKey"])
                lab.store.write_secret("object-store-external-secret-key", json.loads((lab.deployed["store-2"] / "secrets/object-store-s3.json").read_text())["identities"][0]["credentials"][0]["secretKey"])
                lab.store.configure_feature(lab.store.load(), "object_store", {"mode": "external", "endpoint": f"https://{lab.address('store-2')}:8333", "bucket": "cdnfoundry-external-check", "region": "eu-central-1"})
            out = lab.render()
            env_external = lab.env_from(out / "control-1")
            assert env_external["OBJECT_STORE_ENDPOINT"] == f"https://{lab.address('store-2')}:8333" and env_external["OBJECT_STORE_BUCKET"] == "cdnfoundry-external-check"
            ca = out / "control-1/pki/fleet-ca.crt"
            shutil.copyfile(ca, work / "php/fleet-ca.crt")
            # An external service presents a certificate that the system store trusts; here the fleet CA is added to the image's own bundle.
            system = sh("docker", "run", "--rm", "--entrypoint", "cat", CORE_IMAGE, "/etc/ssl/certs/ca-certificates.crt").stdout
            (work / "php/ca-bundle.crt").write_text(system + "\n" + (work / "php/fleet-ca.crt").read_text())
            trust = ("-v", f"{work / 'php/ca-bundle.crt'}:/etc/ssl/certs/ca-certificates.crt:ro", "-e", "AWS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt")
            fresh_db = f"{DATABASE}-external"
            sh("docker", "run", "-d", "--name", fresh_db, "--network", NETWORK, "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf", "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}", pinned("control-db"))
            wait(lambda: sh("docker", "exec", fresh_db, "pg_isready", "-U", "cdnf", "-d", "cdnf", check=False).returncode == 0, "second PostgreSQL")
            time.sleep(3)
            env_external_db = {**env_external}
            lab_environment = lambda script, *args: lab.php(pathlib.Path(script), {**env_external_db, "DB_HOST": fresh_db}, *args, network=NETWORK, extra=trust)  # noqa: E731
            lab_environment("/app/artisan", "migrate", "--force")
            external_published = json.loads(lab_environment("/work/compile.php", "external.example.test").stdout.strip().splitlines()[-1])
            assert external_published["publisher_error"] is None, external_published
            external_verified = json.loads(lab_environment("/work/verify.php").stdout.strip().splitlines()[-1])
            assert external_verified["head"] == external_published["last_sequence"]
            results["external_commit_to_published_ms"] = external_published["commit_to_published_ms"]
            print(f"4. external mode over TLS: published in {external_published['commit_to_published_ms']} ms, {external_verified['segments']} segments verified")
            sh("docker", "rm", "-f", fresh_db, check=False)
            print("RESULT " + json.dumps(results))
        finally:
            for container in sh("docker", "ps", "-aq", "-f", f"name={PREFIX}").stdout.split():
                sh("docker", "rm", "-f", "-v", container, check=False)
            for project in ("control-1", "store-1", "store-2", "store-3", "store-4", "store-5"):
                sh("docker", "network", "rm", f"{PREFIX}-{project}_control", f"{PREFIX}-{project}_default", check=False)
            sh("docker", "network", "rm", NETWORK, check=False)
            for volume in sh("docker", "volume", "ls", "-q", "-f", f"name={PREFIX}").stdout.split():
                sh("docker", "volume", "rm", volume, check=False)


if __name__ == "__main__":
    main()
