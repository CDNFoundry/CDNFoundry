#!/usr/bin/env python3
"""Run the operations of the manual Compose guide that need more than the small installation, on disposable hosts.

Each operation follows its section of docs/deployment/manual/node-types.md or optional-features.md: the commands and the
configuration files come from the page, and only the example addresses, names and passwords are replaced. An operation that
fails is reported and the next one still runs; the last line is `manual_compose_operations=passed` only when all passed.

    python3 tests/e2e/manual_compose_operations.py [monitoring] [usage] [packet-filter] [external-store] [distributed-store] [database] [standby]

The control host is installed with the control blocks of the small installation. Three more hosts, `db-1`, `db-2` and `db-3`,
hold only a checkout and an environment file. Everything is removed at the end; CDNF_MANUAL_KEEP=1 keeps it.
Images: CDNF_MANUAL_IMAGES as in `manual_compose_install.py`; core, web, edge-control, mmdb-updater, edge-gateway and control-db.
Where grafana.com refuses downloads, CDNF_MANUAL_GRAFANA_PLUGINS names a directory with the pinned plugin, unpacked.
"""

import os
import re
import sys
import time
import traceback

import manual_compose_backup as backup
import manual_compose_install as install
from manual_compose_backup import fenced, query, section

NODE_TYPES = backup.NODE_TYPES
OPTIONAL = install.ROOT / "docs/deployment/manual/optional-features.md"
EXTRA = {"db-1": f"{install.SUBNET}.41", "db-2": f"{install.SUBNET}.42", "db-3": f"{install.SUBNET}.43"}
PASSWORDS = {"CONTROL_REPLICATION_PASSWORD": "manual-replication-password", "PATRONI_RESTAPI_PASSWORD": "manual-patroni-password",
             "USAGE_DB_PASSWORD": "manual-usage-password"}
OVERRIDE = 'dc() { docker compose --env-file .env.prod -f compose.prod.yml -f compose.override.yml "$@"; }'
KIT = "/root/cdnf-kit/pki"

shells: dict[str, install.Shell] = {}
control_address = install.ADDRESSES["control"]


def write(host: str, path: str, content: str, mode: str = "0644") -> None:
    shells[host].run_script(f"mkdir -p \"$(dirname {path})\"\ncat > {path} <<'CONTENT_OF_FILE'\n{content.rstrip()}\nCONTENT_OF_FILE\nchmod {mode} {path}")


def copy(source: str, path: str, host: str, target: str) -> None:
    content = install.run("docker", "exec", f"{install.PREFIX}-{source}", "cat", path).stdout
    write(host, target, content, "0600")


def certificate(name: str, address: str) -> None:
    """A server certificate for an address, signed by the server CA, as the page asks for."""
    shells["control"].run_script(
        f"(umask 077; cd {KIT}\nopenssl ecparam -name prime256v1 -genkey -noout -out {name}.key\n"
        f"openssl req -new -sha256 -key {name}.key -out {name}.csr -subj '/CN={name}' -addext 'subjectAltName=IP:{address}' -addext 'extendedKeyUsage=serverAuth'\n"
        f"openssl x509 -req -sha256 -days 30 -in {name}.csr -CA edge-server-ca.crt -CAkey edge-server-ca.key -CAcreateserial -copy_extensions copy -out {name}.crt)")


def wait_for(host: str, command: str, expected: str, seconds: int = 180) -> str:
    deadline = time.monotonic() + seconds
    while True:
        output = shells[host].run_script(f"{{ {command} ; }} 2>&1 || true")
        if re.search(expected, output):
            return output
        if time.monotonic() > deadline:
            raise AssertionError(f"{host}: `{command}` never showed {expected}\n{output[-3000:]}")
        time.sleep(4)


def shell_blocks(text: str, *containing: str) -> list[str]:
    found = [block for block in fenced(text, "bash") if any(part in block for part in containing)]
    if len(found) != len(containing):
        raise AssertionError(f"the page no longer has the blocks {containing}")
    return found


def lines_for(block: str, comment: str) -> str:
    """The commands of a block whose trailing comment names the host they run on."""
    return "\n".join(line for line in block.splitlines() if comment in line)


