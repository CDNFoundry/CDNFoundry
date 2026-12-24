---
title: Security limitations
description: What the managed WAF, upload scanning and security updates do not cover, the risks that remain when they are on, and where the acceptance thresholds come from.
---

# Security limitations

Read this before you rely on a security feature to stop something. Each feature is off until you turn it on.

For example, the managed WAF does not look at traffic that floods your network link before it reaches the edge. If you count on it for that, you are not protected.

## Managed WAF

| Case | What happens | What you can do |
| --- | --- | --- |
| A compressed (`Content-Encoding`) request body on Recommended or High | Refused, because it cannot be read. Observe forwards it and records `unsupported` | Send the body uncompressed |
| A body above the inspection limit (High: 256 KiB) | Refused by a blocking profile | Use Recommended, which inspects larger bodies, or an exclusion |
| `PUT`, `PATCH`, `DELETE` on Recommended or High | Blocked by CRS rule 911100 | Turn that rule off for a REST API |
| A script tag in a multipart filename | Passes at Recommended; it is the one attack in the [evasion corpus](waf-verification-baseline.md#evasion-cases) that does | Add a firewall rule, or scan uploads |
| Responses from your server | Managed rules inspect requests; response leaks were not exercised in qualification | Use the sensitive-data scan |
| Traffic that fills the network link | Not scrubbed; the edge cannot filter what does not reach it | Use upstream DDoS protection |

**Cost is a real limit.** Inspection time grows with the body. On one CPU a 64 KiB body takes about 0.1 seconds of CPU and
a 1 MiB body about 1.3 seconds, and under saturating load a 1 MiB body completes no request on Observe or Recommended
([measurements](waf-verification-baseline.md#large-bodies)). A site that accepts large bodies needs more cells or CPU,
or an exclusion for those paths. A client that sends many large bodies can keep a cell's CPU busy; the per-client and
per-domain limits bound this but do not remove it.

**Accuracy is not measured on your traffic.** Detection is counted on the CRS project's own tests and false positives on a
generated corpus. Start with Observe.

## Upload scanning

- Files split across several requests (resumable protocols, object-storage multipart) cannot be judged. Block mode refuses
  them on protected paths; Observe forwards them.
- A file inside a JSON or XML body, such as base64 text, is not extracted.
- A body above 8 MiB cannot be scanned.
- Only paths and methods you name are inspected. A new upload endpoint is unprotected until you add it.
- A clean verdict means no known signature matched. A new or altered threat can pass.
- Each scanner downloads signatures itself. A host that cannot reach the update servers keeps scanning with old ones and
  raises an alert after three days.
- While the scanner is down or full, Block mode refuses uploads. Anyone who can reach a protected path can use some of the
  scan slots (8 per cell, 4 per domain).
- The temporary copy of a body has a numbered name chosen by Nginx, not a random one. It is readable only inside the cell,
  held in memory, and removed when the request ends.

## Security updates

- The panel records a request. It does not download, check or deploy anything.
- Compatibility is proven on each host just before it takes the image, not earlier.
- Accuracy is compared when the WAF image is built, not on the canary host. A canary shows health only; look at its
  security events before you promote it.
- Only the managed WAF and the upload scanner can be updated alone. Everything else moves with a platform release.
- An image archive is trusted because it matches the digest you gave Fleet. Get that digest from a source you trust.

## Early packet filter {#packet-filter}

The [packet filter](fleet-engine.md#packet-filter) on edge and DNS hosts is not protection against large floods.

| Case | What happens | What you can do |
| --- | --- | --- |
| A flood larger than the host's network link | The link is full before the filter sees a packet. Nothing on the host can help | Use upstream DDoS protection, or spread the traffic over more sites |
| A flood with many or forged source addresses | Each address is far below the per-source rate, so it passes. Forged sources can also push real ones out of the tables, which only resets their allowance | SYN cookies and the DNS and HTTP limits still apply; use upstream protection |
| Many users behind one address (carrier NAT, a large resolver) | They share one allowance and can lose packets above it | Raise the rate for that host, or add the network to the management networks if you trust it fully |
| A forged fleet or management source address | It is not filtered | Filter forged sources at your network edge |
| Established TCP traffic, such as a flood of `ACK` packets | Passes; the filter keeps no connection state | Upstream protection |
| A driver without XDP support | Generic mode: slower, with much less headroom | Use a network card whose driver supports XDP |

Packet rates on real network cards have not been measured. It was tested with real packets between virtual interfaces only, so size a host without counting on the filter.

## Acceptance thresholds {#thresholds}

The security acceptance thresholds are the numbers a change must meet. Their detection
and false-positive references are the [WAF verification baseline](waf-verification-baseline.md), and their cost limits are
set against the managed WAF at Recommended on one CPU. They were measured on a development host: they compare one build
with another and are not a service level.
