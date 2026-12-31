#!/usr/bin/env python3
"""Run the manual Compose guide's backup, restore, and single-node object store on a disposable control host.

The control host is installed by running the control blocks of docs/deployment/manual/small-installation.md, up to the
registration of the DNS primary, with the machinery of `manual_compose_install.py`. A SeaweedFS S3 service on the same
private network stands in for the operator's backup provider. Then, as docs/deployment/manual/maintain.md says:

1. back up (the page's `.env.prod` block and command);
2. lose the control host's containers and volumes, keeping only the files the page says to keep;
3. restore, find the snapshot ID the way the page says, and check that the administrator and the DNS identity are back.

Last, it turns on the single-node object store as docs/deployment/manual/node-types.md says and checks that the change
log reaches it.

Images: CDNF_MANUAL_IMAGES, as in `manual_compose_install.py`; only core, web, edge-control, and mmdb-updater are used.
Set CDNF_MANUAL_KEEP=1 to keep the containers after the run.
"""

import json
import pathlib
import re
import sys

import manual_compose_install as install

MAINTAIN = install.ROOT / "docs/deployment/manual/maintain.md"
NODE_TYPES = install.ROOT / "docs/deployment/manual/node-types.md"
S3_IMAGE = "chrislusf/seaweedfs:4.58@sha256:f26673b1a6c7545d8b68f70513ebe07b71d2c5d1173357039e5b679bcb5ea168"
S3_ADDRESS = f"{install.SUBNET}.40"
ACCESS_KEY, SECRET_KEY = "manual-backup-key", "manual-backup-secret-for-a-disposable-store"

# A new installation has an empty change log, so republishing queues nothing and the store stays empty. This appends one
# entry and waits for the workers to write it: the head must appear in the store within a minute.
PUBLISH = """
App\\Actions\\AppendChangeLogEntries::execute([["kind" => "domain", "key" => "manual-check.example.test", "body" => ["n" => 1]]]);
$found = false;
for ($i = 0; $i < 60 && ! $found; $i++) {
    sleep(1);
    try { $found = Illuminate\\Support\\Facades\\Storage::disk("change_log")->exists("head.json"); } catch (Throwable $e) {}
}
echo "HEAD:", $found ? 1 : 0;
"""


