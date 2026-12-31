---
title: Optional features
description: Every optional feature of the platform and of a domain, with its default, what it needs, what it costs, and why it starts on or off.
---

# Optional features

Some features are on from the start and others wait for you. This page lists all of them and says why.

For example, **Wildcard records** starts on in a new installation: nothing changes until somebody adds a record such as
`*.example.com`. **Require two-factor sign-in for administrators** starts off: it would lock out an administrator who has
no second factor yet.

The admin panel shows the same list, with the present state of each platform feature, at **Settings → Optional features**. See [the handbook](../handbook/admin/settings.md#optional-features).

## How a default is chosen

| The feature | Starts |
| --- | --- |
| Only reads, or does nothing until somebody uses it | On |
| Acts by itself, but has no real drawback | On |
| Can stop a real visitor, or lock somebody out | Off |
| Has terms you must accept | Off |
| Costs noticeable CPU, memory, or disk, or helps only a large fleet | Off |

A platform switch that starts on only *offers* a feature. For example, **Verify crawlers** keeps the crawler lists ready, but
no crawler passes a challenge until a domain chooses **Verified crawlers**.

Six switches start on and act by themselves: **Un-verify domains whose nameservers changed**, **Send public response
headers**, **Show serving PoP location**, **API tokens may run dangerous actions**, **Proxy enabled by default**, and **Redirect
HTTP to HTTPS**. The table gives the reason for each. If you serve clients that speak only plain HTTP, turn the redirect off
in **Platform settings → Proxy defaults** or on the domain.

Some features that start on contact a server outside your platform: the crawler lists, the Tor relay list, a lookup somebody
asks for, and a notification channel or log destination somebody adds. If your control node has no Internet access, turn these off in **Platform
settings**. Nothing else depends on them.

An upgrade never turns a feature on. It keeps every stored choice and adds each new switch turned off, also where a new installation starts with it on. [Which feature works during the upgrade](../deployment/upgrade.md#compatibility-2-12-0) lists what an edge of the older release does with each one.

The column **Effect** says what the feature can do while it is on: *Passive* only reads or reports, *Changes requests* can change what a visitor gets, *Contacts outside* talks to a server that is not yours, and *Changes operations* changes how the platform runs itself.

## For the whole platform

Set in **Platform settings**. Fields, limits, and API names are in the [platform settings reference](platform-settings.md).

| Feature | Effect | Default | Needs | Cost | Why this default |
| --- | --- | --- | --- | --- | --- |
| Request logs are available | Passive | On | ClickHouse | Reads stored events, within the analytics budget | Read-only, and the events are stored either way. |
| Investigate is available | Passive | On | ClickHouse | Reads stored events, limited per user | Read-only, each user sees only their domains, and the events are stored either way. |
| Outside domain lookups | Contacts outside | On | Outbound DNS and HTTPS from the control node | A few lookups a minute | It asks only when a user presses the button for one domain name, and says where the name goes. |
| Internet Intelligence is available | Changes operations | On | Edges with an origin check worker | A few probes from up to six edges for each target | It measures only addresses an administrator names. |
| Read public routing and registry data | Contacts outside | On | Outbound HTTPS from the control node | At most 500 questions a day unless changed | It asks only about what an administrator watches or searches. |
| Un-verify domains whose nameservers changed | Changes operations | On | Outbound DNS from the control node | One DNS lookup per domain and interval | A domain that moved away must not keep serving. It pauses when many domains seem to move at once. |
| Proxy enabled by default | Changes requests | On | Edges | Traffic passes the edges | Proxying is what a proxied record asks for. |
| Redirect HTTP to HTTPS | Changes requests | On | A valid certificate | None | It keeps visitors off plain HTTP, and starts only once the hostname has a valid certificate. A domain can turn it off. |
| Diagnostic response headers by default | Changes requests | Off | Edges | One response header | It tells every visitor how the origin answered. |
| Error pages in the visitor's language by default | Changes requests | Off | The country of the visitor | None | English is safe for every site. A site for one country or many can turn it on, here or on the domain. |
| Send public response headers | Changes requests | On | Edges | A few response headers | Support needs the request ID and cache status, and they hold no private detail. |
| Show serving PoP location | Changes requests | On | Edges with a location | One response header | Support sees at once which country answered. It names no host and no address. |
| Monitor origins actively | Changes operations | On | Edge agents | A few probes a minute for each origin that asks | Only an origin whose record has a health check is checked. |
| Allow manual tests while monitoring is off | Changes operations | On | Edge agents | One probe per test | A person starts each test, and one origin gets at most one every 30 seconds. |
| Offer origin pools (LB) | Changes requests | On | Edges of this release | More health data on the edges | Nothing changes until somebody creates a pool and gives it to a record. |
| Wildcard records | Changes requests | On | DNS nodes of this release | None | Nothing changes until somebody adds a record that starts with *. |
| Verify crawlers | Changes requests | On | Outbound HTTPS from the control node | One small download every six hours | It only keeps the address lists ready. Each domain chooses whether a verified crawler may pass a challenge. |
| Offer virtual patches | Changes requests | On | Managed WAF on the edges | A few more checks per request | Each domain chooses, and a patch only records requests: blocking is not offered yet. |
| Tor exit relays (Tor Project, CC0) | Contacts outside | On | Outbound HTTPS from the control node | One small download every six hours | A small list in the public domain. It is a label in Investigate and stops nobody. |
| Spamhaus DROP (hijacked and criminal networks) | Contacts outside | Off | Outbound HTTPS from the control node | One small download a day | The list has terms of its own, so you accept them by turning it on. |
| Phishing.Database (phishing domains and links, MIT) | Contacts outside | Off | Outbound HTTPS from the control node | 15 MB a day and 450,000 rows in the control database | It is large, and contacts an outside service. |
| Let domains act on listed networks | Changes requests | Off | The Spamhaus DROP list | One lookup per request on domains that use it | It lets a domain block visitors by a list others maintain. |
| Domain users can add notification channels | Contacts outside | On | Outbound HTTPS from the control node | One message per event | Nothing is sent until a user adds a channel, and only events of that user's domains. |
| Domain users can push logs to their own endpoint | Contacts outside | On | The log pusher | Reads and sends every chosen log row | Nothing is sent until a user adds a destination, and only the logs of that user's domains. |
| Domain users can add OpenTelemetry destinations | Contacts outside | On | Log push for domain users | As log push | One more destination type. Nothing is sent until a user adds one. |
| Require two-factor sign-in for administrators | Changes operations | Off | An authenticator app for every administrator | None | It would lock out an administrator who has not set it up. Turn it on once you have. |
| Ask again before dangerous actions | Changes operations | Off | Nothing | None | It adds a password step to daily work. |
| API tokens may run dangerous actions | Changes operations | On | Nothing | None | Automation of earlier releases depends on it. |
| Copy audit entries to the operational logs | Changes operations | On | A log path you keep | One log line per change | A copy outside the database shows later changes to the trail. It holds no addresses and no details. |
| Use ACME renewal information | Changes operations | On | An authority that offers it | One question per certificate | It renews in time when an authority must revoke early. Without an answer, your renewal window applies. |
| Seal certificate keys once per certificate | Changes operations | Off | Edges of this release | Less work with many edges | One key then opens every certificate on every edge, so a stolen host reveals more. |
| Publish placement to the change log | Changes operations | Off | Hosts that follow the change log | More change log entries | Only an edge that follows the change log reads it. |
| Acknowledge by change log sequence | Changes operations | Off | Hosts that follow the change log | Fewer writes with many edges | It changes how a deployment is counted as finished. |
| Write full snapshots | Changes operations | Off | The change log | One signed list every six hours | Useful with many edges, and disk space without them. |
| Remove old change log entries | Changes operations | Off | Full snapshots | Frees disk space | It removes entries, so it needs a decision. |
| Deliver purges on the log | Changes operations | Off | Edges with purge markers | Fewer tasks with many edges | It changes how a purge reaches the edges. |

## For each domain

Set on the domain's page by its users or by an administrator. Where a feature needs a switch on the platform, the domain shows it only while that switch is on. See [Security](../guides/security.md), [Cache](../guides/cache.md), and [Proxy and origins](../guides/proxy-and-origins.md).

| Feature | Effect | Default | Needs | Cost | Why this default |
| --- | --- | --- | --- | --- | --- |
| Cache | Changes requests | On | A proxied record | Disk on the edges | It is what a CDN is for, and it follows the origin's own cache headers. |
| Traffic limits | Changes requests | On, Standard profile | A proxied record | Counters in memory | Without limits one client can use up an edge. |
| Firewall (WAF) | Changes requests | Off | A pool that can run it | CPU on every inspected request | It can block a real visitor. Start with Observe. |
| Firewall rules | Changes requests | No rules | A proxied record | A few checks per request | Only you know what to stop. |
| Upload scanning | Changes requests | Off | The scanner on the edges | Memory and CPU on the edges | It delays uploads and can refuse a file. |
| Security alert | Passive | Off | A notification channel | One count per period | Only you know how many is too many. |
| Credential check | Changes requests | Off | The addresses of your sign-in pages | Reads the body of sign-in requests | It reads passwords in passing, so you decide. |
| Sensitive data | Passive | Off | What to look for | CPU on every inspected response | It reads your responses and costs CPU. |
| AI protection | Changes requests | Off | The addresses of your endpoints | Reads the body of those requests | It reads what your visitors write. |
| Verified crawlers | Changes requests | Off | Verify crawlers on the platform | One lookup per request | It lets a client skip a challenge. |
| Listed networks | Changes requests | Off | Listed networks on the platform | One lookup per request | It can stop a real visitor. |
| Virtual patches | Changes requests | Off | Virtual patches on the platform | A few checks per request | A patch can block a request. |
| API schema | Changes requests | Off | An OpenAPI file | Checks on API requests | It needs your API description. |
| JWT validation | Changes requests | Off | Your public keys | One signature check per request | It needs your keys. |
| Client-side | Changes requests | Off | A proxied record | One header and small reports | It adds a header, and browsers send reports. |
| Platform reputation | Passive | Off | Other domains that take part | A little storage | It gives the platform the addresses that attacked your domain. |
| Origin shield | Changes requests | Off | A regional cache tier | Traffic between regions | It adds a hop between the visitor and the origin. |
| Under attack mode | Changes requests | Off | A proxied record | None | It slows down every visitor. |

## Set when you install or run the servers

HTTP/3, the shared cache of a PoP, the regional cache tier, the packet filter, the upload scanner, and database failover are choices of the installation, not of the panel. All start off. See [Fleet](../operations/fleet-web.md) or, without Fleet, [Manual Compose: optional features](../deployment/manual/optional-features.md). The assistant is off until you add a provider: see [Assistant provider](platform-settings.md#assistant-provider).