def usage() -> str:
    text = section(NODE_TYPES, "usage-database")
    host, address = "db-1", EXTRA["db-1"]
    certificate("usage", address)
    copy("control", f"{KIT}/usage.crt", host, "/opt/cdnfoundry/pki/node.crt")
    copy("control", f"{KIT}/usage.key", host, "/opt/cdnfoundry/pki/node.key")
    write(host, "/opt/cdnfoundry/usage/pg_hba.conf", fenced(text, "text")[0].replace("192.0.2.10", control_address))
    write(host, "/opt/cdnfoundry/compose.override.yml", fenced(text, "yaml")[0])
    commands = shell_blocks(text, "--profile usage up")[0]
    shells[host].run_script(f"set_env USAGE_DB_PASSWORD {PASSWORDS['USAGE_DB_PASSWORD']}\n{OVERRIDE}\n{lines_for(commands, '# usage host')}")
    for name, value in (("USAGE_DB_HOST", address), ("USAGE_DB_PASSWORD", PASSWORDS["USAGE_DB_PASSWORD"]), ("USAGE_DB_SSLMODE", "verify-full"),
                        ("USAGE_DB_CA_FILE", "/etc/cdnfoundry/pki/edge-server-ca.crt")):
        shells["control"].run_script(f"set_env {name} '{value}'")
    output = shells["control"].run_script(lines_for(commands, "# control node") + "\ndc --profile control up -d --wait --wait-timeout 300")
    assert "usage" in output, output[-2000:]
    tables = shells[host].run_script("dc --profile usage exec -T usage-db psql -U cdnfoundry_usage -d cdnfoundry_usage -Atc \"select 'TABLES:' || count(*) from information_schema.tables where table_schema = 'public'\"")
    assert int(re.search(r"TABLES:(\d+)", tables).group(1)) > 1, tables
    seen = shells["control"].run_script("dc --profile control exec -T -e HOME=/tmp core php artisan tinker --execute='echo \"TLS:\", DB::connection(\"usage\")->selectOne(\"select ssl from pg_stat_ssl where pid = pg_backend_pid()\")->ssl ? 1 : 0;'")
    assert "TLS:1" in seen, seen[-2000:]
    return "migrated over verified TLS; the application connects to it"


def packet_filter() -> str:
    text = section(OPTIONAL, "packet-filter")
    host = "db-1"
    network = f"{install.SUBNET}.0/24"
    write(host, "/opt/cdnfoundry/compose.override.yml", fenced(text, "yaml")[0].replace("203.0.113.0/24,10.213.0.0/16", network)
          .replace('PACKET_FILTER_CONFIRM_SECONDS: "180"', 'PACKET_FILTER_CONFIRM_SECONDS: "45"'))
    up, status, confirm = shell_blocks(text, "packet-filter confirm")[0].strip().splitlines()
    shell = shells[host]
    shell.run_script(f"{OVERRIDE}\n{up}")
    wait_for(host, status, r"attached|\"interfaces\"", 60)
    # The host image has no ip command that knows XDP, so this machine's own one looks into the host's network.
    process = install.run("docker", "inspect", "-f", "{{.State.Pid}}", f"{install.PREFIX}-{host}").stdout.strip()
    attached = lambda: "xdp" in install.run("nsenter", "-t", process, "-n", "ip", "-d", "link", "show", "eth0").stdout
    assert attached(), "no XDP program on the interface"
    # Not confirmed: it detaches by itself. Then once more, confirmed: it stays.
    deadline = time.monotonic() + 90
    while attached():
        assert time.monotonic() < deadline, "an unconfirmed filter did not detach"
        time.sleep(3)
    shell.run_script("dc --profile packet-filter up -d --force-recreate packet-filter")
    wait_for(host, status, r"attached|\"interfaces\"", 60)
    print(shell.run_script(confirm)[-300:])
    time.sleep(60)
    assert attached(), "a confirmed filter detached"
    assert install.run("docker", "exec", f"{install.PREFIX}-control", "ping", "-c1", "-W2", EXTRA[host], check=False).returncode == 0
    off = re.search(r"`(dc --profile packet-filter stop packet-filter)`", text).group(1)
    shell.run_script(off)
    assert not attached(), "the program stayed after the stop"
    return "attaches, detaches when nobody confirms, stays after a confirm, and stop removes it"


def check_store() -> None:
    output = shells["control"].run_script(f"dc --profile control exec -T -e HOME=/tmp core php artisan tinker --execute='{backup.PUBLISH}'")
    assert "HEAD:1" in output, output[-3000:]


def finish_store() -> None:
    for block in shell_blocks(section(NODE_TYPES, "object-store"), "change-log:republish"):
        shells["control"].run_script(block)


