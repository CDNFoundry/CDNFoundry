---
title: Authoritative DNS
description: Manage DNS records, import and export zones, and understand how changes reach the DNS servers and how drift is repaired.
---

# Authoritative DNS

<Screenshot name="app-dns-records" alt="The DNS records tab for a test domain, with record values, proxy state, and record actions." />

This page shows how to manage the DNS records of a domain, import and export a zone, and see how a change reaches the DNS servers. **You need:** an active domain. A zone is the set of records for one domain. "Authoritative" means CDNFoundry answers for the zone itself. See the [glossary](../reference/glossary.md) for other terms.

**The problem it solves:** visitors only know the name `www.example.com`. Your
records say which address it has, and CDNFoundry's DNS servers answer that
question. Change the record from `192.0.2.10` to `192.0.2.20` and new answers
follow once the change is delivered and old answers expire (their TTL).

**When it fails:** a change that does not pass the checks is refused and the
previous records keep answering. If one DNS server stops, the others answer.

**Who needs it:** every domain on CDNFoundry. A domain does not have to use the
CDN: a record can stay DNS only.

| Concern | Where it lives, and the limits |
| --- | --- |
| Desired records | Control PostgreSQL |
| Runtime records | Derived PostgreSQL on the hidden primary; SQLite zone caches on private secondaries |
| Public ingress | DNSdist only, UDP and TCP port 53 |
| Change | Each change raises the domain revision. Bulk and import changes are all-or-nothing |
| Target bounds | Up to 16 registered cluster rows, one enabled hidden primary, and 8 nameserver identities |
| Failure | An invalid candidate never replaces the active records |
| Query ceiling | DNSdist answers UDP queries over 500 queries/second per source IP or IPv6 /64, and over 50,000 queries/second globally, with a truncated (TC) reply so real resolvers retry over TCP instead of losing the query |
| TCP limits | 10 connections per client address, 100 queries and 30 seconds per connection, 5-second read and write timeouts |
| `ANY` queries | Truncated over UDP and answered `NOTIMP` over TCP (RFC 8482), so they cannot be used to amplify traffic |
| Other classes | Queries outside the Internet class, such as `CHAOS` `version.bind`, are answered `REFUSED` by DNSdist and never reach PowerDNS |

::: danger Never expose PowerDNS directly
DNSdist is the only public authoritative listener. Keep the raw PowerDNS API
and daemon private behind the source-restricted TLS gateway.
:::

## Records

Open the domain and its **DNS records** tab (choose **Add record**), or use
`/api/domains/{domain}/dns/records`. Lists use cursor pagination with 100 rows.
Create, update, delete, and bulk requests check the final zone before they raise its revision.

**Expected result:** the change is saved, the revision rises, and the DNS servers receive it after reconciliation (see below). If validation fails, the zone is unchanged and the error names the field.

Supported types, modes, field bounds, and CNAME rules are in
[DNS record reference](../reference/dns-records.md).

Bulk input has item and payload limits, and the API rejects input over them. The platform normalizes every record before it checks duplicates and zone-wide rules. One valid bulk request makes one new revision.

### Wildcard records

Use a wildcard when your application creates hostnames on its own, for example one
for each customer. An administrator turns **Wildcard records** on in **Settings →
Platform settings**. Then add a record with the name `*`, or `*.shop` for the names
below `shop`. A wildcard can also answer by location (Geo-DNS), or be proxied
through the edges.

For example, in `example.com` add an `A` record named `*` with `192.0.2.10`.
`anna.example.com` now answers `192.0.2.10`. A record for `www` still wins for
`www.example.com`.

