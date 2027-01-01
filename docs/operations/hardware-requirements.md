---
title: Hardware requirements
description: CPU and RAM for CDNFoundry edge, DNS, control, application, hub, object-store and usage hosts, based on staging measurements.
---

# Hardware requirements

Use this page to size hosts. The host-level numbers come from the staging measurements in the staging qualification of 2026-11-15, taken on 4 vCPU Intel Xeon E5-2697 v4 virtual machines with a 10 Gbit/s NIC. The per-cell and DNS numbers come from the performance audit of 2026-11-21 on the same CPU model. Rows marked **estimate** were not measured at that size.

For example, at a peak of 2,000 requests per second with the WAF on, the [calculator](#calculator) suggests 7 edge hosts of 8 vCPU, one of them spare. With too few hosts, requests queue and visitors see timeouts. Read this before you buy or rent hosts. A test machine only needs the minimum row below.

::: warning The edge host figures predate the 2026-11-21 changes
The 2026-11-21 release cut a cell's CPU per cached request by about 4 times with the WAF off and about 2.3 times with it on, and removed the duplicate stdout access log that cost dockerd CPU on every request. The host-level edge figures below were measured before that and were not measured again, so they are conservative. A whole edge host under combined load has not been re-measured.
:::

## Where to start

Each row is one node. Start here, then use the calculator below to size the edge for your traffic.

| Node | Minimum to start (lab or test) | Recommended start (small production) | How many | What sets the size |
| --- | --- | --- | --- | --- |
| Control node | 4 vCPU, 8 GB RAM, 80 GB SSD | 8 vCPU, 16 GB RAM, 100 GB SSD | 1 (2 for high availability) | CPU. The 4 vCPU, 4 GB staging host averaged 58 % CPU with swap in use, so it was too small |
| Application node (optional `core`, `web`, `horizon`, `scheduler`) | 2 vCPU, 4 GB RAM, 40 GB SSD | 4 vCPU, 8 GB RAM, 60 GB SSD | 0 or more | API requests and queued work. Horizon's idle workers use about 2 GiB (about 65 MiB a process), and its container is limited to 3 GiB by default. See [Application nodes](application-nodes.md) |
| [Octane mode](octane.md) (optional, on a control or application node) | Add 1 GB RAM to the host | Add 1 GB RAM to the host | Per node | **Measured** in a same-host test: the PHP container used 474 MiB against 97 MiB with PHP-FPM. The container is limited to 1 GB |
| Database node (optional [failover](database-failover.md): standby, witness, or replica) | 2 vCPU, 4 GB RAM, 40 GB SSD | Standby and replica: the CPU, memory, and disk of the control node's database | 0, or 2 to 3 | A standby or replica holds a full copy and every commit waits for the standby's disk. A witness only votes |
| Monitor node (Prometheus, Grafana, Loki, ClickHouse) | 4 vCPU, 8 GB RAM, 200 GB SSD | 8 vCPU, 16 GB RAM, 500 GB NVMe | 1 | Telemetry volume: about 83 bytes per request from 2.12.0 on (estimate, see [telemetry storage](#control-plane)), so 100 requests per second on average is about 0.7 GB a day |
| DNS node (DNSdist, PowerDNS) | 2 vCPU, 2 GB RAM, 20 GB SSD | 4 vCPU, 4 GB RAM, 40 GB SSD | 2 or more | Queries per second: about 12,000 with no loss on about 4 cores (DNSdist, PowerDNS and the Vector that takes the dnstap stream) |
| Edge node (cells, gateway, agent) | 4 vCPU, 8 GB RAM, 50 GB SSD | 8 vCPU, 16 GB RAM, 100 GB NVMe | 2 or more | Requests per second and the WAF: about 275 per vCPU with the WAF off, 80 with it on |
| Hub node (regional change log cache) | 2 vCPU, 2 GB RAM, 20 GB SSD | 2 vCPU, 4 GB RAM, 50 GB SSD | 2 per region with PoPs | The hub container is limited to 1 CPU and 512 MB, and its cache to 8 GiB on disk. Raise them with the PoPs it serves and the size of the change log |
| Object-store node (distributed change log store) | 2 vCPU, 4 GB RAM, 120 GB SSD | 4 vCPU, 8 GB RAM, 250 GB SSD | 3 | Change log size. A node holds up to 100 volumes of 1 GiB in a 2 GB container, and two copies of every volume make the usable space half of the sum |
| Usage node (usage database) | 2 vCPU, 4 GB RAM, 40 GB SSD | 4 vCPU, 8 GB RAM, 100 GB SSD | 0 or 1 | Domains and the rollup retention. The database container is limited to 2 GB |

What was measured and what was not:

- **Measured:** the edge and DNS request and query rates, the monitoring and telemetry CPU and memory (under 0.5 GB and about 14 % of one core for Prometheus, Grafana and Loki together at 3,000 requests per second), memory per domain, and the control host being CPU bound.
- **Estimate:** the control and monitor node sizes, the DNS node minimum, the application, database, hub, object-store and usage node sizes (set from their container limits, not from a load test), and anything above the 4 vCPU hosts the staging fleet used. The staging hosts had 3.9 GB of RAM, which worked for edge and DNS with no swap but left only about 1.4 GB free.
- **Network:** 1 Gbit/s is enough to start. The staging path moved about 300 Mbit/s between hosts. Edge and DNS nodes need public IPv4, and IPv6 if you serve it. The control and monitor nodes can stay private. You do not need to build a private network between hosts: Fleet can [connect them itself](node-connections.md).
- **Combining nodes:** DNS and edge shared hosts in staging and that works. For a lab the control and monitor nodes can share one host of 8 vCPU and 16 GB. The single-node object store runs on the control host in a 1 GB container, so add 1 GB and its data to that host instead of a separate node.
- **Smallest useful setup:** one control host, one monitor host (or shared with control), and two hosts that each run DNS and edge. DNS needs two hosts to have a second name server.

## Edge host

One edge host runs the cells, the gateway, the edge agent, DNS and the log shipper. These numbers are for one host with 4 vCPU (Intel Xeon E5-2697 v4 class), 8 cells, 20 busy proxied domains spread over the cells, a 10 KB cached object, and traffic from many client addresses.

| WAF | Requests per second | Busy connections held cleanly | At 500 busy connections | At 2,000 busy connections |
| --- | --- | --- | --- | --- |
| Off | about 1,100 | 100 (median 90 ms) | same rate, median 0.4 s, 1 % errors | same rate, median 0.6 s, 2 % errors |
| Balanced | about 320 to 350 | 100 (median 300 ms) | about 320, median 1.4 s, 15 % time out | 430, most time out |

All of this is measured. Rules that follow from it:

- **The host is the limit, not the cells.** With eight cells at 0.5 CPU (the default when this was measured) or at 2 CPU each, the host served the same rate, and its CPU was 96 % busy either way. Size the host, then let the cells share it.
- **WAF off: about 275 requests per second per vCPU. WAF on: about 80.** The WAF costs roughly 3.5 times the CPU of serving the same cached response.
- **Past the limit, requests queue and time out.** The edge does not return errors; latency rises until clients give up. Plan to run at 60 % of these figures.
- **Busy connections** here means connections that send requests back to back. Idle keep-alive connections cost much less, and their memory cost was not measured.
- **A client address is limited by design.** The gateway allows 256 connections per address and the cell 100 requests per second and 64 connections per address. Real traffic comes from many addresses and is not affected; a test from one machine is. The test lifted those limits.
- **Two edge hosts add up.** 850 and 897 requests per second at the same time, so capacity grows by adding hosts.

### One cell, and one busy domain

A domain lives on one cell per edge host, so a single busy domain gets only its cell's CPU while the rest of the host can be idle. Measured on one cell by itself, a cached 10 KB object, many connections:

| Cell CPU | WAF off | WAF balanced | Notes |
| --- | --- | --- | --- |
| 0.5 (default) | about 740 requests per second | about 70 | one worker, throttled by its quota |
| 1 | about 2,500 | about 350 | |
| 2 | about 5,200 | about 735 | two workers |

A cache MISS to a local origin is about 780 per CPU, and a 4 KB POST with the balanced WAF about 110 per CPU. The WAF costs about 7 times the CPU of serving the same cached response. A cache MISS with the WAF on costs about 3 times the CPU of one without it. So a domain that is mostly uncached and uses the WAF needs about three times the cell CPU: if it ran on 1 CPU with the WAF off, give its cells 3. If one domain carries more than its cell can serve, raise `EDGE_CELL_CPUS`; the calculator below checks this with `--busiest-domain-rps`.

### Other edge numbers

- **Cache MISS to a 40 ms origin:** about 190 requests per second at 8 connections, limited by the origin.
- **Large objects:** 1 MB to 100 MB files cost about a tenth of a core at 34 MB/s. The staging network could not go faster, so the cell's own limit was not reached.
- **New TLS connections:** about 50 per second per client address, set by the gateway.
- **Idle cell memory:** about 92 MiB with no domains, and a cell is ready about 2.3 seconds after it starts (measured 2026-11-21; it was 211 MiB and 7 seconds before).
- **Domains:** 601 domains deployed at about 1.5 per second. The edge agent needs about 19 KB of memory per domain and a cell about 35 KB per domain per worker. The agent's default limit is 1 GiB and 1 CPU; raise it above about 10,000 domains per host, and give cells 2 GB with 4 workers at that scale (estimate).
- **Swap:** none on edge hosts.
- **Upload scanner (optional):** one per edge host. Add about 2 GiB of memory (2.0 GiB at its peak, while signatures reload) and its 1 CPU limit to the host. On a development host it scanned about 20 uploads of 1 MiB per second across 20 domains, with the scanner's CPU as the limit and the 1 CPU cell using up to 0.9 of its CPU; see [measured cost](../guides/upload-scanning.md#cost). The calculator does not include it.
- **Large bodies with the WAF on:** inspecting one 1 MiB body takes about 1.3 CPU seconds; see [large request bodies](waf-verification-baseline.md#large-bodies).

## DNS host

DNS can share the edge host. Measured in the 2026-11-21 audit with real answers:

- **About 12,000 queries per second with no loss**, with DNSdist at 1.6 cores, PowerDNS at 0.9 and Vector (the dnstap stream) at 1.45: about 3,000 queries per second per vCPU for the three together. Budget 1 GB of RAM.
- **Past that, datagrams are dropped** from full UDP receive buffers before either server runs out of CPU: about 1 to 2 % loss at 14,000, about 5 % from 20,000.
- **A random-name (NXDOMAIN) flood** costs PowerDNS about 3 times the CPU of a positive query.
- The earlier figure of 16,000 queries per second "clean" was measured from one load generator, and DNSdist's per-source rule answered nearly all of it with empty truncated replies.

## Packet filter

The optional [packet filter](fleet-engine.md#packet-filter) needs Linux 5.9 or later and uses about 21 MB of kernel memory for its tables plus a small process (128 MB limit). Driver mode needs a network card whose driver supports XDP. No packet rate on a real network card has been measured, so these sizes do not assume the filter.

## Control plane

| Deployment | Control host | Database host | Telemetry host | Monitoring host | Status |
| ---------- | ------------ | ------------- | -------------- | --------------- | ------ |
| Up to 1,000 domains | 8 vCPU, 16 GB, 100 GB SSD | same host | same host | same host | Estimate |
| 50,000 domains | 8 vCPU, 16 GB, 200 GB NVMe | 4 vCPU, 8 GB, 200 GB NVMe | 8 vCPU, 32 GB, 1 TB NVMe | 4 vCPU, 8 GB, 100 GB SSD | Estimate |

What the staging measurements support:

- **Domains barely cost anything in the database.** 50,005 domains and 150,000 records took 145 MB, and API speed was the same as with 1,000 domains.
- **Do not run production on a control host with less than 8 GB.** With 3.9 GB the staging host had to use swap, which slows every job and page. `topology review` reports a host below its minimum.
- **With enough memory, the control host is limited by CPU.** The 4 vCPU host averaged 58 % CPU at idle. The scheduler alone uses half a core to a full core.
- **API capacity on that host was 7 to 10 requests per second.** That image built no Laravel caches, so every request spent about 90 ms of CPU starting the framework. A production container now builds them when it starts and a trivial request costs about 30 ms; API capacity has not been measured again. Moving ClickHouse and the DNS database off the control host also frees CPU for the API.
- **Adding PHP workers did not help.** Add CPU, not workers.
- **Telemetry storage:** about 49 bytes per request event and 24 bytes per DNS event, compressed. For 100 requests per second that is about 0.4 GB a day. That was measured before 2.12.0, which adds sorted copies of a few columns for [Investigate](../guides/investigate.md): in a test with 10 million requests they made the stored request events 69 % larger. Plan about 0.7 GB a day for the same traffic (estimate). Request events are kept for 7 days.

## DNS at 50,000 domains

- **Serving:** zone count did not change query speed on staging (1,003 zones against 3). The 2026-11-21 DNS measurements used 1,000 zones.
- **Memory:** about 8 KB per zone, so plan 0.5 GB extra on each DNS host for 50,000 zones (estimate).
- **Onboarding is the slow part.** The primary's database wrote about 1.6 zones per second, so loading 50,000 zones takes about 9 hours. After that, normal changes are small.

## Edge at 50,000 domains

Size the edge by requests per second from the tables above, not by domains. Spread domains over cells; one domain stays on one cell per edge.

Domain count does set two limits today, measured on 2026-12-10:

- A cell loads its whole runtime file in every worker. At 10,000 hostnames the file is about 59 MB and one worker spends about 1.2 CPU-seconds and 112 MiB loading it; the 64 MiB file limit holds about 10,900 TLS hostnames per cell. The optional [runtime store](../architecture/runtime-store.md) removes that limit: a cell with 50,000 TLS hostnames (a 119 MiB runtime that the JSON path refuses) loaded and served all of them in a local test, with each worker holding 66 MiB when idle and about 175 MiB after it had served every hostname.
- The full snapshot an edge loads at enrollment has a 64 MiB limit, about 8,900 domains per edge. The edge agent needs about 9 CPU-seconds per activation at 10,000 domains, which its default limit of 1 CPU and 1 GiB allows.

50,000 domains on one edge do not fit today. The measurements are from the performance audit of 2026-12-10.

## Monitoring host

Under 3,000 requests per second at the edge, Prometheus, Grafana, Loki and the exporters together used about 14 % of one core and 0.5 GB. ClickHouse used 57 % of a core on average and is the real consumer. 4 vCPU and 8 GB is a safe estimate for 50,000 domains.

## Observability nodes

These hosts run [monitoring members](monitoring-cluster.md). The figures below are estimates from series counts and container limits, not load tests.

| Member | Minimum to start | Disk |
| --- | --- | --- |
| Regional Prometheus | 4 vCPU and 8 GB | `--retention-gb`, 50 GB by default, plus the free space of one compaction |
| Alertmanager, Grafana | 2 vCPU and 2 GB | under 1 GB |
| Loki copy | 2 vCPU and 4 GB | the same as the log host, for 14 days |
| Central Prometheus copy | 2 vCPU and 4 GB | the same as the monitoring host |

An edge host exports about 10,600 series (node exporter 3,900, traffic Vector 5,200, log collector 1,500), measured on a development host with many CPUs and containers. A regional pair holds all of them for its hosts, so size `--regional-memory-mb` by the number of hosts in the region. The 4 GB default is not measured at load; raise it for a region of more than a few dozen hosts and watch the member's memory.

The central Prometheus holds only the bounded series that leave each region. With synthetic targets that use every label value a host can produce, each host adds at most 483 series per region, and 330 hosts in three regions come to 478,000 active series in the central Prometheus, counting both members of each pair and the deduplicated copy (`tests/e2e/monitoring_cardinality.py`).

## ClickHouse cluster and Keeper

For the [ClickHouse cluster](clickhouse-cluster.md). These are starting figures from the container limits and from tests with small data, not load tests.

| Host | Minimum to start | Disk |
| --- | --- | --- |
| ClickHouse server (`clickhouse` role) | 4 vCPU and 8 GB; the server is limited to 4 GB by default | What the single server uses today, divided by the number of shards, plus room for merges |
| Keeper member (`clickhouse-keeper` role) | 2 vCPU and 2 GB | 20 GB on a fast disk; Keeper waits for each write to reach it |
| Hub that also receives telemetry | 2 more GB of memory | 10 GB free for its buffer |

Put the replicas of a shard, and the three Keeper members, in different locations that are close to each other. Every insert waits for a Keeper answer, so a slow link between them slows storing.

## Calculator

Run the calculator with your peak numbers. It uses the figures on this page and keeps them at the top of the file so you can change them.

```bash
python3 scripts/sizing-calculator.py --peak-rps 600 --waf-share 0.5 --domains 100 --dns-qps 2000 --average-kb 50
```

| Input | Meaning |
| --- | --- |
| `--peak-rps` | Requests per second at your busiest moment, across all domains |
| `--waf-share` | Share of that traffic on domains with the WAF on, from 0 to 1 |
| `--domains` | Number of proxied domains |
| `--connections` | Connections actively sending requests, if you know it |
| `--average-kb` | Average response size, for bandwidth |
| `--dns-qps` | Peak DNS queries per second |
| `--host-vcpu` | vCPU of each edge host, default 8 |
| `--no-ha` | Leave out the spare host |
| `--busiest-domain-rps` | Peak requests per second of your single busiest domain. The calculator says whether one cell per edge host can carry it at `--cell-cpus` (default 1) |
| `--busiest-domain-waf-off` | The busiest domain has the WAF off |

It adds the CPU for requests and DNS, divides by 60 % utilization, adds one spare host for high availability, and prints the edge hosts, memory, bandwidth, telemetry growth and the control plane size. The result is a planning figure for small cached objects. Large objects, a different CPU, or traffic from few client addresses change it.

Worked examples, with the WAF off or on for every domain:

| Peak requests per second | WAF | Edge hosts of 8 vCPU (with one spare) | Edge CPU needed |
| --- | --- | --- | --- |
| 500 | off | 2 | 3 vCPU |
| 500 | on | 3 | 10 vCPU |
| 2,000 | off | 3 | 12 vCPU |
| 2,000 | on | 7 | 42 vCPU |

## Not measured

Cell bandwidth above 34 MB/s, TLS handshake capacity of a cell (the gateway limits one client), edge memory above 601 domains, more than two edge hosts, and a whole edge host under combined load since the 2026-11-21 changes.
