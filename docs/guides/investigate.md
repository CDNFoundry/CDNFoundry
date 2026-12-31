---
title: Investigate an address or a domain
description: One search for an address, network, AS number, domain, URL or request ID, with the actions to block, challenge or list it.
---

# Investigate an address or a domain

Investigate is one search box. You type an address, a network, an AS number, a
domain, a URL or a request ID, and one report shows what the platform knows about it.

**The problem it solves:** a client at `203.0.113.9` sends many requests to
`www.example.com`. Instead of reading the request logs, the security events and the
IP lists one after another, you search the address once. The report shows its
country and network, its requests to your domains, the rules that stopped it, and
whether it is on an IP list. From the same page you block it, challenge it or add
it to a list.

**When it fails:** if the analytics store is down, the page still opens and says
which parts are unavailable. A public list that cannot be downloaded keeps the last
good copy and shows its age. Investigating changes no traffic.

**Who needs it:** anyone who answers security questions about their domains. It is
on in a new installation, because it only reads. An upgrade that adds it leaves it off
until an administrator turns it on. Turning it off removes the page.

## Turn it on or off

Open **Platform settings → Investigate** as an administrator.

| Setting | Default | What it does |
| --- | --- | --- |
| **Investigate is available** | on; off after an upgrade that adds it | Shows the page in both panels and opens the API |
| **Searches per user per minute** | 20 | A search over the limit answers 429 |
| **Outside domain lookups** | on in a new installation, off after an upgrade that adds it | Lets users [look up a domain outside the platform](#look-up-a-domain-outside-the-platform) |
| **Outside lookups per user per minute** | 5 | The platform as a whole runs at most 30 a minute |

## The summary before a search

The page opens with the last 24 hours of the domains you can see, so you do not need to
know what to look for.

**Example.** After an alert you open the page. The summary says that 9,412 requests were
blocked, 3.1 times the day before, and that 4,018 of them came from `198.51.100.0/24`. You
select that network, and its report opens.

| Part | What it shows |
| --- | --- |
| Requests, Blocked, Challenged | The totals, each compared with the same hours of the day before |
| Client network | The masked networks with the most refused requests. **Listed** means that an address in it is on a [public threat list](#public-threat-lists) that is turned on |
| Hostname, AS number | The five with the most refused requests |
| Rule or protection | What refused them: a firewall rule, the managed WAF, a rate limit, a challenge or another protection. A rule of a domain opens the **Firewall** tab of that domain |

- **Blocked** and **Challenged** are counted apart here: a visitor who was asked for a browser
  check is challenged, not blocked. The report of one value counts both as blocked, because
  the request did not reach the origin.
- On a day without refused requests the summary says so, and shows the totals and three
  example searches.
- The summary does not count as a search. One answer is kept for a minute.
- If the analytics store is down, the summary says that it is unavailable. The search box
  stays.

## What you can search

| You type | Example | The report covers |
| --- | --- | --- |
| Address | `203.0.113.9`, `2001:db8::9` | Requests from it, decisions, rules, IP lists |
| Network | `203.0.113.0/24` | The same for every address in it. The widest is `/8` for IPv4 and `/16` for IPv6 |
| AS number | `AS64500` | Requests from that network number |
| Domain | `example.com` | Requests and DNS queries for your own domain |
| URL | `https://example.com/login` | Requests for that path of your domain |
| Request ID | the value in a block page or a log line | That one request |

A URL is only compared with stored data and public lists. The platform never opens
it. The part after `?` is compared with public lists and is not stored or shown.

The time range is 1 hour, 24 hours or 7 days. The default is 24 hours, and 7 days
for a request ID.

An administrator's search of all domains for a network or an AS number uses a sorted copy
of the stored requests. Requests stored before the upgrade to 2.12.0 have no copy. In the
first seven days after that upgrade, such a search over 7 days can run past the query time
limit, and the page then says which parts are unavailable. Choose 24 hours until then.

## Who sees what

A domain user sees only their own domains. Client addresses are masked the same way
as in [request logs](logs.md). If a domain user searches one address, the platform
searches the whole masked network instead and says so.

An administrator can search one address. That search is written to the
[audit log](../handbook/admin/security-and-access.md#audit-logs) as
`investigate.address_searched`.

## Block, challenge or add to a list

1. Search the address, network, AS number or URL.
2. Choose **Block**, **Challenge** or **Add to IP list** at the top of the page.
3. Pick the domain. For **Add to IP list**, type the name of a list.
4. Confirm.

The result is an ordinary [security rule](security.md) or IP list entry of that
domain. Change or remove it under the domain's **Security** tab. An IP list does
something only where a rule uses it. The page never blocks anything by itself.

## Public threat lists

An administrator can let the report say whether a value is on a public list. Turn
lists on under **Platform settings → Public threat lists**. The Tor list starts on in
a new installation. The others start off: Spamhaus has terms you accept by turning it on, and Phishing.Database is large.

| List | Marks | Read every |
| --- | --- | --- |
| Tor exit relays (Tor Project) | Addresses where Tor traffic leaves. Using Tor is not an attack | 6 hours |
| Spamhaus DROP | Networks that are hijacked or run by criminals | 24 hours |
| Phishing.Database | Domains and links reported as phishing | 24 hours |

The platform downloads each list and compares on its own servers. A searched value
or a visitor address is never sent to a list provider. A listing is the source's
opinion, not proof, and blocks nothing on this page. A domain can choose to act on
visitors from Spamhaus DROP networks: see [Listed networks](security.md#listed-networks).

A download that fails, is cut off, is not the expected format, or changes size by
far (under half or over three times the last one) is refused. The last good copy
stays in use. A copy older than **List stale threshold (hours)**, 72 by default, is
marked **Old**. Administrators can read a list again at once:

```bash
php artisan cdnf:threat-lists:update spamhaus_drop --force
```

`--force` accepts a large change of size. Read the source's page first.

Turning on Spamhaus DROP means you accept the
[DROP terms](https://www.spamhaus.org/drop/terms/). Phishing.Database takes about
15 MB per download and keeps about 450,000 entries in the control database.
There is no list of malware download URLs.

## Look up a domain outside the platform

When **Outside domain lookups** is on, a report about a domain or URL has a
**Look up** button. It shows:

- DNS records: A, AAAA, CNAME, NS and MX;
- the registration: registrar, dates, status and nameservers, from the registry's
  RDAP service;
- up to 10 certificates that are still valid, from the
  [crt.sh](https://crt.sh/) certificate transparency search.

Nothing is read until someone asks. Only the domain name is sent: to DNS, to the
registry and to crt.sh. The path and query of a URL are never sent, and nothing at
the domain is opened.

Addresses, internal names (such as `.local`, `.internal`, `.lan` or `.arpa`) and
the platform's own names are refused. A name that resolves to a private, loopback or
other internal address goes no further than DNS. If DNS gives no answer, nothing
else is asked.

The lookup runs in the background. DNS, the registry and crt.sh together get about
30 seconds. A part that did not answer in that time says so and the rest is shown.

The platform runs one lookup at a time, so that a slow outside service never holds up
domain verification. Others wait their turn. One that waited 2 minutes fails with
*Other lookups were running. Try again in a few minutes.*

## API

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/investigate?q=203.0.113.0/24&window=24h"

curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" -H "Content-Type: application/json" \
  -d '{"q": "example.org"}' https://panel.example.com/api/investigate/lookup
```

The second call answers `202` with an `operation_id`. Read
`GET /api/operations/{operation_id}` until `status` is `succeeded`. Only the person
who asked and administrators can read it. See the
[API reference](../reference/api/endpoints.md).

## Limits

- Events older than the [telemetry retention](../reference/platform-settings.md#telemetry)
  are gone, and a search reaches back at most 7 days. An administrator's search of all
  domains for a network or an AS number reads the sorted request copy for the selected
  range. During the first seven days after upgrading to 2.12.0, older requests may not
  have a sorted copy yet; a long search can then report unavailable parts.
- All the parts of a report that come from stored events share one 4 second time
  budget. A very wide search on a busy platform, such as a network or an AS number
  over all domains, can use it up. The parts that did not finish then say they are
  unavailable, and the rest of the page is shown. Choose a shorter time range, or look
  at one domain: search the domain or a URL of it, or open its
  [request logs](logs.md) and filter by client network or AS number.
- The summary shares one 4 second time budget too. If the totals or the four tables did
  not finish in time, they say so, and the rest is shown.
- IP list comparison reads at most 100,000 entries and 2,000 rules.
