---
title: Domain tabs
description: The tabs of a domain page in the domain panel. DNS records, Firewall, Rules, Security events, Scripts, History, Log push, and WAF exclusions.
pageClass: cdnf-wide
---

# Domain tabs

**Where:** **Domains**, open a domain, then a tab under the page title.
**Who:** every user assigned to the domain, and administrators.

For example, to block a path you use **Firewall**, and to send `/old-page` to `/new-page` you use **Rules**.

The tabs that do not fit your screen are in the **More** menu at the end of the row.

Each tab has its own address, so you can bookmark or share it:
`/app/domains/<number>?relation=<key>`. The keys are listed with each tab.
Before the nameservers are verified, only **DNS records** and **History** are
shown.

| Tab | Key | Shown | Holds |
| --- | --- | --- | --- |
| [DNS records](#dns-records) | `dns` | Always | Records, proxy, origins, health checks, Geo-DNS |
| [Firewall](#firewall) | `firewall` | Verified domains | Firewall rules and named IP lists |
| [Rules](#rules) | `rules` | Verified domains | Redirects, URL rewrites, header rules, cache rules |
| [Security events](#security-events) | `events` | Verified domains | Requests the protections acted on |
| [Scripts](#scripts) | `scripts` | Once client-side security is set up | Resources browsers report loading |
| [History](#history) | `history` | Always | Every change to the domain, by whom |
| [Log push](#log-push) | `log-push` | When the platform allows log push, or the domain already has a destination | Destinations for this domain's logs |
| [WAF exclusions](#waf-exclusions) | `exclusions` | Only while old exclusions remain | Exclusions saved before they were retired |

Administrators also see a **Users** tab. See the
[Admin handbook](../admin/domains.md#assign-users-to-a-domain).

## DNS records

<Screenshot name="app-dns-records" alt="The DNS records tab of a test domain, listing records with their type, name, value, TTL, proxy status, and origin health." caption="DNS records. A proxied record shows its origin's health." />

| Column | What it shows |
| --- | --- |
| **Type**, **Name**, **Content** | The record. Names are shown relative to the domain |
| **TTL** | Seconds resolvers may cache the answer |
| **Proxy status** | The record's mode. *DNS only*: the platform answers with your value. *Proxied*: the platform answers with its edges, which forward HTTP traffic to your origin. *Geo-DNS*: the answer depends on the visitor's country or continent |
| **Origin** | The latest health result for a proxied record's origin |
| **DNS route** | Hidden by default. For a proxied record, what the platform publishes: managed A and AAAA answers at the apex, or a CNAME to the service pool for a subdomain. *Waiting for service-pool placement* until the domain is placed |

**Add a record:** choose **Add record**, pick the type, fill in the name and
value, and choose **Create**. Set **Mode** to *Proxied* on an A, AAAA, or CNAME
record and give the **Origin server**, or to *Geo-DNS* to answer by location.
Both modes are offered only once the nameservers are verified.

**Save a proxied HTTPS origin:** **Verify origin TLS** is on for a new origin. After **Create**, the form says
*Testing the certificate of your server from an edge* and saves by itself when the test passes. If the certificate
has a problem, the form stays open and names it under the switch. What each message means:
[Verify the origin certificate](../../guides/proxy-and-origins.md#verify-the-origin-certificate).

**Key exchange** of an HTTPS origin stays on **Automatic** for almost every server. What it does and when to choose
**Classic only**: [Key exchange of an origin](../../guides/proxy-and-origins.md#origin-key-exchange).

**Find origins that are not verified:** open the filter above the list and choose **Origin certificate not
verified**. The number beside it counts the records whose origin or backup uses HTTPS without verification.

**Add a wildcard record:** when an administrator has turned wildcard records on,
give the name `*`, or `*.shop` for the names below `shop`. It answers every such
name that has no record of its own, and its **Mode** is *DNS only*, *Geo-DNS*, or
*Proxied*. A proxied wildcard serves one label, so `anna.example.com` but not
`a.anna.example.com`; the form says so under **Name**. A **Host header** equal to the
record name, such as `*.example.com`, sends the origin the name the visitor asked for.
While the setting is off, the form refuses the name; a wildcard record you already have
keeps answering and can be deleted. Rules:
[Wildcard records](../../reference/dns-records.md#wildcard-records).

<Screenshot name="app-dns-record-form" alt="The Add record sheet with fields for type, name, value, TTL, and proxy status." caption="Add record. The fields change with the record type and the proxy status." />

Each row's menu holds **Test origin**, **Test backup**, **Origin health**,
**Preview** (for Geo-DNS answers), and **Delete**. **Origin health** also shows
how long a failing origin has been down, its recent down times, and, after a test
of an HTTPS origin, whether its **Certificate** passes verification. See
[How long an origin has been down](../../guides/proxy-and-origins.md#how-long-an-origin-has-been-down).

After you save, the **Latest change** card on the Overview counts DNS targets
as they take the new zone. A new proxied hostname also gets a certificate,
shown in the **TLS** card. Procedures: [DNS](../../guides/dns.md),
[Proxy and origins](../../guides/proxy-and-origins.md), and
[Geo-DNS](../../guides/geo-dns.md).

## Origin pools

A pool is a load balancer (LB) for your origins: it spreads the requests of a hostname over several of them.

**Where:** a domain, then **Origin pools (LB)**. **Who:** users of the domain. The tab
shows while **Platform settings → Origin pools (LB)** is on, or while the
domain still has a pool.

<Screenshot name="app-origin-pools" alt="The Origin pools (LB) tab with one pool of two weighted origins, in the seeded test stack." caption="Origin pools. The numbers after the origins are their weights." />

| Column | What it shows |
| --- | --- |
| **Pool** | The pool's name |
| **Origins** | Each origin with its weight, and **(disabled)** when it receives nothing |
| **Used by** | The proxied records that use the pool |
| **Changed** | When the pool was last saved |

1. Choose **Add pool**, give a **Name**, and add the origins.
2. Optionally set **Steering** and **Health check**, then **Add pool**. **Verify the
   certificate** is on for a new origin, and the certificates are tested before the
   pool is saved, as for a record.
3. On **DNS records**, open a proxied record's menu, choose **Load balancing**,
   and choose the **Default pool**. **Load balancing** shows on a proxied record
   when the domain has a pool, or while the record still uses one.
4. The change is live when **Latest change** says so.

**Edit** shows only while pools are offered. **Delete** is refused while a record
uses the pool. How the edges choose: [Origin pools](../../guides/proxy-and-origins.md#origin-pools).

## Firewall

<Screenshot name="app-firewall-rules" alt="The Firewall tab with firewall rules and, below them, named IP lists, in the seeded test stack." caption="Firewall. Rules run in order; IP lists are named sets the rules refer to." />

The tab has two tables. **Firewall rules** match requests by typed fields
(path, country, ASN, IP list, header, and more) and block, challenge, log, or
allow them, with optional rate limits. **IP lists** are named sets of addresses
and networks that rules use. The number on the tab is how many firewall rules
the domain has. **Presets** write rules for common needs: probes for secret
files, private pages, countries, sign-in and request limits, user agents, and
hotlinks ([what each one writes](../../guides/security.md#presets)). A block or challenge rule shows a
**Mode** field: **Shadow** records the requests the rule would block or
challenge and changes no response, and **Enforce** (the default) acts. The
**State** column shows which one applies without opening the rule: *Enforcing*,
*Shadow* ("Records only"), *Enabled* for a log, allow, or skip rule, which never
stops a request and so has no **Mode**, and *Ended* or *Disabled*. Visitors
a challenge rule reaches see the browser check page described in
[Challenge](../../guides/security.md#challenge). Procedure:
[Firewall rules](../../guides/security.md#firewall-rules).

A rule takes effect on the edges after the deployment shown in **Latest
change**. Check its effect on the **Security events** tab.

## Rules

<Screenshot name="app-request-rules" alt="The Rules tab with Redirects selected, listing ordered redirect rules with their action and state." caption="Rules. The buttons above the table switch between redirects, rewrites, headers, and cache rules." />

The edges apply these rules before your origin sees a request. The buttons above
the table switch between **Redirects**, URL rewrites, header rules, and cache
rules. Rules run in their listed order: use **Move up** and **Move down** to
change it. **Presets** add common rules, such as HTTP to HTTPS or longer caching
for static files. Procedure: [Request rules](../../guides/request-rules.md).

## Security events

<Screenshot name="app-security-events" alt="The Security events tab listing mitigated requests with time, action, rule, path, country, ASN, and request ID." caption="Security events. Each row is a request a protection acted on." />

Each row is one request that a firewall rule, the WAF, a limit, or another
protection acted on, with the **Time**, **Action**, **Rule**, **Path**,
**Country**, **ASN**, and **Request ID**. Filter by action, rule, path,
country, ASN, or user agent.

- **Trace** on a row shows the whole request.
- **Create exception** lets a request like this one through next time.
- **Create rule** starts a firewall rule from the row's values.
- **Attack episodes** and **Possible false positives** group the events.

Events come from the analytics store. If it is unavailable, the tab says so and
the rest of the page keeps working. Procedure:
[Security events](../../guides/security.md#security-events).

## Scripts

Shown once you set up **Client-side** on the **Protection** card. It lists the
scripts and connections your visitors' browsers report, marks the ones seen for
the first time, and lets you acknowledge the ones you reviewed. That is a note only: it allows and blocks nothing. Procedure:
[Client-side security](../../guides/security.md#client-side-security).

## History

<Screenshot name="app-history" alt="The History tab listing events with when, by whom, event name, and detail." caption="History. Filter by source to tell your own changes from automatic ones." />

Every change to the domain, with **When**, **By**, **Event**, and **Detail**,
including automatic changes such as security-state changes and nameserver
checks. Filter by **Source** to separate people from the platform.

## Log push

Shown when the platform allows domain users to push logs, or when the domain
already has a destination. **Add destination** sends this domain's request logs
to your own HTTPS endpoint or storage bucket, and, when the administrator allows it, as
[OpenTelemetry logs](../../guides/log-push.md#opentelemetry-logs); **Send test** checks it. The **Status** column
reads *Rows missed* or *Rows rejected* for a day after rows were lost. Procedure:
[Log push](../../guides/log-push.md).

## WAF exclusions

Shown only while the domain still has exclusions saved before exclusions were
retired. They have no effect: the edge ignores them. Delete them, and use the
**Observe** protection level for a false positive. See
[Managed WAF](../../guides/managed-waf.md).
