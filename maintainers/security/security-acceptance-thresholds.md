---
title: Security acceptance thresholds
description: The numbers a new inspection engine must meet before it may block or ship, the versioned corpora they are measured on, and who may change them.
---

# Security acceptance thresholds

**Version 4, 25 December 2026.** Every engine in the [roadmap](../roadmap.md) is judged against these numbers. Changing a
number needs the owner's approval and a reason recorded in the table at the end. A failed threshold is never lowered to make
a test pass.

## Corpora

| Corpus | Version |
| --- | --- |
| Attacks | OWASP CRS regression stages at commit `e03a4f6dabc7`, digest `980a5cca4272` |
| Evasions | `evasions-1`, `tests/e2e/fixtures/waf-evasion-corpus.json` |
| Benign | `clean-1`, seed `20261125`, digest `22518b0e1794` |
| Held out for a learned model | A second benign and attack set, generated with a different seed, never used while learning or tuning |

All are synthetic. They show coverage, not the accuracy a real site will see. The reference values are the
[WAF verification baseline](../../docs/operations/waf-verification-baseline.md).

No learned model that inspects requests is admitted today. Its rows are the bar a new proposal has to meet; see the
[machine learning record](ml-waf-feasibility.md). The traffic score of FEAT-13 scores visitors, not requests, and has its
own limits [below](#traffic-score).

**Injection categories** are CRS 930 to 934 and 941 to 944. Protocol, method, scanner and multipart rules (911 to 922) are
checks a learned model is not expected to replace; the native safeguards and the managed WAF keep them.

## Detection

| Mode | Must meet |
| --- | --- |
| Managed WAF | `waf_baseline.py compare` passes: no fall in detection or rise in clean blocks beyond 0.5 points |
| A learned model may block | At least 90% of in-scope injection stages blocked; at most 0.5% of ordinary benign requests blocked; at most 5% of hard negatives blocked; the attack in every framing evasion case (query, form, JSON, multipart, chunked, HTTP/2) blocked |
| Hybrid may enforce both | Detection at least that of the managed WAF alone; clean blocks at most 0.5 points above it |

## Cost

Measured with the managed WAF at Recommended as the comparison, on the same host, one CPU per cell, at a fixed 100 requests
per second so that latency is not queueing.

| Measure | Limit |
| --- | --- |
| Added CPU per cached GET | 2 ms |
| Added CPU per 4 KiB body | 10 ms |
| Added latency, P95 and P99 | 25 ms and 50 ms |
| Added cell memory | 256 MiB |
| Engine agent memory per edge | 1 GiB |
| Feature present but disabled | CPU per request within 3% of today |

## Traffic score {#traffic-score}

For the optional visitor score of FEAT-13. An action is offered to customers only while its row is met.

| Action | Normal visitors wrongly flagged, at most |
| --- | --- |
| Log | 1 in 100 |
| Challenge | 1 in 1,000 |
| Block | 1 in 10,000 |
| Challenge or block of a verified search crawler | None |

| Measure | Must meet |
| --- | --- |
| Usefulness | Finds at least 20% more attacking visitors than simple counting rules, with no more normal visitors flagged |
| Evidence for block | At least 30,000 known-normal visitors with none wrongly blocked |
| Per site | The limits hold on every test site, not only on average |
| API and mobile app traffic | Measured separately, because an app cannot solve a browser challenge |
| Safety stop | A sudden rise in flagged visitors returns the score to log only and raises an alert. The trigger is set with the model |
| Data | Traffic the model was not trained on, from a later period |

A known-normal visitor logged in successfully or returned over several days, and caused no security event. A sample is
checked by hand. If the block row is not met, customers get log and challenge only.

## Virtual patches {#virtual-patches}

For the rules of FEAT-15. A patch may block on a domain only while all three rows are met. A patch or domain that does not
meet all three stays log only.

| Measure | Must meet |
| --- | --- |
| Malicious samples of the patch | Every one matched |
| Normal samples | No match |
| Time in log mode on that domain | At least 7 days without a false match |

A domain that turns patches on may cost this much more cell CPU per request:

| Request | At most |
| --- | --- |
| A path that no patch names | 3% |
| A path that a patch names | 150 µs |
| The same with a 4 KB form of 340 fields, the most expensive case measured | 600 µs |

The samples are `tests/e2e/fixtures/virtual-patch-samples.json`. Block is not offered until the control plane enforces these
rows for each patch on each domain; see the [virtual patches record](virtual-patches-record.md). A new patch ships with a
normal release only, never as a security patch release.

## Uploads

| Measure | Limit |
| --- | --- |
| EICAR and the prohibited-format fixtures in Block mode | None reaches the origin |
| Benign fixtures | None blocked |
| Added P95 latency for a 1 MiB upload | 250 ms |
| Scanner memory, including a signature reload | Within its container limit with no restart |

## Changes

| Version | Change | Reason | Approved by |
| --- | --- | --- | --- |
| 1 | First set | Set before engine work, from the 2026-11-26 baseline | Owner, 8 December 2026 |
| 2 | Added the traffic score limits | FEAT-13 admits a visitor score. Set by judgement before any measurement, stricter the more an action hurts a visitor | Owner, 23 December 2026 |
| 3 | Added the limits before a virtual patch may block | FEAT-15 step 2. A patch can refuse a real request, so it first has to prove itself on samples and on the domain's own traffic | Owner, 24 December 2026 |
| 4 | Added the CPU budget of virtual patches | FEAT-15 ships in log mode. The measured cost was 94 and 454 µs, so the limits leave room for noise and not for a slower engine | Set by the maintainer on 25 December 2026, after the owner asked for the recommended choice |
