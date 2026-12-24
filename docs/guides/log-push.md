---
title: Log push
description: Send the logs and traces of your own domains to an HTTPS endpoint, S3-compatible storage, or an OpenTelemetry receiver.
---

# Log push

Log push delivers the logs of one domain to an endpoint you control. It is separate from
the platform's central logs, which do not change.

**The problem it solves:** your security team wants the requests for
`www.example.com` in their own system. Instead of exporting them by hand, the
platform sends new rows to `https://logs.example.com/ingest` as they arrive.

**When it fails:** delivery is retried and keeps its place; your website is not
affected. A destination down longer than the platform keeps logs loses the
oldest rows.

**Who needs it:** those who keep or analyse logs elsewhere. If the panel's
[request logs](logs.md) are enough, leave it off.

**You need:** access to a verified domain, and an administrator who has turned on
**Platform settings, Log push, Domain users can push logs to their own endpoint**. It is off by default.

Administrators can always open **Log push** on a verified domain, even while the
switch is off and no destination exists. Choose **Log push settings** there to
open the platform setting. Turning its toggle on enables **Save changes**;
save to allow destinations and deliveries. Switching it off keeps destinations
and stops deliveries within a minute.

## Add a destination

1. Open the domain and choose the **Log push** tab.
2. Choose **Add destination**. A domain has up to two.
3. Choose **HTTPS endpoint** or **S3-compatible storage**, then the logs to send:

   | Log | Contains |
   | --- | --- |
   | HTTP requests | Each request served for the domain: time, request ID, host, method, path, query hash, status, bytes, cache status, timing, client address, country, ASN, user agent, referrer, protocol |
   | Security events | The requests the platform blocked or flagged, with the action, reason, rule, rule set, and upload verdict |
   | DNS queries | Questions answered for your zone: name, type, response code, client address, country, ASN |

   For a domain that keeps [a sample of its request rows](logs.md#which-requests-are-kept),
   **HTTP requests** delivers only the kept rows.

4. For HTTPS, give an `https://` URL and choose how the platform authenticates. **Bearer token** sends your token in the
   `Authorization` header. **Signature** adds an `X-CDNFoundry-Signature` header (`sha256=` and the HMAC-SHA256 of the body)
   and shows you the signing secret once.
5. For S3, give the endpoint, bucket, region, an optional folder, and an access key. Each batch becomes one object named
   `folder/example.com/log/year/month/day/time-id.ndjson`, where the second part is the domain's hostname.
6. Optionally truncate client addresses to `203.0.113.0` (IPv4 /24) or the first 48 bits (IPv6).
7. Choose **Send test**. The test is an operation; it sends one line and does not move the cursor.

Credentials are stored encrypted and are never shown again. The same actions are in the API under
`/api/domains/{domain}/log-push`.

## OpenTelemetry logs

OpenTelemetry is an open standard that many observability tools read. Its transfer protocol is called OTLP. With an
OpenTelemetry destination the platform sends the same rows as log records, so your tool needs no custom parser.

**Example:** your team already runs an OpenTelemetry Collector at `https://otel.example.com:4318`. You add it as a
destination, and each request for `www.example.com` shows up there as one log record within about two minutes.

An administrator must also turn on **Platform settings, Log push, Domain users can add OpenTelemetry destinations**. It is
off by default.

1. Choose **Add destination**, then **OpenTelemetry (OTLP)** as the type, and **Logs** under **Send**.
2. Give the **OTLP endpoint**, the base `https://` address of the receiver. The platform adds `/v1/logs`. An address that
   already ends in `/v1/logs` is used as it is. A query string is refused.
3. Add the **Headers** your receiver asks for, for example an API key. At most ten. Names and values are stored encrypted and
   never shown again. The platform sets `Host`, `Content-Type`, `Content-Length`, `User-Agent`, and the connection headers
   itself and refuses them here.
4. Pick the logs, then choose **Send test**. It sends one record with the path `/cdnfoundry-log-push-test`.

[Connect OpenTelemetry tools](opentelemetry.md) has receiver examples.

### What a record holds

The request body is OTLP over HTTP in its JSON encoding (`Content-Type: application/json`), without compression.

| Part | Content |
| --- | --- |
| Resource attributes | `service.name` = `cdnfoundry`, `cdnfoundry.domain` = your domain |
| Time | `timeUnixNano` is when the event happened |
| Severity | `INFO`; security events are `WARN` |
| Body | A short line, such as `GET /a 200` |
| Attributes | `cdnfoundry.dataset`, `cdnfoundry.event_id`, and the fields of the dataset under the same names as in JSON lines. Empty fields are left out |
| Trace and span id | Set when the request was [traced](#traces) |

One request holds at most 5,000 records, or fewer when **Rows per batch** is lower.

### What happens when the receiver does not accept a request

The platform follows the OTLP specification:

| Answer | What the platform does |
| --- | --- |
| 200 | Done |
| 200 with a partial success | The accepted part is done. The rejected count is added to the destination, and these records are **not** sent again |
| 408, 429, 502, 503, 504, or no connection | Sends the same rows again later. A `Retry-After` header is honoured, up to one hour |
| Any other 4xx or 5xx, for example 400, 401, or 404 | **Drops that batch.** The specification says not to send it again. The rows are counted as rejected, and the destination backs off |

So a wrong API key or address loses one batch at each attempt, up to 30 minutes apart, until you fix it. **Send test** finds
this before you lose rows. The status reads **Failing**, then **Rows rejected** for a day after the last rejected row. The API
returns the total as `rejected_rows`.

## Traces

A trace shows the time each step of one request took. It is off for the platform and for every domain.

**The problem it solves:** `www.example.com/search` is sometimes slow. A trace of one slow request shows 2 ms in the
security check, 30 ms to connect to your origin server, and 900 ms waiting for its answer. Your application continues the
same trace, so you see which database query took the 900 ms.

**When it fails:** nothing is sent during a request. A failing receiver affects only the delivery of traces.

**Who needs it:** those who already use a tracing tool. Without one, leave it off; the
[analytics](analytics.md) show times for all requests.

1. An administrator turns on **Platform settings, Trace export, Domain users can export traces**.
2. Add an OpenTelemetry destination and choose **Traces** under **Send**. A domain has one traces destination. It counts
   toward the destination limit. The platform adds `/v1/traces` to the endpoint.
3. Set **Traced requests (%)**. The default is 1, and the administrator sets the largest value (10 by default).
4. The change reaches the edges within about a minute. Then send some requests.

The edge decides once for each request. A traced request gets these spans:

| Span | Measured time | Present |
| --- | --- | --- |
| Named after the method, for example `GET` | The whole request | Always |
| `security` | The WAF inspection | When the WAF inspected the request |
| `cache` | Start of the request until the response headers leave the edge | When the cache was consulted |
| `origin` | The fetch from your origin server | When the origin server was asked |
| `origin.connect` | Opening the connection to the origin server. 0 when an open one was reused | With `origin` |
| `origin.response` | The rest of the fetch | With `origin` |

A request answered from the cache has no `origin` spans. Edge and cell names are not sent.

### The traceparent header

The edge sends the standard [W3C `traceparent`](https://www.w3.org/TR/trace-context/) header to your origin server. An
application with OpenTelemetry instrumentation then adds its own spans under the `origin` span.

| Domain | A traced request | A request that is not traced |
| --- | --- | --- |
| Not traced | (none) | A visitor's `traceparent` passes unchanged, as before |
| Traced, visitor headers not trusted (default) | The edge's own `traceparent`; `tracestate` is removed | The visitor's `traceparent` and `tracestate` are removed |
| Traced, **Trust visitor trace headers** on | The visitor's trace id with the edge's span id; `tracestate` passes | The visitor's headers pass unchanged |

Trust visitor headers only when your own clients send them. Anyone can send one, and could attach requests to your traces.

### Limits of traces

- A domain that keeps [a sample of its request rows](logs.md#which-requests-are-kept) traces only kept rows, so tracing never
  stores more rows. With 5 % of rows kept, at most about 5 % of successful requests can be traced.
- Traces are read from the stored request rows, so they are kept 7 days and follow the delivery, late row, and retry rules on
  this page.
- One request to the receiver holds at most 2,000 traces. For a traces destination the rejected count is the number of spans
  the receiver reported, at most the number of traced requests in the batch.

## What you receive

For the HTTPS and S3 types, a delivery is a plain-text body of JSON lines (NDJSON, `application/x-ndjson`, no compression), one row each, in time order. An HTTPS request also names the dataset in `X-CDNFoundry-Dataset`. Each row has a `dataset`, an `event_id`, and
an `occurred_at` time (UTC) followed by that dataset's fields. Only rows of your own domain are ever read. Edge and cell names,
internal addresses, platform hostnames, other domains' IDs, and raw query strings are never included; a request carries only
its `query_hash`. Use `event_id` to drop a duplicate if a delivery is retried. On a single ClickHouse server, a request that was stored twice because the server stopped in the middle of a write has two different `event_id` values. With [hub telemetry or a ClickHouse cluster](../operations/clickhouse-cluster.md) both rows keep the same one.

Delivery starts with the next new row after you add the destination and runs about once a minute. Each run leaves the last
30 seconds for rows still on their way into the log store, so expect a delay of about a minute and a half.

DNS queries are matched to your domain by the zone that answered them: a query belongs to the domain of the longest zone the
platform serves that contains the name, so a subdomain registered as its own domain keeps its own queries.

## Rows that arrive late

A row can reach the log store long after it happened, for example when the store was restarted and the edges send what they
held meanwhile. Each run also sends the rows that arrived since the previous run and are up to 15 minutes older than the
destination's position, each one once. A row that arrives later than that is not sent. It is counted instead: the destination's
status reads **Rows missed**, and hovering it shows how many and when the last one was counted. The status stays for a day
after the last missed row. The API returns the total as `missed_rows` and the time as `last_gap_at`. Administrators can change
the 30 seconds and the 15 minutes in [Platform settings](../reference/platform-settings.md#log-push).

## When a destination fails

A failing destination retries with a growing delay (one minute up to thirty) and keeps its place, so nothing is skipped. After
five failures in a row you get a **Log push failing** notification. The tab shows the last delivery, lag, failures, bytes sent,
and the last error on hover.

If a destination stays down longer than the platform keeps raw logs (7 days by default), it skips ahead to the oldest row that
still exists and records the gap.

## Limits and safety

- An endpoint goes through the same destination checks as an origin: no loopback, private, link-local, metadata, or platform
  address. The address is resolved again and pinned when the worker connects.
- An OTLP destination has at most ten custom headers, each value at most 2,048 printable ASCII characters.
- One shared `log-pusher` worker serves every destination. Nothing runs per domain, and the worker is separate from the
  notifier, so a slow endpoint never delays alerts. Serving and central telemetry are never affected.
- A batch holds at most 5,000 rows, a destination sends at most five batches a minute, and the platform holds at most 2,000
  destinations. Administrators can change these in [Platform settings](../reference/platform-settings.md#log-push).
- When the administrator turns the switch off, every push stops within a minute and the destinations are kept.
