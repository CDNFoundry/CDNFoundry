---
title: Troubleshoot telemetry
description: Fix analytics 503 errors, missing events, full Vector buffers, DNS events with domain ID zero, stale usage, and masked client addresses.
---

# Troubleshoot telemetry

Use this page when analytics pages fail, events are missing, or usage numbers are
old. You need administrator access.

::: info Serving continues
A telemetry outage does not stop DNS or HTTP. During a long outage, bounded buffers
fill and then discard new events. Missing history cannot always be recovered
after the sink returns.
:::

## Analytics returns 503

The error code `analytics_unavailable` means the bounded ClickHouse request failed.
Check ClickHouse health, credentials, URL and TLS settings, the query timeout, and
the network. Serving traffic should stay healthy.

## Analytics stop after a change to the ClickHouse cluster

A Fleet change that did not finish leaves the message `Run clickhouse rollback first`. Run `scripts/cdnfoundry-fleet clickhouse rollback`. While a server is closed for the conversion, 503 `analytics_unavailable` is expected. `TOO_MANY_PARTS` or `TABLE_IS_READ_ONLY` in the collector log mean a replica cannot reach Keeper: check `scripts/cdnfoundry-fleet clickhouse status` and the private network between the Keeper members (ports 9181 and 9234).

## Telemetry through hubs delivers nothing

Check that the edge reaches the hub's private address on ports 6441 to 6445 (with the private network on, `network status` shows the path), and that the edge and hub bundles come from the same `apply-config`. See [the runbook](../operations/runbooks.md#hub-telemetry).

## Events are missing

Follow the path the event takes:

- OpenResty syslog or HTTP source, then Vector `safe_edge_events`.
- DNSdist dnstap, then Vector `decoded_dns_dnstap`, then `safe_dns_events`.
- The Vector sink, then the ClickHouse table.

Inspect Vector transform errors, discarded-event counters, disk-buffer bytes,
delivery errors, and ClickHouse insert errors. You cannot rebuild events dropped
after a buffer filled.

Each sink has its own disk buffer. All of them use `drop_newest` when full:

| Stream | Disk buffer |
| --- | --- |
| Edge requests and billing | 1 GiB |
| Security events | 256 MiB |
| DNS telemetry | 256 MiB |

A flood of ordinary requests cannot push out security events, and DNS has a smaller
loss budget. A long ClickHouse outage can still fill any buffer. Before you bill
from an interval with a gap, compare it with other durable records.

The administrator **Traffic analytics** page shows labeled Vector Prometheus series. Buffer
bytes and events are current values. Discarded events and component errors are
counters since Vector started. Discarded events counts only drops Vector did not
intend, such as a full buffer or a failed delivery. It leaves out drops Vector marks
`intentional="true"`: events a filter leaves to another branch of the pipeline, and
lines a transform refuses because the telemetry proof or the format is wrong. Refused
lines are counted on the
[Telemetry integrity dashboard](../reference/grafana/telemetry-integrity.md).
When the collector is available, the page shows zeros instead of an empty panel.

A [sampled domain](../guides/logs.md#which-requests-are-kept) is counted by the
cells. While the collector is away, a cell keeps those counts and sends them
when it answers again. A cell that cannot deliver logs `request counts` warnings;
`docker compose logs` of the cell shows them, with the number of requests dropped
when its queue is full. The Prometheus request duration histogram is built from
rows, so for a sampled domain it covers only the kept rows.

## A Grafana panel says it has nothing to show

The word the panel shows names the source that came back empty: **No traffic**,
**Not reporting**, **No matching records**, or **No data**. The table in
[Using Grafana](../handbook/grafana.md#empty-panels-zero-missing-and-no-data)
says which of them can mean an idle platform, and each dashboard's reference page
explains its own panels.

Single shares and percentiles (5xx ratio, cache hit, p50, p95) read ClickHouse over the dashboard's time range, so a longer
range answers when the last minutes were quiet. DNS shares read at most the last 48 hours.

Request, byte and query rates read Prometheus. A PoP with no requests for an hour stops being exported, and its rate
panels then say **No traffic**. If a PoP is busy and still missing, check that Prometheus reaches its collector:

```text
up{job=~"vector.*"}
```

Releases before the exporter stopped stamping samples with the last request time also lost every series five minutes into
a quiet spell, which left rate panels and the alerts built on them with gaps. Deploying a newer release restarts Vector.

## DNS events have domain ID zero

The dnstap fallback does not map question names to Laravel domain IDs, so it stores
zero by design. Zone and name analytics still work. Usage that needs an exact domain
mapping depends on enriched events.

## Usage is stale

<div class="steps">

1. Confirm the scheduler is running.
2. Confirm the `cdnf:usage:finalize` command runs. The scheduler starts it hourly,
   at 20 minutes past the hour.
3. Check ClickHouse availability.
4. Find the newest `usage_coverage.interval_end`. Each row is one hour that was built.

</div>

**Expected result:** the Usage rollups component is healthy. It becomes degraded
when no hour was built or the newest built hour ended more than three hours ago. An
hour without traffic counts as built. Up to 2.11.0 the component stayed healthy
even when usage had stopped, so check step 4 on those releases.

The live 24-hour analytics range includes the newest `finalization_delay_minutes`
window. The blue **Live window included** label is information, not a health problem.
The **Finalized usage** section is separate. It reads stable PostgreSQL rollups and
shows the latest five intervals.

## Client address looks truncated

Normal views and exports apply the platform IPv4 and IPv6 prefix mask on purpose.
Raw storage is kept briefly, and access follows policy. Do not weaken masking to
debug an unrelated delivery problem.

Use the
[ClickHouse or Vector runbook](../operations/runbooks.md#clickhouse-or-vector-outage).
