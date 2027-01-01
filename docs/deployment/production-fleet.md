---
title: Production fleet reference
description: "How a CDNFoundry production fleet fits together: which service runs on which host, how certificates and secrets are shared, and how to start and roll back."
---

# Production fleet reference

This page explains how a production fleet is built. Read it before you plan hosts, open firewall ports, or rotate a secret. For the commands, see the [Fleet operator guide](production-fleet-operator-guide.md). For every option and JSON field, see the [Fleet configuration reference](production-fleet-config-reference.md).

For example, an edge host gets only what it needs to serve visitors, and never the database password. If that host is broken into, the control plane's secrets are not on it.

## How the fleet is built

A fleet is a set of hosts. Each host has one role. A starter fleet uses `control` and `dns-edge` (DNS and edge together). Larger fleets also use `dns`, `edge`, `monitoring`, and the optional `hub`, `usage`, `object-store`, `application`, `database`, and `observability` roles. [Fleet](../operations/fleet-engine.md), the infrastructure tool, runs on your workstation. It keeps the plan, the secrets, and the certificate authorities in an encrypted vault. For each host it writes one private bundle that holds only what that role needs. Docker Compose runs the bundle on the host.

- The control host runs the hidden PowerDNS primary (`pdns-primary`) with its own PostgreSQL (`pdns-db`). It never uses the control-plane application's database.
- Each `dns` or `dns-edge` host runs a PowerDNS secondary (`pdns-auth`) with a local SQLite store and no database service. It pulls its zones from the primary over TSIG-signed transfers (transfers signed with a shared key). See [DNS nodes](../operations/dns-nodes.md).
- The control host has its own `PDNS_DB_PASSWORD` and `PDNS_API_KEY`. Each DNS host has its own `PDNS_API_KEY`.
- A feature you turn off (monitoring, central logs, backups, IPv6) adds no variables or secrets to any bundle.
- A DNS or edge host keeps serving its last valid state when the control plane or a region is down.

## Global topology

```mermaid
flowchart TB
    accTitle: Production fleet topology
    accDescr: The management plane holds the control plane, PostgreSQL, Valkey, edge-control, the hidden PowerDNS primary, and telemetry. Regional hosts run edge agents, gateways and cells, PowerDNS secondaries, and DNSdist. Resolvers and clients reach the regional hosts, and the regional hosts send telemetry back.
    subgraph Management["Management"]
      CONTROL["Control plane"] --> PG[("PostgreSQL")]
      CONTROL --> V[("Valkey")]
      EDGE_CONTROL["edge-control"] --> CONTROL
      CONTROL -->|"zones"| PRIMARY["Hidden PowerDNS primary"]
      TELEMETRY["Telemetry + Grafana"]
    end
    subgraph Runtime["Regional runtime"]
      Agents["Edge agents"] -->|"outbound mTLS"| EDGE_CONTROL
      Agents --> CELLS["Gateway + bounded cells"] --> Origins["Validated origins"]
      PDNS["PowerDNS secondary"] -->|"pulls signed transfers"| PRIMARY
      DNSDIST["DNSdist"] --> PDNS
    end
    Resolvers["Resolvers"] --> DNSDIST
    Clients["HTTP/S clients"] --> CELLS
    DNSDIST -. "telemetry" .-> TELEMETRY
    CELLS -. "telemetry" .-> TELEMETRY
```

::: danger Keep management DNS independent
Publish the names under your operator domain (`control`, `edge-control`, `telemetry`, `grafana`, and each node name) at an independent external DNS provider. CDNFoundry's PowerDNS holds derived state for the platform zone and customer zones. If it also served your management names, you could not reach the control plane to repair it.
:::

## DNS and geo-routing flow

```mermaid
flowchart TD
    accTitle: Geo-Unicast answer selection
    accDescr: DNS locates the requester from a valid ECS client subnet or the resolver address, filters to the ready service addresses of the pool, and answers with the country set, else the continent set, else the global set.
    subgraph Locate["Locate requester"]
      Q["DNS query"] --> ECS{"Valid ECS?"}
      ECS -->|Yes| C["Client subnet"]
      ECS -->|No| R["Resolver IP"]
      C --> P["Local MMDB: country and continent"]
      R --> P
    end
    subgraph Filter["Published candidates"]
      P --> H["Ready service addresses of the pool;<br/>if none is ready, the last published set stays"]
    end
    subgraph Answer["Choose answer"]
      H --> CC{"Addresses for the country?"}
      CC -->|Yes| A["A or AAAA"]
      CC -->|No| CN{"Addresses for the continent?"}
      CN -->|Yes| A
      CN -->|No| GF["Global set"] --> A
    end
```