def external_store() -> str:
    backup.start_s3()
    for name, value in (("OBJECT_STORE_ENABLED", "true"), ("OBJECT_STORE_ENDPOINT", f"http://{backup.S3_ADDRESS}:8333"), ("OBJECT_STORE_BUCKET", "cdnfoundry-change-log"),
                        ("OBJECT_STORE_ACCESS_KEY", backup.ACCESS_KEY), ("OBJECT_STORE_SECRET_KEY", backup.SECRET_KEY)):
        shells["control"].run_script(f"set_env {name} {value}")
    finish_store()
    check_store()
    return "the change log head is in the outside bucket"


def distributed_store() -> str:
    text = section(NODE_TYPES, "object-store")
    identity = fenced(text, "json")[0].replace("<access key>", "manual-store-key").replace("<secret key>", "manual-store-secret-disposable")
    masters = ",".join(f"{address}:9333" for address in EXTRA.values())
    nodes, balancer = shell_blocks(text, "--profile object-store-node up")[0].strip().splitlines()
    for host, address in EXTRA.items():
        certificate(f"store-{host}", address)
        copy("control", f"{KIT}/store-{host}.crt", host, "/etc/cdnfoundry/store.crt")
        copy("control", f"{KIT}/store-{host}.key", host, "/etc/cdnfoundry/store.key")
        write(host, "/etc/cdnfoundry/store-s3.json", identity, "0640")
        settings = {"OBJECT_STORE_S3_CONFIG_FILE": "/etc/cdnfoundry/store-s3.json", "OBJECT_STORE_TLS_CERTIFICATE": "/etc/cdnfoundry/store.crt",
                    "OBJECT_STORE_TLS_PRIVATE_KEY": "/etc/cdnfoundry/store.key", "OBJECT_STORE_NODE_ADDRESS": address, "OBJECT_STORE_NODE_NAME": host,
                    "OBJECT_STORE_MASTERS": masters, "OBJECT_STORE_RUN_MASTER": "true", "OBJECT_STORE_VOLUME_MAX": "20"}
        shells[host].run_script("chgrp 1000 /etc/cdnfoundry/store.key /etc/cdnfoundry/store-s3.json && chmod 0640 /etc/cdnfoundry/store.key && chmod 0644 /etc/cdnfoundry/store.crt\n"
                                + "\n".join(f"set_env {name} '{value}'" for name, value in settings.items()))
    # A master alone has no quorum, so the three start side by side, as the page says: masters first, and here all are masters.
    for host in EXTRA:
        shells[host].run_script(nodes.replace(" --wait", ""))
    for host in EXTRA:
        shells[host].run_script(nodes)
    status = re.search(r"`(dc --profile object-store-node exec [^`]+cluster/status)`", text).group(1)
    wait_for("db-1", status.replace(" exec ", " exec -T "), r'"Leader"')
    caddyfile = fenced(text, "caddy")[0]
    for documented, address in zip(("203.0.113.21", "203.0.113.22", "203.0.113.23"), EXTRA.values()):
        caddyfile = caddyfile.replace(documented, address)
    write("control", "/opt/cdnfoundry/generated/object-store/Caddyfile", caddyfile)
    shells["control"].run_script(f"mkdir -p pki && install -m 0644 {KIT}/edge-server-ca.crt pki/fleet-ca.crt\n{balancer}")
    for name, value in (("OBJECT_STORE_ENABLED", "true"), ("OBJECT_STORE_ENDPOINT", "http://object-store:8333"), ("OBJECT_STORE_BUCKET", "cdnfoundry-change-log"),
                        ("OBJECT_STORE_ACCESS_KEY", "manual-store-key"), ("OBJECT_STORE_SECRET_KEY", "manual-store-secret-disposable")):
        shells["control"].run_script(f"set_env {name} {value}")
    finish_store()
    check_store()
    # One node goes away: the balancer moves on and a new change still reaches the store.
    shells["db-1"].run_script("dc --profile object-store-node stop object-store-node")
    time.sleep(10)
    check_store()
    shells["db-1"].run_script(nodes)
    return "three nodes elect a leader, the change log reaches them, and reads and writes go on without one node"


