---
title: DNS record reference
description: Reference supported DNS record types, modes, normalization, and zone-wide constraints.
---

# DNS record reference

A DNS record is one line that answers a question about a name, such as "`www.example.com` has the address `192.0.2.10`". This page lists what each record type accepts.

::: warning Record modes are mutually constrained
Geo-DNS picks the DNS answer by the client's location. Proxied mode routes
traffic through the CDN. You cannot use both on one record. When you change a
record's type or mode, CDNFoundry checks the whole owner name and the whole
zone before it saves the change.
:::

Every record needs `type`, `name`, and `ttl`. `mode` is optional and defaults to
`dns_only`. TTL (time to live, how long resolvers cache an answer) is 30 through
2,147,483,647 seconds. CDNFoundry lower-cases names and converts them to IDNA
ASCII (Punycode). A name has at most 253 characters, and each label at most 63.
The name must stay inside the managed zone. Use `@` for the apex, which is the
zone name itself.

| Type | Content | Additional rules |
| --- | --- | --- |
| `A` | IPv4 address | May be DNS-only, Geo-DNS, or proxied |
| `AAAA` | IPv6 address | Stored in lower case. May be DNS-only, Geo-DNS, or proxied |
| `CNAME` | DNS target, underscores allowed | May be DNS-only, Geo-DNS, or proxied |
| `MX` | DNS target | Priority 0 to 65,535 is required |
| `TXT` | 1 to 4,096 printable ASCII characters | No line breaks, tabs, or accented letters. Enter a long value, such as a DKIM key, as one text; CDNFoundry splits it for DNS |
| `NS` | DNS target | Only administrators can create or change NS records, and only for a subdomain. CDNFoundry publishes the NS records of the domain itself |
| `CAA` | flags, tag, value | Write `flags tag "value"`. Flags are 0 to 255. The tag is `issue`, `issuewild`, or `iodef` |
| `SRV` | DNS target | The name starts with `_service._tcp`, `_udp`, or `_sctp`. Priority, weight, and port are required |
| `PTR` | DNS target | Only in managed `in-addr.arpa` or `ip6.arpa` zones |

Priority, weight, and port are integers from 0 through 65,535. A target
without a dot is relative to the zone. A target with a dot is a full name.
`@` as a target means the apex. A single `.` stays the DNS root.

## Modes

| Mode | Meaning |
| --- | --- |
| `dns_only` | Publish the record content after normalization |
| `geo_dns` | Publish answers by country, then continent, then a default set |
| `proxied` | Publish the CDN pool addresses. The record stores `origin.host` as its content |

See [Geo-DNS](../guides/geo-dns.md) for how answers are chosen, panel and API
examples, resolver limits, and the GeoIP database (MMDB) behavior.

