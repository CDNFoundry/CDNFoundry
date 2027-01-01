---
title: Services and ports
description: Map CDNFoundry Compose services, profiles, listeners, networks, and durable volumes.
---

# Services and ports

::: danger A bind is not a firewall policy
A listener address is not a firewall rule. Even a private bind needs provider
and host firewall rules. Keep databases, control endpoints, metrics, cell
diagnostics, and telemetry services off public networks.
:::

A Compose profile is a named group of services. Start the profiles that match
the role of each host. This table lists the long-running services in each
profile of `compose.prod.yml`.

## Production profiles

| Profile | Services |
| --- | --- |
| `control` | `caddy`, `core`, `web`, `edge-control`, `horizon`, `notifier`, `log-pusher`, `scheduler`, `control-db`, `redis`, `cache`, `pdns-db`, `pdns-primary`, `mmdb-updater`, `node-exporter` |
| `application` | `core`, `web`, `horizon`, `scheduler`, `mmdb-updater`, `node-exporter` on an [application node](../operations/application-nodes.md). `web` listens on TCP 8080 of the node's private address, admitted for the control node only |
| `application-listeners` | The `application-listeners` relay on the control node, only while an application node exists. It publishes PostgreSQL (5432), Valkey (6379 queues, 6380 cache), the PowerDNS API (8081), ClickHouse (8123), Prometheus (9090), Loki (3100), Alertmanager (9093), the object store (8333), and Vector metrics (9698) on the control node's private address, for those services the control node runs. Only application nodes are admitted. With a two-node control plane, PostgreSQL is published on 15432 and queue Valkey on 16379, because replication uses 5432 and 6379 |
| `database-etcd`, `database-member`, `database-router` | Optional [automatic database failover](../operations/database-failover.md): `etcd` (2379, 2380), `database-member` (PostgreSQL under Patroni, published on 5440, health on 8008), and the HAProxy router that takes the `control-db` name on the control node. Private address only |
| `octane` | The `octane` service of the optional [Octane mode](../operations/octane.md) on a control or application node. It listens on TCP 8000 of the private network between it and `web`. No published port |
| `database-backup` | Optional [return to any minute](../operations/database-recovery.md): takes backups and tries restores beside each copy of the control database. With it on, `control-db` runs from the CDNFoundry database image. No published port |
| `db-pooler` | Optional [connection pooling](../operations/database-failover.md#connection-pooling): PgBouncer on the control and application nodes. No published port |
| `dns` | `pdns-auth`, `dnsdist`, `vector`, `node-exporter`, `mmdb-updater` |
| `dns-agent` | The `dns-agent` service (the edge-agent image started with `--dns`) on a host that serves DNS only, beside the `dns` profile. It sets up and pulls the zones. It has no published port, joins `dns-private` and `egress`, and keeps its identity in the volume `dns-agent-state`. Not used with the Lightning Stream distribution |
| `dns-lightning-primary` | The optional `pdns-lightning-primary` (Lightning Stream `sync`) beside `pdns-primary` on the control host, only with the Lightning Stream distribution. It has no published port, joins `control` and `egress`, and shares the `pdns-lmdb` volume with the primary. See [DNS nodes](../operations/dns-nodes.md#distribute-zones-with-lightning-stream) |
| `dns-lightning-node` | The optional `pdns-lightning-node` (Lightning Stream `receive`) beside `pdns-auth` on a DNS host. It publishes TCP 8500 (metrics) to the monitoring address, joins `dns-private` and `egress`, and shares the `pdns-lmdb` volume with `pdns-auth`. It never writes to the object store |
| `telemetry` | `telemetry-gateway`, `clickhouse`, `vector`, `loki`, `prometheus`, `grafana`, `alertmanager`, `blackbox`, `node-exporter`, and one-shot setup services (`loki-data-init`, `grafana-plugins-init`, `grafana-control-db-provision`, `grafana-bootstrap`) |
| `edge` | `cell-01` through `cell-08`, `edge-agent`, `edge-gateway`, `edge-gateway-state-init`, `vector`, `node-exporter`, `mmdb-updater` |
| `hub` | The optional `hub` (the edge-agent image started with `--hub`) on its own host. It relays the signed change log to edge hosts, publishes TCP `${EDGE_HUB_PORT}` (8443) to fleet addresses only, and joins `egress`. It has volumes `hub-state` and `hub-cache`. See [Regional hubs](../architecture/regional-hubs.md) |
| `object-store` | The optional single-node `object-store` on the control node. Off by default. See [The object store](../operations/object-store.md) |
| `object-store-node` | One member of the distributed object store, on its own `object-store` host: a SeaweedFS master (on three nodes), volume server, filer and S3 gateway over TLS. It publishes TCP 8333, 9333, 19333, 8080, 18080, 8888 and 18888 to fleet addresses only (Fleet's firewall), has the volume `object-store-node`, and joins `egress`. See [The object store](../operations/object-store.md#distributed) |
| `object-store-balancer` | The Caddy balancer of a distributed object store on every control node. It answers `object-store:8333` on the `control` network and reaches the nodes through `egress`. See [The object store](../operations/object-store.md#distributed) |
| `logs` | `log-collector` and `docker-socket-proxy` on the current host. Combine it once with a role profile |
| `origin-probe` | The optional `origin-probe` worker (the edge-agent image started with `--origin-probe-worker`), beside the edge profile on the same host. It has no published port, joins only `egress`, and talks to `edge-agent` over the `origin-probe-socket` volume. It also measures the targets of [Internet Intelligence](../guides/internet-intelligence.md). Fleet starts it while origin monitoring, manual origin tests or Internet Intelligence is on, and stops it otherwise |
| `upload-scanner` | The optional ClamAV `upload-scanner`, beside the edge profile on the same host. It has no published port, joins only `egress` for daily signature updates, and cells reach it over the `upload-scanner-socket` volume. See [Upload scanning](../guides/upload-scanning.md) |
| `packet-filter` | The optional `packet-filter` (the edge-gateway image started as `packet-filter`) on an edge or DNS host. It runs on the host network as root with only the `BPF`, `NET_ADMIN` and `PERFMON` capabilities, publishes no port, and has the volumes `packet-filter-state` and `packet-filter-metrics`. See [Packet filter](../operations/fleet-engine.md#packet-filter) |
| `tools` | The one-shot `migrate`, `pdns-migrate`, and `clickhouse-migrate` services. Run them on purpose |

`compose.prod.yml` is the only production Compose file. Fleet generates a
manifest for each node. That manifest keeps only the services the node needs.
It can also point Laravel, Valkey clients, Vector, or Grafana at external data
endpoints.

## Private network

The optional [private network](../operations/node-connections.md) adds, on each node with a tunnel, the WireGuard interface `cdnf0` (or the next free name) and UDP `51830` (or the next free port), admitted from the public addresses of the node's peers only. Tunnel addresses come from `10.213.0.0/16` and `fd4e:c3f1:9a20::/64` unless you chose other ranges. A peer reaches only the ports its link needs.

## Production listeners

| Listener | Default host bind | Exposure |
| --- | --- | --- |
| Browser and API web (`web`) | `${CONTROL_BIND}`, default `127.0.0.1:8080` | Caddy in the `control` profile publishes HTTPS on `${HOST_BIND_IPV4}` ports 80 and 443 (TCP) and 443 (UDP) |
| Edge control mTLS | `${EDGE_CONTROL_BIND}`, default `0.0.0.0:8443` | Restrict to registered edge sources |
| DNSdist | `${DNS_BIND_V4}:53` TCP and UDP | Dual-homed on `ingress` and `dns-private`; public authoritative DNS with a private PowerDNS backend |
| Cell host diagnostics | loopback `18081` to `18088` (HTTP), `18444` to `18451` (HTTPS), `19081` to `19088` (status) | Never public |
| Edge gateway | The service IPv4 and IPv6 addresses, TCP `80` and `443` | The gateway runs on the host network. Public or NAT addresses map one-to-one to local listeners. TLS passes through. A plain-HTTP request for a host that is not routed here gets a `421` from the gateway, so synthetic probes can tell a serving PoP from a dead one. An unrouted TLS name is dropped |
| Peer cache listeners | the host's private or tunnel address, TCP `18601` to `18608`, one per cell | Only for a PoP with [one cache per PoP](../operations/peer-cache.md). Entered with `peer-cache address`, or chosen by the [private network](../operations/node-connections.md). Mutual TLS; the Fleet firewall admits the other hosts of the PoP only |
| Cache tier listeners | the host's public address, TCP `18611` to `18618`, one per cell | Only on a host of the [regional cache tier](../operations/cache-tier.md). Mutual TLS; the Fleet firewall admits the other edge hosts of the fleet only |
| Gateway metrics | `${EDGE_GATEWAY_METRICS_ADDRESS}`, default `0.0.0.0:9105` | Fleet firewall admits fleet node addresses and local containers only |
| Cell listeners inside the cell | TCP `8081` (HTTP), `8444` (HTTPS) | Private gateway-to-cell network. PROXY protocol version 2 is required |
| Cells in [host network mode](../operations/edge-host-network.md) | The pool service addresses, TCP `80` and `443`, and UDP `443` where [HTTP/3](../operations/edge-host-network.md#http3) is on; `127.0.0.1` ports `18081`-`18088`, `18444`-`18451`, `19081`-`19088` | Only on a host where the mode is on. The gateway then holds no listener. The firewall limits connections per source on TCP `80` and `443`, and on UDP `443` with HTTP/3 |
| DNS primary transfers | `${HOST_BIND_IPV4}:5300` (TCP and UDP) | Control host only; transfers are refused unless TSIG-signed. The Fleet firewall admits node addresses only. Not published with the Lightning Stream distribution |
| Lightning Stream metrics | `${monitor address}:8500` (TCP) on a DNS host | Only with the Lightning Stream distribution. The Fleet firewall admits fleet node addresses only |
| Telemetry gateway (Caddy) | `${HOST_BIND_IPV4}` ports 80, 443, and 8444 | Joins the `ingress` and `telemetry` networks. Uses an exact-source allowlist and TLS. Routes Loki push and ClickHouse ingestion privately |
| Grafana | `${GRAFANA_BIND}`, default `127.0.0.1:3000` | Operator UI. Publish it only through an authenticated HTTPS reverse proxy |
| Loki (development only) | `127.0.0.1:3100` | Direct diagnostics; production has no host publication |
| Operational collector metrics | `${LOG_METRICS_BIND}` port `9599` | Bind to a private monitoring address; the Fleet firewall admits fleet node addresses only |
| Vector traffic metrics | `${VECTOR_METRICS_BIND}` port `9598` | Bind to a private monitoring address; the Fleet firewall admits fleet node addresses only |

A host bind is separate from the public, routed, or NAT address that DNS
advertises. The default IPv4 wildcard works when the public address exists only
on an external firewall or load balancer. Configure IPv6 only when the host has
a working route, a firewall policy, a local bind, and a published AAAA or
service address. Otherwise leave the IPv6 values empty.

The edge gateway binds an advertised service address directly when the host owns
it. For NAT or a load balancer, map each advertised address one-to-one to a
distinct private local listener with `EDGE_GATEWAY_ADDRESS_MAP`. To require a
mapping for every endpoint, set `EDGE_GATEWAY_REQUIRE_ADDRESS_MAP=true`.

These ports stay inside containers in the intended production topology:
PowerDNS `8081`, DNSdist statistics `8083`, Vector ingestion `8686` and `8687`,
Loki `3100`, ClickHouse `8123` and its exporter `9363`, Prometheus `9090`,
Alertmanager `9093`, PostgreSQL `5432`, Valkey `6379`, and OpenResty control
`9080`.

## Monitoring members

These listeners exist only with [monitoring members](../operations/monitoring-cluster.md). Each binds the private address of its host, and the Fleet firewall admits only the hosts in the last column.

| Listener | On | Admitted |
| --- | --- | --- |
| Prometheus `9090` | A regional member | The central Prometheus and the other member of the pair |
| Prometheus `9090` | A central Prometheus | The other central Prometheus and a Grafana copy |
| Alertmanager `9093` | Every Alertmanager | Every Prometheus, Grafana copies, the other members |
| Alertmanager cluster `9094`, TCP and UDP | Every Alertmanager, with two or more | The other members |
| Loki push gateway `8444` | A Loki copy | Fleet node addresses, with TLS and the log token |
| Loki `3100` | The log host and each copy | The central Prometheus and Grafana copies |
| ClickHouse `9000` and `9363` | The monitoring host | `9000` Grafana copies, `9363` a second central Prometheus |
| Grafana `3000` | The monitoring host | A second central Prometheus. A Grafana copy itself listens on `127.0.0.1:3000` only |

## ClickHouse cluster and hub telemetry

These listeners exist only with [hub telemetry or the ClickHouse cluster](../operations/clickhouse-cluster.md). Each binds the private address of its host, and the Fleet firewall admits only the hosts in the last column.

| Listener | On | Admitted |
| --- | --- | --- |
| Hub telemetry `6441` request events, `6442` counts, `6443` security, `6444` DNS, `6445` origin probes | Every hub with a private address | Edge and DNS hosts, with a certificate of the telemetry CA on both sides |
| Vector metrics `9598` | Every such hub | Fleet node addresses |
| ClickHouse HTTP `8123` and native `9000` | Every ClickHouse server of the cluster | The other servers, control, application, hub, and monitoring hosts, and Grafana copies |
| ClickHouse replication `9009` | Every ClickHouse server | The other servers |
| Keeper client `9181` | Every Keeper member | The servers and the other members |
| Keeper consensus `9234` | Every Keeper member | The other members |
| Metrics `9363` | Every server and Keeper member | The monitoring host |

`clickhouse-router` on each host that reads or writes telemetry listens on `8123` and `9000` inside its Docker network only. `telemetry-relay` on an edge or DNS host listens on the hub ports inside its Docker network only.

## Networks

| Network | Property |
| --- | --- |
| `control` | Internal control plane |
| `fpm` | Internal. Only `core` and the two Nginx containers join. PHP-FPM listens here alone |
| `dns-private` | Internal. PowerDNS and its API. `pdns-auth` also joins `egress` so it can pull zones from the primary |
| `telemetry` | Internal telemetry |
| `docker-api` | Internal. Only the log collector and its read-only Docker API proxy |
| `ingress` | Reverse-proxy ingress |
| `edge` | Edge runtime and agent. Cells trust PROXY protocol headers only from this network's subnet (`EDGE_NETWORK_SUBNET`) |
| `egress` | Explicit outbound access |

Compose network isolation complements, but does not replace, provider and host
firewalls.

## Durable volumes

`compose.prod.yml` defines these volumes: `core-storage`, `control-db`, `control-db-socket`, `database-recovery`,
`object-store` (only with the single-node store), `object-store-node` (object-store nodes), `hub-state`, `hub-cache`, `redis`, `pdns-db`, `pdns-node`, `clickhouse`, `clickhouse-logs`, `vector-data`,
`operational-vector-data`, `loki-data`, `loki-tools`, `prometheus`,
`grafana-data`, `grafana-plugins`, `edge-agent-state`, `edge-route-health`, `edge-gateway-state`,
`packet-filter-state` and `packet-filter-metrics` (only on a host with the packet filter), `pdns-lmdb` (the LMDB database of the primary and of a DNS node with the Lightning Stream distribution; it can always be rebuilt),
`mmdb`, `origin-probe-socket` (the Unix socket shared by `edge-agent` and the
origin probe worker), one cache volume for each cell (`cell-01-cache` to
`cell-08-cache`), and the data and config volumes of both Caddy services
(`caddy-data`, `caddy-config`, `telemetry-caddy-data`, `telemetry-caddy-config`).

Three volumes hold only working files and can be removed while their service is stopped: `web-temp` (request bodies and answers that
nginx buffers), `mmdb-work` (a GeoIP download before it is checked), and `clickhouse-logs` (the log files of ClickHouse itself).

`edge-route-health` is a 1 MB tmpfs volume that holds the [route health](../operations/simple-anycast.md#route-health) statement.

`edge-runtime-memory` is a tmpfs volume of 512 MB shared by the edge agent and
the cells. It lives in memory and is empty after a restart. The persistent
`edge-agent-state` volume holds an encrypted recovery snapshot of the runtime.
The key for that snapshot stays in external secret storage.

Do not remove these volumes during a routine stop, upgrade, or test. To recover,
you need the control database, its encryption and signing keys, and your
externally stored TLS material. The PowerDNS database and the edge snapshots
can be rebuilt, but keeping them makes recovery faster.

With the cluster, each Keeper host keeps `clickhouse-keeper-<generation>-<member id>`, and a hub that receives telemetry keeps `telemetry-hub-data`, its disk buffer.

## Container filesystems

A bug in one service should not be able to change that service's program files or
use up the host. So every production service has:

- **A read-only root filesystem.** It can write only to its volumes and to a
  private tmpfs for the named paths that need it.
- **A memory limit and a process limit.** For example, `web` may run 512
  processes and uses about 40. Under attack or after a bug, it cannot start
  thousands more and stop the other services of the host.
- **No Linux capabilities** except the few that its start needs.
- **Its own user** where the image allows it. The services below start as root,
  each for one reason. None can gain new privileges.

| Service | Why it starts as root |
| --- | --- |
| `control-db`, `usage-db`, `pdns-db`, `redis`, `cache`, `clickhouse`, `object-store`, `object-store-node`, `upload-scanner` | Takes ownership of its data volume, then continues as its own user |
| `core`, `octane`, `horizon`, `scheduler`, `notifier`, `log-pusher`, `migrate` | Prepares storage ownership. PHP runs as `www-data` |
| `edge-control`, `application-listeners`, `cell-01` to `cell-08` | The nginx master opens what only root may read. Unprivileged workers serve the requests |
| `mmdb-updater` | Writes the GeoIP files that other services only read |
| `vector`, `log-collector`, `etcd`, `caddy`, `telemetry-gateway` | Its data volume belongs to root. It has no root capability |
| `docker-socket-proxy` | Only root may open the Docker socket |
| `packet-filter` | Loads the packet filter into the kernel |
| `object-store-balancer`, `grafana-bootstrap` | Reads configuration that belongs to root. It has no capability |
| `edge-gateway-state-init`, `loki-data-init`, `grafana-plugins-init`, `grafana-control-db-provision`, `pdns-migrate`, `clickhouse-migrate` | Runs one short task, then ends |

`scripts/ci/check_compose_policy.py` refuses a service without these limits, and
a service that gets a root capability without a reason.

**If a service reaches its process limit**, its log shows
`Resource temporarily unavailable` or `can't start new thread`. Find out why it
needs so many before you raise `pids_limit` in a Compose override file.

The five PHP services (`core`,
`horizon`, `scheduler`, `notifier`, `log-pusher`) also mount a 16 MB tmpfs at
`/app/bootstrap/cache`. Each container builds Laravel's configuration, route
and event caches and Filament's component and icon caches there when it starts,
from its own environment, and the caches disappear with the container. Without
that mount `php artisan optimize` cannot write its files, the container reports
`Laravel caches could not be built; serving without them.` and then serves every
request uncached, which costs roughly three times the CPU per request.

Nothing in `config/` may hold an object or a closure, because
`php artisan config:cache` writes the whole configuration with `var_export` and
reads it back. A validation rule that needs an object is named in configuration
by its class and instantiated where the rules are read.

## Development services

The development stack adds persistent dependency and bootstrap volumes and two
simulated edge nodes, `edge-a` and `edge-b`. Each node has a shared cell and a
quarantine cell, an agent, and a gateway. It also adds Pebble (a test ACME
server), origin test servers, PowerAdmin, and a development PKI. The
[developer setup](../development/index.md) lists the host ports.

PowerAdmin is for development diagnosis only. It is not part of production.
