---
title: Trace export budget
description: The CPU and storage budget for one traced request, set before trace storage was built, and what was measured against it.
---

# Trace export budget

## Budget

Set on 2026-12-24, before the storage and the edge code were written.

| Measure | Budget |
| --- | --- |
| Cell CPU for a request of a domain that does not trace | within 3 % of the same build without the feature |
| Added cell CPU for one traced request | at most 15 microseconds on the development host |
| Added stored bytes for one traced request, compressed, in `cdnf.edge_events` | at most 120 bytes |
| Added stored bytes for an untraced request | at most 2 bytes |
| Raw rows added by tracing | none: a traced request is one of the raw rows the domain already keeps |

If a measured value is above its budget, traces do not ship and only logs do. A budget is never raised to pass.

## Measurement

Measured on 2026-12-25 on the development host with a real cell, limited to two CPUs. Each figure is the median of nine
samples, in microseconds of cell CPU for one request. The build without the feature runs the cell files of commit `163c015a`.

| Request | Without the feature | Feature, not traced | Feature, traced | Added by one trace | Budget |
| --- | --- | --- | --- | --- | --- |
| Cache hit | 360.0 (348.8 to 372.3) | 355.6 (329.6 to 385.5) | 372.6 (341.5 to 399.7) | 17.0 | 15 |
| Cache miss | 675.1 (655.3 to 768.7) | 652.9 (618.6 to 761.8) | 673.4 (646.8 to 690.6) | 20.5 | 15 |

- **Untraced requests:** no added cost was seen, so this row met its budget.
- **Traced requests:** over the budget for a hit and for a miss. The samples spread by more than the difference, so the exact
  number is uncertain, but the measurement was not repeated to find a lower one.
- **Stored bytes:** not measured. ClickHouse ran out of memory in that step, after the CPU result had already decided.

## Result

Traces do not ship. The code was removed on 2026-12-25 and stays in the Git history: commits `1a8074fe`, `50b8d4f7`,
`703c3360`, `516d6f71` and `e748f520`, with the qualification `tests/e2e/otlp_traces.py`. Only the export of logs ships.

An earlier run gave no result. Its test origin server delayed each answer by 40 ms, so it was stopped, and no CPU figure was read.