Only A, AAAA, and CNAME records can be proxied. A proxied hostname has exactly
one record and one origin, which [origin pools](../guides/proxy-and-origins.md#origin-pools) can replace. No other A, AAAA, or CNAME can exist at the same
name. A proxied name that is not the apex is published as a CNAME, and it must
be the only record at that name. A proxied apex can share its name with other
types such as MX and TXT.

## Wildcard records

A wildcard record answers for names that you have not added one by one. Its name
starts with `*`, a label of its own.

For example, `*.example.com` with the address `192.0.2.10` answers for
`anna.example.com` and `ben.example.com`. `www.example.com` has its own record,
so it keeps its own answer.

Wildcard records start on in a new installation. After an upgrade they are off until an administrator turns on **Wildcard records** in
[Platform settings](platform-settings.md#dns-records). While they are off, the
panel, the API, bulk changes, and zone imports refuse a wildcard name, for
administrators too. Records that already exist keep answering and can be
deleted, but not changed.

- `*` must be the whole first label. `*.example.com` and `*.shop.example.com` are
  valid. `a*.example.com` and `www.*.example.com` are not.
- A wildcard can be `dns_only`, `geo_dns`, or `proxied`. A Geo-DNS wildcard picks the
  answer by the visitor's location in the same way as any other Geo-DNS record. `NS`
  and `SRV` records cannot use a wildcard.
- Matching follows [RFC 4592](https://www.rfc-editor.org/rfc/rfc4592). A name that
  has a record of its own, of any type, is not answered by the wildcard. Neither is
  a name that has names below it: with a record at `a.shop.example.com`,
  `shop.example.com` is not answered by `*.example.com`.
- In DNS, a wildcard answers names at any depth below its point, so `*.example.com`
  also answers `a.b.example.com`. A proxied wildcard serves less, as described below.
- A subdomain added to CDNFoundry as its own domain answers for itself. The
  wildcard of the parent never answers below it.
- A wildcard counts as one record in the [account limits](limits.md).

### Proxied wildcards

A proxied wildcard sends the traffic of every name it answers through the edges.
For example, a proxied `*.example.com` serves `anna.example.com` from the origin of
that record.

- **It serves one label.** `anna.example.com` is served. `a.b.example.com` is not:
  its HTTPS connection fails, and a plain HTTP request gets status 421, although DNS
  answers the name. Add a record for that name, or a second wildcard `*.b.example.com`.
- **An exact name wins.** A proxied record for `www.example.com` keeps its own origin
  and settings.
- **A name that exists is left out.** The edges do not serve a name under the wildcard
  that has other records, or names below it: its HTTPS connection fails, and a plain
  HTTP request gets status 421. For example, a `TXT` record at `note.example.com`, or
  an alias `blog.example.com` that points at another name under the wildcard, is not
  served by `*.example.com`. Give that name a proxied record of its own.
- **A separately added subdomain is left alone.** When `shop.example.com` is its own
  domain, the parent's wildcard does not serve it.
- **Host header and SNI.** Set them to the record name, `*.example.com`, to send the
  origin the name the visitor asked for. Any other value is sent as written. A new
  record in the panel uses the record name. Origins in an origin pool keep their own
  fixed Host header. Origin tests and health checks use `origin-check.example.com`.
- **One record at the name.** A proxied wildcard publishes a CNAME, so no other record,
  such as MX, can share `*.example.com`.
- **Every edge must support it.** The record is refused while an enabled edge runs a
  release that cannot serve wildcards. An edge that later reports such a release, for
  example after a rollback, is sent the domain without its wildcard names, so those
  names are not served on that edge. Delete the proxied wildcard records before you
  roll an edge back. An edge that takes its configuration from the change log has no
  such filter.
- **Certificates.** Managed issuance adds `*.example.com` through DNS-01. A deeper
  wildcard such as `*.shop.example.com` gets its own certificate name. An uploaded
  certificate must name the wildcard.
- **Cache, rules, and purge** work on the name the visitor asked for. A purge URL names
  one hostname, such as `https://anna.example.com/logo.png`, never `*`.
- **Logs and analytics** group the names of one wildcard under `*.example.com`. The
  [raw request row](telemetry-schema.md) keeps the requested name.

## Zone-wide validation

Zones are currently unsigned. CDNFoundry does not publish a DNSSEC signing-key
or parent DS lifecycle. When migrating a previously signed domain, follow the
[delegation steps](../getting-started/first-domain.md#delegate-and-activate-the-domain)
so old parent DS records do not make the new unsigned zone fail validation.

- A duplicate record is rejected after normalization.
- A published CNAME cannot share a name with any other record.
- A Geo-DNS record must be the only record of its type at its name.
- Names of `TXT`, `CNAME`, `NS`, and `SRV` records can contain underscores, for example `_dmarc` and
  `selector._domainkey`. Names of `A`, `AAAA`, `MX`, `CAA`, `PTR`, and proxied records cannot.
- Only `TXT` records can use the name `_acme-challenge`, alone or in front of another name. CDNFoundry publishes its own
  certificate checks there, next to your values.
- A record name cannot leave the managed zone. A name that ends with a dot is complete: in the zone `example.com`,
  `www.other.net.` is refused, and `www` means `www.example.com`.
- You do not set zone serials. CDNFoundry keeps them increasing.
