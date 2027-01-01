---
title: Proxy and origins
description: Proxy a hostname through CDNFoundry, set its primary and backup origin, test it, and roll back a bad change.
---

# Proxy and origins

A proxied hostname sends visitors to a CDNFoundry edge. The edge fetches content
from your origin server, the machine that holds the real site. This page shows
how to set an origin, add a backup, test both, and roll back.

**The problem it solves:** your server at `192.0.2.10` answers every visitor
itself and its address is public. Proxy `www.example.com` and visitors reach an
edge host instead, which adds HTTPS, caching, and security checks.

**When it fails:** if the primary origin fails repeatedly and you set a backup,
the cell uses the backup. Without one, visitors get stored copies where allowed,
else an error page.

**Who needs it:** websites and HTTP APIs. Keep a record DNS only for anything
that is not web traffic, such as mail.

**Role:** domain owner or administrator.

**You need:** an active domain with verified nameservers, and an `A`, `AAAA`, or
`CNAME` record you want to proxy. Other record types cannot be proxied. A proxied
record's DNS value is managed by the platform. Do not treat it as the origin.

A hostname has one required primary origin and at most one optional backup. Where
the administrator offers them, it can use [origin pools](#origin-pools) instead.
All cells run the same shared, data-driven OpenResty runtime.

A request reaches the origin only after the cell has refused unknown hosts, applied the security policy, and missed the cache. The full order is in [Customer HTTP and HTTPS](../architecture/data-flows.md#customer-http-and-https). This is what the cell does for the origin hop:

```mermaid steps
flowchart LR
    accTitle: Origin selection and destination safety
    accDescr: On a cache miss the cell checks the cache-only modes, picks the primary or backup origin, takes a connection slot, resolves the origin name, refuses any destination that is not allowed, and checks the numeric address again at connect time.
    Miss["Cache miss or bypass"] e1@--> Mode{"Cache-only or stale-only mode?"}:::decision
    Mode -- Yes --> Closed["503 without an origin request"]:::fault
    Mode e2@-->|No| Role["Pick the primary or backup origin"]
    Role e3@--> Slot{"Circuit open or no connection slot?"}:::decision
    Slot -- Yes --> Busy["503 origin_circuit_open or origin_capacity_exceeded"]:::fault
    Slot e4@-->|No| Resolve["Resolve the origin name"]
    Resolve e5@--> Safe{"Public address, allowed port, not blocked?"}:::decision
    Safe -- No --> Fail["502 blocked_destination, nothing is sent"]:::fault
    Safe e6@-->|Yes| Peer["Connect to the numeric address, check it again"]
    Peer e7@--> Origin(["Origin"]):::outside
    e1@{ animate: true }
    e2@{ animate: true }
    e3@{ animate: true }
    e4@{ animate: true }
    e5@{ animate: true }
    e6@{ animate: true }
    e7@{ animate: true }
```

Code path: `docker/openresty/runtime.lua` (`origin_access` and `balance`) and `docker/openresty/origin_resolver.lua`.

::: warning Private origins are not supported
Origins on private networks (RFC1918), loopback, link-local, metadata, platform
services, or the proxy itself are refused. Do not try to weaken the checks. An
administrator can allow narrow private networks (see
[Destination safety](#destination-safety)).
:::

## 1. Set the origin

<DocTabs :labels="['Domain panel', 'API']">
<template #tab-1>

Open the domain, then its DNS records. Add or edit an `A`, `AAAA`, or `CNAME`
record and set its mode to proxied. Fill **Origin server**, **Host header**, and
**TLS server name (SNI)**. Turn on **Enable backup origin** to add a backup.

</template>
<template #tab-2>

```sh
curl -X PUT "$CDNF_URL/api/domains/$DOMAIN_ID/dns/records/$RECORD_ID/origin" \
  -H "Authorization: Bearer $CDNF_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"host": "origin.example.net", "scheme": "https", "port": 443,
       "host_header": "www.example.com", "sni": "www.example.com",
       "verify_tls": true}'
```

</template>
</DocTabs>

### Verify the origin certificate

With verification on, the edge connects only to a server that proves it is yours: its certificate must be valid
today, cover the TLS server name, and come from an authority the edges trust. Without it the connection is
encrypted, but anyone who can sit between the edge and your server can pretend to be your server.

**In the panel, a new HTTPS origin starts with verification on.** When you save it, one edge tests the certificate
first. For example, you proxy `shop.example.com` to a server whose certificate is for `www.example.org`. The form
stays open and says: *The certificate of your server is not for shop.example.com, it is for* `www.example.org`. No
visitor has met an error.

| The form says | Do this |
| --- | --- |
| The certificate expired | Renew it on the server |
| The certificate is not valid yet | Correct the clock of the server, or wait for the start date |
| The certificate is not for this name | Enter a name it covers as **TLS server name (SNI)**, or install one for this name |
| It is not from an authority the edges trust | Install a certificate from a public authority, with its full chain. A self-signed certificate also shows this |

Then save again: the form tests again. To use a self-signed certificate, turn **Verify origin TLS** off for that
origin.

- Only a certificate problem holds the form. When no edge can test, the server does not answer, or the answer
  takes longer than 45 seconds, the origin is saved with the setting you chose.
- An origin you saved earlier keeps its setting. To find the ones that are not verified, open the filter of the
  **DNS records** list and choose **Origin certificate not verified**, which also shows their number. Run **Test
  origin** on one, then open **Origin health**: **Certificate** says whether verification would pass.
- Scheduled health checks and origin pools follow the same setting.

::: warning The API keeps its default
Without `verify_tls`, a new origin is stored with `verify_tls: false`, as before. The answer then carries a
notice, and the same applies to each origin of a pool:

```json
"meta": {"notices": [{"code": "origin_certificate_not_verified",
                      "message": "...", "fields": ["origin.verify_tls"]}]}
```

Send `verify_tls` as `true` or `false` and the notice goes away. The API does not wait for a certificate test, so
run [Test the origin](#test-the-origin) after a change. The bulk record request stores the same default and
gives no notice.
:::

Destination checks apply with verification on and off. Only origin connections have this setting: control, agent,
ACME, telemetry, DNS and backup connections always verify.

**Expected result:** the record shows as proxied. CDNFoundry raises the domain
revision and queues an edge update. The control plane resolves and validates the
destination before it saves, so an unsafe origin is refused at this step.

### Key exchange of an origin {#origin-key-exchange}

The edge and your server agree on a secret key at the start of each HTTPS connection. The edge offers two ways: the classic one that
every server knows, and a post-quantum one that new servers know. **You do not need to do anything.** A server that only knows the
classic one uses it.

For example, your shop runs on a server from 2016. It answers with the classic key exchange, and visitors notice nothing. If an old
firewall in front of it drops the longer first message, the edge connects again with the classic one by itself.

| Key exchange | What the edge does |
| --- | --- |
| **Automatic** (the default) | Offers both and falls back to the classic one |
| **Classic only** | Never offers the post-quantum one to this server |

Choose **Classic only** when **Test origin** passes and visitors still see now and then a slow first request or a 502. In the panel,
edit the record and set **Key exchange**. The backup origin has its own **Backup key exchange**, and each origin of a
[pool](#origin-pools) has one. With the API, send `key_exchange`.

After a test, **Origin health** can show **Key exchange: Classic only** with *Your server does not support the newer key exchange. The
connection is still encrypted.* That is information, not an error. It goes away after the next test when the server was updated.

An administrator can turn the post-quantum key exchange off for all origins of an edge. See
[Post-quantum key exchange](../operations/key-exchange.md).

### Origin fields

| Field | Rule |
| --- | --- |
| `host` | DNS hostname or IP address, up to 253 characters |
| `scheme` | `http` or `https` |
| `port` | One of the [allowed ports](#allowed-origin-ports) |
| `host_header` | Required. The `Host` value sent to the origin, up to 253 characters. On a [proxied wildcard](../reference/dns-records.md#proxied-wildcards), the record name `*.example.com` sends the name the visitor asked for |
| `sni` | Required for verified HTTPS, up to 253 characters |
| `verify_tls` | Verify the origin certificate chain, host name, dates and SNI when the scheme is HTTPS. Omitted on create through the API it is `false`; omitted on update the stored value is kept |
| `key_exchange` | `auto` (the default) or `classic`, for HTTPS. Omitted on update, the stored value is kept. Returned only when it is `classic`. See [Key exchange of an origin](#origin-key-exchange) |
| `connect_timeout_ms` | 100 to 10,000 ms |
| `response_timeout_ms` | 500 to 60,000 ms |
| `retry_count` | 0 to 2 |
| `websocket` | Allow WebSocket upgrade |
| `health_check` | Optional path and an interval of 60 to 86,400 seconds |
| `backup` | Optional origin with the same destination, TLS, header, and timeout rules |
| `failover.failure_threshold` | 1 to 20 consecutive primary failures |
| `failover.recovery_threshold` | 1 to 20 consecutive primary successes |
| `failover.hold_down_seconds` | 5 to 3,600 seconds |
| `failover.failback_delay_seconds` | 5 to 86,400 seconds |

**Undo:** edit the record, turn proxying off, and enter the address that DNS should
answer with. Visitors then reach that address directly. To return to an earlier
origin instead, see [Deploy and roll back](#deploy-and-roll-back).

## 2. Test the origin {#test-the-origin}

<DocTabs :labels="['Domain panel', 'API']">
<template #tab-1>

In the DNS records list, choose **Test origin**, or **Test backup** for the backup.

</template>
<template #tab-2>

```sh
curl -X POST "$CDNF_URL/api/domains/$DOMAIN_ID/dns/records/$RECORD_ID/origin/test" \
  -H "Authorization: Bearer $CDNF_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"origin_role": "primary"}'
```

`origin_role` is `primary` (the default) or `backup`. Add `edge_ids` (up to 20
edge UUIDs) to choose recipients.

</template>
</DocTabs>

**Expected result:** an operation is queued ("Origin test queued" in the panel).
When it finishes, the origin health shows the result of that test with its
address, latency, HTTP status, or a stable failure reason. Read it with
`GET .../origin/health`. See [Origin health states](#origin-health-states).

**If it fails:** tests need an active domain with verified nameservers and update
permission. Pending, disabled, and deprovisioning domains cannot start probes.
Platform settings must allow manual tests. The domain also needs a serving edge
with a ready origin health-check worker that has recently reported support for
the origin's address family. Fleet manages the worker container.
The test route is rate limited. Request a fresh test after DNS changes.

### Origin health states

Each proxied record shows one state per origin role (`primary` and `backup`),
computed from separate signals that never overwrite each other: the scheduled
check (`active`), the last manual test (`manual`) and failures reported from
traffic (`passive`). Each signal records its observer, time and the checksum of
the origin configuration it measured.

| State | Meaning |
| --- | --- |
| `healthy` | Every fresh signal succeeded |
| `unhealthy` | Every fresh signal failed |
| `degraded` | Fresh signals disagree, for example a healthy scheduled check and a passive failure |
| `pending` | Scheduled checks are on and the first result is not due yet |
| `unknown` | Scheduled checks are on and no result arrived within three intervals |
| `stale` | Evidence exists and none is fresh: the origin was edited, or it aged out |
| `disabled` | Scheduled checks are off and there is no other evidence; the panel shows "Health check disabled" |

Evidence expires: a passive failure after 15 minutes, a manual test after 24
hours, a scheduled result after three intervals (at least 15 minutes). Editing
an origin makes earlier evidence stale at once and queues the next scheduled
check immediately. Turning scheduled checks off clears the scheduled result and
leaves passive detection and runtime failover unchanged: health state is
reporting only and never decides where a request goes. Absent evidence is never
shown as unhealthy. Passive failures are attributed to the primary origin. A
hostname served by [origin pools](#origin-pools) sends none, and its **Origin**
status reports the record's own origin, not the pools.

#### How long an origin has been down

For an origin that is `unhealthy` or `degraded`, **Origin health** in the
record's row menu shows the length of the current failure and when it started:

- **Down for** means every fresh signal fails.
- **Failing for** means only some do, for example one region.

**Recent down times** lists the last 10 finished down times with their start,
end, and duration, for example `26 min 42 s`. Older ones are dropped when a new
one ends, so the list stays short however often an origin fails. The domain's
**Needs attention** box shows the length of the current failure too.

- The times come from the scheduled check, so they are as exact as its interval.
  A failing origin is checked less often, up to five times its interval, so the
  end of a down time can be recorded that much later than the real recovery.
- Without a scheduled check that fails, the start is the first of the failures
  seen in traffic, with no gap longer than 15 minutes. Those failures are not
  added to the list.
- A failure from some regions only is not a down time and is not listed.
- A pause in the checks is not counted. The down time ends at the last check
  before the pause.
- Editing the origin does not restart the clock. Changing the record's proxy
  mode removes the history.

`GET .../origin/health` returns `failing_since` and `failing_seconds` (`null`
when nothing fails) and `outages` (`from`, `to`, `seconds`) for each role.

How a test works:

- Recipients are edges in the domain's placement. Naming any other edge returns
  `422`. With no list, the placement edges are used. At most 20 are allowed.
- The edge agent resolves the hostname again, validates every answer, and
  requires each to belong to the approved address set for that operation. A
  mix of safe and unsafe answers, new unapproved answers, or a failed lookup
  stops the probe. Literal IP origins are checked without a DNS query.
- A probe admits at most 64 approved addresses and 64 fresh DNS answers, connects
  to one approved address, never follows redirects, and caps response headers
  at 64 KiB. DNS is bounded by the connect timeout and at most three seconds.
  The response timeout covers the whole DNS, HTTP, and TLS operation.
- HTTPS reports `tls_result=verified` only when certificate verification is on.
  Otherwise it reports `unverified`.
- With verification on or off, an HTTPS test also reports what verification finds as `certificate`: `valid`,
  `expired`, `not_yet_valid`, `wrong_name`, `unknown_issuer`, or `invalid`, with the end date and up to five names.
- When the TLS handshake ends before a certificate was judged, the test connects once more with the classic key exchange only. If that
  works, the result is healthy and carries `key_exchange=classic_only`. See [Key exchange of an origin](#origin-key-exchange).
- Dispatch and delivery recheck permission, lifecycle, and configuration.
  Obsolete pending tasks are cancelled. Retries keep their recipients.
- Delivery claims an exclusive lease of at most 60 seconds, bounded by the
  task's deadline. The agent verifies the signed edge, task, deadline and full
  probe inputs before connecting or forwarding to the worker socket. Another
  poll cannot claim that task. An unanswered lease or a late receipt becomes
  a worker failure; confirmation uses a fresh task within the existing budget.
  The scheduler expires at most 100 unanswered leases per minute by default
  (`cdnf:edge:expire-origin-probes --limit=100`, hard maximum 500), even if the
  missing worker never polls again. Unavailable workers do not establish an
  origin failure: without an origin observation the active state is unknown;
  a failed origin observation with unavailable confirmation stays degraded.
  Two probe groups that both fail confirm each other, so that origin is
  unhealthy even when no other worker is left to ask.
- The agent pauses probe delivery when a cell reaches 80% of its CPU quota
  or connection limit. Every configured cell must report available capacity
  within 15 seconds. The worker has a lower CPU scheduling weight than the
  serving containers and keeps its hard CPU quota.
- Editing an origin clears its old health. Late results for a changed origin stay
  in the operation history and do not replace current health.
- Old agent builds keep their old probe behavior until upgraded. Probes do not
  qualify public IPv6 paths or replace customer-traffic checks.

Scheduled health checks run only when you turn them on. The scheduler sends them
in batches of at most 100 per minute.

Click a proxied record's **Origin** status in the DNS records tab to inspect its
health. The sheet separates scheduled probes, user tests and live traffic for
the primary and configured backup origin. Scheduled readings show each selected
probe group, its address family, status, observation age and measured latency.
Every group ages independently: a recent result from one group cannot refresh
another group's old reading. A missing observation stays unknown, and a measured
zero latency is displayed as zero. Disabling monitoring hides earlier scheduled
readings from current evidence. Probe samples do not establish reachability from
every edge; live traffic may report a different result.

## Origin pools

An origin pool is a load balancer (LB) for your origins: a list of origins that share the work of one hostname. It is optional: nothing
changes until you create one. After an upgrade, an administrator turns the feature on first.

**The problem it solves, by example:** `www.example.com` has two web servers in
Singapore and one in Frankfurt. Put the two in a pool `singapore` with weights 3
and 1, and the third in a pool `frankfurt`. Choose `singapore` as the default pool,
`frankfurt` as the fallback, and `frankfurt` for the continent Europe. A visitor
from Japan now reaches Singapore, three times as often the first server. A visitor
from Germany reaches Frankfurt. When the first Singapore server stops answering its
health check, the edge stops sending it visitors. When both Singapore servers are
out, Japanese visitors are served by Frankfurt until one returns.

**When it fails:** if every origin looks unhealthy, the edge does not refuse
visitors. It tries the pool it would have used, as configured. If health data is
missing or old, an origin counts as healthy. The edges decide on their own, so all
of this goes on while the control plane is down.

**Who needs it:** sites with two or more servers that can each answer any request.
Keep the single origin and backup if you have one server and a spare.

::: warning Every origin of a hostname must serve the same content
The cache does not record which origin answered. A page fetched from Frankfurt is
served from cache to a visitor in Singapore.
:::

### Set up pools

<DocTabs :labels="['Domain panel', 'API']">
<template #tab-1>

1. Open the domain, then **Origin pools (LB)**, then **Add pool**. Give it a name and
   add its origins, each with an address, scheme, port, Host header and weight.
2. Under **Health check**, turn on **Check the origins** and set a path.
3. On the **DNS records** tab, open the proxied record's menu and choose
   **Load balancing**. Choose the **Default pool**, the **Fallback pools** in
   order, and any **Country pools** or **Continent pools**.
4. Choose **Save**. The change is live when **Latest change** on the domain says so.

</template>
<template #tab-2>

```sh
curl -X POST "$CDNF_URL/api/domains/$DOMAIN_ID/origin-pools" \
  -H "Authorization: Bearer $CDNF_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"name": "singapore",
       "health_check": {"path": "/healthz", "interval_seconds": 30, "failure_threshold": 3,
                        "recovery_threshold": 2, "hold_down_seconds": 30},
       "origins": [{"host": "origin1.example.net", "scheme": "https", "port": 443,
                    "host_header": "www.example.com", "sni": "www.example.com", "verify_tls": true,
                    "connect_timeout_ms": 1000, "response_timeout_ms": 5000, "retry_count": 1,
                    "weight": 3}]}'

curl -X PUT "$CDNF_URL/api/domains/$DOMAIN_ID/dns/records/$RECORD_ID/load-balancing" \
  -H "Authorization: Bearer $CDNF_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"pools": [1, 2], "countries": {"SG": 1}, "continents": {"EU": 2}, "affinity": false}'
```

`pools` is the fallback order. Its first entry is the default pool.

</template>
</DocTabs>

**Undo:** choose **Load balancing** on the record and leave **Default pool** empty, or
`DELETE` the same address. The record uses its own origin and backup again. They
were never changed. This works even when the administrator has turned pools off.
A pool that a record still uses cannot be deleted.

### How an edge chooses

1. The visitor's country picks a pool, else the continent, else the default pool.
2. Among the healthy origins of that pool, the weights share the requests.
3. If the pool has no healthy origin, the other pools are tried in the listed order.
4. If no pool has one, the picked pool is used as configured.

The retries of the chosen origin apply to that origin. A retry does not move to
another one. The destination rules of [Destination safety](#destination-safety)
apply to every origin of every pool, before each connection and each health check.

### Health, hold-down, and failed requests

Each edge cell checks the origins it sends visitors to. It asks for the path with
`GET`, the origin's Host header and TLS settings, and waits at most 3 seconds. A
2xx or 3xx answer is healthy.

- An origin is left out after `failure_threshold` failed checks in a row.
- It returns after `recovery_threshold` good checks in a row, and not sooner than
  `hold_down_seconds` after it was left out.
- Failed visitor requests also count: the same number of requests in a row that
  end with no answer, or with 502, 503 or 504, leave the origin out for the
  hold-down. An error 500 from your application does not count. This works without
  a health check, with 3 failures and 30 seconds.
- A check is registered by the first request through the pool and dropped ten
  minutes after the last one. A quiet hostname therefore has no checks running.
- Each cell keeps its own result, so cells can differ for a short time. A cell
  that restarts starts with every origin healthy.

### Seeing what the edges do

The panel does not show the health of pool origins: each edge cell keeps its own
result. You can see the effect:

- **Request logs**: filter **Origin used** by `pool`.
- [Origin health in Grafana](../reference/grafana/origin-health.md), for
  operators: **Failover events** counts `pool_fallback` (the visitor's pool had no
  usable origin and another pool served) and `pool_down` (no pool had one). The
  same events raise the [origin failover alert](../operations/runbooks.md#origin-failover).
- One origin left out inside a pool that can still serve raises no event.

### Fastest origin and keeping a visitor on one origin

A pool can steer by **Fastest healthy origin** (`"steering": "latency"`). It needs a
health check. The edge sends every request to the origin that answers its check
soonest. It moves only when another one is at least 20% and 10 ms faster, and not
before the hold-down, so similar origins do not take turns. Until every origin has
a measured time, the weights apply.

**Keep a visitor on one origin** (`"affinity": true`) picks the origin from the
visitor's address, so no cookie is set and the cache is unchanged. The visitor
moves only if that origin fails. Visitors behind one shared address stay together.
A pool that steers by latency ignores this setting.

### Pool fields and limits

| Field | Rule |
| --- | --- |
| `name` | Lower case letters, digits, hyphens, underscores; up to 40 characters; unique in the domain |
| `steering` | `weighted` (default) or `latency` |
| `origins` | 1 to 8. The [origin fields](#origin-fields) without `backup`, `failover` and `health_check`, plus `weight` (1 to 100) and `enabled` |
| `health_check.path` | Starts with `/`, visible ASCII, up to 1,024 characters |
| `health_check.interval_seconds` | 10 to 3,600 |
| `health_check.failure_threshold`, `recovery_threshold` | 1 to 20 |
| `health_check.hold_down_seconds` | 5 to 3,600 |

A domain holds at most 10 pools and a record uses at most 4. The limits of the
checks are in [Limits](../reference/limits.md#origin-pools). Rolling back a proxy
revision restores each record's choice of pools, never what a pool holds: see
[Deploy and roll back](#deploy-and-roll-back).

## Destination safety

The control plane, the edge agent, and OpenResty all refuse these IPv4 and IPv6
destinations: unspecified, loopback, link-local, multicast, metadata, reserved,
platform listener, edge-service, and proxy-loop addresses. An administrator can
block more networks or single addresses in platform settings.

Private destinations are refused unless they fall inside the narrow
`origin_safety.private_origin_allowlist`. That list never overrides a blocked
network or address. The shared-address range `100.64.0.0/10` also needs an
allowlist entry.

IPv6 transition ranges are refused, because each one embeds an IPv4 address that
could bypass the IPv4 rules: IPv4-compatible `::/96`, 6to4 `2002::/16`, Teredo
and the rest of the IETF block `2001::/23`, and the discard prefix `100::/64`.
IPv4-mapped IPv6 origins are refused too, in any spelling. Use the native IPv4
address instead. Address checks compare IPv6 values whether they are compressed
or expanded.

Native IPv6 origins work with HTTP and verified HTTPS. TLS SNI stays a DNS
hostname.

### Allowed origin ports

An origin may use only these ports: 80, 443, 2052, 2053, 2082, 2083, 2086, 2087,
2095, 2096, 8000, 8008, 8080, 8081, 8088, 8443, 8444, 8880, 8888, 9000, and 9443.
Any other port is refused with a validation error on `port`. The edge enforces
the same set when it connects and probes, so a stale or tampered snapshot cannot
aim an edge at a database or mail port. A test keeps the three copies of the list
equal.

### Resolution at request time

For customer traffic, OpenResty checks the full A and AAAA answer sets before it
picks an address.

- An empty answer for one address family is valid.
- A resolver error, an unsafe address, or an incomplete answer fails that origin
  attempt.
- The answer sections may hold at most 64 records, including CNAME records.
- The whole lookup, with retries and TCP fallback, has a three-second ceiling. It
  is lowered to the response timeout when that is smaller. Connection and
  response limits apply separately.
- Each OpenResty worker keeps a resolved answer for the answer's own TTL (the
  smallest TTL among its A, AAAA and CNAME records), and never longer than 300
  seconds. An answer with a TTL of 0 is never kept, so every attempt resolves
  again. A kept answer is checked again on every attempt against that origin's
  own allowed and blocked addresses, so it never lets through an address the
  origin would refuse.
- After an origin hostname moves to a new address, cells can keep using the old
  address until the old answer's TTL runs out. Lower the TTL before you move an
  origin.

The origin connection limit counts in-flight attempts for each domain and origin
role in a cell, including DNS lookup time. When the limit is full, the edge
returns `503`. Those rejections are not origin failures and do not trigger
failover. Removing a hostname from a cell stops new requests for it. Requests
already in flight still release their slots, so a later restore keeps its
capacity.

## Active-passive failover

Each OpenResty cell decides failover on its own and never calls Laravel while
serving. A cell normally uses the primary.

1. Consecutive DNS, connection, timeout, or 5xx failures reach
   `failure_threshold`. The cell switches to the backup.
2. The cell stays on the backup for the longer of the hold-down and the failback
   delay.
3. After `recovery_threshold` successful primary requests, it returns to the
   primary.

```mermaid steps
sequenceDiagram
    accTitle: Active-passive origin failover
    accDescr: Primary failures reach the threshold and the cell switches to the backup. After the hold-down and failback delay the cell tries the primary again, and returns to it after the recovery threshold of successes.
    participant C as Client
    participant E as Cell
    participant P as Primary origin
    participant B as Backup origin
    C->>E: Request
    E->>P: Request to the primary
    P-->>E: DNS, connection, timeout, or 5xx failure
    Note over E: Count consecutive primary failures
    E->>P: Later requests also fail
    Note over E: The count reaches failure_threshold, the cell switches to the backup
    C->>E: Next request
    E->>B: Request to the backup
    B-->>E: Response
    E-->>C: Response, with the role and reason in the cell status
    Note over E: Stay on the backup for the longer of hold_down_seconds and failback_delay_seconds
    C->>E: Request after the delay
    E->>P: Try the primary again
    P-->>E: Success
    Note over E: recovery_threshold successes in a row return the cell to the primary
```

Code path: `docker/openresty/runtime.lua` (`origin_access` chooses the role, `origin_done` counts failures and recoveries). The state lives in the cell, so cells can switch at slightly different times.

Cells may switch at slightly different times, because each uses its own bounded
evidence.

Retries use one budget per origin request. At most two extra attempts are made,
and the security retry limit or an emergency retry stop can lower that. A failed
attempt never renews the budget. Health and failover use the final upstream
response, so a successful retry is not an origin failure. Exhausting retries
records one failed request. Nginx still refuses to replay a POST that was
already sent to an origin.

The origin role and its transitions (`primary`, `backup`, and the transition reason)
are not sent in response headers. Read them in the authenticated cell status, in the
request events (the origin role and transition), and in the origin health view. With
diagnostics on for a domain, the response also carries `cdnf-diag-origin-status`, the
HTTP status the origin returned (see
[Public response headers](../reference/platform-settings.md#public-response-headers)).

The authenticated cell status lists the active role, the reason, and the
failback time without destination secrets. Vector stores the role and reason with
request events.

When both origins fail, the cache stale window applies before the edge returns a
bounded upstream failure. Cache-only, stale-only, and maintenance policies keep
their precedence. The bounded stale-cache policy may also serve a cached response
after one origin failure.

## Proxy defaults

Domain proxy settings cover: enablement, HTTPS redirect, [HSTS](tls.md#hsts), HTTP versions (`1.1`,
`2`), retry count, diagnostic headers, the [language of the error pages](#show-the-pages-in-the-language-of-a-country), and an
optional maintenance response. Platform `proxy_defaults`
fill any value the domain does not set. In the panel, choose **Proxy defaults** on
the domain. In the API, use `GET` and `PATCH /api/domains/{domain}/proxy`.
Settings are revisioned and delivered as signed artifacts.

OpenResty strips hop-by-hop input and controls `Host`, SNI, and forwarded
headers. It bounds request and response buffering, temporary storage, and origin
connections. See [Cache and purge](cache.md) for cache admission and stale
behavior.

### Read the visitor's address at your origin {#visitor-address}

Read the visitor's address from `X-Forwarded-For` or `Forwarded`. The edge writes both itself.

Other proxies use other names for the same thing, such as `X-Real-IP`. The edge never sends those, and it removes them
when a client does, because an origin that trusts one would believe any address the client writes. For example, a client
sends `X-Real-IP: 10.0.0.1` to look like an internal machine. Your origin receives the request without that header and
with the client's real address in `X-Forwarded-For`.

Removed from every request: `X-Real-IP`, `X-Client-IP`, `Client-IP`, `X-Cluster-Client-IP`, `X-Original-Forwarded-For`,
`X-Originating-IP`, `True-Client-IP`, `CF-Connecting-IP`, `CF-Connecting-IPv6`, and `Fastly-Client-IP`, and the edge's own
[public headers](../reference/platform-settings.md#public-response-headers) such as `cdnf-ray`. Firewall and request
rules can still match on what the client sent. If your application expects one of these names with a fixed value, a
[request header rule](request-rules.md) can set it, except `X-Real-IP`, which is protected.

If your domain sits behind another proxy of your own, that proxy must send the visitor in `X-Forwarded-For`, and you list
its networks as trusted proxies.

The cells serve HTTP/1.1 and HTTP/2 over TCP, and HTTP/3 only on a host where an
operator turned it on ([HTTP/3](../operations/edge-host-network.md#http3)). An
`Alt-Svc` header from the origin is removed before the response is cached or sent
on: it advertises the origin's own protocols, and a visitor that believed it would
spend a failed QUIC attempt on every request for the advertised lifetime. A host
that serves HTTP/3 adds its own. Set `Alt-Svc` with a
[response header rule](request-rules.md) if you front the edge with something that
does answer on UDP.

## Pages the edge writes itself

When the edge refuses a request or cannot complete it, it answers with one small neutral page instead of the web
server's built-in one. For example, a visitor whom a firewall rule blocks sees the hostname, `403`, **Access
denied**, one or two short sentences, and a strip at the bottom of the page:

| In the strip | Example | Use |
| --- | --- | --- |
| Your IP address | `203.0.113.42` | The address your rules and logs see. Behind a [trusted proxy](security.md) it is the address that proxy forwards |
| Time | `2026-12-31 14:05:22 UTC` | When the edge answered |
| Reference | 32 letters and digits | Search the request logs for it |

A visitor who writes to you can copy these three values, and you find the request at once. The page uses the system
font, adapts to a light or dark browser setting and to a phone, and loads nothing from outside. It names no product,
project, vendor or runtime, and the `Server` header is never sent. The browser check looks the same, with the
heading **Please be patient** and a progress bar.

| Situation | Status |
| --- | --- |
| A firewall rule or the managed firewall blocks the request | 403 |
| The method is not allowed, or the request is malformed or too large | 405, 400, 413 |
| Nothing is served at the host name | 421 |
| Too many requests | 429, with `Retry-After` |
| The origin refused the connection, could not be resolved, or failed TLS verification | 502 |
| The origin did not answer in time | 504 |
| The origin has no capacity left, or its circuit is open | 503, with `Retry-After` |

### Show the pages in the language of a country

For example, a visitor from Germany reads **Zugriff verweigert** instead of **Access denied**, and a visitor from Saudi Arabia
reads the page in Arabic, from right to left.

The pages are in English until somebody chooses otherwise:

| Who | Where | Choices |
| --- | --- | --- |
| Administrator, for every domain that inherits | **Platform settings → Proxy defaults → Error pages in the visitor's language by default** | Off (English) at first |
| Anyone who can edit the domain | The domain, **Proxy defaults → Language of error pages** | **Inherit the platform default**, **English**, or **Language of the visitor's country** |

In the API, send `page_language` with `inherit`, `english`, or `country` in `PATCH /api/domains/{domain}/proxy`. The choice
applies to the browser check too.

- The country comes from the visitor's address, so a VPN can change it, and a traveler reads the language of the country
  they are in. In a country with several of these languages, such as Switzerland, Canada, or India, the browser's own language decides
  among them.
- Every country has a language. Where the country's own language is not in the list, visitors get another language that is
  widely used there, such as English, French, or Russian. An address without a known country gets English.
- Languages: Albanian, Amharic, Arabic, Armenian, Azerbaijani, Bengali, Bosnian, Bulgarian, Burmese, Chinese (simplified and
  traditional), Croatian, Czech, Danish, Dutch, English, Estonian, Filipino, Finnish, French, Georgian, German, Greek, Hebrew,
  Hindi, Hungarian, Icelandic, Indonesian, Italian, Japanese, Kazakh, Khmer, Korean, Lao, Latvian, Lithuanian, Macedonian,
  Malay, Mongolian, Nepali, Norwegian, Persian, Polish, Portuguese, Romanian, Russian, Serbian, Sinhala, Slovak, Slovenian,
  Spanish, Swahili, Swedish, Thai, Turkish, Ukrainian, Urdu, Uzbek, and Vietnamese.
- A less common status, such as `405` or `413`, shows a general sentence in the visitor's language. The status number
  stays the same.
- The JSON answer for programs is always in English. A page your origin writes is never translated.
- Every edge needs release 2.12.0. An older edge keeps showing its English page.

To check it, open a blocked address from that country and look for the `Content-Language` response header.

### Who gets which answer

A browser (a request whose `Accept` lists `text/html`) gets the page. Any other client gets a short JSON body with
the same status, a message and the reference, without the address. A `HEAD` request gets the status and headers without a body. These
responses are never cached and never expose an edge or origin address, a version, a rule or the topology. The reference is
the request identifier: it equals the `ray` public header and the `request_id` in the logs.

A response your origin writes itself, including its own error page, passes through unchanged. A stale cached copy is
still served when the origin fails inside the stale window.

The browser challenge uses a neutral cookie (`_chk`) and verification path (`/.chk/verify`). A challenge page that a
visitor loaded before the rename still verifies through the previous path, and a token issued before it still
passes, so a challenge in flight survives an upgrade.

## Deploy and roll back

Every origin or proxy change raises the domain revision and queues an edge
update. Read `/deployment` and `/revisions` under the domain to follow it.
`/revisions` returns only the revision number, status, checksum, creation time,
and a short summary (hostname count, TLS mode, pools). It never returns the stored
snapshot or certificate keys.

<DocTabs :labels="['Domain panel', 'API']">
<template #tab-1>

Choose **Rollback proxy revision**, pick a retained validated revision, and
confirm. The action shows only when an earlier validated revision exists.

</template>
<template #tab-2>

```sh
curl -X POST "$CDNF_URL/api/domains/$DOMAIN_ID/rollback" \
  -H "Authorization: Bearer $CDNF_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"revision": 7}'
```

</template>
</DocTabs>

Rollback creates a new, higher revision. It restores only customer-owned fields:
proxied records and origins, proxy defaults, cache, security settings and rules,
WAF level, TLS mode, and each record's choice of origin pools. Platform policy is
never copied back. Every restored value is validated again against current rules.

A revision that served a record from its own origin clears the record's choice of
pools. A revision that served it from pools chooses the same pools, countries,
continents, and visitor affinity again. The pools keep their current origins,
weights, and health check: rollback never changes a pool. A fallback pool that had
no enabled origin in that revision, and that no country or continent named, is
not chosen again.

**If it is refused:** the whole rollback is refused and nothing changes when:

- a restored value no longer passes (for example, an origin address that policy
  now blocks),
- a DNS-only A, AAAA, or CNAME record now uses a proxied hostname (MX, TXT, and
  other types may share the name),
- the revision used origin pools, and one of them was deleted or origin load
  balancing is now off, or
- a custom certificate is gone.

WAF exclusions are not restored. If a deployment fails, the previous valid edge
revision stays active.