def database() -> str:
    text = section(NODE_TYPES, "database-members")
    etcd, patroni, router = fenced(text, "yaml")
    haproxy = fenced(text, "text")[0]
    example = {"10.213.0.1": control_address, "10.213.0.2": EXTRA["db-1"], "10.213.0.4": EXTRA["db-2"]}

    def addressed(content: str) -> str:
        for documented in example:
            content = re.sub(re.escape(documented) + r"(?!\d)", example[documented], content)
        return content

    password = re.search(r"SECRET:(\S+)", shells["control"].run_script("sed -n 's/^CONTROL_DB_PASSWORD=/SECRET:/p' .env.prod")).group(1)
    for host in ("control", "db-1", "db-2"):
        values = {"CONTROL_DB_PASSWORD": password, "CONTROL_REPLICATION_PASSWORD": PASSWORDS["CONTROL_REPLICATION_PASSWORD"],
                  "PATRONI_RESTAPI_PASSWORD": PASSWORDS["PATRONI_RESTAPI_PASSWORD"]}
        shells[host].run_script("\n".join(f"set_env {name} '{value}'" for name, value in values.items()))
    names = {"control": "control-1", "db-1": "db-1", "db-2": "db-2"}
    addresses = {"control": control_address, "db-1": EXTRA["db-1"], "db-2": EXTRA["db-2"]}

    def for_host(content: str, host: str) -> str:
        # The page shows the files of db-1; the cluster list is the same on every host.
        kept = {line: line for line in addressed(content).splitlines() if "INITIAL_CLUSTER:" in line}
        return "\n".join(kept.get(line, line.replace(EXTRA["db-1"], addresses[host]).replace("db-1", names[host])) for line in addressed(content).splitlines())

    overrides = {host: for_host(etcd, host) for host in names}
    # The witness runs only etcd.
    overrides["db-2"] = overrides["db-2"].split("  database-member:")[0]
    for host, override in overrides.items():
        write(host, "/opt/cdnfoundry/compose.override.yml", override)
        shells[host].run_script(OVERRIDE)
    members = {"control": ["etcd:2379", f"{EXTRA['db-1']}:2379", f"{EXTRA['db-2']}:2379"], "db-1": [f"{control_address}:2379", "etcd:2379", f"{EXTRA['db-2']}:2379"]}
    for host, hosts in members.items():
        listed = "\n".join(f"  hosts: {hosts}" if line.strip().startswith("hosts:") else line for line in for_host(patroni, host).splitlines())
        write(host, "/opt/cdnfoundry/generated/database/patroni.yml", listed)
    write("control", "/opt/cdnfoundry/generated/database/haproxy.cfg", addressed(haproxy))
    before = query(shells["control"], "select count(*) from users")

    steps = re.findall(r"^\d\. (.*)$", text, re.M)
    commands = [re.findall(r"`([^`]+)`", step) for step in steps]
    shells["control"].run_script(commands[0][0])
    for host in ("db-2", "db-1"):
        shells[host].run_script(commands[0][0])
    wait_for("db-2", commands[1][1].replace(" exec etcd", " exec -T etcd"), r"(is healthy[\s\S]*){3}")
    shells["control"].run_script(next(c for c in commands[2] if c.startswith("printf")).replace("<password>", PASSWORDS["CONTROL_REPLICATION_PASSWORD"]))
    stop, member, restart = [c for c in commands[3] if c.startswith("dc ")]
    shells["control"].run_script(f"{stop}\n{member}")
    write("control", "/opt/cdnfoundry/compose.override.yml", overrides["control"].rstrip() + "\n" + router.replace("services:\n", ""))
    shells["control"].run_script(restart)
    shells["db-1"].run_script(commands[4][0])
    listing = re.search(r"\*\*Check:\*\* `([^`]+patronictl[^`]+list)`", text).group(1).replace(" exec database-member", " exec -T database-member")
    wait_for("control", listing, r"Leader[\s\S]*Sync Standby[^\n]*streaming|Sync Standby[^\n]*streaming[\s\S]*Leader", 300)

    def through_router(sql: str) -> str:
        return shells["control"].run_script(f"dc --profile control exec -T control-db sh -c \"PGPASSWORD='{password}' psql -h 127.0.0.1 -U cdnf -d cdnf -Atc \\\"{sql}\\\"\" | sed 's/^/ROW:/'")

    assert f"ROW:{before}" in through_router("select count(*) from users"), "the data is not behind the router"
    # Lose the primary: the standby takes over by itself and the application answers again.
    shells["control"].run_script("dc --profile database-member stop database-member")
    began = time.monotonic()
    wait_for("db-1", listing, r"db-1[^\n]*Leader", 120)
    wait_for("control", "curl --silent --show-error http://127.0.0.1:8080/api/ready", r'"ready"', 180)
    took = time.monotonic() - began
    assert f"ROW:{before}" in through_router("select count(*) from users")
    shells["control"].run_script(member)
    wait_for("control", listing, r"control-1[^\n]*(Sync Standby|Replica)[^\n]*streaming", 300)
    return f"failover on, the primary stopped, the standby took over and the panel was ready again within {took:.0f} s, and the old primary came back as a standby"


