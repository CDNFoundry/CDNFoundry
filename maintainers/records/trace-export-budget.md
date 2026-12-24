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

Not measured yet.
