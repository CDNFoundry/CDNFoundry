---
title: How CDNFoundry works
description: The whole system in plain words, with one visitor request and one change followed from start to end, and where each part is explained.
keywords: how CDNFoundry works, private CDN workflow, desired state reconciliation, CDN request flow
---

# How CDNFoundry works

CDNFoundry is a CDN that you run on your own servers. It answers DNS for your
domains, receives your visitors' web requests close to them, keeps copies of
files so your web server does less work, and handles HTTPS certificates.

The problem it solves, with an example: your web server is in Frankfurt and a
visitor in Singapore asks for `photo.jpg`. Without a CDN every visitor makes the
long trip to Frankfurt. With edge servers in Singapore, the first visitor's copy
is kept there, and the next visitor gets it from nearby.

You need it if you want this on your own servers and network. A small site with
all its visitors near its web server may not need a CDN at all. See
[CDN fundamentals](cdn-fundamentals.md) if the words are new.

## The parts

| Part | What it does, in plain words | More |
| --- | --- | --- |
| **Control** | The web panels and the API. It stores what you asked for in PostgreSQL and sends it out. Visitors never talk to it | [Architecture](../architecture/index.md) |
| **DNS** | Servers that answer "what is the address of `www.example.com`?" | [Domains and DNS](domains-and-dns.md) |
| **Edge host** | A server that receives visitors' requests. It runs a few small web servers called **cells** | [Edges, pools, and cells](edges-and-cells.md) |
| **Origin** | Your own web server, where the files come from | [Proxy and origins](../guides/proxy-and-origins.md) |
| **Telemetry** | Records of what happened: logs, counts, and dashboards | [Analytics](../guides/analytics.md) |

One host can have more than one of these jobs. The **Fleet** tool installs them
on your servers, deploys releases, and takes backups. See
[What is in CDNFoundry](../getting-started/whats-in-the-box.md).

The rule that holds everywhere: **DNS and visitor traffic never wait for
control.** If control is down, you cannot change anything, but the DNS and edge
servers keep serving what they already have.

## One request, from start to end

A visitor in Singapore asks for `https://www.example.com/photo.jpg`. You have two
edge hosts in Singapore, `sin-1` and `sin-2`.

```mermaid steps
sequenceDiagram
    accTitle: One visitor request
    accDescr: A resolver asks a DNS server for the hostname and gets one edge address. The browser connects to that edge host, which runs security checks and looks in its cache. On a miss it fetches the file from the origin, returns it, and sends a record to telemetry.
    participant V as Visitor
    participant D as DNS server
    participant E as Edge host sin-1
    participant O as Your origin
    participant T as Telemetry
    V->>D: Where is www.example.com? (through the visitor's resolver)
    D-->>V: The address of sin-1
    V->>E: HTTPS request for /photo.jpg
    E->>E: Security checks, limits, request rules, cache lookup
    E->>O: Miss: fetch /photo.jpg
    O-->>E: The photo
    E-->>V: The photo
    E-->>T: A record of the request, after serving it
```

Code path: `core/app/Support/EdgeRoutingCompiler.php` (the DNS answer), `edge-gateway/` (routing to a cell), and `docker/openresty/runtime.lua` (the cell).

