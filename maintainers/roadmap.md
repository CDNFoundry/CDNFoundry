---
title: CDNFoundry roadmap
description: Owner-admitted features and fixes that are still open.
---

# CDNFoundry roadmap

This page lists only what is still open. Work happens on the `dev` branch in bounded increments. Nothing is built until the owner
admits it here, and the rules in `AGENTS.md` apply to every item.

| Looking for | Page |
| --- | --- |
| Finished items, their design and measurements | [Items built for 2.9.0 to 2.12.0](records/completed-items-2-12.md) |
| Checks that need staging, the benchmark host, special hardware or real traffic | [Staging checks](staging-checks.md) |
| The closed security programme | [Programme record](security/security-and-analytics-programme-record.md) |

`Done` means built, documented, and tested on the development machine. It does not mean tested on a real fleet.

## Open for 2.12.0

| Item | What is left |
| --- | --- |
| FEAT-8: response time breakdown | **Not met:** the latency rollups are 76 to 87 % of the traffic rollups (limit 25 %), and a 30-day view of 5,000 domains or the platform does not answer (limit 1 s at P95) |
| FEAT-27: Internet Intelligence | Everything; see [below](#feat-27-internet-intelligence) |
| FEAT-19: manual installation guide | On containers: a real upgrade, database failover, a standby, the distributed object store, the usage database, the packet filter, the shared cache and Lightning Stream |
| FEAT-20: documentation that explains simply | The reader test by a new reader; so far an agent made it |

Then the release itself: the full check on `dev`, the README, a pull request into `main`, and the owner's signed tag.

## FEAT-27: Internet Intelligence

Admitted by the owner on 31 December 2026 for 2.12.0 (GitHub issue 141). Off by default.

| Field | Content |
| --- | --- |
| Requirement | An administrator sees from several places whether an address, a network or a name can be reached, how it is routed on the Internet, who holds it, and which problems were measured at the same time. |
| Measurements | The edges measure from their existing origin check worker: ping, TCP, path, path MTU, DNS with DNSSEC, HTTP and TLS, for IPv4 and IPv6. Each result names its edge, its family, its method and its time. No shell command and no new privilege. |
| Routing | Two independent public collections, RIPE RIS (through RIPEstat) and RouteViews, both without a key: origin AS, paths, upstreams, more specific networks, how many observers see the network, and the RPKI state with its ROAs. A change becomes an event only when the source answered completely enough; missing sight is shown as missing. |
| Registry | RDAP of all five regional registries through the IANA lists, for addresses, networks, AS numbers and domains. |
| Incidents | Opened from evidence of several probes or both routing sources, with the evidence, time range, recovery and a confidence. What was measured and what is concluded are shown apart. |
| Durable state | `network_targets`, `network_measurements`, `network_routes`, `network_events`, `network_incidents`. All rows can be deleted without an effect on serving. |
| Bounds and permissions | Administrators only. At most 50 watched targets, one measurement at a time for each edge, fixed ceilings for each check, limits for each administrator, and at most 1,000 public questions a day. Private, reserved and platform addresses are refused; a private one is allowed only for a registered target inside the private origin list. |
| Failure | A public source that does not answer never fails a page: its age and state are shown. Nothing here is read by an edge while it serves. |
| Tests | Go tests for each check, PHP feature tests for parsing, stale and partial sources, access, SSRF, limits and incidents, an e2e test with real probes, and browser specs. |
| Docs | A guide, the handbook, settings, API reference, optional features, and what leaves the platform. |

## How an item is written

Add one row above and one section below it, keep it short, and move the section to the record when it is done.

| Field | Content |
| --- | --- |
| Id | `FIX-n` for a fix, `FEAT-n` for a feature, `PERF-n` for a performance or scalability item. Ids are never reused. |
| Requirement | What must be true when it is done, in one or two sentences. |
| Durable state | Tables, settings or files that change, and how it rolls back. |
| Bounds and permissions | Limits, who may use it, and what it must not touch. |
| Tests | The unit, e2e, and browser specs that prove it. |
| Docs | The pages that must be updated. |

## Not in 2.12.0

Decided on 25 December 2026. None of these is being built.

| Left out | Reason |
| --- | --- |
| Removing a usage node with Fleet (FEAT-4) | There is no tested way to bring its history back |
| Monthly partitions in PostgreSQL (PERF-31) | They need a planned table rewrite; bounded deletion covers today's sizes |
| An image mirror on the hubs (PERF-34) | Docker does not fall back when a mirror returns damaged content |
| Automatic Valkey failover (PERF-30) | Not built |
| Traces to OpenTelemetry (FEAT-16) | Dropped, see the [budget](records/trace-export-budget.md) |

## Deferred scope

Not admitted:

- Machine learning detection other than the traffic score of FEAT-13, until a candidate passes the
  [thresholds](security/security-acceptance-thresholds.md) in a new owner-admitted proposal.
- Scheduled or automatic security updates, and previewing an update in the panel.
- Bot scoring and shared reputation enforcement beyond FEAT-13, and an interactive CAPTCHA.
- A rewrite of the documentation site or of all dashboards.
