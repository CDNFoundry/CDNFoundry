---
title: "Manual Compose: node types"
description: Files, ports, firewall rules, start order, and a working check for each kind of CDNFoundry host run with Docker Compose alone.
---

# Node types

A node type is a set of Compose profiles on one host. Each section below lists the files, ports, firewall rules, start order, and a check. Prepare the host first ([prepare hosts](prepare-hosts.md)).

Every command runs in `/opt/cdnfoundry`. These examples use a shortcut:

```bash
cd /opt/cdnfoundry
dc() { docker compose --env-file .env.prod -f compose.prod.yml "$@"; }
```

A section that adds `compose.override.yml` needs it in the shortcut, or Compose does not read it:

```bash
dc() { docker compose --env-file .env.prod -f compose.prod.yml -f compose.override.yml "$@"; }
```

| Node type | Profiles | Public ports |
| --- | --- | --- |
| [Control](#control) | `control` | TCP 80, 443, 8443; UDP 443; TCP and UDP 5300 from DNS hosts |
| [Control standby](#control-standby) | `control`, partly | None until promoted |
| [Application](#application-node) | `application` | None |
| [Database members](#database-members) | `database-etcd`, `database-member` | None |
| [DNS](#dns) | `dns` and `edge` | UDP and TCP 53 |
| [Edge](#edge) | `edge` | TCP 80 and 443; UDP 443 with HTTP/3 |
| [Regional hub](#regional-hub) | `hub` | TCP 8443 for edges |
| [Object store](#object-store) | `object-store-node`, or `object-store` on control | None |
| [Usage database](#usage-database) | `usage` | None |
| [Monitoring and logs](#monitoring-and-logs) | `telemetry`, `logs` | TCP 80, 443 and 8444 on a dedicated host |

A migration never runs by itself. `migrate`, `pdns-migrate`, and `clickhouse-migrate` are one-off services in the `tools` profile.

::: warning What was run
Run on test containers: control, DNS and edge through [the small installation](small-installation.md), a standby with a switch in both directions, database failover, the usage database, and the object store on one host and spread over several. The other node types were checked against the Compose files and the code and were not run. Try each one on a test host first.
:::

## Control {#control}

One host: panels, API, queue workers, control database, two Valkey instances, the hidden DNS primary, and the public gateway.

| Item | Value |
| --- | --- |
| Files | `.env.prod`; `generated/allowlists/`; identity CA certificate and key, server CA certificate, edge-control certificate and key; metrics token, edge proxy secret, Valkey configuration files |
| Ports | 80, 443 and UDP 443 (gateway), 8443 (`EDGE_CONTROL_BIND`, mutual TLS), 5300 (zone transfer), 8444 (telemetry ingestion, only listed sources) |
| Firewall | Admit 5300 (TCP and UDP) from the DNS hosts only, in `DOCKER-USER`. The gateway checks the sources of 8444 and of `/admin` itself |

Start order, then the check:

```bash
dc --profile control pull
dc --profile control up -d --wait control-db redis cache mmdb-updater
dc --profile control exec -T control-db sh -c 'until pg_isready -q -h 127.0.0.1 -U cdnf -d cdnf; do sleep 2; done'
dc --profile control --profile tools run --rm migrate
dc --profile control up -d --wait pdns-db
dc --profile control exec -T pdns-db sh /usr/local/bin/ensure-pdns-runtime.sh
dc --profile control --profile tools run --rm pdns-migrate
dc --profile control up -d --wait
curl --fail http://127.0.0.1:8080/api/ready
curl --fail https://control.ops.example.com/api/health
```

Both `curl` commands answer. Then create the administrator, set the platform DNS identity, and register the primary as in [the small installation](small-installation.md#set-up-dns). Turn on [backups](maintain.md#back-up) before you add customers.

To keep a second PostgreSQL elsewhere, see [remote PostgreSQL](../../operations/remote-databases.md).

## Control standby {#control-standby}

A second control host with copies of both databases and Valkey, promoted by hand. It excludes application nodes and database failover. Read [control-plane high availability](../../operations/control-plane-high-availability.md) first: it explains promotion, fencing, and the limits.

It is the only layout that uses scripts from the repository, in `deploy/production/ha/`. Both control hosts need the same files as a control host, plus:

| File | Content |
| --- | --- |
| `ha/` | The scripts of `deploy/production/ha/` (mode `0700`) |
| `ha/ha.env` | `HA_NODE` (this node's name), `HA_ROLE` (`active` or `standby`), `HA_SELF_ADDRESS`, `HA_PEER_ADDRESS` (private addresses), `HA_CONTROL_DB_PORT=5432`, `HA_PDNS_DB_PORT=5433` |
| `ha/pg_hba.conf` | Access for the host's own containers, and replication from the other control host only (below) |
| `ha/replication.pgpass` | `<peer>:5432:*:replicator:<password>` and the same line for port `5433`; owner `70:70`, mode `0600` |
| `secrets/replication-password`, `secrets/valkey-cache.conf` | The replication password; the cache's `requirepass` line. Both mode `0640`, the second with group `1000` |
| `secrets/valkey.conf` | On both: `requirepass` and `masterauth`. On the standby also `replicaof <active private address> 6379` |
| `compose.override.yml` | Publishes the replication listeners and mounts the files (below) |

`control-2` uses the same secrets and address lists as `control-1`: copy `/etc/cdnfoundry`, `.env.prod`, and `generated/`. The scripts run `docker compose --env-file .env.prod` without `-f` and look for `pki/` and `secrets/` beside it, so give them the names they expect. Compose then also reads `compose.override.yml`. On both hosts:

```bash
cd /opt/cdnfoundry
ln -s compose.prod.yml compose.yml
ln -s /etc/cdnfoundry/pki pki
ln -s /etc/cdnfoundry/secrets secrets
install -d -m 0700 ha
install -m 0700 deploy/production/ha/*.sh ha/
```

`ha/pg_hba.conf` on `control-1`, whose peer has the private address `10.213.0.2`:

```text
local all all trust
host all all 127.0.0.1/32 trust
local replication all trust
host all all 172.16.0.0/12 scram-sha-256
host all all 192.168.0.0/16 scram-sha-256
host replication replicator 10.213.0.2/32 scram-sha-256
host postgres replicator 10.213.0.2/32 scram-sha-256
```

The last line lets a former active node catch up without a full copy. `compose.override.yml` on `control-1`, with its private address `10.213.0.1`:

```yaml
services:
  control-db:
    command: [postgres, -c, hba_file=/etc/postgresql/pg_hba.conf, -c, wal_keep_size=512MB, -c, max_replication_slots=8]
    ports: ["10.213.0.1:5432:5432/tcp"]
    networks: [control, egress]
    volumes:
      - ./ha/pg_hba.conf:/etc/postgresql/pg_hba.conf:ro
      - ./ha/replication.pgpass:/run/secrets/replication.pgpass:ro
  pdns-db:
    command: [postgres, -c, hba_file=/etc/postgresql/pg_hba.conf, -c, wal_keep_size=512MB, -c, max_replication_slots=8]
    ports: ["10.213.0.1:5433:5432/tcp"]
    networks: [dns-private, egress]
    volumes:
      - ./ha/pg_hba.conf:/etc/postgresql/pg_hba.conf:ro
      - ./ha/replication.pgpass:/run/secrets/replication.pgpass:ro
  redis:
    ports: ["10.213.0.1:6379:6379/tcp"]
    networks: [control, egress]
  cache:
    volumes: !override
      - ./secrets/valkey-cache.conf:/run/secrets/valkey.conf:ro
```

Also set `CONTROL_NODE_NAME` and `CONTROL_PEER_ADDRESSES` (the public addresses of the other node) in each `.env.prod`. Admit 5432, 5433, and 6379 only from the peer, in `DOCKER-USER`. Both nodes serve your operator certificate ([management certificates](optional-features.md#own-certificates)), because the standby cannot obtain one while it is idle.

Order: on the active node `./ha/prepare-source.sh`, then on the new standby `./ha/seed-standby.sh`. A planned switchover is `./ha/demote.sh` on the active node, then `./ha/promote.sh '<positions that demote printed>'` on the standby, then `dc --profile control up -d` there, then move the DNS names. A node that was active before comes back with `./ha/rejoin.sh`. `./ha/status.sh` on each node shows its databases, Valkey, and secret fingerprints, which must match.

**Check:** `./ha/status.sh` on the active node reports one streaming replica for each database.

## Application node {#application-node}

More hosts that run the panels, the API, and workers. The control host keeps the databases, Valkey, and the gateway. See [application nodes](../../operations/application-nodes.md).

| Item | Value |
| --- | --- |
| Files on the application node | The control node's `.env.prod`, identity CA certificate and key, server CA certificate, edge proxy secret, metrics token, `generated/allowlists/` |
| Ports on the control node | On its private address only: 5432, 6379, 6380, 8081, 8123, 9090, 3100, 9093, 8333, 9698 |
| Port on the application node | Its private address, TCP 8080 (`CONTROL_BIND`) |
| Firewall | Control node: those ports from application nodes only. Application node: 8080 from the control node only |

On the control node, run the `application-listeners` service, which forwards the private ports. Write `generated/application/listeners.conf`, keeping only the lines for services that run there:

```nginx
pid /var/run/listeners.pid;
worker_processes 1;
error_log stderr warn;
worker_rlimit_nofile 16384;
events { worker_connections 4096; }
stream {
  resolver 127.0.0.11 valid=5s;
  server { listen 5432; set $target control-db; proxy_pass $target:5432; proxy_connect_timeout 3s; proxy_timeout 1h; }
  server { listen 6379; set $target redis; proxy_pass $target:6379; proxy_connect_timeout 3s; proxy_timeout 1h; }
  server { listen 6380; set $target cache; proxy_pass $target:6379; proxy_connect_timeout 3s; proxy_timeout 1h; }
  server { listen 8081; set $target pdns-primary; proxy_pass $target:8081; proxy_connect_timeout 3s; proxy_timeout 1h; }
}
```

Publish them on the control node's private address, and give the gateway the list of application nodes in `generated/allowlists/application-upstreams.caddy`:

```yaml
# compose.override.yml on the control node
services:
  application-listeners:
    ports: ["10.213.0.1:5432:5432", "10.213.0.1:6379:6379", "10.213.0.1:6380:6380", "10.213.0.1:8081:8081"]
```

```text
to http://10.213.0.3:8080
lb_policy least_conn
lb_retries 2
lb_try_duration 10s
health_uri /api/health
health_interval 3s
health_timeout 2s
health_status 2xx
health_headers {
  Host control.ops.example.com
}
fail_duration 10s
header_up Host control.ops.example.com
```

The control node also gets `APPLICATION_NODE_NAME=control-1` and `APPLICATION_NODE_KIND=control`. The application node gets `APPLICATION_NODE_NAME=app-1`, `APPLICATION_NODE_KIND=application`, `CONTROL_BIND=10.213.0.3:8080`, `REDIS_CACHE_PORT=6380`, `VECTOR_METRICS_URL=http://vector:9698/metrics`, and `TRUSTED_PROXIES=127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7`, and names that point at the control node:

```yaml
# compose.override.yml on the application node
x-peer: &peer
  extra_hosts: ["control-db=10.213.0.1", "redis=10.213.0.1", "cache=10.213.0.1", "pdns-primary=10.213.0.1", "clickhouse=10.213.0.1", "vector=10.213.0.1", "object-store=10.213.0.1", "prometheus=10.213.0.1", "loki=10.213.0.1", "alertmanager=10.213.0.1"]
services:
  core: { <<: *peer, depends_on: !override { mmdb-updater: { condition: service_healthy } } }
  horizon: { <<: *peer, depends_on: !override { mmdb-updater: { condition: service_healthy } } }
  scheduler: { <<: *peer, depends_on: !override { mmdb-updater: { condition: service_healthy } } }
  octane: { <<: *peer, depends_on: !override { mmdb-updater: { condition: service_healthy } } }
  web: { <<: *peer }
```

The application services of `compose.prod.yml` wait for `control-db`, `redis`, and `cache`, which are not on this host. The override removes that wait; without it Compose refuses the file.

```bash
dc --profile application up -d --wait
dc kill -s USR1 caddy   # on the control node, after its upstream file is in place
```

`horizon` and `scheduler` never run `bulk-maintenance` or `log-exports` work there by design; those need files on the control node.

**Check:** on the control node, `dc logs caddy | tail` shows no failed health check of `10.213.0.3`, and stopping `web` on the application node does not interrupt the panel.

## Database members {#database-members}

Optional automatic failover of the control database. Three hosts vote: the control node, a standby that holds a copy, and a witness. Read [database failover](../../operations/database-failover.md) for behavior, measured times, and limits. It excludes a two-node control plane.

| Host | Profiles | Ports on its private address |
| --- | --- | --- |
| Control | `database-etcd`, `database-member` | 2379, 2380, 5440, 8008 |
| Standby (and optional replica) | `database-member`, standby also `database-etcd` | 5440, 8008, and 2379/2380 on the standby |
| Witness | `database-etcd` | 2379, 2380 |

Admit these ports only from the cluster members. Every member needs `CONTROL_DB_PASSWORD`, `CONTROL_REPLICATION_PASSWORD`, `PATRONI_RESTAPI_PASSWORD`, and `CDNF_CONTROL_DB_IMAGE`.

Each etcd host needs these variables on its `etcd` service, in a `compose.override.yml` (`ETCD_INITIAL_CLUSTER_STATE` is `new` for the three first members and `existing` for a replacement):

```yaml
services:
  etcd:
    ports: ["10.213.0.2:2379:2379", "10.213.0.2:2380:2380"]
    environment:
      ETCD_NAME: db-1
      ETCD_DATA_DIR: /var/lib/etcd-data
      ETCD_INITIAL_CLUSTER: "control-1=http://10.213.0.1:2380,db-1=http://10.213.0.2:2380,db-2=http://10.213.0.4:2380"
      ETCD_INITIAL_CLUSTER_STATE: new
      ETCD_INITIAL_CLUSTER_TOKEN: cdnfoundry-control
      ETCD_LISTEN_PEER_URLS: http://0.0.0.0:2380
      ETCD_LISTEN_CLIENT_URLS: http://0.0.0.0:2379
      ETCD_INITIAL_ADVERTISE_PEER_URLS: http://10.213.0.2:2380
      ETCD_ADVERTISE_CLIENT_URLS: http://10.213.0.2:2379
      ETCD_AUTO_COMPACTION_RETENTION: 1h
      ETCD_QUOTA_BACKEND_BYTES: "536870912"
  database-member:
    ports: ["10.213.0.2:5440:5432", "10.213.0.2:8008:8008"]
```

Each data member needs `generated/database/patroni.yml`. Change `name`, the addresses, and the `etcd` list for each host: a member reaches the etcd on its own host as `etcd:2379`. A replica adds `tags: {nofailover: true, nosync: true}`.

```yaml
scope: cdnfoundry-control
name: db-1
restapi:
  listen: 0.0.0.0:8008
  connect_address: '10.213.0.2:8008'
etcd3:
  hosts: ['10.213.0.1:2379', 'etcd:2379', '10.213.0.4:2379']
  use_proxies: true
bootstrap:
  dcs:
    ttl: 20
    loop_wait: 2
    retry_timeout: 5
    maximum_lag_on_failover: 1048576
    synchronous_mode: true
    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
        synchronous_commit: 'on'
        max_slot_wal_keep_size: 8GB
  initdb: [data-checksums, {encoding: UTF8}]
postgresql:
  listen: '*:5432'
  connect_address: '10.213.0.2:5440'
  data_dir: /var/lib/postgresql/18/docker
  pg_hba:
    - local all all trust
    - host all all 0.0.0.0/0 scram-sha-256
    - host all all ::/0 scram-sha-256
    - local replication all trust
    - host replication replicator 0.0.0.0/0 scram-sha-256
    - host replication replicator ::/0 scram-sha-256
  parameters:
    unix_socket_directories: /var/run/postgresql
watchdog:
  mode: 'off'
```

The control node also needs `generated/database/haproxy.cfg`, the router that takes over the name `control-db`:

```text
global
  maxconn 4000
  log stdout format raw local0 notice
defaults
  mode tcp
  log global
  timeout connect 3s
  timeout client 1h
  timeout server 1h
  option clitcpka
  option srvtcpka
resolvers docker
  nameserver dns 127.0.0.11:53
  hold valid 5s
listen postgres
  bind *:5432
  option httpchk
  http-check send meth GET uri /primary
  http-check expect status 200
  default-server inter 1s fastinter 500ms fall 2 rise 1 on-marked-down shutdown-sessions resolvers docker init-addr libc,none
  server local database-member:5432 check port 8008
  server standby 10.213.0.2:5440 check port 8008
```

The router takes over the name `control-db`, so every setting that names the database keeps working. Replace the service in the control node's `compose.override.yml`:

```yaml
services:
  control-db: !override
    image: ${CDNF_CONTROL_DB_IMAGE}
    profiles: [control]
    command: [haproxy, -W, -db, -f, /etc/haproxy.cfg]
    volumes: [./generated/database/haproxy.cfg:/etc/haproxy.cfg:ro]
    networks: [control, egress]
    restart: unless-stopped
    read_only: true
    tmpfs: [/tmp]
    mem_limit: 256m
    pids_limit: 256
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    healthcheck:
      test: [CMD, pg_isready, -q, -h, 127.0.0.1, -p, "5432", -U, cdnf]
      interval: 5s
      timeout: 3s
      retries: 36
```

Turn failover on in this order, after a [backup](maintain.md#back-up). Stop `control-db` **before** you add the override, or Compose stops it for you under the new definition.

1. Control node: `dc --profile database-etcd up -d --no-deps etcd`.
2. Witness, then standby: start `etcd`. Then `dc --profile database-etcd exec etcd etcdctl endpoint health --cluster` reports all three healthy.
3. Control node, create the role: `printf "CREATE ROLE replicator;\nALTER ROLE replicator WITH REPLICATION LOGIN PASSWORD '<password>';\n" | dc exec -T control-db psql -v ON_ERROR_STOP=1 -U cdnf -d cdnf`.
4. Control node: `dc stop control-db` with the file not yet changed, then `dc --profile database-member up -d --no-deps database-member`. Add the override, then `dc --profile control up -d --no-deps --wait control-db`. Writes stop for this restart. The data stays in the `control-db` volume.
5. Standby: `dc --profile database-member up -d --no-deps database-member`. It copies the database by itself.

**Check:** `dc --profile database-member exec database-member /opt/patroni/bin/patronictl -c /etc/patroni.yml list` shows one `Leader` and one `Sync Standby` in state `streaming`. A planned switch is `/opt/patroni/bin/patronictl ... switchover`. Turning failover off by hand means stopping the router and members on every host, removing the override, and starting `control-db` again on the control node's volume; follow the steps Fleet's `database disable` describes in [database failover](../../operations/database-failover.md#change-the-cluster) with a current backup.

## DNS {#dns}

A DNS host serves your zones. DNSdist is the only public DNS endpoint. PowerDNS stays private. The edge agent on the same host hands PowerDNS the zones, so a DNS host runs the `dns` and `edge` profiles and is enrolled like an edge, **without** a service address.

| Item | Value |
| --- | --- |
| Files | `.env.prod`, `/etc/cdnfoundry/pki` (both CA certificates), `/dev/shm/cdnfoundry` keys, PowerDNS API key in `.env.prod` |
| Ports | 53 UDP and TCP on `DNS_BIND_V4`; gateway metrics 9105 on the host |
| Outbound | TCP 8443 and 5300 to the control host, HTTPS for GeoIP and images |
| Firewall | Block 9105 except from loopback and Docker bridges |

```bash
dc --profile dns --profile edge pull
dc --profile dns --profile edge up -d --wait --wait-timeout 600
dig +short @192.0.2.20 example.net SOA
```

A host that serves DNS only runs the `dns` and `dns-agent` profiles instead. Enroll it on a control node with `cdnf:edges:enroll NAME --dns`, which needs no country or address, and put the printed values in `EDGE_ID` and `EDGE_BOOTSTRAP_TOKEN` of its `.env.prod`:

```bash
dc exec -T core php artisan cdnf:edges:enroll dns-fra-1 --dns    # control node
dc --profile dns --profile dns-agent up -d --wait --wait-timeout 600   # DNS host
```

Its **DNS node report** under **Infrastructure → Edges** then shows the zones converging.

**Check:** the `dig` answers, and the DNS field of the edge's heartbeat says it is converged (**Infrastructure → Edges**). PowerDNS keeps its zones in a local SQLite store that the primary can rebuild, so there is no database to migrate or back up. [DNS nodes](../../operations/dns-nodes.md) explains transfers and failures.

## Edge {#edge}

An edge host answers visitors. It runs eight cells (web servers that each hold the domains of one pool slot), the gateway, the agent, a telemetry collector, and the GeoIP updater.

| Item | Value |
| --- | --- |
| Files | `.env.prod`, both CA certificates, and in `/dev/shm/cdnfoundry`: `edge-runtime.crt` (`0444`), `edge-runtime.key` and `edge-state-encryption.key` (`10101:10101`, `0400`) |
| Ports | 80 and 443 on the service addresses; 9105 (gateway metrics) on the host |
| Outbound | TCP 8443 to control, HTTP and HTTPS to origins, HTTPS for GeoIP |
| Firewall | Block 9105 from outside. Keep 80 and 443 open |
| Before | Swap off; enrollment with `cdnf:edges:enroll NAME --country= --continent= --ipv4= [--ipv6=]` on a control node |

```bash
dc --profile edge pull
dc --profile edge up -d --wait --wait-timeout 600
```

**Check** on the control node: `dc exec -T core php artisan cdnf:edges:lifecycle status NAME` reports `registered`, `heartbeat_fresh`, `listener_ready`, all assigned cells ready, and the endpoint `published`.

### Keys after a reboot {#keys-after-a-reboot}

`/dev/shm` is memory, so a reboot empties it. Restore the files before Docker starts. With `systemd` 250 or newer, keep them encrypted to the host:

```bash
tar -C /dev/shm/cdnfoundry -cf - . | systemd-creds encrypt --with-key=host --name=edge-material - /etc/credstore.encrypted/cdnfoundry-edge-material
cat > /usr/local/libexec/cdnfoundry-restore-edge-material <<'RESTORE'
#!/bin/sh
set -eu
umask 077
install -d -m 0700 /dev/shm/cdnfoundry
tar -xf "$CREDENTIALS_DIRECTORY/edge-material" -C /dev/shm/cdnfoundry --no-same-owner
chown -R 10101:10101 /dev/shm/cdnfoundry
chmod 0400 /dev/shm/cdnfoundry/*.key
chmod 0444 /dev/shm/cdnfoundry/*.crt
RESTORE
chmod 0700 /usr/local/libexec/cdnfoundry-restore-edge-material
cat > /etc/systemd/system/cdnfoundry-edge-material.service <<'UNIT'
[Unit]
Description=Restore CDNFoundry edge material into memory
Before=docker.service
RequiresMountsFor=/dev/shm

[Service]
Type=oneshot
LoadCredentialEncrypted=edge-material:/etc/credstore.encrypted/cdnfoundry-edge-material
ExecStart=/usr/local/libexec/cdnfoundry-restore-edge-material
UNIT
mkdir -p /etc/systemd/system/docker.service.d
printf '[Unit]\nRequires=cdnfoundry-edge-material.service\nAfter=cdnfoundry-edge-material.service\n' > /etc/systemd/system/docker.service.d/cdnfoundry-edge-material.conf
systemctl daemon-reload
systemctl start cdnfoundry-edge-material.service
```

## Regional hub {#regional-hub}

A hub is the agent in relay mode. It caches the signed change log near the edges of one region. It serves no visitor traffic and holds no secret of a domain. See [regional hubs](../../architecture/regional-hubs.md).

| Item | Value |
| --- | --- |
| Files | `.env.prod`, both CA certificates |
| Ports | `EDGE_HUB_PORT` (default 8443), mutual TLS with edge identities |
| Outbound | TCP 8443 to the control host |
| Firewall | Admit the hub port from your edge addresses only, in `DOCKER-USER` |

Enroll it on the control node, put `EDGE_ID` and `EDGE_BOOTSTRAP_TOKEN` in the hub's `.env.prod`, and set `EDGE_CONTROL_URL`, `EDGE_CONTROL_CA_CERTIFICATE`, and `EDGE_IDENTITY_CA_CERTIFICATE`:

```bash
dc exec -T core php artisan cdnf:edges:enroll hub-sin --country=SG --continent=AS --hub --region=asia   # control node
dc --profile hub up -d --wait                                                                          # hub
```

Then, on each edge of the region, set `EDGE_HUBS=<hub edge id>=https://192.0.2.40:8443` (up to two, comma separated, tried in order) and recreate `edge-agent`. **Check:** the edge page shows that the edge reads from the hub.

## Object store {#object-store}

An S3 store for the change log and, optionally, DNS snapshots. It is optional: without it the control plane serves the log from PostgreSQL. Read [object store](../../operations/object-store.md) for the choices. In all cases set on the control node `OBJECT_STORE_ENABLED=true`, `OBJECT_STORE_ENDPOINT`, `OBJECT_STORE_ACCESS_KEY`, `OBJECT_STORE_SECRET_KEY`, `OBJECT_STORE_BUCKET` (`cdnfoundry-change-log`). Start the store first (below), then follow [the last two commands](#object-store-finish).

**External service:** set the endpoint (`https://...`), bucket, region and keys. Run no store container.

**Single node on the control host:** add `OBJECT_STORE_S3_CONFIG_FILE`, a file (mode `0640`, group 1000) with the identity, and use `http://object-store:8333`:

```json
{"identities": [{"name": "cdnfoundry", "credentials": [{"accessKey": "<access key>", "secretKey": "<secret key>"}], "actions": ["Admin", "Read", "Write", "List"]}]}
```

```bash
dc --profile object-store up -d --wait object-store
```

**Distributed, three hosts or more:**

| Item | Value |
| --- | --- |
| Store host files | The identity file above, a TLS certificate and key for the host's address signed by the server CA (`OBJECT_STORE_TLS_CERTIFICATE`, `..._PRIVATE_KEY`, group 1000, `0640` for the key) |
| Store host `.env.prod` | `OBJECT_STORE_NODE_ADDRESS`, `OBJECT_STORE_NODE_NAME`, `OBJECT_STORE_MASTERS` (the first three hosts as `ip:9333`, comma separated), `OBJECT_STORE_RUN_MASTER=true` on those three, `false` on others, `OBJECT_STORE_VOLUME_MAX` |
| Ports | 8333, 9333, 19333, 8080, 18080, 8888, 18888; admit them from store hosts and control nodes only, in `DOCKER-USER`. Traffic between store processes is not encrypted |
| Control node | `generated/object-store/Caddyfile` and `pki/fleet-ca.crt` (your server CA), profile `object-store-balancer` |

```caddy
{
  auto_https off
}

:8333 {
  reverse_proxy https://203.0.113.21:8333 https://203.0.113.22:8333 https://203.0.113.23:8333 {
    lb_policy first
    lb_try_duration 20s
    lb_try_interval 250ms
    fail_duration 30s
    max_fails 1
    health_uri /status
    health_interval 3s
    health_timeout 2s
    health_status 2xx
    request_buffers 32MiB
    transport http {
      tls_trusted_ca_certs /etc/caddy/fleet-ca.crt
    }
  }
}
```

```bash
dc --profile object-store-node up -d --wait          # each store host, masters first
dc --profile object-store-balancer up -d --wait      # each control node
```

**Check:** `dc --profile object-store-node exec object-store-node wget -qO- http://127.0.0.1:9333/cluster/status` on a master lists a leader. Adding, removing, and replacing members changes replication; do it with the commands in [object store](../../operations/object-store.md), or repeat their steps with `weed shell`.

### In every case, last {#object-store-finish}

On a control node, recreate the control services so they read the `OBJECT_STORE_*` values, and write the existing log to the store once:

```bash
dc --profile control up -d --wait --wait-timeout 300
dc --profile control exec -T core php artisan cdnf:change-log:republish
```

A new installation has an empty log, so the command reports 0 segments and the store gets its first files with the first change.

## Usage database {#usage-database}

Keeps usage history on its own PostgreSQL. See [usage database](../../operations/usage-database.md) for what moves and for copying history.

| Item | Value |
| --- | --- |
| Files | A server certificate for the usage host's address signed by the server CA, and `usage/pg_hba.conf` |
| Ports | TCP 5432 |
| Firewall | Admit 5432 from control and monitoring hosts only, in `DOCKER-USER` |

`compose.prod.yml` starts `usage-db` without TLS and without a published port. Add both in the host's `compose.override.yml`:

```yaml
services:
  usage-db:
    ports: ["5432:5432"]
    command:
      - sh
      - -ec
      - |
        install -d -o postgres -g postgres -m 0700 /var/run/cdnf-tls
        install -o postgres -g postgres -m 0644 /run/secrets/node.crt /var/run/cdnf-tls/server.crt
        install -o postgres -g postgres -m 0600 /run/secrets/node.key /var/run/cdnf-tls/server.key
        exec docker-entrypoint.sh postgres -c ssl=on -c ssl_min_protocol_version=TLSv1.2 \
          -c ssl_cert_file=/var/run/cdnf-tls/server.crt -c ssl_key_file=/var/run/cdnf-tls/server.key \
          -c hba_file=/etc/cdnfoundry/pg_hba.conf
    volumes:
      - ./usage/pg_hba.conf:/etc/cdnfoundry/pg_hba.conf:ro
      - ./pki/node.crt:/run/secrets/node.crt:ro
      - ./pki/node.key:/run/secrets/node.key:ro
```

```text
local all all trust
host all all 127.0.0.1/32 trust
host all all ::1/128 trust
hostssl cdnfoundry_usage cdnfoundry_usage 192.0.2.10/32 scram-sha-256
```

Set `USAGE_DB_PASSWORD` on the usage host, start it first, then set on every control node `USAGE_DB_HOST` (the address in the certificate), `USAGE_DB_PASSWORD`, `USAGE_DB_SSLMODE=verify-full`, and `USAGE_DB_CA_FILE`, and run `migrate`.

```bash
dc --profile usage up -d --wait                                             # usage host
dc --profile tools run --rm migrate                                         # control node
```

**Check:** the `migrate` output ends with the usage migrations, and the usage section of a domain page shows numbers instead of "Usage is unavailable".

## Monitoring and logs {#monitoring-and-logs}

Metrics, logs, and request analytics. Neither DNS nor HTTP serving depends on them. Choose where they run:

- **On the control host:** add the `telemetry` profile. The control gateway already serves `telemetry.` on 8444 and `grafana.`, and it owns ports 80 and 443, so `telemetry-gateway` stays out.
- **On its own host:** run `telemetry` there. It includes `telemetry-gateway`, which owns 80, 443 and 8444.

| Item | Value |
| --- | --- |
| Files | Metrics token, `generated/allowlists/`, `docker/prometheus/*.prod.yml` target files |
| Ports | 8444 (ingestion and log push); 80 and 443 for Grafana on a dedicated host; Grafana itself binds `127.0.0.1:3000` |
| Settings | All `CLICKHOUSE_*` passwords, `GRAFANA_*`, `CLICKHOUSE_URL`, `LOKI_ENDPOINT`, `LOG_AUTH_TOKEN` |

```bash
dc --profile telemetry up -d --wait --wait-timeout 300 clickhouse
dc --profile telemetry --profile tools run --rm clickhouse-migrate
dc --profile telemetry up -d --wait --wait-timeout 600 --scale telemetry-gateway=0 # on the control host
dc --profile telemetry up -d --wait --wait-timeout 600 # on its own host
```

On the control node set `CLICKHOUSE_URL` to `http://clickhouse:8123` (same host) or `https://telemetry.ops.example.com:8444`; edge and DNS hosts always use the second. Edge, DNS, and control hosts that are not the monitoring host also need their addresses in `EDGE_PUBLIC_IPV4_ALLOWLIST` and `LOG_SOURCE_IPV4_ALLOWLIST` on the monitoring host.

**Logs:** run one collector on each host. Give it `LOG_HOST`, `LOG_ROLE`, `LOG_COLLECTOR_ID`, `LOKI_ENDPOINT`, and `LOG_AUTH_TOKEN`, then `dc --profile logs up -d --wait log-collector`.

**Metrics targets:** Prometheus reads files of targets. Fill the files named by the `PROMETHEUS_*_TARGETS_FILE` variables. Each is a list of targets with labels, for example:

```yaml
- targets: [edge-1.ops.example.com:9105]
  labels: { node: edge-1, role: edge }
```

| File variable | Port | Note |
| --- | --- | --- |
| `PROMETHEUS_EDGE_TARGETS_FILE` | 9105 | Edge gateway, on the host network |
| `PROMETHEUS_VECTOR_TARGETS_FILE` | 9598 | Set `VECTOR_METRICS_BIND` to a private address on the node and admit only the monitoring host |
| `PROMETHEUS_DNS_TARGETS_FILE` | 8083 | Publish DNSdist statistics on a private address with a Compose override |
| `PROMETHEUS_NODE_TARGETS_FILE` | 9100 | `node-exporter` publishes no port. Add `ports: ["10.213.0.5:9100:9100"]` to it |
| `PROMETHEUS_LOG_TARGETS_FILE` | 9599 | `LOG_METRICS_BIND` |
| `PROMETHEUS_PROBE_TARGETS_FILE` | none | Public addresses to probe |

**Check:** Grafana shows every data source working, and in Prometheus **Status → Targets** all targets are up. [Monitoring](../../operations/monitoring.md) lists the alerts.

A replicated ClickHouse cluster and telemetry through hubs [need Fleet](optional-features.md#clickhouse-cluster). By hand you run one ClickHouse server.

## Monitoring members {#monitoring-members}

A second copy of Prometheus, Alertmanager, or Loki on another host keeps alerts and logs through the loss of the monitoring host. Fleet calls this [monitoring members](../../operations/monitoring-cluster.md). By hand you can run full copies:

- **Alertmanager pair:** on each, add `--cluster.listen-address=0.0.0.0:9094`, `--cluster.advertise-address=<private>:9094`, and `--cluster.peer=<other>:9094` as arguments of the `alertmanager` service, and publish 9093 and 9094 (TCP and UDP) on the private address. The members deduplicate notifications. A member away from the control host posts to `ALERT_RECEIVER_URL=https://control.ops.example.com/internal/alertmanager`.
- **Second Prometheus:** the same `prometheus.yml` and target files on the second host, with both Alertmanagers listed under `alerting`.
- **Second Loki:** run `loki` on the second host behind a TLS gateway, and add a second `loki` sink to each collector with its endpoint.

Splitting alert evaluation between regions (regional Prometheus pairs, federation) needs rule files that Fleet generates from the shipped rules. There is no documented way to write them by hand.
