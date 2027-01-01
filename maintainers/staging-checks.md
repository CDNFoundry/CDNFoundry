# Checks that need staging or special hardware

These checks cannot run on the development machine. They used to be open gates in the [roadmap](roadmap.md), where they kept
finished work looking unfinished. This page keeps what still has to be shown elsewhere.

**Nothing on this page has passed.** Do not report a row as passed until it ran. When one has run, record the date, the version
and the result in `records/`, link it from the row, and remove the row after the owner accepts it. A check that fails becomes a
fix in the roadmap.

## On a staging fleet

Needs a release or a signed candidate on the staging hosts, which only the owner starts.

| Item | What to check |
| --- | --- |
| FIX-2 | A DNS-only node gets its zones on a real host, on installation and on upgrade |
| FEAT-2 | The assistant answers the qualification questions with the configured provider |
| FEAT-4 | `tests/e2e/node_lifecycle.py`: add, remove and re-role edge, DNS, hub and object store nodes under steady HTTP and DNS load over IPv4 and IPv6, with no failed request |
| FEAT-4 | How long the panels and the API are down in a planned control switchover; DNS and websites keep serving |
| FEAT-4 | Move the monitoring host: metrics and logs keep arriving, and the old host stops only after the new one serves |
| FEAT-5 | The Edges list and a hub's page show a real hub, and which edges read from it |
| FEAT-6 | A nameserver address shared by several DNS nodes, with one node removed |
| FEAT-17 | WireGuard on real hosts: package installation, start after a reboot, a deployment and a database failover over the tunnel, a real NAT, and cells that share a cache over it |
| FEAT-18 | The Fleet web forms run against real hosts |
| FEAT-19 | The manual installation on real hardware, and DNS distribution with Lightning Stream without Fleet |
| FEAT-21 | An edge that is not upgraded yet and asks for an IPv4 nameserver address |
| FEAT-22 | Backup and restore to any minute against a real storage provider |
| FEAT-23 | Object lock against a real storage provider, and a freeze while a certificate renews |
| FEAT-24 | Build one proposed topology on real hosts, step by step |
| FEAT-25 | Wildcard records through public resolvers over IPv4 and IPv6; a real certificate authority issues `*.example.com` and a deeper wildcard through DNS-01; a proxied wildcard is refused while one edge still runs 2.11 |
| FEAT-27 | Internet Intelligence with edges in several places: measurements over IPv4 and IPv6 on the public Internet, and an incident that names the right place |
| PERF-18 | The time of one client report read (100 domains, 30 minutes of stored events) on a fleet with real traffic; a slow read is the reason to add a rollup |
| PERF-24 | The shared cache of a PoP over a real PoP network |
| PERF-25 | The regional cache tier with hosts in real regions |
| PERF-26 | Renewal with a real authority, a real ARI endpoint, and a ZeroSSL or Google Trust Services account; the agent change on a fleet |
| PERF-29 | ClickHouse cluster: cold storage, a real network between hosts, IPv6 at runtime and a full release upgrade |
| PERF-30 | Several application nodes on real hosts, and a promotion and a switchover of a control pair with them |
| PERF-31 | Database failover across real hosts and two sites; replication lag during a platform-wide recompile |
| PERF-32 | Add, remove and replace monitoring members on real hosts; memory of a regional Prometheus under load |
| PERF-33 | Traffic moves to the next PoP with real routers; the same check in host network mode; a full disk and a saturated uplink |
| PERF-36 | HTTP/3 with real browsers and packet loss |
| 2.15.0 | The upgrade from 2.12.0 with traffic: no PoP answers while it restarts, and old and new edges serve side by side. Then the way back |
| 2.15.0 | The load test of the 2.12.0 qualification again, after the control host has more memory |
| FEAT-32 | `network apply --encrypt on` on running hosts: failover time of the database and the time of a panel page, before and after |
| FEAT-33 | Replace the identity authority with every edge, hub and DNS host of the fleet |
| FEAT-35 | No trial alert fires by itself during a normal week |
| FEAT-36 | A real domain turns HSTS on and off again |
| FEAT-39 | The TLS posture dashboard shows no rise of failures for real origins |
| FEAT-40 | The [comparison below](#feat-40) |

### FEAT-40: compare the key exchange on real networks {#feat-40}

Two edges with the same hardware serve the same hostname. One offers the hybrid key exchange, the other does not.

1. `cdnfoundry-fleet key-exchange set visitors classic --node EDGE-2`, then `cdnfoundry-fleet apply-config`. The other edge keeps `auto`.
2. From each network (at least three countries, two mobile networks, and one network with deep packet inspection if one can be found), run
   `python3 tests/e2e/key_exchange_field_check.py HOSTNAME auto=ADDRESS-1 classic=ADDRESS-2 --count 300`, over IPv4 and IPv6. It prints failures, the
   median and the slowest times, and never a hostname or an address.
3. Swap the two values and repeat, so that a difference between the two hosts does not look like a difference of the key exchange.
4. Note the CPU of both edges at the same request rate, and the failures in the TLS posture dashboard after one day.
5. Measurements from Internet Intelligence show whether a country reaches both edges at all. They do not perform a handshake.

**Decision:** `auto` stays the default only if the failures with it are not measurably higher than with `classic`. Otherwise that direction
becomes `classic`. Record the number of networks: a few networks prove nothing about all of them, and the user page must say so.

## On the benchmark host

The gate is `make bench-check` (PERF-44).

| Item | What to check |
| --- | --- |
| PERF-5 | CPU per cached request below 250 µs, and growth from 1 to 32 workers below 10 %. The last run on this host, on 11 December, missed both: 344 to 497 µs, and 29 % |
| PERF-8 | CPU per cache miss below 500 µs |
| FEAT-8 | One cell at 0.5 CPU serves a cached 10 KB object within 2 % of the baseline, with the WAF off and on |
| FEAT-3 | The challenge timing test with a throttled thread, on a quiet host |
| PERF-1 | No throttled periods, and the first byte in time, at 60 % load |
| FEAT-11 | The request path with origin pools stays within its latency budget |
| FEAT-13, 14, 15 | CPU per request with threat lists, verified crawlers and virtual patches off (within 3 % of before) and on |

## Waiting for real traffic {#waiting-for-real-traffic}

These two parts are **not built**. They need traffic that only a running platform has.

| Item | What is needed | Then |
| --- | --- | --- |
| FEAT-13, traffic score | Later traffic with at least 30,000 visitors known to be normal, and the owner's choice of where it comes from | Train and compare the model with simple rules against the [limits](security/security-acceptance-thresholds.md#traffic-score). Drop it if it is not better |
| FEAT-15, block | At least 7 days in log mode on a domain without a false match | Build the review screen and the per-patch block list described in the [record](security/virtual-patches-record.md#limits-before-block) |

## On hardware or at a scale this project does not have

| Item | What to check |
| --- | --- |
| PERF-2, 3, 4, 21, 22 | 1,000,000 domains, 3,000,000 hostnames and 330 hosts: the 1 ms cold lookup, 5 ms apply, agent memory, snapshot time and size, change time at p95, and heartbeat p99 |
| PERF-9 | 1,200,000 certificates |
| PERF-12 | 40 Gbit/s and 500,000 open connections on a host with two 25 GbE ports |
| PERF-14, 35 | DNS and SYN floods, packet rates, and driver mode on real network cards |
| PERF-15 | 1,000,000 zones on 150 PoPs, and 50,000 queries per second on a node of its own |
| PERF-18, 19 | Page times and scheduled sweeps with 1,000,000 domains |
| PERF-23 | 2,000 purges per second for one hour, with a sampled check of 10,000 keys |
| PERF-6, 27, 29 | The 24-hour runs, with 12 hubs |
| PERF-30 | 2,000 panel and API requests per second, and the size of the Horizon pools |
| PERF-34 | A release on 330 real hosts within 2 hours |
| PERF-37 | A recompile of 1,000,000 domains on 64 workers |

The [final acceptance](records/completed-items-2-12.md#final-acceptance) with 1,000,000 domains needs the same fleet.

## Targets that were missed and changed {#targets-that-were-missed-and-changed}

The work is built and faster than before, but it missed its first target in measurements on the development machine. The targets
below replace the first ones for 2.12.0 (25 December 2026). The first ones stay on record, so nobody reads them as met.

| Item | First target | Measured | Target now | Why |
| --- | --- | --- | --- | --- |
| PERF-9 | 250 µs of CPU per full TLS handshake | 1,254 µs (EC), from 1,584 | Lower than without the certificate cache | Most of the cost is the cryptography, outside certificate loading |
| PERF-15 | 500 zones written per second; a change on every node within 5 s at any size | About 70 per second; 6.0 s at 100,000 zones, 4.0 s at 10,000 | A change on every node within 5 s up to 50,000 zones | Snapshots are whole copies. More zones need several independent primaries |
| PERF-40 | At most 3 rows read per row exported | 4.4 to 6.1 for common exports, 13.8 for every domain over 2 minutes | At most 7, and 15 for every domain over a few minutes | Reaching 3 needs a second sorted copy of all events |