def standby() -> str:
    text = section(NODE_TYPES, "control-standby")
    nodes = {"control": ("control-1", "active", control_address, EXTRA["db-1"]), "db-1": ("control-2", "standby", EXTRA["db-1"], control_address)}
    valkey = re.search(r"VALKEY:(\S+)", shells["control"].run_script("sed -n 's/^requirepass /VALKEY:/p' /etc/cdnfoundry/secrets/valkey.conf")).group(1)
    password = PASSWORDS["CONTROL_REPLICATION_PASSWORD"]
    # The second control host starts as a copy of the files of the first.
    for path in ("/etc/cdnfoundry", "/opt/cdnfoundry/.env.prod", "/opt/cdnfoundry/generated"):
        packed = install.subprocess.run(["docker", "exec", f"{install.PREFIX}-control", "tar", "-C", "/", "-cf", "-", path.lstrip("/")], capture_output=True, check=True).stdout
        install.subprocess.run(["docker", "exec", "-i", f"{install.PREFIX}-db-1", "tar", "-C", "/", "-xf", "-"], input=packed, check=True)
    for host, (name, role, own, peer) in nodes.items():
        def addressed(content: str) -> str:
            return content.replace("10.213.0.1:", f"{own}:").replace("10.213.0.2/", f"{peer}/")

        shells[host].run_script(fenced(text, "bash")[0])
        write(host, "/opt/cdnfoundry/ha/ha.env", f"HA_NODE={name}\nHA_ROLE={role}\nHA_SELF_ADDRESS={own}\nHA_PEER_ADDRESS={peer}\nHA_CONTROL_DB_PORT=5432\nHA_PDNS_DB_PORT=5433", "0600")
        write(host, "/opt/cdnfoundry/ha/pg_hba.conf", addressed(fenced(text, "text")[0]))
        write(host, "/opt/cdnfoundry/ha/replication.pgpass", f"{peer}:5432:*:replicator:{password}\n{peer}:5433:*:replicator:{password}", "0600")
        write(host, "/etc/cdnfoundry/secrets/replication-password", password, "0640")
        write(host, "/etc/cdnfoundry/secrets/valkey-cache.conf", f"requirepass {valkey}", "0640")
        write(host, "/etc/cdnfoundry/secrets/valkey.conf", f"requirepass {valkey}\nmasterauth {valkey}" + (f"\nreplicaof {peer} 6379" if role == "standby" else ""), "0640")
        write(host, "/opt/cdnfoundry/compose.override.yml", addressed(fenced(text, "yaml")[0]))
        shells[host].run_script(f"chown 70:70 ha/replication.pgpass; chgrp 1000 secrets/valkey.conf secrets/valkey-cache.conf\nset_env CONTROL_NODE_NAME {name}\nset_env CONTROL_PEER_ADDRESSES {peer}\n{OVERRIDE}")
    active, passive = shells["control"], shells["db-1"]
    before = query(active, "select count(*) from users")
    active.run_script("./ha/prepare-source.sh\ndc --profile control up -d --wait --wait-timeout 300")
    passive.run_script("./ha/seed-standby.sh")
    streaming = r'"control_db":\{[^}]*"streaming_replicas":1[^}]*\},"pdns_db":\{[^}]*"streaming_replicas":1'
    wait_for("control", "./ha/status.sh", streaming, 120)
    positions = re.search(r"^(control-db=\S+)", active.run_script("./ha/demote.sh"), re.M).group(1).strip()
    passive.run_script(f"./ha/promote.sh '{positions}'\ndc --profile control up -d")
    wait_for("db-1", "curl --silent --show-error http://127.0.0.1:8080/api/ready", r'"ready"', 240)
    assert query(passive, "select count(*) from users") == before, "the data is not on the promoted node"
    rejoined = active.run_script("./ha/rejoin.sh 2>&1")
    wait_for("db-1", "./ha/status.sh", streaming, 120)
    way = "with pg_rewind" if "control-db rewound" in rejoined else "with a new copy"
    return f"both databases stream, the switchover keeps the data, the promoted node is ready, and the old one came back {way}"


