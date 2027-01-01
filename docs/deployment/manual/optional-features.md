---
title: "Manual Compose: optional features"
description: Turn each optional feature on by hand with Docker Compose, check that it works, and turn it off again.
---

# Optional features

## Explain it simply first

A small installation works without anything on this page. Each feature here is off until you turn it on, and each solves one problem.

For example, your visitors in one city report slow downloads on bad mobile networks. You turn on [HTTP/3](#host-network-and-http3) on the edge host there, and you turn nothing else on.

If a feature fails or you set it wrongly, undo its one change and recreate the service it belongs to. The sections say how, and what keeps serving meanwhile. You do not need a feature whose problem you do not have.

## How to turn a feature on

Most features are a value in `.env.prod`. Change it, then recreate the service that reads it:

```bash
cd /opt/cdnfoundry
dc() { docker compose --env-file .env.prod -f compose.prod.yml "$@"; }
dc --profile edge up -d --wait
```

Some need more than a value. Put that in `compose.override.yml`, beside `compose.prod.yml`, and add it to the shortcut, or Compose does not read it:

```bash
dc() { docker compose --env-file .env.prod -f compose.prod.yml -f compose.override.yml "$@"; }
```

Run `dc config --quiet` before you apply an override. Keep the override in your own records: an upgrade replaces the checkout, not your file.

| Feature | Where it runs | What you change |
| --- | --- | --- |
| [Runtime store](#runtime-store) | Edge | `.env.prod` |
| [Fill the store from the change log, purge log](#change-log) | Edge | `.env.prod`, platform settings |
| [Host network mode and HTTP/3](#host-network-and-http3) | Edge | Override, firewall |
| [Shared cache per PoP](#peer-cache) | Edges of one PoP | Override, certificates, firewall |
| [Regional cache tier](#cache-tier) | All edges, and control | Override, certificates, firewall |
| [Classic key exchange only](../../operations/key-exchange.md#without-fleet) | Edge, control, hubs, DNS | Override |
| [Packet filter](#packet-filter) | Edge, DNS | Override |
| [Anycast health signal](#anycast) | Edge | `.env.prod` |
| [Upload scanner and origin checks](#scanner-and-probe) | Edge | Profiles |
| [DNS distribution through an object store](#dns-distribution) | Control, DNS | `.env.prod`, files |
| [Failover and connection pooling](#database) | Database hosts, control | Override, files |
| [Private links between hosts](#private-links) | All | WireGuard |
| [Your own management certificate](#own-certificates) | Control, monitoring | Override |
| [Row sampling](#row-sampling) | Panel | Nothing to install |
| [ClickHouse cluster and hub telemetry](#clickhouse-cluster) | Monitoring, hubs, edges | Needs Fleet |
| [Octane mode](#octane) | Control, application | Extra Compose file and profile |

::: warning What was run
Run on test containers as written: the runtime store, host network mode, HTTP/3 (UDP 443 listens, no HTTP/3 request was sent), connection pooling, the packet filter, the shared cache of a PoP, your own management certificate on the control host, and Octane mode. Every other feature on this page was checked against the Compose files and the code and was not run. Try it on a test host first.
:::

## Runtime store {#runtime-store}

Cells read each hostname from one memory-mapped store when a request needs it. Use it for large domain counts; host network mode needs it. [The runtime store](../../operations/runtime-generations.md#the-runtime-store) explains it and lists its limits.

Set on the edge host, then recreate:

```ini
EDGE_RUNTIME_STORE=true
EDGE_STORE_SIZE=2g
```

**Check:** `dc --profile edge exec -T edge-agent ls /var/lib/cdnfoundry/store` lists a data file, and the edge stays ready. **Off:** set `false` and recreate `edge-agent`.

## Change log and purge log on edges {#change-log}

Both need `EDGE_RUNTIME_STORE=true`. The change log also needs a [regional hub](node-types.md#regional-hub) in `EDGE_HUBS`, and the purge log needs the **Purge log** platform setting. Follow [runtime generations](../../operations/runtime-generations.md#fill-the-store-from-the-change-log) for the order, then set `EDGE_STORE_FROM_CHANGE_LOG=true` or `EDGE_PURGE_MARKERS=true` in `.env.prod` and recreate `edge-agent`. **Off:** set `false` and recreate it.

## Host network mode and HTTP/3 {#host-network-and-http3}

The cells listen on the service addresses themselves instead of through the gateway. HTTP/3 (QUIC on UDP 443) exists only in this mode. Read [edge host network mode](../../operations/edge-host-network.md) first: it says who needs it, what it costs, and its limits.

You need the runtime store, checked and serving, Docker Compose with support for `!reset`, and a Linux kernel with the iptables `connlimit` match. The change has two steps, so that the path that takes over is ready before the other one stops.

Write the override with this script on the edge host. It takes the stage and, optionally, `http3`:

```bash
cat > /usr/local/sbin/cdnf-host-network <<'SCRIPT'
#!/bin/sh
# Usage: cdnf-host-network prepared|active [http3]
set -eu
stage=$1
telemetry=172.29.250.254
echo 'services:'
n=0
while [ $n -lt 8 ]; do
  cat <<CELL
  cell-0$((n + 1)):
    networks: !reset []
    ports: !reset []
    sysctls: !reset {}
    network_mode: host
    cap_add: [NET_BIND_SERVICE]
    ulimits:
      nofile: { soft: 131072, hard: 131072 }
    entrypoint: [/usr/local/bin/cdnfoundry-edge-host-network]
    command: [/usr/local/openresty/bin/openresty, -g, 'daemon off;']
    environment:
      EDGE_LOOPBACK_HTTP_PORT: "$((18081 + n))"
      EDGE_LOOPBACK_HTTPS_PORT: "$((18444 + n))"
      EDGE_LOOPBACK_STATUS_PORT: "$((19081 + n))"
      EDGE_CELL_SOCKET_DIR: /run/cdnfoundry-cells
      EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS: 127.0.0.1/32
      EDGE_TELEMETRY_HOST: $telemetry
CELL
  if [ "${2:-}" = http3 ] && [ "$stage" = active ]; then
    echo '      EDGE_HTTP3: "true"'
  fi
  cat <<CELL
    volumes:
      - edge-cell-sockets:/run/cdnfoundry-cells
    healthcheck:
      test: [CMD, wget, -qO-, "http://127.0.0.1:$((19081 + n))/healthz"]
CELL
  n=$((n + 1))
done
active=false
if [ "$stage" = active ]; then active=true; fi
cat <<REST
  edge-agent:
    environment:
      EDGE_CELL_SOCKET_DIR: /run/cdnfoundry-cells
      EDGE_HOST_NETWORK: "$active"
    volumes:
      - edge-cell-sockets:/run/cdnfoundry-cells
  vector:
    networks:
      edge:
        ipv4_address: $telemetry
volumes:
  edge-cell-sockets: {}
REST
SCRIPT
chmod 0755 /usr/local/sbin/cdnf-host-network
```

`172.29.250.254` is the collector's fixed address in the default `EDGE_NETWORK_SUBNET` (`172.29.250.0/24`). Change it if you changed the subnet. On a host that already has an override, merge the two files by hand.

1. Add the connection limit to the firewall script of the host, because visitors now reach the cells without the gateway's limit. Run it for IPv4 (`iptables`, mask 32) and IPv6 (`ip6tables`, mask 64), with `256` or your `EDGE_GATEWAY_MAX_CONNECTIONS_PER_ADDRESS`:

   ```bash
   iptables -w -A INPUT -p tcp -m multiport --dports 80,443 --syn -m connlimit --connlimit-above 256 --connlimit-mask 32 -j REJECT --reject-with tcp-reset
   ip6tables -w -A INPUT -p tcp -m multiport --dports 80,443 --syn -m connlimit --connlimit-above 256 --connlimit-mask 64 -j REJECT --reject-with tcp-reset
   ```

2. Move the cells to the host network. The gateway keeps serving.

   ```bash
   cdnf-host-network prepared > compose.override.yml
   dc config --quiet && dc --profile edge up -d --wait
   ```

3. Check that the site still answers, then give the cells the addresses. New connections are refused for a few seconds.

   ```bash
   cdnf-host-network active > compose.override.yml
   dc --profile edge up -d --wait
   ```

4. **Check:** one cell of each pool holds its addresses, and the gateway holds none:

   ```bash
   for n in 1 2 3 4 5 6 7 8; do curl -s http://127.0.0.1:$((19080 + n))/listeners; echo; done
   curl -s http://127.0.0.1:9105/metrics | grep '^cdnfoundry_gateway_listeners '
   ```

   The second command prints `0`. In the first output, a cell that holds addresses prints its own digest. A cell that holds none, including the standby cells of a pool, prints `e3b0c442...b855`.

For HTTP/3, first open UDP 443 for IPv4 and IPv6 in every firewall in front of the host, then run `cdnf-host-network active http3 > compose.override.yml` and `dc --profile edge up -d --wait`. Add the matching UDP limit:

```bash
iptables -w -A INPUT -p udp --dport 443 -m conntrack --ctstate NEW -m connlimit --connlimit-above 256 --connlimit-mask 32 -j DROP
ip6tables -w -A INPUT -p udp --dport 443 -m conntrack --ctstate NEW -m connlimit --connlimit-above 256 --connlimit-mask 64 -j DROP
```

**Turn it off,** in the reverse order: run `cdnf-host-network prepared > compose.override.yml` and `up -d --wait`, check that the gateway listeners are no longer `0`, then delete the override and run `up -d --wait` without it. The agent needs the control plane for the hand-back. Turn the mode off before you turn the runtime store off or roll back to a release without it.

## Shared cache per PoP {#peer-cache}

Edges in the same place ask each other before they ask your origin. Read [shared cache](../../operations/peer-cache.md) first. You need a private network between the hosts of the PoP (see [private links](#private-links)).

1. Make one authority for the PoP, and on it one certificate for each host, with the name `peer.cdnfoundry.internal` and both server and client use:

   ```bash
   openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
     -subj '/CN=CDNFoundry peer authority' -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
     -addext 'keyUsage=critical,keyCertSign,cRLSign' -keyout peer-ca.key -out peer-ca.crt
   printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth,clientAuth\nsubjectAltName=DNS:peer.cdnfoundry.internal\n' > peer.ext
   openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj /CN=peer.cdnfoundry.internal \
     -keyout sin-1.key -out sin-1.csr
   openssl x509 -req -in sin-1.csr -CA peer-ca.crt -CAkey peer-ca.key -CAcreateserial -days 825 -extfile peer.ext -out sin-1.crt
   ```

2. On each host, write the files of each cell. Cell `N` listens on port `18600+N`, so each `peers.json` names that port. `sin-1` and `sin-2` are two hosts with private addresses `10.213.0.11` and `10.213.0.12`; run this on `sin-1`:

   ```bash
   cd /opt/cdnfoundry
   for n in 1 2 3 4 5 6 7 8; do
     dir=secrets/peer-cache/cell-0$n
     install -d -m 0750 "$dir"
     install -m 0644 peer-ca.crt "$dir/ca.crt"
     install -m 0644 sin-1.crt "$dir/node.crt"
     install -m 0640 sin-1.key "$dir/node.key"
     printf '{"schema_version":1,"self":"sin-1","members":[{"name":"sin-1","addresses":["10.213.0.11"],"port":%s},{"name":"sin-2","addresses":["10.213.0.12"],"port":%s}]}\n' \
       $((18600 + n)) $((18600 + n)) > "$dir/peers.json"
   done
   ```

3. Write the override for the host's own private address:

   ```bash
   {
     echo 'services:'
     for n in 1 2 3 4 5 6 7 8; do
       cat <<CELL
     cell-0$n:
       environment: { EDGE_PEER_CACHE: "true" }
       ports: ["10.213.0.11:$((18600 + n)):8445/tcp"]
       volumes: ["./secrets/peer-cache/cell-0$n:/run/peer-cache:ro"]
   CELL
     done
   } > compose.override.yml
   ```

   In host network mode, do not publish ports. Instead set `EDGE_PEER_LISTEN: "10.213.0.11:1860N"` in each cell's environment, and filter the ports in `INPUT` rather than in `DOCKER-USER`.

4. Admit TCP `18601` to `18608` from the other hosts of the PoP only, then run `dc --profile edge up -d --wait`.

**Check:** request one object from `sin-1`, then from `sin-2`. The second answer says `HIT` and your origin saw one request. **Off:** remove the override entries and the files, and recreate. Remake the authority when a host leaves the PoP.

## Regional cache tier {#cache-tier}

A few edges fetch from your origins for all PoPs of their region. Read [regional cache tier](../../operations/cache-tier.md) first. No private network is needed.

In this example `fra-1` (`203.0.113.11`, region `eu`) is the tier host, and `par-1` (`203.0.113.21`, region `eu`) asks it.

1. Make one authority for the tier and one certificate for **every** edge, with the commands of step 1 of the [shared cache](#peer-cache). Use a new authority, not the one of a PoP. The name in the certificate is the same, `peer.cdnfoundry.internal`.

2. On every edge, write the files of each cell. Change `self`, `region`, and the certificate names per host; `regions` is the same everywhere. On `par-1`:

   ```bash
   cd /opt/cdnfoundry
   for n in 1 2 3 4 5 6 7 8; do
     dir=secrets/cache-tier/cell-0$n
     list=generated/cache-tier/cell-0$n
     install -d -m 0750 "$dir"
     install -d -m 0755 "$list"
     install -m 0644 tier-ca.crt "$dir/ca.crt"
     install -m 0644 par-1.crt "$dir/node.crt"
     install -m 0640 par-1.key "$dir/node.key"
     printf '{"schema_version":1,"self":"par-1","region":"eu","regions":{"eu":[{"name":"fra-1","addresses":["203.0.113.11"],"port":%s}]}}\n' \
       $((18610 + n)) > "$list/tier.json"
   done
   ```

3. Write the override. The `ports` line and `EDGE_TIER_LISTEN` belong **only** on a tier host. On `fra-1`:

   ```bash
   {
     echo 'services:'
     for n in 1 2 3 4 5 6 7 8; do
       cat <<CELL
     cell-0$n:
       environment: { EDGE_CACHE_TIER: "true", EDGE_TIER_LISTEN: "8446,[::]:8446" }
       ports: ["203.0.113.11:$((18610 + n)):8446/tcp"]
       volumes: ["./secrets/cache-tier/cell-0$n:/run/cache-tier:ro", "./generated/cache-tier/cell-0$n:/run/cache-tier-list:ro"]
   CELL
     done
   } > compose.override.yml
   ```

   In host network mode, do not publish ports. Instead set `EDGE_TIER_LISTEN: "203.0.113.11:1861N"` in each cell's environment.

4. On the tier host, admit TCP `18611` to `18618` from the other edges only. Then run `dc --profile edge up -d --wait` on every edge, the tier host first.

5. On control, add `EDGE_CACHE_TIER_REGIONS=eu` to the environment file and recreate the control services. Domains can then choose the region.

**Check:** request one new object from two PoPs of the region. Your origin saw one request. **Off:** remove the override entries, the files, and the variable, and recreate. Remake the authority when an edge leaves the fleet.

## Packet filter {#packet-filter}

A small XDP program that drops unwanted packets before the kernel works on them. It is off on every host until you turn it on. What it drops and what it cannot do is in [the packet filter](../../operations/fleet-engine.md#packet-filter). It needs Linux 5.9 or later.

The `packet-filter` service of `compose.prod.yml` has no settings of its own. Add them, and the counters for node metrics:

```yaml
services:
  packet-filter:
    environment:
      PACKET_FILTER_ALLOW: "203.0.113.0/24,10.213.0.0/16"
      PACKET_FILTER_INTERFACES: ""
      PACKET_FILTER_SYN_PER_SECOND: "1000"
      PACKET_FILTER_UDP_PER_SECOND: "10000"
      PACKET_FILTER_CONFIRM_SECONDS: "180"
  node-exporter:
    command:
      - --path.procfs=/host/proc
      - --path.sysfs=/host/sys
      - --path.rootfs=/host/root
      - --collector.filesystem.mount-points-exclude=^/(sys|proc|dev|host|etc)($$|/)
      - --collector.textfile.directory=/textfile
    volumes:
      - packet-filter-metrics:/textfile:ro
```

`PACKET_FILTER_ALLOW` holds the addresses of all your hosts and the networks you administer from. The filter never filters them. Empty interfaces means the interfaces of the default routes. The `command` replaces the one of `compose.prod.yml`, so compare the two after every upgrade.

```bash
dc --profile packet-filter up -d packet-filter
dc --profile packet-filter exec -T packet-filter packet-filter status
dc --profile packet-filter exec -T packet-filter packet-filter confirm
```

With `PACKET_FILTER_CONFIRM_SECONDS=180`, the filter detaches by itself unless you run `confirm` within three minutes. Before you confirm, check from outside that DNS answers and that ports 80 and 443 connect. **Off:** `dc --profile packet-filter stop packet-filter` detaches the program, and so does any end of its process.

## Anycast health signal {#anycast}

The edge writes a small signed statement that your router software reads to announce or withdraw an address. It does not route anything itself. Read [anycast](../../operations/simple-anycast.md#route-health), including how to check the statement and connect BIRD.

The `.env.prod` of every host already holds the [`EDGE_ANYCAST_*` values](prepare-hosts.md#anycast-values), which leave the signal off.

Each value is described in [configuration](../../reference/configuration.md). To turn it on, follow [turn it on for one host](../../operations/simple-anycast.md#route-health), then recreate `edge-agent`.

## Upload scanner and origin checks {#scanner-and-probe}

Add a profile on each edge host:

```bash
dc --profile edge --profile upload-scanner up -d --wait      # ClamAV; about 3 GB of memory
dc --profile edge --profile origin-probe up -d --wait        # origin checks and measurements
```

The scanner also needs the pool setting **Offer upload scanning** and each domain's mode: see [upload scanning](../../guides/upload-scanning.md). Turn the pool setting on only when every edge of the pool runs the scanner. The origin check worker is needed for active origin monitoring, manual origin tests and the measurements of [Internet Intelligence](../../guides/internet-intelligence.md). Without it, the panel says **No edge can measure**. **Off:** `dc --profile upload-scanner stop upload-scanner`, after the pool stops offering it.

## DNS distribution through an object store {#dns-distribution}

DNS nodes read zone snapshots from an object store instead of transferring zones. You need a distributed or external [object store](node-types.md#object-store). Read [DNS nodes](../../operations/dns-nodes.md) for how it behaves and fails.

On the control node, add the profile `dns-lightning-primary`, set `DNS_DISTRIBUTION=lightning_stream` and the `DNS_LIGHTNING_*` variables, replace the content of `docker/pdns/primary.conf` with `docker/pdns/primary-lightning.conf` (with your API key filled in), and put `secrets/dns-lightning-access-key` and `secrets/dns-lightning-secret-key` (mode `0640`). Each DNS node adds the profile `dns-lightning-node`, uses `docker/pdns/pdns-lightning.conf` as its `pdns.conf`, has the same secret files and `pki/fleet-ca.crt`, and leaves `EDGE_DNS_API_URL` empty. Give the DNS nodes their own identity in the store, `dns-node-reader`, allowed only `Read` and `List` on the bucket `cdnfoundry-dns-lightning`. Then run **Reconcile all zones** in the panel.

**Check:** `dig` on each DNS node answers a record you just changed. **Off:** set `DNS_DISTRIBUTION` back, restore the two files, remove the profiles, and reconcile all zones again.

## Database failover and connection pooling {#database}

Failover is described in [database members](node-types.md#database-members). Both features are explained in [database failover](../../operations/database-failover.md).

Pooling puts PgBouncer between the application and PostgreSQL on control and application nodes. Write two files:

`generated/database/pgbouncer.ini` (mode `0644`):

```ini
[databases]
* = host=control-db port=5432

[pgbouncer]
listen_addr = *
listen_port = 5432
auth_type = scram-sha-256
auth_file = /etc/pgbouncer/users.txt
pool_mode = transaction
max_client_conn = 1000
default_pool_size = 20
reserve_pool_size = 5
reserve_pool_timeout = 3
max_prepared_statements = 200
server_tls_sslmode = prefer
server_lifetime = 3600
ignore_startup_parameters = extra_float_digits
```

`secrets/pgbouncer-users.txt` (owner `70:70`, mode `0400`), one line: `"cdnf" "<CONTROL_DB_PASSWORD>"`.

Point the application at the pooler, but not the migration:

```yaml
services:
  core: &pooled
    environment: { DB_HOST: db-pooler, DB_POOLED: "true", DB_DIRECT_HOST: control-db }
  horizon: *pooled
  notifier: *pooled
  log-pusher: *pooled
  scheduler: *pooled
```

Then `dc --profile db-pooler --profile control up -d --wait`. On an application node use `--profile application` instead of `control`, add `db-pooler: { extra_hosts: ["control-db=10.213.0.1"] }` to the override. The five services are the ones that connect to the database; check after an upgrade that no new one was added. **Check:** `dc --profile db-pooler exec -T db-pooler pg_isready -h 127.0.0.1` reports accepting, and the panel loads. **Off:** remove the override, recreate with `dc --profile control up -d --wait`, then stop the pooler with `dc --profile db-pooler stop db-pooler`.

Both changes recreate the application containers, and the panels do not answer for a minute or two. If `up` stops with `web` reported as unhealthy, run the same command again once `core` is healthy.

## Private links between hosts {#private-links}

A private network keeps database, store, and peer traffic off the internet. A cloud private network or your own WireGuard works; see [prepare hosts](prepare-hosts.md). Where a section of these pages says "private address", use it. Services that bind a private address publish it in the override, never on `0.0.0.0`.

## Your own management certificate {#own-certificates}

By default the gateway obtains certificates for the panel, Grafana, and telemetry names. You can give your own, for example when no certificate authority can reach the host, or for a [control standby](node-types.md#control-standby). The gateway imports files from `/etc/caddy/own-tls`, which `compose.prod.yml` does not mount. Put your certificate, key, and one file per name in `./tls`:

```text
# ./tls/control-own.caddy  (also telemetry-own.caddy and grafana-own.caddy)
tls /etc/caddy/own-tls/control.crt /etc/caddy/own-tls/control.key
```

```yaml
services:
  caddy:
    volumes: [./tls:/etc/caddy/own-tls:ro]
  telemetry-gateway:
    volumes: [./tls:/etc/caddy/own-tls:ro]
```

Name each file after the name it serves: `control-`, `telemetry-`, or `grafana-`. Keep the certificate's key at mode `0600`, owned by root, and renew it yourself before it expires. **Check:** `curl -v https://control.ops.example.com/api/health` shows your certificate's issuer.

## Octane mode {#octane}

The panels and the API answer faster, at the price of about 1 GB more memory on the host. [Octane mode](../../operations/octane.md) says who needs it and what happens when it fails.

By hand it differs from the other features: you add `compose.octane.yml` and the `octane` profile to the `dc` shortcut, and you start it with two `up` commands, not one. Use [the commands for a manual installation](../../operations/octane.md#a-manual-compose-installation). Do one control or application host at a time.

## ClickHouse cluster and hub telemetry {#clickhouse-cluster}

One ClickHouse server is one copy of your request logs, and every edge writes to it directly. Two options change that: edges send their records through the regional hubs, and ClickHouse runs as a replicated cluster.

**Both need Fleet.** `compose.prod.yml` has no services for them, and these pages give no manual steps. Fleet renders the configuration, converts the tables, and moves replicas. A manual installation keeps one ClickHouse server and works without either option. To use them, run your hosts with Fleet, as described in [telemetry through hubs and a ClickHouse cluster](../../operations/clickhouse-cluster.md).

## Row sampling {#row-sampling}

A domain can keep only a share of its request rows to use less analytics space. It is a setting of the domain in the panel, with nothing to install. The choices are in [limits](../../reference/limits.md).