To serve customer sites through the CDN, add `*` as a proxied record with your
origin. Keep **Host header** as `*.example.com`, so the origin learns which name the
visitor asked for. A proxied wildcard serves `anna.example.com`, not
`a.anna.example.com`: see [Proxied wildcards](../reference/dns-records.md#proxied-wildcards).

If the setting is off, the record is refused and nothing changes. You do not need a
wildcard when you know your hostnames: add them as records. The exact rules are in
the [DNS record reference](../reference/dns-records.md#wildcard-records).

## Import

`POST /api/domains/{domain}/dns/import` accepts:

```json
{
  "zone": "$ORIGIN example.com.\n@ 300 IN A 192.0.2.10\n",
  "replace_existing": false
}
```

The parser supports `$ORIGIN`, `$TTL`, comments, parenthesized multiline
records, omitted owners, relative names, common TTL suffixes, and supported
record types. Input is limited to 1 MiB and 5,000 records.

Imports over 64 KiB or 100 lines create a `dns.zone_import` operation on the `bulk_maintenance` queue and return `202`. Smaller imports apply in the request, in one transaction. A failed import leaves the previous zone and revision unchanged.

You can import the file that your old DNS provider exports. For example, this file adds three records:

```text
$ORIGIN example.com.
@            3600 IN SOA ns1.old-provider.example. admin.example.com. 1 7200 3600 1209600 3600
@            3600 IN NS  ns1.old-provider.example.
www           300 IN A   192.0.2.10
_dmarc        300 IN TXT "v=DMARC1; p=none"
s1._domainkey 300 IN TXT ( "v=DKIM1; k=rsa; p=MIIB"
                           "IjANBg" )
```

- The SOA record and the NS records of the domain itself are skipped, because CDNFoundry publishes them. The NS records of
  a subdomain are imported, and only an administrator can import those.
- The quoted parts of one TXT record become one value. Parentheses and semicolons inside quotes belong to the value.
- A name outside the domain, such as `www.other.net.`, stops the import, and the error names the line.
- Proxied and Geo-DNS settings are not part of a zone file. An imported record is DNS only.

The serial of the platform zone rises by exactly one when the zone content changes. It does not change when the content
stays the same, so the every-minute render does not move it.

## Export

`GET /api/domains/{domain}/dns/export` returns deterministic BIND text with
`$ORIGIN`, `$TTL`, and stable owner/type ordering. Platform-managed SOA is not
exported. Re-importing with replacement recreates the desired customer records as DNS-only records. A TXT value longer than
255 characters is written as several quoted strings, as other DNS software expects.

## Reconciliation

```mermaid steps
sequenceDiagram
    accTitle: Publishing a DNS change
    accDescr: An authorized change commits a new revision and returns an operation receipt. One unique job renders and checksums the zone, writes it to the hidden primary and verifies it, and records the result. Secondary nodes then pull the raised serial over a TSIG-signed transfer. A failure keeps the previous zone.
    box Control plane
      participant U as User or API client
      participant C as Control plane
      participant W as Runtime worker
    end
    box DNS
      participant P as Hidden PowerDNS primary
      participant N as Secondary node and DNSdist
    end
    U->>C: Record or import change
    C->>C: Validate, commit the revision and audit event
    C-->>U: 202 with an operation receipt
    C->>W: Dispatch one unique job after the commit
    W->>W: Render canonical record sets and a checksum
    W->>P: Write the candidate zone through the private API
    alt Primary rejects or fails verification
      P-->>W: Error, the previous zone stays active
      W->>W: Record the failure and retry with backoff
    else Primary accepts
      P-->>W: Verified, the deployment is acknowledged
      W-->>C: Record the deployment result
      N->>P: TSIG-signed transfer of the raised serial
    end
```

Code path: `core/app/Jobs/ReconcileDnsZone.php`, `core/app/Support/PowerDnsZone.php` (render), and `core/app/Support/PowerDnsClient.php` (`activate` writes the zone and checks it, or rolls it back). The control plane never connects to a DNS node to publish a zone.

Reconciliation is how a desired record becomes a live DNS answer. The enabled,
healthy hidden primary has one deployment row per active domain. A worker
builds the records in a fixed order, compares checksums, writes the candidate,
checks the active zone, and records the primary's acknowledgement. A failed
replacement retains the previous valid zone.

Private secondary nodes pull signed zone transfers from that primary. Their
agents report convergence separately through DNS cursors and pending changes.
After a successful primary operation, query each public DNS host as well; the
primary's acknowledgement alone does not prove every secondary is current.
See [DNS nodes and the hidden primary](../operations/dns-nodes.md).

Administrators can reconcile one domain (`POST /api/domains/{domain}/dns/reconcile`), all DNS zones (`POST /api/admin/dns/reconcile`), or the platform DNS
identity. Global work runs in chunks of 500 domain IDs.

A failed push is retried with backoff (10, 30, 60, 120, then 300 seconds) for up
to 30 minutes. One reconcile runs per domain at a time and the revision is
re-checked immediately before each target is changed, so an older revision never
overwrites a newer one. The operation stays `running`, with the last error
visible, until the retry window ends; only then is it `failed`.

## Customer nameserver pairs

The platform DNS identity holds two separate sets. `nameservers` are the platform
zone's own authoritative NS records. `customer_nameserver_pairs` (one to eight
pairs of two hostnames with public IPv4 and optional IPv6) are what customer
claims are delegated to. Pair hostnames are published as explicit A/AAAA records in
the platform zone, never as apex NS records and never through a wildcard. Changing
the pool is an audited, revisioned platform DNS operation; a new pair is offered to
claims only after every enabled DNS cluster's platform deployment publishes its
address records. See [Domain lifecycle](domains.md#nameserver-pairs) for
allocation, reservation and takeover.

## Drift

PowerAdmin is a diagnostic tool only. Any edit made directly on the DNS runtime is drift. Fix drift by reconciling from PostgreSQL. Never copy runtime data back into the desired state.

`cdnf:dns:repair-drift` runs every five minutes. For enough deployments to check
every one once a day (at least 100 and at most 1,000 a run), failed
platform deployments first, then failed content rejections, oldest check first, it compares the zone each DNS target actually serves (records and
SOA serial) with what was deployed, and what was deployed with the current
desired state. Any difference, and any failed deployment, queues one coalesced
reconcile and writes a `dns.drift_repair_queued` audit entry. A target that
cannot be reached is not treated as drift. A DNS host that was down longer than
the retry window is therefore repaired automatically once it returns.

### Failed deployments and platform health

A failed deployment records why it failed and since when (`failure_class` and
`first_failed_at`, shown as `failure_class` in the deployment API).

| Class | Meaning | Effect on platform health |
| --- | --- | --- |
| `platform` | PowerDNS did not answer, timed out, returned a server error, failed read-back or rollback, or a retirement failed | Degrades the DNS rows of the status page once it has lasted 2 minutes. A failed retirement counts at once |
| `customer_content` | PowerDNS answered `422` for a zone that Laravel rendered and validated, so the record content is the problem | None. It is listed for the domain's users and for administrators, and counted in `cdnfoundry_dns_deployments_customer_rejected` |

Other rules:

- If 20 or more zones are rejected within 15 minutes, the rejections count as a
  platform fault, because that points at a validator and PowerDNS disagreeing.
- A `pending` deployment is planned work, for example after a takeover, and
  counts only when it is older than 10 minutes.
- Pending verification, a competing claim, an unverified child and a lost
  delegation never create a platform signal. An unverified domain whose
  delegation zone fails because PowerDNS is down still counts, because the
  cause is the platform.
- A failure without a recorded class counts as a platform failure.

`cdnfoundry_dns_deployments_drifted` counts only what degrades the platform.

DNSdist resolves the `pdns-auth` backend again every 15 seconds, so a recreated
PowerDNS container that receives a new address is picked up without restarting
DNSdist.