1. **DNS picks an edge host.** Each host has its own public address. The DNS
   server answers with one of them: a host in the visitor's country, else on the
   visitor's continent, else any. With two hosts in Singapore, each visitor's
   network gets one of the two, and keeps getting the same one. See
   [pool routing](../architecture/data-flows.md#pool-routing). A pool can instead
   share one address between hosts with [Simple Anycast](../operations/simple-anycast.md).
2. **The host picks a cell.** The [edge gateway](../operations/gateway-ingress.md)
   reads the hostname and passes the connection on. In
   [host network mode](../operations/edge-host-network.md) the cell receives it
   directly, and can also offer [HTTP/3](../operations/edge-host-network.md#http3).
3. **The cell checks the request.** Security rules and limits come first, then
   your [request rules](../guides/request-rules.md).
4. **The cell looks in its cache.** A stored copy that is still fresh is returned
   at once. Otherwise the cell asks your origin.
5. **The hosts of one location can share their copies.** With
   [one cache per PoP](../operations/peer-cache.md) on, `sin-1` asks `sin-2`
   when `sin-2` is the host that keeps this file, so your origin sends it once.
6. **The host records the request** after it has answered.

What the visitor sees when a part fails:

- **The origin is down:** a stored copy may still be served, under your
  [stale settings](../guides/cache.md#cache-settings). Other requests get an
  error page. [Origin health](../guides/proxy-and-origins.md#how-long-an-origin-has-been-down)
  shows since when.
- **`sin-1` stops:** visitors sent to it get errors until DNS stops giving out
  its address and their cached answer expires. See
  [when DNS removes a host](../operations/pool-service-endpoints.md#publication-and-fallback).
  Two other hosts must see it fail before that happens by itself, so in a small
  fleet you drain it.
- **Control is down:** nothing changes for the visitor.

## One change, from start to end

You move your site's web server, so you change the origin of `www.example.com`
from `192.0.2.10` to `192.0.2.20`.

1. You save the change in the panel or send it to the API.
2. Control checks your permission and the new address, then writes it to
   PostgreSQL with a new number, the **revision**. This stored wish is the
   **desired state**.
3. You get an **operation** back at once. It means "recorded", not "live".
4. A background worker builds a signed file for the edge hosts. A DNS change is
   written to a hidden DNS primary, and the DNS servers copy it from there.
5. Each edge host fetches its file over a connection it opens itself, checks the
   signature, and switches to it in one step.
6. Each host reports back, and the operation shows **Succeeded**.

```mermaid
flowchart LR
    accTitle: One change
    accDescr: A saved change is written to PostgreSQL. A worker builds signed edge files and writes DNS zones to a hidden primary. Edge hosts pull their files and DNS nodes pull zones, and both report back.
    U(["Panel or API"]):::outside --> C["Control"]
    C --> DB[("PostgreSQL: desired state")]:::store
    C --> W["Worker"]
    W -->|"signed files"| E["Edge hosts pull, check, switch"]
    W -->|"zones"| P["Hidden DNS primary"]
    N["DNS servers"] -->|"pull"| P
    E -->|"report back"| C
```

Code path: `core/app/Jobs/ReconcileEdgeDomain.php`, `core/app/Jobs/ReconcileDnsZone.php`, and `edge-agent/`.

If anything in steps 4 to 6 fails, the previous origin stays in use and the
operation shows the failure. To follow each state, read
[Desired state](desired-state.md) and [Revisions and operations](revisions-and-operations.md).

::: warning Acknowledgement has a scope
A report from a host shows that it switched to the change. It does not prove that
your registrar settings are right, that resolvers have dropped old answers, or
that the new origin works. Test the public path after a change.
:::

## Larger fleets

Each of these is optional. A small fleet uses none of them.

| You want | What it is | Read |
| --- | --- | --- |
| Several edge hosts in a location | Each is enrolled on its own and has its own address. DNS splits the visitors | [Add a node](../operations/node-changes.md) |
| Your origin to send a file once per location | The hosts of a location share their cache over their private network | [One cache per PoP](../operations/peer-cache.md) |
| Your origin to send a file once per region, or once in all | A few chosen edge hosts fetch for the others | [Regional cache tier](../operations/cache-tier.md) |
| Servers in places with no private network between them | Fleet connects those that must talk, with an encrypted tunnel (WireGuard, UDP 51830) | [How nodes connect](../operations/node-connections.md) |
| Less load on control from many edge hosts | A **hub** relays the list of changes to the hosts near it | [Regional hubs](../architecture/regional-hubs.md) |
| A place to keep that list outside PostgreSQL | A private **object store**. It does not hold your visitors' files | [The object store](../operations/object-store.md) |
| The control database to survive the loss of a server | A second copy, promoted by hand or automatically | [HA](../operations/control-plane-high-availability.md), [automatic failover](../operations/database-failover.md) |
| Faster panels and API | Octane mode | [Octane mode](../operations/octane.md) |

## Watching the system

| You ask | Where it is kept | You look in |
| --- | --- | --- |
| What did visitors request? | ClickHouse, sent there by Vector | The panels' analytics and [request logs](../guides/logs.md) |
| What did the services report? | Loki | [Operational logging](../operations/operational-logging.md) |
| Are the servers healthy? | Prometheus, with alerts through Alertmanager | [Monitoring](../operations/monitoring.md) and [Grafana](../handbook/grafana.md) |

If telemetry fails, DNS and the websites keep serving. Some records are lost,
and analytics pages say the data is unavailable.

## Failure behavior

| Failure | What continues | What pauses or degrades |
| --- | --- | --- |
| Control unavailable | Active DNS and websites | Panels, API changes, and new rollouts |
| PostgreSQL or Valkey unavailable | Active DNS and websites | Management, unless [failover](../operations/database-failover.md) takes over |
| One DNS server unavailable | The other DNS servers | Redundancy |
| A change that fails its checks | The previous version | The new revision stays failed or pending |
| Origin unavailable | Stored copies that may still be served | Cache misses and uncacheable requests |
| Certificate renewal fails | The current certificate, until it expires | The next certificate |
| ClickHouse or Vector unavailable | DNS and websites | Analytics |
| One edge host unavailable | The other hosts | Visitors with the old DNS answer, until it expires |

Control also refuses a change that would leave your sites with nothing to serve
them, such as draining the last edge host. See
[protection from mistakes](../operations/safeguards.md).

## Who does what

- **Administrators** run the platform: DNS identity, edge hosts, pools, users,
  settings, backups. See the [Admin handbook](../handbook/admin/index.md).
- **Domain users** manage only the domains assigned to them. See the
  [Domain User handbook](../handbook/domain-user/index.md).
- **API clients** follow the same permissions as the panels. See the
  [API conventions](../reference/api/index.md).
- **Edge hosts** fetch their own configuration and receive only the domains and
  certificates their cells serve.

Next, read [Using CDNFoundry](../getting-started/using-cdnfoundry.md) or follow
the [data flows](../architecture/data-flows.md) step by step.
