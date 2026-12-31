---
title: Optional features
description: Every optional feature of the platform and of a domain, with its default, what it needs, what it costs, and why it starts on or off.
---

# Optional features

Some features are on from the start and others wait for you. This page lists all of them and says why.

For example, **Investigate is available** starts on in a new installation: it only reads events that are stored anyway. **Verify crawlers** starts off: a verified crawler can pass a challenge, so an administrator decides.

The admin panel shows the same list, with the present state of each platform feature, at **Settings → Optional features**. See [the handbook](../handbook/admin/settings.md#optional-features).

## How a default is chosen

| The feature | Starts |
| --- | --- |
| Only reads, costs next to nothing, and changes no request | On |
| Changes what a visitor gets, or can let one skip a check | Off |
| Sends data to, or fetches it from, someone else's server | Off |
| Costs noticeable CPU, memory, or disk | Off |

Four switches start on although they do more than read, because the platform would not do its job without them: **Un-verify domains whose nameservers changed**, **Send public response headers**, **API tokens may run dangerous actions**, and **Proxy enabled by default**. The table gives the reason for each.

An upgrade never turns a feature on. It keeps every stored choice and adds each new switch turned off, also where a new installation starts with it on.

The column **Effect** says what the feature can do while it is on: *Passive* only reads or reports, *Changes requests* can change what a visitor gets, *Contacts outside* talks to a server that is not yours, and *Changes operations* changes how the platform runs itself.

## For the whole platform

Set in **Platform settings**. Fields, limits, and API names are in the [platform settings reference](platform-settings.md).

| Feature | Effect | Default | Needs | Cost | Why this default |
| --- | --- | --- | --- | --- | --- |
| Request logs are available | Passive | On | ClickHouse | Reads stored events, within the analytics budget | Read-only, and the events are stored either way. |
| Investigate is available | Passive | On | ClickHouse | Reads stored events, limited per user | Read-only, each user sees only their domains, and the events are stored either way. An upgrade keeps it off. |
| Outside domain lookups | Contacts outside | Off | Outbound DNS and HTTPS from the control node | A few lookups a minute | It sends the searched domain name to outside services. |
| Internet Intelligence is available | Changes operations | Off | Edges with an origin check worker | A few probes from up to six edges for each target | It sends traffic from your edges to addresses you name. |
| Read public routing and registry data | Contacts outside | Off | Outbound HTTPS from the control node | At most 500 questions a day unless changed | It sends the watched addresses and names to public services. |
| Un-verify domains whose nameservers changed | Changes operations | On | Outbound DNS from the control node | One DNS lookup per domain and interval | A domain that moved away must not keep serving. It pauses when many domains seem to move at once. |
| Proxy enabled by default | Changes requests | On | Edges | Traffic passes the edges | Proxying is what a proxied record asks for. |
| Redirect HTTP to HTTPS | Changes requests | Off | A valid certificate | None | It changes the address every visitor uses. |
| Diagnostic response headers by default | Changes requests | Off | Edges | One response header | It tells every visitor how the origin answered. |
| Send public response headers | Changes requests | On | Edges | A few response headers | Support needs the request ID and cache status, and they hold no private detail. |
| Show serving PoP location | Changes requests | Off | Edges with a location | One response header | It tells every visitor where your edges are. |
| Monitor origins actively | Changes operations | Off | Edge agents | Probes from the edges to every origin | It sends traffic to servers you do not own. |
| Allow manual tests while monitoring is off | Changes operations | Off | Edge agents | One probe per test | It sends traffic to an origin although monitoring is off. |
| Offer origin pools | Changes requests | Off | Edges of this release | More health data on the edges | It changes which origin answers a visitor. |
| Wildcard records | Changes requests | Off | DNS nodes of this release | None | One record answers for every name that was not planned. |
| Verify crawlers | Changes requests | Off | Outbound HTTPS from the control node | One small download every six hours | A verified crawler can pass a challenge that would stop another client. |
| Offer virtual patches | Changes requests | Off | Managed WAF on the edges | A few more checks per request | A patch can block a request. |
| Tor exit relays (Tor Project, CC0) | Contacts outside | Off | Outbound HTTPS from the control node | One small download every six hours | It contacts an outside service under its terms. |
| Spamhaus DROP (hijacked and criminal networks) | Contacts outside | Off | Outbound HTTPS from the control node | One small download a day | It contacts an outside service under its terms. |
| Phishing.Database (phishing domains and links, MIT) | Contacts outside | Off | Outbound HTTPS from the control node | 15 MB a day and 450,000 rows in the control database | It is large, and contacts an outside service. |
| Let domains act on listed networks | Changes requests | Off | The Spamhaus DROP list | One lookup per request on domains that use it | It lets a domain block visitors by a list others maintain. |
| Domain users can add notification channels | Contacts outside | Off | Outbound HTTPS from the control node | One message per event | Domain users choose where messages go. |
| Domain users can push logs to their own endpoint | Contacts outside | Off | The log pusher | Reads and sends every chosen log row | It sends visitor data to servers that domain users choose. |
| Domain users can add OpenTelemetry destinations | Contacts outside | Off | Log push for domain users | As log push | It sends visitor data to servers that domain users choose. |
| Require two-factor sign-in for administrators | Changes operations | Off | An authenticator app for every administrator | None | It would lock out an administrator who has not set it up. Turn it on once you have. |
| Ask again before dangerous actions | Changes operations | Off | Nothing | None | It adds a password step to daily work. |
| API tokens may run dangerous actions | Changes operations | On | Nothing | None | Automation of earlier releases depends on it. |
| Copy audit entries to the operational logs | Changes operations | Off | A log path you keep | One log line per change | It copies the audit trail to wherever your logs go. |
| Use ACME renewal information | Changes operations | Off | An authority that offers it | One question per certificate | It lets the authority move your renewal times. |
| Seal certificate keys once per certificate | Changes operations | Off | Edges of this release | Less work with many edges | Older hosts cannot open the shared form. |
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
