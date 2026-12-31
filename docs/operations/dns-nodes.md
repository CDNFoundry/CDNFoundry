---
title: DNS nodes and the hidden primary
description: How zones reach the DNS nodes, how convergence is reported, and how to add or lose a node.
---

# DNS nodes and the hidden primary

<Screenshot name="admin-dns-clusters" alt="The DNS primary list in the admin panel, including health and enablement state from the test stack." />

CDNFoundry answers DNS queries on DNS nodes. Laravel never talks to them. It writes each zone (the records of one domain) to one private PowerDNS primary on the control host. Each DNS node is a PowerDNS secondary that pulls the zones it serves. This page explains the flow, how to register the primary and a node, how to check that nodes are current, and what happens when one is lost.

For example, you change the address of `www.example.com` to `192.0.2.10`. Laravel writes the change to the primary, and each DNS node pulls it. A resolver can ask any node and gets the new address once that node has it.

**When it fails:** if one node stops, resolvers ask the others. If the primary stops, the nodes keep answering with the zones they already have, and new changes wait. See [Lose a node, or the primary](#lose-a-node-or-the-primary).

**Who needs this page:** every installation has these parts. Fleet sets them up, so read the manual steps only when you add them by hand.

**You need:** a running control host, administrator access, and for a node, a PoP host that runs the edge agent.

The primary is hidden: it answers no public queries. The control plane never calls a node, and a node needs no API gateway, no certificate, and no `dns-api-N` name.

```mermaid
flowchart LR
    accTitle: Default DNS zone distribution
    accDescr: Laravel writes zones to the hidden primary through the private PowerDNS API. Each DNS node pulls the catalog zone and the zones from the primary with TSIG-signed transfers. A PoP agent on each node reads a changes feed from Laravel over mTLS and asks the local PowerDNS API to pull a zone.
    Laravel["Laravel (Horizon)"] -->|"PowerDNS API, private network"| Primary["pdns-primary (control host)"]
    Node1["DNS node 1"] -->|"pulls catalog zone + zones, TSIG-signed, TCP 5300"| Primary
    Node2["DNS node 2"] --> Primary
    NodeN["DNS node N"] --> Primary
    Agent["PoP agent on each node"] -->|"changes feed over mTLS"| Laravel
    Agent -->|"local API: pull zone"| Node1
```

## Add the primary

You register the one primary once. The panel and the API both call it a DNS cluster.

When Fleet installs the control node, it registers the primary for you: the cluster `pdns-primary` is created with the nameservers `ns1` and `ns2` of the platform domain, tested in the background, and enabled once healthy. Use the steps below only to add it by hand, for example after an install from an earlier Fleet version.

<DocTabs :labels="['Admin panel', 'API']">
<template #tab-1>

1. Open **Infrastructure → DNS primary** and create a cluster.
2. Fill in the form:

   | Field | Value |
   | --- | --- |
   | Name, Location | Labels for you |
   | API URL | `http://pdns-primary:8081` |
   | Server ID | `localhost` (the default) |
   | API key | The control host's `PDNS_API_KEY` |
   | Transfer endpoint | The control host's public IP and `5300`, such as `192.0.2.10:5300` or `[2001:db8::10]:5300` |
   | Zone capacity | Default 100,000 |
   | Nameservers | At least two authoritative nameserver hostnames |

3. Save, then choose **Test connection** on the cluster. The new cluster stays disabled until a connection test succeeds.
4. When the **Health** column is healthy, turn on **Enabled** and save.

</template>
<template #tab-2>

1. `POST /api/admin/dns/clusters` creates the cluster, always disabled.
2. `POST /api/admin/dns/clusters/{cluster}/test` starts the connection test and returns an operation.
3. After the cluster reports healthy, `POST /api/admin/dns/clusters/{cluster}/enable` enables it.

</template>
</DocTabs>

The transfer endpoint must be an IP address, because PowerDNS accepts a primary only as an IP. Only one cluster can be enabled, because zones are written to exactly one primary. Enabling a second returns `409`. Enabling before a successful test also returns `409`.

To check it worked, open the cluster: **Health** shows a healthy test result.

## Add a node

A DNS node runs the `dns` Compose profile and an agent that sets up its zones. Which agent depends on the role:

| Fleet role | Agent | Use it for |
| --- | --- | --- |
| `dns-edge` | The edge agent of the PoP on the same host | A host that serves DNS and HTTP |
| `dns` | The `dns-agent` service: the same program started with `--dns`, which only sets up and pulls zones | A host that serves DNS only |

For example, `scripts/cdnfoundry-fleet node add --node dns-fra-1` installs a `dns` host that is already in the plan. Fleet enrolls its agent on the control node and starts it. To give an existing PoP DNS instead, run `node change-role --node edge-fra-1 --role dns-edge`. See [Add, remove, or re-role a node](node-changes.md).

A `dns` host installed by an earlier release has no agent and receives no zones. The next `upgrade` enrolls it and starts `dns-agent`.

Fleet keeps `ns1` and `ns2` on the nodes that hold them when you add a DNS node. Move a name only with [the nameserver procedure](node-changes.md#move-ns1-or-ns2). An address that several DNS nodes announce is an [anycast nameserver address](node-changes.md#shared-nameserver-addresses). To decide how many nodes, names, and pairs to run and where, see [Plan nameservers and DNS nodes](../architecture/plan-nameservers-and-dns-nodes.md).

On its first synchronization, the agent installs the transfer key and creates the catalog consumer. The node then fills itself with zones. It keeps them in a local SQLite store that the primary can always rebuild, so a node needs no database and no backup.

## How a change reaches a node

1. A change is committed in PostgreSQL. The `ReconcileDnsZone` job renders the zone and writes it to the primary. The job reads the write back before it counts.
2. The primary adds the zone to its **catalog zone**, `catalog.cdnfoundry.invalid`. The control plane records the zone in a change feed.
3. Each node's agent reads the feed from `GET /edge/v1/dns/changes` after its cursor. For every changed zone, the agent makes sure the zone carries the transfer key. It then asks its local PowerDNS to pull the zone. PowerDNS fetches it over TSIG-signed TCP from the primary.
4. The agent moves its cursor forward only past zones the node already serves. It reports the cursor in its heartbeat.

A zone deleted on the primary leaves the catalog, and every node drops it. A new node needs no list of zones: it follows the catalog and pulls them all.

## Transfers are signed

The primary accepts zone transfers only when they are signed with the TSIG key `cdnf-nodes`. CDNFoundry sets it as `TSIG-ALLOW-AXFR` on every zone and on the catalog. You do not maintain an address allowlist.

The secret is generated when the primary is registered and stored encrypted in PostgreSQL. Each node's agent receives it sealed to that agent's identity key. It appears in no API response and no log.

The primary listens for transfers on port `5300`, TCP and UDP, published on the control host. Restrict that port in your firewall to the node addresses. An unsigned request is refused either way.

## Check that a node has converged

Each heartbeat carries `dns.cursor` (the last change this node serves), `dns.latest` (the newest change the control plane knows), `dns.pending`, the catalog serial, and any `dns.error`.

A `dns` node shows the same figures in the Admin panel under **Infrastructure → Edges**, in the **DNS node report** of its page.

A node is converged when `cursor` equals `latest` and `pending` is `0`. If a node cannot pull a zone for ten minutes, that zone stops holding the cursor back. The agent logs it as `dns_zone_stuck`.

## Distribute zones with Lightning Stream

The catalog and transfer path above is the default, and it needs no object store. For a large zone count, Fleet can switch to a second distribution. It is optional, off by default, and it needs a configured [object store](object-store.md) (`distributed` or `external`).

In this mode the primary stores its zones in the PowerDNS LMDB backend instead of PostgreSQL. A [PowerDNS Lightning Stream](https://github.com/PowerDNS/lightningstream) container beside it copies the database to the object store as snapshots. A Lightning Stream container beside each DNS node reads those snapshots and merges them into that node's own LMDB database. No NOTIFY, no AXFR, no catalog zone, no TSIG key, and no change feed are used, and the PoP agent runs no DNS loop.

```mermaid
flowchart LR
    accTitle: Zone distribution with Lightning Stream
    accDescr: Laravel writes zones to the primary, which stores them in LMDB. A Lightning Stream container copies the database to the object store as snapshots, and a receiving container beside each DNS node reads the snapshots into that node's LMDB database.
    Laravel["Laravel (Horizon)"] -->|"PowerDNS API, batched on the bulk lane"| Primary["pdns-primary (LMDB)"]
    Primary --- LSP["pdns-lightning-primary (sync)"]
    LSP -->|"snapshots, S3"| Store[("object store, bucket cdnfoundry-dns-lightning")]
    LSN1["pdns-lightning-node (receive) on node 1"] -->|"reads snapshots, read-only key"| Store
    LSN2["... node N"] --> Store
    LSN1 --- Node1["pdns-auth (LMDB) on node 1"]
```

### Turn it on

```bash
python3 -m cdnfoundry_fleet configure-dns-distribution --mode lightning_stream
python3 -m cdnfoundry_fleet render
```

Fleet refuses the mode unless the object store is `distributed` or `external`. It then renders everything:

- On the control node: `DNS_DISTRIBUTION=lightning_stream` for Laravel, the `pdns-primary` configuration with `launch=lmdb`, and the `pdns-lightning-primary` service (`sync`). The primary publishes no port `5300`, and Fleet's firewall drops that rule.
- On every DNS node: `launch=lmdb,geoip`, the `pdns-lightning-node` service (`receive`), and an empty `EDGE_DNS_API_URL`, which turns the agent's DNS loop off.
- A second object-store identity, `dns-node-reader`, that can list and read the DNS bucket only. DNS nodes hold this key and never the writing key. For an external store, put your own read-only pair in the vault with `set-secret dns-lightning-reader-access-key` and `dns-lightning-reader-secret-key`; the render stops when they are missing.
- A Prometheus scrape of every Lightning Stream container on port `8500` and the `DNSLightningStreamLag` alert.

Switching modes does not move data by itself. The primary starts with an empty LMDB database in the new mode, so choose **Reconcile all zones** on **Infrastructure → DNS primary** afterwards. It rewrites every zone in batches of 50 on the bulk lane. Switching back to `axfr` works the same way. The PostgreSQL desired state is untouched in both directions.

The **Transfer endpoint** field of the primary stays required but unused in this mode.

### How a change reaches a node with Lightning Stream

1. A change is committed in PostgreSQL and `ReconcileDnsZone` renders the zone.
2. The job writes the zone with one `POST /zones` (kind `Native`, all record sets in the body) or one `PATCH`, then reads it back. If the read-back differs, it restores the previous zone, as in the catalog mode. This costs two requests per zone instead of four or five.
3. The Lightning Stream container of the primary writes a snapshot of each changed database to the object store. It polls once a second.
4. Each node's Lightning Stream container sees the new snapshot, downloads it, and merges it into the node's LMDB database. PowerDNS answers from that database, with its caches held to one second.

### What a failure does

- **The object store is unreachable.** Nodes keep answering their last merged data. The primary keeps its own copy and publishes again when the store is back. A node catches up from the newest snapshot. Lightning Stream retries without limit.
- **A snapshot a node cannot load.** The node keeps its last valid database and takes the next good snapshot.
- **A new or replaced node.** It starts with an empty database, reads the newest snapshots, and serves. Nothing needs to be restored.
- **The primary is lost.** Nodes keep serving. After a rebuild, choose **Reconcile all zones**. A rebuilt primary reads the old snapshots in the bucket first, so empty the bucket before you start it when you want a clean state.

### Know the limits

- Lightning Stream copies **whole snapshots of each database, not differences**. A record change makes the primary write the full records snapshot again, at most once a second, and every node downloads it. The snapshot grows with the zone count (measurements below), so the download load on the object store is the number of nodes times the snapshot size per change. Plan the store's bandwidth for it.
- PowerDNS requires `lmdb-shards=1` with Lightning Stream, so there is one records database and one zones database per instance.
- A change reaches a node in about the poll interval plus the download. With the packet cache and PowerDNS caches on, add up to the packet cache ceiling.

### DNSdist packet cache

DNSdist can answer repeated queries from memory. It is off by default. Set it with:

```bash
python3 -m cdnfoundry_fleet configure-dns-distribution --packet-cache-entries 100000 --packet-cache-max-ttl 3
```

`--packet-cache-entries` is the bound on stored answers (`0` is off, the default; up to 5,000,000). `--packet-cache-max-ttl` caps how long any answer stays cached, from 1 to 30 seconds (default 3), so a record change is visible to resolvers no later than the replication time plus this ceiling. The cache never stores queries for `_acme-challenge.` names, so a certificate challenge is always answered live. It keys on the client subnet that DNSdist already forwards, so Geo-DNS answers for one network are never served to another. Both settings work with either distribution mode.

### Measured results

Measured on one shared development host with Docker (one primary, three or four real DNS nodes, SeaweedFS as the store, PowerDNS 5.1.8, Lightning Stream 1.0.5), by `tests/e2e/dns_lightning_stream.py` and `tests/e2e/dns_lightning_scale.py`. Zones have 11 records each. These are measurements, not the acceptance size. Nothing here was run with 1,000,000 zones or 150 PoPs.

| Zones | Records | Load rate (zones per s) | Records snapshot | Zones snapshot | Change reaches every node (p50 / p95) | A new node serves the newest zone |
| --- | --- | --- | --- | --- | --- | --- |
| 100 | 900 | 92 | small | small | 3.97 s / 4.03 s | 1.9 s |
| 10,000 | 110,000 | 72 | 0.85 MB | 0.65 MB | 2.4 s / 4.0 s | 7.1 s |
| 50,000 | 550,000 | 68 | 4.2 MB | 3.3 MB | 4.0 s / 6.0 s | 9.0 s |
| 100,000 | 1,100,000 | 67 | 8.3 MB | 6.5 MB | 6.0 s / 6.0 s | 25.5 s |

What this shows:

- **The change time grows with the zone count.** About four seconds of a change is fixed (the one-second snapshot poll, the one-second PowerDNS caches, and the node's poll). Beyond roughly 50,000 zones the snapshot download and merge add more, and the p95 passes five seconds. A straight-line estimate puts the snapshot of 1,000,000 zones near 85 MB (records) and 65 MB (zones) compressed, and a merge in the tens of seconds. That is an extrapolation, not a measurement.
- **The load rate is bounded by the primary's PowerDNS API**, about 70 zones per second with 32 parallel requests, with or without Lightning Stream. One batch of 50 zones takes under a second to write. A million zones at this rate take about four hours.
- **Faults.** With the store paused, nodes kept answering their last data and caught up 1.6 s after it returned. A corrupt snapshot left every node answering and the next change was applied. A new node served every zone 1.9 s after it started (100 zones).
- **IPv4 and IPv6, UDP and TCP** all answered from every node.

### DNSdist packet cache measurements

`tests/e2e/dns_benchmark.py --packet-cache-entries` ran DNSdist with two CPUs and PowerDNS with two CPUs on the same shared host (load average 6 to 11, so figures are noisy). With the cache off, 17,000 to 19,000 answers per second with 3 percent loss at offers of 20,000 to 50,000, and 100 microseconds of DNSdist CPU per query. With 100,000 cache entries, 40 to 62 microseconds per query, PowerDNS CPU fell from 0.9 to 0.18 cores, and 28,000 to 30,000 answers per second with 2 to 3 percent loss, all of it as UDP receive-buffer drops in DNSdist's single receiver thread. Two `reusePort` listeners raised that to about 35,000 answers per second. The target of 50,000 queries per second with a p99 below 2 ms and no loss was **not reached** on this host. At 10,000 queries per second the p99 was 2.3 ms with per-query logging on the load generator. Repeat the measurement on a dedicated 4-core host before relying on any figure.

## Lose a node, or the primary

- **A node:** nothing changes for the others. Resolvers use the remaining nodes, and DNSdist and anycast routing already do that. Replace the node and let it fill itself. To retire a node on purpose, use `node remove`: Fleet keeps at least two DNS nodes and refuses to remove the holder of `ns1` or `ns2`.
- **The primary:** nodes keep serving the zones they have. Writes queue and retry for 30 minutes, then the drift check repairs the rest. When a rebuilt primary is up, run a global DNS reconcile. It recreates every zone, and nodes pull them again.
