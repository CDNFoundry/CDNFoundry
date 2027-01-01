---
title: Limits reference
description: Reference CDNFoundry API, DNS, edge, cache, security, analytics, and resource bounds.
---

# Limits reference

::: warning Limits protect shared capacity
These ceilings are correctness and failure-isolation controls, not sizing
recommendations. Do not remove them to solve load; measure the constrained
resource and add bounded capacity instead.
:::

For example, one upload or one very large purge request must not use all the memory of a host, so each has a ceiling. Look here when a request is refused for its size or count.

These limits are enforced by application validation or the shipped runtime.
[Platform settings](platform-settings.md) can make some limits stricter within
their documented bounds. The per-user and per-domain caps are under
[Account limits](platform-settings.md#account-limits).

## API and bulk work

| Resource | Limit |
| --- | --- |
| Normal list page | 50 or 100 items depending on endpoint |
| Active API tokens | 50 per user across password login, API creation, and panel creation |
| Edge routing snapshot | 250 edges per page |
| Edge manifest | 500 artifacts |
| Full edge snapshot | 100,000 domain artifacts, 96 MiB response |
| BIND import | 1 MiB and 5,000 records |
| DNS records | 10,000 per domain and 1,000 proxied per domain, lower with `dns_records_per_domain` and `proxied_records_per_domain`. A [wildcard record](dns-records.md#wildcard-records) counts as one |
| Domains | 100 per domain user, 20 of them unverified, set with `domains_per_user` and `pending_domains_per_user` |
| API writes to one domain | 120 a minute across every user and token, set with `domain_changes_per_minute` |
| Asynchronous import threshold | over 64 KiB or over 100 physical lines |
| URL purge | 100 URLs, 2,048 characters each, 128 KiB payload |
| Cache key | 128 query arguments; none is cached beyond that |
| [Regional cache tier](../operations/cache-tier.md) | 32 regions, 8 hosts per region |
| Request rules | 50 per type per domain (lower with `request_rules_per_type`), 5 conditions per rule, 10 header changes per rule, 50 header changes per request; ignored cookie names 32 |
| Persisted URL purges per PoP (purge tasks) | 50,000 keys, kept one year |
| URL purge markers per PoP ([purge log](../architecture/change-log.md#the-purge-log)) | 4,000,000, kept 367 days; beyond it the oldest quarter becomes a floor that makes older cached objects misses |
| Purge log batch | 1,000 purges by default (**Purges per response**) and 2 MiB; 12,000 requests a minute per client certificate; a request waits at most 20 s |
| Purge log cache on a hub | 64 MiB in memory |
| Outstanding purges (pending or running) | 1,000 per domain |
| Platform rulesets | 10 rulesets, 100 rules per ruleset, 500 listed domains per ruleset |
| Firewall presets | 50 user agents, 50 file extensions, 48 allowed referer hosts, and 20 paths in each path preset per domain |
| Managed WAF adjustments | 100 disabled rules and 100 log-only rules per domain, from the pinned ruleset's catalog |
| Upload scanning | 10 paths per domain; 50 files and 8 MiB per request; 8 concurrent scans per cell, 4 per domain |
| Security rules | 1,000 per domain (lower with `security_rules_per_domain`), 500 per import, 5 conditions per rule, 100 values per list condition, 20 rate-limit rules (ceiling 50) |
| Usage export | 10,000 rows |
| Investigate | 20 searches per user per minute (setting), ranges up to 7 days, 4 s shared by the stored-event parts of one report, 50 requests in a report, 100,000 IP list entries and 2,000 rules compared |
| Investigate summary | The last 24 hours, compared with the day before. Five values in each table, 4 s shared by its queries, an answer kept 60 s for each set of domains (15 s when a part is missing). It does not count as a search |
| Outside domain lookup | 5 per user per minute (setting), 30 for the platform; one at a time on the platform, about 30 s for each, at most 2 minutes of waiting; 10 certificates; a 2 MB certificate answer |
| Internet Intelligence | 50 watched targets, 1 to 6 edges for each (3), one round every 15 minutes at most; 10 lookups and measurements per administrator per minute (setting) |
| A measurement | One at a time on each edge with at most 8 waiting up to 30 s, 45 s in all; 10 pings, 5 connections, 30 routers. An answer that is not there after 4 minutes counts as missing |
| Public routing and registry sources | 500 questions a day for the platform (setting, at most 1,000), at most 5 for one reading of a target, 10 s and 4 MB for each answer. Routing is read hourly, or less often so that watched targets use at most 80 % of the day's questions |
| Public threat lists | Download: 60 s; 8 MB for Tor and DROP, 32 MB per Phishing.Database file; at most 1,500,000 entries per list |
| Request log export | 100,000 requests and about 64 MiB per file; one unfinished export per account; 2 GiB for all stored files; files kept 24 hours |
| TLS upload | 16 KiB leaf, 64 KiB chain, 16 KiB key. Keys: RSA 2048 to 4096 bits, or EC P-256 or P-384 |

## Queue lanes

| Lane | Production processes | Worker memory | Tries | Timeout |
| --- | --- | --- | --- | --- |
| `interactive` | 4 | 128 MiB | 1 | 60 s |
| `dns` | 2 | 128 MiB | 3 | 120 s |
| `edge` | 3 | 128 MiB | 3 | 120 s |
| `verification` | 2 | 128 MiB | 3 | 120 s |
| `tls` | 2 | 128 MiB | 3 | 120 s |
| `purge` | 1 | 128 MiB | 3 | 120 s |
| `bulk_maintenance` | 1 | 192 MiB | 2 | 300 s |
| `change_log_recompile` | 1 while the queue is empty, up to 4 for each Horizon container | 256 MiB | 3 | 600 s |
| `log_exports` | 1 | 192 MiB | 1 | 300 s |
| `assistant` | 1 | 128 MiB | 1 | 75 s |

Fleet-wide and pool-wide edge reconciliation runs on `bulk_maintenance`; a single domain's change runs on `edge`, and so does the change log publisher. A platform-wide recompile of the change log runs on `change_log_recompile`, which no other work uses. A lane is degraded when it holds more than 1,000 jobs or its oldest waiting job is older than 15 minutes; `change_log_recompile` queues one job per chunk, so it has no depth bound and is degraded only when a chunk has waited more than an hour. `CDNFoundryQueueBacklog` uses the same bounds. Request log exports run one at a time on `log_exports`, so a long export never delays maintenance work. A service pool policy change waits up to 30 minutes for edge acknowledgements.

All lanes run in one Horizon container, limited to 3 GiB (`HORIZON_MEMORY`). Its idle workers use about 1.9 GiB on a control node, and about 2.1 GiB with application nodes.

Health marks a queue degraded when its depth is above 1,000 or its oldest job is older than 900 seconds.

## Change log

| Limit | Value |
| --- | --- |
| Entries in one segment | 1,000 (`change_log.segment_entries`) |
| Segments written in one publisher run | 20, then the job queues itself again |
| One object | The per-domain artifact limit, `max_domain_artifact_bytes` (2 MiB by default); a larger object fails the compile |
| Object store memory and processes (when on) | 1 GiB, 512 processes |
| Object store capacity | 100 volumes of 1 GiB |
| Object-store node (distributed) | 2 GiB, 1024 processes, 100 volumes of 1 GiB; two copies of each volume, so usable capacity is half of the sum |
| Distributed store size | At least 3 enabled object-store nodes and 2 nodes in the balancer; 3 or 5 Raft masters |
| Balancer | 256 MiB; a request body up to 32 MiB is buffered so a failed node can be retried; retries for up to 20 s; health check every 3 s with a 2 s timeout |
| Publisher | One at a time, on the `edge` lane |
| Full snapshot | At most every 6 hours or after 10,000 entries (`change_log.snapshot`), parts of 5,000 objects, the newest 2 kept. One job, 3 tries, on the `change_log_recompile` lane |
| Retention | 3 revisions of each object; 1,000 rows a statement and 200 statements a run; nothing a host heard from in the last 7 days has not read (`change_log.retention`) |
| Snapshot parts a reader accepts | 4,096 |
| Recompile chunk | 1,000 domains by default, 500 to 2,000 (**Recompile chunk (domains)** in the Change log settings); one job each, 3 tries, on the `change_log_recompile` lane |
| Rows in one multi-row append statement | 1,000 |
| Domains appended under one hold of the writer lock by a recompile | 250 |
| Recompile chunk not moving | Dispatched again after 15 minutes (`change_log.recompile.stale_minutes`) |

See [the change log](../architecture/change-log.md).

### An agent applying the log

These bounds apply when `EDGE_STORE_FROM_CHANGE_LOG` is on.

| Limit | Value |
| --- | --- |
| One segment | 1,000 entries from the publisher; the agent accepts up to 5,000 entries and 8 MiB |
| One object fetched | 4 MiB, checked against its digest |
| Parallel object fetches while applying a segment | 8 |
| Domain records and certificates it holds | Only the domains this host serves, and the certificates they name; other domains keep a digest of 64 bytes |
| Environment size | 8 GiB of address space in `change-log-state` of the agent state directory, not memory |
| Retry of a segment that does not follow the applied position | After 30 seconds, doubling to 5 minutes |
| Samples of a difference in the heartbeat | 5, each at most 300 characters; the rejection text at most 500 |
| A difference counts as one after | 30 seconds, while the log is fully applied |

## Verified crawlers

| Limit | Value |
| --- | --- |
| One downloaded address file | 1 MiB, 5,000 networks, 10 seconds, no redirects |
| Widest network accepted | IPv4 `/12`, IPv6 `/24`; a private or reserved network refuses the whole file |
| Sudden size change that is refused | Under half or over twice the networks (by more than 10), or under a quarter or over four times the IPv4 addresses |
| Data set on an edge | One signed document, at most 16 crawlers and 20,000 networks |
| Download | Every six hours, on the `bulk_maintenance` queue; edges ask for the data set once a minute |
| User agent read for a crawler name | The first 512 bytes |

See [Verified crawlers](../guides/security.md#verified-crawlers).

## Listed networks

| Limit | Value |
| --- | --- |
| Networks of one list on an edge | 10,000; a larger download is refused and the last good list stays |
| Lists in one data set | 4 |
| Delivery | One signed document; edges ask for it once a minute |
| Change of a protected address, such as a new edge | Leaves the list within 5 minutes |
| A list stops matching | When it is older than the stale threshold, rounded up to whole days, plus the rest of that day |

See [Listed networks](../guides/security.md#listed-networks).

## Virtual patches

| Limit | Value |
| --- | --- |
| Data set in an edge image | At most 256 KiB and 500 patches; a patch has at most 8 alternatives of 12 conditions |
| Values read from one query or body | At most 1,000 |
| Nesting read in a JSON body | 32 levels |
| Request headers read | The first 200 |
| Body inspected | Complete, not compressed, and within the domain's WAF body limit, at most 1 MiB |

See [Virtual patches](../guides/security.md#virtual-patches).

## Origin pools

| Limit | Value |
| --- | --- |
| Pools per domain, pools per record, origins per pool | 10, 4, 8 |
| Health checks per edge cell | 256 distinct checks |
| Distinct checks of one address and port per cell | 4, however many domains use it |
| Checks running at once per cell | 8 |
| One check | 3 seconds for each of connect, send and read |
| A check stays registered after the last request | 10 minutes |
| Failed requests that leave an origin out without a health check | 3 in a row, for 30 seconds |

Domains that share an origin and use the same check share one check in a cell. Each
cell of an edge host checks on its own, so an origin receives at most one check per
interval from each cell that serves it. An origin past a limit is not checked and
counts as healthy. Checks run in rounds, so origins that do not answer make a round
longer and a check can run later than its interval. See [Origin pools](../guides/proxy-and-origins.md#origin-pools).

## Regional hubs

| Limit | Value |
| --- | --- |
| Hubs in an agent's list | 2, then the control region |
| Long poll wait | 20 seconds at most, polled every 500 ms |
| Segments in one answer | 50 |
| Delivery requests per client certificate | 12,000 a minute (`change-log-delivery` limiter) |
| Hub cache | `EDGE_HUB_CACHE_MAX_BYTES`, 8 GiB by default; least recently used files go first, the newest segment stays |
| Verified index | `EDGE_HUB_INDEX_LIMIT`, 200,000 entries |
| Waiting long polls on one hub | 2,000 |
| Concurrent reads from the control plane by one hub | 8, with 4 background object fetches |
| Attempt timeout | 4 seconds for a hub, 10 seconds for the control region |
| Retry of a failed source | After 30 seconds, doubling to 5 minutes |
| A hub reported as behind | After a segment has been published for 2 minutes and the hub has not verified it |
| Source value in a heartbeat | 64 characters; `control`, an enrolled hub's edge ID, or stored as `unknown` |

See [Regional hubs](../architecture/regional-hubs.md).

## Security profiles

| Limit | Standard | Protected | Quarantine |
| --- | ---: | ---: | ---: |
| Requests/second | 100 | 50 | 10 |
| Request burst | 200 | 75 | 10 |
| Requests/second for the domain, all clients together, on one cell | 1,000 | 475 | 90 |
| Connections/client | 64 | 24 | 4 |
| Connections/domain | 512 | 256 | 48 |
| TLS handshakes/second per client | 50 | 20 | 5 |
| TLS handshakes/second per domain (cell ceiling, 20 × per client) | 1,000 | 400 | 100 |
| Maximum body bytes | 8,388,608 | 4,194,304 | 1,048,576 |
| Maximum header bytes | 32,768 | 16,384 | 8,192 |
| Header timeout seconds | 10 | 7 | 5 |
| Body timeout seconds | 30 | 15 | 10 |
| Keepalive seconds | 30 | 15 | 5 |
| Requests/connection | 1,000 | 250 | 50 |
| Maximum request seconds (time a client may take to send the request, body included; a response is not cut by it) | 60 | 30 | 15 |
| Origin connections | 128 | 64 | 16 |
| Origin connect seconds | 3 | 2 | 1 |
| Origin read/send seconds | 30 | 15 | 10 |
| Origin retry limit | 2 | 1 | 0 |
| Origin failure threshold | 10 | 5 | 3 |
| Origin recovery seconds | 30 | 60 | 120 |
| Maximum cache-key bytes | 4,096 | 2,048 | 1,024 |
| Cache admissions/second | 50 | 20 | 5 |

Manual profile values (the **Advanced** profile in the panel) cannot exceed the standard ceiling. The one exception is
the domain's own request limit: an administrator can raise its ceiling up to 100,000 with
[`domain_requests_per_second`](platform-settings.md#account-limits).

**The domain's own request limit** counts every visitor of the domain together, on each cell. For example, a shop on the
Standard profile gets 1,400 requests in one second on one cell. The first 1,000 are answered and the other 400 get `429`,
even when each visitor sent only one. An edge has several cells and a domain can be served by more than one edge, so the
domain as a whole can get more than this number. Settings saved before this limit could be set keep the value they had:
8 times the requests per second plus the burst.

### What a client sees at a limit

Measured on a staging fleet from one client address:

| Condition | Result |
| --- | --- |
| Above 100 requests/second plus the 200-request burst from one address | `503` from the cell's request limiter, bounded to that address. Other clients are not affected. Recorded as blocked requests with the reason `client_rate_exceeded`. |
| Above 1,000 requests/second for the domain on one cell, from all visitors together | `429` with the reason `domain_rate_exceeded` for the requests above the limit. The alert `DomainRequestLimitReached` fires when a PoP refuses more than one such request a second for five minutes. |
| More than 64 concurrent connections from one address to one cell | `503` for the extra connections, recorded with the reason `client_connections_exceeded`. |
| More than 256 TLS connections from one address to the gateway | The connection is refused. Idle connections that send no request are closed after the header timeout (10 seconds in the standard profile). |
| 20 escalating events (for example blocked attack requests) in a minute | `429` with `client_temporarily_blocked` for five minutes on that cell and domain, then it clears by itself. |
| A request body above the domain's body limit | `413`. |
| A flood of refused or served requests faster than the log pipeline reads them | Serving is unaffected, but some events are lost, so analytics and security views undercount. This was measured on staging on 10 December 2026. |
| A request whose body is not complete within the maximum request seconds, for example one sent a byte at a time | `408` with the reason `request_duration_exceeded`. |
| One header field above 8 KB on HTTP/1.1, or about 16 KB on HTTP/2, or more than about 32 KB of headers in total | HTTP/1.1: `400`. HTTP/2: the connection is closed without a status. A request line above 8 KB answers `414`. |
| Many concurrent uncached requests to a slow origin | `504` after the origin timeout; the cell stays up and cached objects keep answering. |

**A site behind another proxy.** When a domain has trusted proxy networks and a request comes from one of them, the request and connection limits count the visitor in `X-Forwarded-For`, not the proxy. For example, a second CDN in front of your site sends 500 visitors through one address. Without its networks in the domain's trusted proxies, those visitors share one allowance and get `503`. With them, each visitor has their own. A client outside the trusted networks cannot use the header to get a new allowance. The gateway's limits on TLS connections and handshakes still count the proxy's address, because the gateway does not read HTTP headers.

## Runtime store

These bounds apply when the optional [runtime store](../architecture/runtime-store.md) is on.

| Limit | Value |
| --- | --- |
| One record (host, certificate, or IP list) | 1 MiB; a larger one fails the activation and the previous state keeps serving |
| Cells in one store | 32 |
| Decoded host records one worker keeps | 4,096 (`EDGE_STORE_CACHE_ENTRIES`) |
| Decoded certificate records one worker keeps | 512 |
| Parsed certificates and keys one worker keeps, with the store on or off | 8 MiB, about 500 certificates |
| Largest size of the store | 64 GiB of address space (`EDGE_STORE_MAP_BYTES`); the memory-backed volume is capped by `EDGE_STORE_SIZE` (default 2g) |
| Runtime file a cell loads when the store is off | 64 MiB, about 10,900 TLS hostnames |

## Standard cell resources

Compose sets these limits in `compose.prod.yml`. Every OpenResty cell uses the
same limits.

| Container | Memory | CPU | PID limit |
| --- | ---: | ---: | ---: |
| OpenResty cell (each of the eight slots) | 512 MiB (`EDGE_CELL_MEMORY`) | 1 (`EDGE_CELL_CPUS`) | 128 |
| Edge agent | 1 GiB (`EDGE_AGENT_MEMORY`) | 1 (`EDGE_AGENT_CPUS`) | 64 |
| Edge gateway | 1 GiB (`EDGE_GATEWAY_MEMORY`) | 2 (`EDGE_GATEWAY_CPUS`) | 128 |
| Log pipeline (`vector`) | 512 MiB | 1.5 (`VECTOR_CPUS`), with half the normal CPU priority | 128 |

Each cell worker writes at most 50 request rows a second for requests refused over a request or connection limit, or
because the client is blocked for a while. The others are counted and have no row of their own. See
[Which requests are kept](../guides/logs.md#which-requests-are-kept).

A request line the cell cannot read, such as `CONNECT` or a broken address, answers 400 or 405 and never reaches an origin.

A cell gets whole CPUs because a fractional limit pauses its single worker for the
rest of each 100 ms scheduling period once it has used its share, which shows up as
tens of milliseconds of added latency. The gateway's memory covers its default of
8,192 connections: each relayed connection holds two 32 KiB buffers.

Each cell caches on its own volume. Four cache areas bound the disk use of one
cell. These are the defaults:

| Cache area | Maximum size | Key index memory |
| --- | ---: | ---: |
| `small` | 256 MiB | 8 MiB |
| `standard` | 1 GiB | 16 MiB |
| `large` | 4 GiB | 32 MiB |
| `streaming` | 8 GiB | 32 MiB |

Set `EDGE_CACHE_MAX_SIZE` (from `1g` to `64t`) to give the four areas of every cell
that much disk together, in the same 1 : 4 : 16 : 32 proportions. Key index memory
grows with each area up to 32, 128, 64 and 64 MiB, which is shared memory inside
the cell's memory limit: raise `EDGE_CELL_MEMORY` to at least `1g` when the cache is
larger than about 50 GiB. Minimum free space and the inactive times stay as in the
cache guide.

### Raise the cache size {#raise-the-cache-size}

The default is 13.25 GiB for each cell. An edge runs up to eight cells, so the
host disk needs room for that many times the size, plus the minimum free space.
For a node named `pop-1` with room for 50 GiB per cell:

```sh
cdnfoundry-fleet update-node --node pop-1 --extra-env EDGE_CACHE_MAX_SIZE=50g
cdnfoundry-fleet apply-config
```

`apply-config` shows which bundles changed and deploys them. The cells of the node
start with the new size, and the Admin panel shows it under the edge's **Cells** as
**Cache size**. A smaller size makes the cache evict the least recently used
objects until it fits.

## Analytics and telemetry

| Resource | Limit |
| --- | --- |
| Aggregate query range | 90 days |
| Raw query range | 24 hours |
| Raw event reads | One domain at a time (paths, user agents, response time by path, event-level diagnosis); only the request log and Investigate read events across domains |
| Metrics gauge snapshot | Rebuilt every minute; a scrape runs no database query |
| Domains in one Analytics or log view | 5,000 |
| Response time card and API | 3 seconds for each query, 4 seconds for the card; a large view over weeks can exceed it (see [response time](../guides/analytics.md#response-time)) |
| Vector batch, request and DNS sinks | 1,000 events or 10 seconds, whichever comes first |
| Vector batch, security sink | 500 events or 10 seconds, whichever comes first |
| Vector disk buffer, request sink | 1 GiB |
| Vector disk buffer, security and DNS sinks | 256 MiB each |
| Vector buffer when full | Drops the newest events; serving never stops |
| Request row sample, per domain | 1, 2, 4, 5 (default), 10, 20, 25 or 50 percent of requests that are neither errors nor security events |
| Count keys held by one cell worker | 1,000 between two flushes (every 2 seconds) |
| Counts waiting for the collector, per cell | 8 MiB of shared memory; a full queue drops new counts and logs how many |
| Count records per request to the collector | 100, at most 20 requests each second |
| Vector dnstap frame | 102,400 bytes |
| Vector dnstap connections | 32 |
| Domains with their own [usage counters](../guides/edges.md#usage-counters) in one cell, until it restarts | 20,000; further domains are counted as unattributed |
| Usage counter memory of one cell | 24 MiB for counters and 16 MiB for closed buckets, fixed |
| Usage report request from an edge | At most 24 reports, and about 1 MiB unless one report alone is larger; the control plane accepts 4 MiB |
| [Log push](../guides/log-push.md) destinations per domain | 2 by default, set by the administrator |
| Log push batch | 1,000 to 50,000 rows as set; an OTLP request holds at most 5,000 log records |
| Custom headers of an OTLP destination | 10, each value up to 2,048 printable ASCII characters |
| Raw event TTL | 7 days |
| Hourly aggregate TTL | 400 days |
| Daily aggregate TTL | 3 years |

## Runtime health

Edge capacity health scans at most 1,000 cells. It marks a cell as under
pressure at 80% of a reported memory, temporary-storage, or connection limit.
The reported cache value is the cell's counter memory for rate limits and
challenges. It fills by design and frees expired entries when it needs room, so
it never marks a cell as under pressure. It also reports degraded when more than 1,000 cells exist, because the
scan is then incomplete. The default fresh-heartbeat threshold is 45 seconds
(`heartbeat_fresh_seconds` in [Platform settings](platform-settings.md)).