Code path: `core/app/Actions/EvaluateEndpointPublication.php` decides which endpoints are published (when every endpoint looks unhealthy, the last published set stays) and `core/app/Support/PlatformDnsZone.php` writes the country, continent, and global sets.

ECS (EDNS Client Subnet) lets a resolver pass the client's network to the authoritative server. When it is missing or invalid, the answer uses the resolver address. A and AAAA health are judged separately. DNS TTLs make global changes eventual, not instant. See [Geo-DNS](../guides/geo-dns.md) for the settings.

## Edge request flow

The request path from DNS answer to origin is drawn once, with its code path, in [Customer HTTP and HTTPS](../architecture/data-flows.md#customer-http-and-https). The DNS side is in [Authoritative DNS](../architecture/data-flows.md#authoritative-dns).

## Monitoring and logging flow

```mermaid
flowchart LR
    accTitle: Monitoring and logging flow
    accDescr: Prometheus scrapes the control, DNS, edge, and monitoring hosts. Each host's log collector sends logs to Loki. Grafana reads from Prometheus and Loki.
    subgraph Fleet["Every fleet host"]
      C["Control"]
      D["DNS"]
      E["Edge"]
      MH["Monitoring"]
    end
    subgraph Collect["Central collection"]
      P["Prometheus"] -->|"scrapes"| C
      P --> D
      P --> E
      P --> MH
      C -->|"logs, bounded disk buffer"| L[("Loki")]:::store
      D --> L
      E --> L
      MH --> L
    end
    subgraph View["Operations"]
      G["Grafana"] --> P
      G --> L
    end
```

Code path: `docker/prometheus/` (scrape jobs) and `docker/vector/operational.yaml` (the log collector).

Prometheus scrapes every enabled host. Each host's log collector (a Vector instance) sends logs to Loki with a bounded disk buffer and retries. Fleet creates one log token for the whole fleet and puts it in every bundle that runs a collector. If you turn central logs off, the collector and the token leave the bundles. See [Monitoring](../operations/monitoring.md) and [Operational logging](../operations/operational-logging.md).

## Certificate trust

```mermaid
flowchart TB
    accTitle: Fleet certificate authorities
    accDescr: The edge identity CA signs edge-agent certificates. The edge server CA signs one node certificate per host. The control host's certificate also names edge-control, and the same certificate secures the edge runtime listener on each PoP.
    subgraph Authority["Protected fleet authority"]
      ICA["Edge identity CA"]
      SCA["Edge server CA"]
    end
    subgraph Identities["Client identities"]
      ICA --> EI["Edge-agent certificates"]
    end
    subgraph Servers["Server certificates"]
      SCA --> NC["One node certificate per host<br/>(the control host's also names edge-control)"]
      NC --> EC["Used by edge-control and by the edge runtime listener on each PoP"]
    end
```

Code path: `scripts/cdnfoundry_fleet/certs.py` (`ensure` creates both CAs, `ensure_node_certificate` signs a node certificate).

Fleet creates two certificate authorities (CAs), each valid for 10 years:

- The **edge identity CA** signs edge-agent identities. Only the control bundle receives its private key, because the control service issues the identities.
- The **edge server CA** signs one certificate for every node. That certificate is valid for 825 days, and Fleet issues a new one with the first `deploy`, `upgrade`, or `apply-config` in its last 30 days. Each node gets its own certificate, and the server CA certificate. The server CA private key stays in the vault.

Fleet reissues a node certificate when the node's hostname, public addresses, or (on control) the `edge-control` name change. Fleet refuses to start if only one half of a CA pair exists, if a reused pair does not match, or if it expires in less than 24 hours. Restore the matching pair from backup. See [Certificates](certificates.md).

## Fleet startup order

```mermaid
flowchart TD
    accTitle: Fleet startup order
    accDescr: Fleet validates the bundles, starts the dedicated monitoring data services and the usage database, then the control host database, Valkey, migrations, and control services. DNS hosts start next, then edge gateways and cells, and exporters and log collectors start last.
    subgraph Prepare["Prepare"]
      V["Validate bundles"] --> M["Dedicated monitoring data services"] --> U["Dedicated usage database"]
    end
    subgraph Control["Control host"]
      U --> CDB["PostgreSQL + Valkey"] --> CM["Application, then PowerDNS migrations"] --> CS["Control services"]
    end
    subgraph Runtime["Traffic hosts"]
      CS --> DS["PowerDNS secondary + DNSdist"]
      DS --> ES["Edge gateways + cells"]
    end
    subgraph Observe["After runtime"]
      ES --> O["Exporters + log collectors"]
    end
```

Code path: `scripts/cdnfoundry_fleet/render.py` (`Renderer.start_order`). Hub and object-store hosts are not part of this order. Fleet installs them with the other pending hosts.

Run `show-start-order` to list your own nodes in this order; a step with no host of its role is skipped. Fleet also writes `STARTUP-ORDER.md` in the bundle directory. The control host starts `control-db` and Valkey, runs the application migration, starts `pdns-db`, then runs the PowerDNS migration. A DNS host has no database to migrate.

This is service order only. After DNS services are healthy, the one hidden
primary must be registered, tested, and enabled before the platform DNS identity
is applied. Guided Fleet bootstrap performs that registration and initial
identity seeding; review the result in the panel. In a manual bundle workflow,
follow [First domain](../getting-started/first-domain.md) rather than registering
each secondary as a writable cluster.

A `dns-edge` host starts DNS first. Its edge services start only after you set its `EDGE_ID` (see [Enroll an edge by hand](production-fleet-operator-guide.md#edge-registration-and-mtls-enrollment)). When Fleet runs `bootstrap`, it enrolls the edge for you.

## Upgrade, rollback, and regional failure

```mermaid
flowchart TD
    accTitle: Release deployment and rollback
    accDescr: Fleet renders a bundle, pulls the images, uploads the bundle next to the active one, validates it on the node, copies it over the active bundle, starts it, and checks health. A healthy node keeps the previous bundle as the rollback target. An unhealthy node returns to the previous bundle without deleting volumes. Separately, a regional failure removes its addresses from DNS and the wider sets answer.
    subgraph Deploy["Release deployment, one host at a time"]
      R["Render bundle"] --> PP["Pull images on the host"] --> T["Upload next to active"] --> V["Validate on the node"] --> P["Copy over active and start"] --> H{"Healthy?"}:::decision
      H -->|Yes| K["Keep previous bundle as rollback target"]:::healthy
      H -->|No| B["Return node to previous bundle"]:::fault --> S["Restart without deleting volumes"]
    end
    subgraph Traffic["Independent traffic fallback"]
      RF["Regional failure"] --> HF["Its addresses leave DNS"] --> RR["Continent set answers"] --> GF["Global set answers"]
    end
```

Code path: `scripts/cdnfoundry_fleet/actions.py` (`plan_upgrade` lists the steps, `Engine._run` runs them, and `Engine._rollback` restores the previous bundle). The canary host goes first within its role, and a control standby is upgraded before the active node.

`upgrade`, `apply-config`, and `rollback` do this, one node at a time. See [Fleet engine](../operations/fleet-engine.md#upgrades) for the plan, the health gate, and what a rollback cannot undo.

::: danger Never delete volumes
Do not run `docker compose down -v` or prune named volumes during a rollback or a credential recovery. Volumes hold the databases, the edge identity, and the logs.
:::

## Fleet state and secret distribution

The vault records global settings, nodes, addresses, feature modes, release identifiers, secrets, certificate authorities, and the last validation and render times. Fleet takes a lock before it changes the state, so two commands cannot write at once. Fleet keeps the 20 most recent previous states.

Fleet puts a secret in a bundle only when a service in that bundle uses it. Node secrets are:

| Node role | Secrets |
| --- | --- |
| `control` | `pdns-db-password`, `pdns-api-key` |
| `dns`, `dns-edge` | `pdns-api-key` |
| `edge`, `dns-edge` | `edge-status-token`, and the one-time `edge-bootstrap-token` while an edge is enrolling |

Global secrets (application key, artifact signing key, database, Valkey, ClickHouse, Grafana, metrics, telemetry, log, and backup credentials) are shared by the nodes whose services need them. Only the control host has a PowerDNS database password.

## Primary database lifecycle

The control host runs the PowerDNS database. These steps happen on its first start and on every later start:

1. `pdns-db` starts from the host's persistent PostgreSQL volume.
2. The start script runs `ensure-pdns-runtime.sh` inside `pdns-db`. It creates the pinned PowerDNS schema if it is missing and sets the `pdns` role password to the one in the bundle. This repairs an interrupted first start without deleting data.
3. `pdns-migrate` applies the maintained PowerDNS runtime migrations.
4. `pdns-primary` connects to host `pdns-db`, database `pdns`, user `pdns`, with that password.
5. A normal render never creates a new password.

DNS hosts keep a local SQLite store that the primary rebuilds, so they need none of this.

For an existing installation, run `adopt-existing --env-file .env.prod` with the existing environment file. Fleet stores `PDNS_DB_PASSWORD` for that node without printing it. It does not delete the old volume. If the file has no `EDGE_ARTIFACT_SIGNING_KEY`, Fleet keeps signing with `APP_KEY` so the edges go on, and tells you to [separate the two keys](../operations/signing-key-rotation.md#shared-key).

### Rotate the PowerDNS database password

Rotation has three phases and runs on the control node:

<div class="steps">

1. Prepare a pending password. The active one does not change.

   ```sh
   cdnfoundry-fleet rotate-secret --node control-1 --secret pdns-db-password --phase prepare
   ```

   Expected: JSON with `"status": "prepare"`.

2. Render the control bundle, upload it, and on the control host run the reconcile script as root.

   ```sh
   sudo ./reconcile-pdns-password.sh
   ```

   Expected: `Local PostgreSQL, PowerDNS configuration, and .env.prod now use the pending password.`

3. Commit the rotation, then render again.

   ```sh
   cdnfoundry-fleet rotate-secret --node control-1 --secret pdns-db-password --phase commit
   ```

   Expected: JSON with `"status": "commit"`.

</div>

The script takes a lock, so two rotations cannot run together. It stages `.env.prod` and `docker/pdns/primary.conf` before it changes PostgreSQL. It keeps a private copy of the old environment file as `.env.prod.before-pdns-rotation`. It then recreates only `pdns-primary`, with `--no-deps`, and leaves `pdns-db` and its volume alone. The PowerDNS configuration stays `root:82`, mode `0640`.

If the script stops half way, keep the pending file and run the same script again. It accepts a password that was already applied. If the new service does not become healthy, fix its health and run the script again. Do not abort the rotation or restore an old bundle after the database password has changed, because the database and the application would then disagree. Commit only after PowerDNS is healthy. Move the before-rotation backup out of the bundle before the next rotation. Use `--phase abort` only to remove a pending value that no host has applied.

## Geo-routing policy

Live Geo-DNS answers come from the platform's DNS settings and the edge health data, as described in [Geo-DNS](../guides/geo-dns.md). Fleet also writes a record of the intended decision order to `generated/geo-routing-policy.json` in the monitoring host's bundle. No runtime service reads that file. It lists every edge with its region, addresses, draining state, and health thresholds, and this order:

```text
valid ECS client subnet
→ resolver IP fallback
→ country and ASN policy
→ health filtering
→ preferred healthy edge IP
```

The default health thresholds in that file are three failures before removal, two successes before return, and 90 seconds before health data counts as stale. Tune them to your probe interval and DNS TTL.

## MMDB (GeoIP database) behavior

The `mmdb-updater` service caches IP geolocation and ASN data locally. Its default provider is
[IPFire Location](https://www.ipfire.org/location/): daily IPv4/IPv6 downloads without an API
key, verified with a bundled IPFire public key and converted to the MMDB files already used by
PowerDNS and edge cells. Records include country, continent, ASN, organization and network flags;
IPFire does not provide city coordinates. The native signed database is cached as well.

PowerDNS reloads changed files within a minute; edge workers reopen them within 30 seconds.
Download, signature or conversion failures retain previous valid files. A first-start outage uses
empty fallbacks, so Geo-DNS serves default answers and ASN is unknown until recovery.
Custom MMDB sources, checksum verification and authenticated download headers remain supported;
see [Cached IP data and custom MMDB sources](../reference/configuration.md#cached-ip-data-and-custom-mmdb-sources).
Fleet bundles include only the settings and volumes selected for the node's role.

To check a rendered bundle on the control machine:

```bash
# Run on the workstation against a rendered bundle.
cd ~/.config/cdnfoundry-fleet/bundles/NODE_NAME
grep -Rni -- 'mmdb\|geoip' ./*.yml .env.prod generated 2>/dev/null || true
```

Expected: matches only for `dns`, `edge`, and `dns-edge` nodes. Then check on the target host that the `mmdb` volume holds a database and that the consuming service reports a successful load.

## Monitoring modes

- `disabled`: no monitoring stack, no node exporter, no monitoring credentials in any bundle.
- `colocated`: the monitoring services run on the control host. Prometheus targets cover every enabled host.
- `dedicated`: the monitoring services run on the monitoring-role host you name. The control host must have an externally reachable PostgreSQL endpoint, so Fleet can set up the read-only Grafana role. Rendering fails without it.

Fleet regenerates the Prometheus target files when you add, change, disable, or remove a node. Render the monitoring host again to apply them.

### Set up a dedicated monitoring host

A `monitoring`-role host always runs the whole telemetry stack (Prometheus, Grafana, Loki, ClickHouse, Vector). Grafana reads the control database, so the monitoring host must reach PostgreSQL over a **private** network. A control node installed by Fleet keeps its database on a private Docker network, so you must make it reachable first. With the [private network](../operations/node-connections.md) on, `network status` shows the address Fleet uses between the two hosts, and you skip step 1. Never publish PostgreSQL on a public address.

1. Connect the control and monitoring hosts privately. Below, the control host has `10.77.0.1` and the monitoring host `10.77.0.2`.
2. Make PostgreSQL on the control host reachable on its private address only. One way is a small forwarder container that publishes the port on that address only:

   ```sh
   docker run -d --name cdnf-pg-forward --restart unless-stopped \
     -p 10.77.0.1:5432:5432 alpine/socat TCP-LISTEN:5432,fork,reuseaddr TCP:control-db:5432
   docker network connect cdnfoundry_control cdnf-pg-forward
   ```

   Create the container first, connect it to the network, then start it. The control network is internal, so a container that is only on it cannot publish a port. Check `docker port cdnf-pg-forward`: it must print `5432/tcp -> 10.77.0.1:5432`. Only the tunnel or LAN can reach that address. If you can, run PostgreSQL with TLS and leave `DB_SSLMODE` at its default instead.
3. Add the host and tell Fleet where PostgreSQL is:

   ```sh
   cdnfoundry-fleet add-node --node monitoring-1 --role monitoring --region eu --location fra \
     --public-ipv4 203.0.113.40 --hostname monitoring-1.example.com
   cdnfoundry-fleet node-ssh --node monitoring-1 --host 203.0.113.40
   cdnfoundry-fleet update-node --node monitoring-1 \
     --extra-env GRAFANA_POSTGRES_HOST=10.77.0.1 \
     --extra-env GRAFANA_POSTGRES_SSLMODE=disable --extra-env DB_SSLMODE=disable
   cdnfoundry-fleet configure-monitoring --mode dedicated --host monitoring-1
   cdnfoundry-fleet render
   cdnfoundry-fleet bootstrap --node monitoring-1
   ```

   Leave out the two `SSLMODE` settings when your PostgreSQL endpoint has a certificate that Fleet's `verify-full` default accepts. `render` fails with `Dedicated monitoring requires an externally reachable control PostgreSQL endpoint` while `GRAFANA_POSTGRES_HOST` is not set, and with `has the monitoring role, but monitoring is colocated` while the mode is still `colocated`.
4. Check it: `cdnfoundry-fleet watch` shows the host `online`, and Grafana answers on the monitoring name.

The Grafana ClickHouse plugin is downloaded from `grafana.com` the first time the stack starts. If your network blocks that host, download the pinned version once from a machine that can, unpack it into the `grafana-plugins` volume, and the start step finds it present. On a fleet that is already installed, use [`monitoring move`](../operations/node-changes.md#move-the-monitoring-host) instead of `configure-monitoring`: it starts and checks the new host before the old one stops. To remove the host, move monitoring away with it, then run `remove-node`, and clean the host as described in [Removing a node](../operations/fleet-engine.md#removing-a-node).

## Backup modes

- `disabled`: no backup settings or credentials.
- `control`: set up backups of the control plane (application database and control state).
- `all-stateful`: accepted as a setting name. Fleet currently writes the same backup settings for it as for `control`.

Backups must be encrypted, stored off the host, and tested by a restore. Back up the vault too, with `vault-backup`. See [Backup and recovery](../operations/backup-and-recovery.md).

## IPv4 and dual stack

To plan IPv6, run `setup --dual-stack` (or `"ipv6": true` in the JSON), then give each node `public_ipv6` and, if needed, `bind_ipv6`. With `bind_ipv6` set, Fleet publishes IPv6 next to IPv4 for these services:

- DNS: `dnsdist` and the primary's transfer port 5300;
- control ingress: `caddy` (80, 443, and 8444) and `edge-control` (8443, so a PoP with only IPv6 can still enroll and sync);
- `telemetry-gateway` and `edge-gateway`.

The Docker daemon on the host must have IPv6 enabled.

Each new nameserver address is checked before it is saved: up to three edges send a SOA query for the platform zone to it. In the admin panel, open **Infrastructure → System DNS identity**. Through the API, use `PATCH /api/admin/system/settings/dns` (or check first with `POST /api/admin/system/settings/dns/validate`, which lists `unanswered`). Until an address answers, saving it is refused with `nameserver_not_answering` unless you send the platform domain as `confirm_name`. See [Nameserver address probe](../operations/health-probes.md#nameserver-address-probe).

On a new installation, save IPv4 first, because the zone must be served before an address can answer for it. Set up firewalls, glue records, health probes, monitoring, and routing for each address family separately. An edge can be healthy for A and unhealthy for AAAA without leaving both.

## Hardware sizing

CDNFoundry publishes no throughput numbers, because capacity depends on your hardware and traffic. Use the [sizing guide](sizing.md) for starting layouts, the limits the software sets, and a method to measure your own hosts.

## Firewall requirements

| Destination | Port | Allowed sources |
| --- | --- | --- |
| DNSdist on DNS hosts | UDP and TCP 53 | Internet |
| Edge HTTP and HTTPS | TCP 80 and 443 | Internet or your customer networks |
| Customer panel, customer API, and status page | TCP 80 and 443 | Internet |
| Administrator panel and API, Horizon, metrics, and Grafana | TCP 80 and 443 | Your operators: the fleet's `management_networks` |
| Edge control (mTLS) | TCP 8443 | Edge node addresses only |
| DNS primary transfers | TCP and UDP 5300 | DNS node addresses only |
| Node exporter, DNSdist statistics, gateway and Vector metrics | TCP 9100, 8083, 9105, 9598, 9599 | Fleet node addresses only |
| PostgreSQL, Valkey, ClickHouse, Loki ports | service-specific | Local Docker network or exact private peers only, never the Internet |
| SSH | TCP 22 or your port | Administrative bastions or VPN only |

The Fleet tool enforces the internal rows of this table on every host with a generated `firewall.sh`, which `start.sh` runs before the containers. See [Deployment hardening](../security/hardening.md#internal-listener-firewall). Keep your provider firewall as a second layer.

Publish NS and glue records for every unicast DNS host, and allow both UDP and TCP on port 53. The full listener list is in [Services and ports](../reference/services-and-ports.md).

## Multi-region reference topology

The shipped example `deploy/production/examples/multi-region-fleet.json` has one control node, three monitoring nodes, four DNS nodes, and ten edge nodes, with dedicated monitoring and central logs on `monitoring-1`. Its locations are placeholders (`site-a` and so on). Copy it and edit it on your workstation:

```bash
install -m 0600 deploy/production/examples/multi-region-fleet.json ./fleet.json
./scripts/cdnfoundry-fleet --config fleet.json --non-interactive --dry-run setup
```

Expected: lines starting with `Dry run, not persisted:` and a JSON status of `validated`. Replace the documentation IP addresses before a real setup. See the [multi-region quick start](production-quick-start-multi-region.md).

## Troubleshooting

### PowerDNS cannot authenticate

On the control host, confirm that `pdns-db` and `pdns-primary` are in the same bundle and that PowerDNS points to `pdns-db`.

```bash
cd /opt/cdnfoundry
docker compose --env-file .env.prod config | grep -A12 -E 'pdns-db:|pdns-primary:'
docker compose --env-file .env.prod ps
docker compose --env-file .env.prod logs --since 15m pdns-db pdns-primary
```

Do not print the password. Use `adopt-existing` to import a password that is already deployed, or use the rotation above. Do not delete the database volume.

### Compose asks for another role's variables

Render the node again and inspect it. The node's generated Compose manifest holds only the services for its role and enabled features. `.env.prod` holds only the variables that file uses.

### A bundle render fails

The active bundle stays unchanged until the new one is complete. Fix the error, run `validate`, and render again. The previous bundle stays in `NODE.previous`.

### A removed node still shows in monitoring

Render the monitoring host again. Prometheus targets come from the current enabled nodes.

### Fleet reports another process

Another Fleet command holds the state lock. Wait for it to finish. Do not delete the lock file while it runs.

## Deployment runbooks

- [Three-node production quick start](production-quick-start.md)
- [Multi-region fleet quick start](production-quick-start-multi-region.md)
- [Production fleet operator guide](production-fleet-operator-guide.md)
