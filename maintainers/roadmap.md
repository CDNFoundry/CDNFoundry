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
| FEAT-25: wildcard DNS records | The proxied part, its tests and the browser specs |
| PERF-30: several application nodes | Working together with a standby control node, on containers |
| FEAT-12: Investigate page | An administrator's search for a wide network or AS number within the 4 second budget |
| PERF-18: panel queries on rollups only | The browser specs of the analytics screens |
| FEAT-8, 9, 10, 19, 20 and PERF-2, 22 | Local size, speed and render checks, the store's status in the edge report, and more of the manual installation guide run on containers |

Then the release itself: the full check on `dev`, the README, a pull request into `main`, and the owner's signed tag.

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