def monitoring() -> str:
    """Metrics, logs, and analytics on the control host, started twice: the second start finds the files of the first."""
    commands = [block for block in fenced(section(NODE_TYPES, "monitoring-and-logs"), "bash") if "clickhouse-migrate" in block][0]
    commands = "\n".join(line for line in commands.splitlines() if "# on its own host" not in line)
    if plugins := os.environ.get("CDNF_MANUAL_GRAFANA_PLUGINS"):
        install.run("docker", "cp", f"{plugins}/.", f"{install.PREFIX}-control:/var/tmp/grafana-plugins")
        shells["control"].run_script("dc --profile telemetry run --rm --no-deps -v /var/tmp/grafana-plugins:/seed:ro --entrypoint cp grafana-plugins-init -r /seed/. /plugins/")
    for _ in range(2):
        shells["control"].run_script(commands)
        shells["control"].run_script("dc --profile telemetry restart")
    answer = shells["control"].run_script("dc --profile telemetry exec -T clickhouse sh -c 'clickhouse-client -u cdnf --password \"$CLICKHOUSE_PASSWORD\" -q \"select concat(toString(count() > 5), char(58), char(79), char(75)) from system.tables where database = currentDatabase() or database = char(99,100,110,102)\"'")
    assert "1:OK" in answer, answer[-2000:]
    wait_for("control", "dc --profile telemetry exec -T prometheus wget -qO- http://127.0.0.1:9090/-/ready", "Ready")
    return "ClickHouse keeps its tables over a restart, Prometheus is ready"


OPERATIONS = {"monitoring": monitoring, "usage": usage, "packet-filter": packet_filter, "external-store": external_store, "distributed-store": distributed_store, "database": database, "standby": standby}


def main() -> int:
    if set(sys.argv[1:]) - set(OPERATIONS):
        raise SystemExit(f"choose from: {' '.join(OPERATIONS)}")
    # Always in this order: after `standby` the control host is the read-only one, and nothing else can be set up on it.
    chosen = [name for name in OPERATIONS if name in (sys.argv[1:] or OPERATIONS)]
    full = dict(install.ADDRESSES)
    page = backup.control_blocks(full)
    shared = [body for hosts, reason, body in install.blocks() if len(hosts) == len(full) and not reason]
    install.ADDRESSES = {"control": full["control"], **EXTRA}
    install.HOSTNAMES.update({host: host for host in EXTRA})
    install.COMPONENTS = ("core", "web", "edge-control", "mmdb-updater", "edge-gateway", "control-db")
    install.UNUSED = ("edge-runtime", "edge-agent", "lightning-stream")
    results = {}
    try:
        install.run("docker", "network", "create", "--subnet", f"{install.SUBNET}.0/24", install.PREFIX)
        install.start_hosts(install.publish_images())
        for host in install.ADDRESSES:
            shells[host] = install.Shell(host)
        for body in page:
            shells["control"].run_script(body)
        for host in EXTRA:
            for body in shared:
                shells[host].run_script(body)
            shells[host].run_script('dc() { docker compose --env-file .env.prod -f compose.prod.yml "$@"; }')
        print("control host installed", flush=True)
        for name in chosen:
            began = time.monotonic()
            try:
                results[name] = f"passed ({OPERATIONS[name]()})"
            except (AssertionError, SystemExit) as error:
                traceback.print_exc()
                results[name] = f"FAILED: {str(error)[-1500:]}"
            print(f"{name}: {results[name]} [{time.monotonic() - began:.0f} s]", flush=True)
        install.container_limits(shells)
        passed = all(result.startswith("passed") for result in results.values())
        print(f"manual_compose_operations={'passed' if passed else 'failed'}")
        return 0 if passed else 1
    finally:
        if install.os.environ.get("CDNF_MANUAL_KEEP"):
            print(f"kept: containers and network {install.PREFIX}")
        else:
            install.run("docker", "rm", "-fv", f"{install.PREFIX}-s3", check=False)
            install.cleanup()


if __name__ == "__main__":
    wanted = sys.argv[1:] or list(OPERATIONS)
    if {"database", "standby"} <= set(wanted):
        # Both replace the control database, so each starts from a fresh installation.
        runs = [[name for name in wanted if name != "standby"], ["standby"]]
        sys.exit(max([install.subprocess.run([sys.executable, __file__, *names]).returncode for names in runs]))
    sys.exit(main())
