---
title: CDNFoundry roadmap
description: Owner-admitted features and fixes that are still open.
---

# CDNFoundry roadmap

This page lists only what is still open. Work happens on the `dev` branch in bounded increments. Nothing is built until the owner
admits it here, and the rules in `AGENTS.md` apply to every item.

| Looking for | Page |
| --- | --- |
| Finished items, their design and measurements | [Built for 2.15.0](records/completed-items-2-15.md), [built for 2.9.0 to 2.12.0](records/completed-items-2-12.md) |
| Checks that need staging, the benchmark host, special hardware or real traffic | [Staging checks](staging-checks.md) |
| The security plan behind 2.15.0 | [Security modernization plan](security/security-modernization-plan.md) |
| The closed security programme | [Programme record](security/security-and-analytics-programme-record.md) |

`Done` means built, documented, and tested on the development machine. It does not mean tested on a real fleet.

## Open for 2.15.0

No feature is left to build. What is left is the release itself: a pull request into `main` and the owner's signed tag.

## Waiting

These items of the [security plan](security/security-modernization-plan.md) cannot be finished by writing code now.

| Item | Waits for |
| --- | --- |
| FEAT-40: compare the key exchange on real networks | The upgrade of staging to 2.15.0, then the [staging checks](staging-checks.md) |
| FEAT-31, step two: remove old TLS suites | Numbers from real visitors, and the share below which the owner accepts losing them |
| FEAT-41: hybrid sealing of certificate keys | [Functions in PHP](records/completed-items-2-15.md#feat-41) that do not exist yet |

## Planned for 2.16.0

| Item | Requirement |
| --- | --- |
| [FEAT-44: optional DNSSEC per domain](#feat-44) | The owner of a domain can have its zone signed, and no path in the product can break the chain of trust |

Image versions that 2.15.0 kept, because they need a test of their own or the owner's decision:

- Vector 0.64 (2.15.0 has 0.58). It has fixes for 22 serious findings, and a version before 1.0 may change its configuration.
- The next major of PostgreSQL, Valkey, etcd and Grafana. The ones in use are still supported.
- The tools of CI: Trivy, Syft and Cosign.

### FEAT-44: optional DNSSEC per domain {#feat-44}

Admitted by the owner on 1 January 2027, after the [evaluation](records/dnssec-evaluation.md). Not started.

| Field | Content |
| --- | --- |
| Requirement | Off by default. Every DNS node signs as it answers, with both ways of distributing zones. The panel shows the DS record only after every node's answers were validated. |
| Durable state | One encrypted key per signed zone in PostgreSQL, its state, and the DS record seen at the parent. Turning it off waits until the DS record has expired. |
| Bounds and permissions | The [five conditions](records/dnssec-evaluation.md#conditions) come first: key delivery to transfer nodes, a validator with an alert, guards on nameserver changes, moves, deletion and restored nodes, and a limit for random names. |
| Tests | `tests/e2e/dnssec_evaluation.py` as the base, a nameserver change, a node added and restored, turning it off, a flood with the LMDB store, and the browser specs of the panel page. |
| Docs | DNS guide, DNS records reference, DNS troubleshooting, backup and recovery, both handbooks. |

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

## Left out of 2.12.0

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