def section(page: pathlib.Path, anchor: str) -> str:
    text = page.read_text(encoding="utf-8")
    found = re.search(r"^## [^\n]*\{#" + anchor + r"\}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not found:
        raise SystemExit(f"{page.name} has no section {anchor}")
    return found.group(1)


def fenced(text: str, language: str) -> list[str]:
    # A block inside a list item is indented with its fence, and only by as much.
    return [re.sub("^" + indent, "", body, flags=re.M) for indent, body in re.findall(r"^( *)```" + language + r"\n(.*?)^ *```$", text, re.M | re.S)]


def start_s3() -> None:
    directory = install.DATA / "s3"
    directory.mkdir(parents=True)
    (directory / "s3.json").write_text(json.dumps({"identities": [{"name": "backup", "credentials": [
        {"accessKey": ACCESS_KEY, "secretKey": SECRET_KEY}], "actions": ["Admin", "Read", "Write", "List"]}]}))
    install.run("docker", "run", "-d", "--name", f"{install.PREFIX}-s3", "--network", install.PREFIX, "--ip", S3_ADDRESS,
                "-v", f"{directory}:/cfg:ro", S3_IMAGE, "server", "-dir=/data", "-s3", "-s3.config=/cfg/s3.json", "-ip.bind=0.0.0.0")


def query(shell: install.Shell, sql: str) -> str:
    output = shell.run_script(f"dc --profile control exec -T control-db psql -U cdnf -d cdnf -Atc \"{sql}\" | sed 's/^/ROW:/'")
    return "\n".join(line.strip()[4:] for line in output.splitlines() if line.strip().startswith("ROW:"))


def control_blocks(full: dict[str, str]) -> list[str]:
    result = []
    for hosts, reason, body in install.blocks():
        if "control" not in hosts or reason:
            continue
        if body.startswith("export CONTROL_IP"):
            for documented, host in install.DOCUMENTED.items():
                body = body.replace(documented, full[host])
        result.append(body)
        if "register-primary" in body:
            return result
    raise SystemExit("the page no longer registers the DNS primary")


def back_up(control: install.Shell) -> None:
    text = section(MAINTAIN, "back-up")
    control.run_script("cd /opt/cdnfoundry\n(umask 077; openssl rand -hex 32 > /etc/cdnfoundry/secrets/restic-password)\n"
                       "chgrp 82 /etc/cdnfoundry/secrets/restic-password && chmod 0640 /etc/cdnfoundry/secrets/restic-password")
    values = {"RESTIC_REPOSITORY": f"s3:http://{S3_ADDRESS}:8333/backups/cdnfoundry-control",
              "BACKUP_ACCESS_KEY_ID": ACCESS_KEY, "BACKUP_SECRET_ACCESS_KEY": SECRET_KEY}
    for line in fenced(text, "ini")[0].strip().splitlines():
        name, documented = line.split("=", 1)
        control.run_script(f"set_env {name} '{values.get(name, documented)}'")
    control.run_script("dc --profile control up -d --wait --wait-timeout 300")
    for block in fenced(text, "bash"):
        output = control.run_script(block)
    assert '"status":"succeeded"' in output, output[-3000:]


def restore(control: install.Shell) -> None:
    # The replacement host: nothing is left of the containers and their volumes; the files of the host are.
    control.run_script("dc --profile '*' down -v --remove-orphans")
    control.run_script(
        "dc --profile control up -d --wait --wait-timeout 300 control-db redis cache mmdb-updater\n"
        "dc --profile control exec -T control-db sh -c 'until pg_isready -q -h 127.0.0.1 -U cdnf -d cdnf; do sleep 2; done'\n"
        "dc --profile control --profile tools run --rm migrate")
    text = section(MAINTAIN, "restore")
    listing, command = fenced(text, "bash")
    output = control.run_script(listing)
    # The terminal puts cursor codes before the line that follows Compose's progress display.
    output = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\r", "", output)
    found = re.search(r"^([0-9a-f]{8})\s.*cdnfoundry-control", output, re.M)
    assert found, output[-3000:]
    output = control.run_script(command.replace("<snapshot ID>", found.group(1)))
    assert "Restore completed" in output, output[-3000:]
    control.run_script("dc --profile control up -d --wait --wait-timeout 300\ncurl --fail --silent --show-error http://127.0.0.1:8080/api/ready")


def object_store(control: install.Shell) -> None:
    text = section(NODE_TYPES, "object-store")
    identity = fenced(text, "json")[0].replace("<access key>", "manual-store-key").replace("<secret key>", "manual-store-secret-disposable")
    control.run_script(f"cat > /etc/cdnfoundry/secrets/object-store-s3.json <<'JSON'\n{identity}JSON\n"
                       "chgrp 1000 /etc/cdnfoundry/secrets/object-store-s3.json && chmod 0640 /etc/cdnfoundry/secrets/object-store-s3.json")
    for name, value in (("OBJECT_STORE_S3_CONFIG_FILE", "/etc/cdnfoundry/secrets/object-store-s3.json"),
                        ("OBJECT_STORE_ENABLED", "true"), ("OBJECT_STORE_ENDPOINT", "http://object-store:8333"),
                        ("OBJECT_STORE_ACCESS_KEY", "manual-store-key"), ("OBJECT_STORE_SECRET_KEY", "manual-store-secret-disposable"),
                        ("OBJECT_STORE_BUCKET", "cdnfoundry-change-log")):
        control.run_script(f"set_env {name} {value}")
    for block in fenced(text, "bash"):
        if "--profile object-store up" in block or "change-log:republish" in block or "--profile control up" in block:
            print(control.run_script(block)[-600:])


def main() -> int:
    full = dict(install.ADDRESSES)
    page = control_blocks(full)
    install.ADDRESSES = {"control": full["control"]}
    install.COMPONENTS = ("core", "web", "edge-control", "mmdb-updater")
    install.UNUSED = ("edge-runtime", "edge-agent", "edge-gateway", "lightning-stream", "control-db")
    try:
        install.run("docker", "network", "create", "--subnet", f"{install.SUBNET}.0/24", install.PREFIX)
        install.start_hosts(install.publish_images())
        start_s3()
        control = install.Shell("control")
        for body in page:
            output = control.run_script(body)
            if "cdnf:admin:create" in body:
                assert "created." in output, output[-2000:]
        print("control host installed", flush=True)
        before = query(control, "select (select count(*) from users), (select platform_domain from platform_dns_settings limit 1)")
        back_up(control)
        print("backup succeeded", flush=True)
        restore(control)
        after = query(control, "select (select count(*) from users), (select platform_domain from platform_dns_settings limit 1)")
        assert before and before == after, (before, after)
        print(f"restore brought back users|platform zone = {after}", flush=True)
        object_store(control)
        output = control.run_script(
            f"dc --profile control exec -T -e HOME=/tmp core php artisan tinker --execute='{PUBLISH}'")
        assert "HEAD:1" in output, output[-3000:]
        print("the object store holds the change log head")
        print("manual_compose_backup=passed")
        return 0
    finally:
        if not install.os.environ.get("CDNF_MANUAL_KEEP"):
            install.run("docker", "rm", "-fv", f"{install.PREFIX}-s3", check=False)
            install.cleanup()


if __name__ == "__main__":
    sys.exit(main())
