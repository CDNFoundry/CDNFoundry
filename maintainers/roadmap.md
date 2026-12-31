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
| The plan for security after 2.12.0 | [Security modernization plan](security/security-modernization-plan.md) |
| The closed security programme | [Programme record](security/security-and-analytics-programme-record.md) |

`Done` means built, documented, and tested on the development machine. It does not mean tested on a real fleet.

## Open for 2.12.0

| Item | What is left |
| --- | --- |
| FEAT-19: manual installation guide | On containers: a real upgrade, database failover, a standby, the distributed object store, the usage database, the packet filter, the shared cache and Lightning Stream |

Then the release itself: the full check on `dev`, the README, a pull request into `main`, and the owner's signed tag.

## After 2.12.0: security modernization and optional post-quantum cryptography

The goal is stronger security that nobody notices: TLS 1.2 and 1.3 stay, existing settings stay, and post-quantum support is
never required from anyone. The [plan](security/security-modernization-plan.md) holds what the code does today, the change,
the files, the risks, the tests and the way back for each item. None is started.

| Phase | Items, most important first |
| --- | --- |
| 1. See and stabilise TLS | FEAT-28 show what TLS negotiates, FEAT-29 compatibility test matrix, FIX-3 TLS 1.2 on every internal link, FEAT-30 verify new origins by default, FEAT-31 written cipher policy |
| 2. Harden inside | FEAT-32 encrypted database and cache traffic between hosts, FEAT-33 replaceable edge identity authority, FIX-4 separate signing key, FEAT-34 tighter containers, FEAT-35 alerts, FEAT-36 guided HSTS, FEAT-37 upstream image signatures |
| 3. Post-quantum control | FEAT-38 separate switches for visitors, origins and internal links, FEAT-39 fallback for old origins, FEAT-40 staged rollout |
| 4. Longer term | FEAT-41 hybrid sealing of certificate keys, FEAT-42 DNSSEC evaluation, FEAT-43 post-quantum signature evaluation |

Cells already negotiate the hybrid group `X25519MLKEM768` with clients and origins that support it. Phase 3 adds sight,
control and a fallback, not the algorithm.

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
