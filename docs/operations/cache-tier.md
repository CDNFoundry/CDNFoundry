---
title: Regional cache tier
description: Let the edge hosts of one region ask a few chosen hosts before they ask an origin, so a new object is fetched once per region, or once in all.
---

# Regional cache tier

A few of your edge servers can fetch files from the origin for all the others. A new file is then fetched once per region, not once in every location. This is often called an origin shield.

Words used on this page:

- **Origin:** the web server the files come from.
- **PoP** (point of presence): the edge hosts in one location.
- **Region:** the `region` label of a host in the Fleet inventory, for example `eu` or `asia`.
- **Tier host:** an edge host that you chose to fetch for its region. It still serves visitors as before.

## The problem, with an example

You have PoPs in Paris, Milan, Frankfurt, Singapore, and Tokyo. Your origin is in Frankfurt. A new `video.mp4` is asked for in every city.

| | Without a tier | A tier in `eu` and in `asia` | The domain also chose `eu` |
| --- | --- | --- | --- |
| Paris, Milan, Frankfurt | Each asks the origin | They ask the `eu` tier host, which asks the origin once | They ask the `eu` tier host |
| Singapore, Tokyo | Each asks the origin | They ask the `asia` tier host, which asks the origin once | They ask the `eu` tier host too |
| Requests at the origin | 5 | 2 | 1 |

Each PoP still keeps its own copy, so only the first request in a city takes the longer way.

### If a tier host stops

The PoPs that ask it notice at the next miss: they get no connection within a second and ask the origin themselves. For the next 10 seconds they do not try that host again. If the region has a second tier host, it takes over the files of the first. The visitor sees no error, only a slower answer.

### Who needs it

| Use it when | Leave it off when |
| --- | --- |
| You have several PoPs in a region | You have one PoP per region: it already fetches each file once |
| Origins are slow, far away, or charge for traffic | Your origins are close to every PoP and not busy |
| Some regions are far from the origin | The tier host would have little free network capacity: it sends every miss of its region |

It is off by default. With it off, every generated file is the same as without the feature.

It works together with [one cache per PoP](peer-cache.md), which shares files inside one location. With both on, a miss goes first to the owner in the PoP, then to the tier, then to the origin.

```mermaid steps
flowchart LR
    accTitle: A miss with a regional cache tier
    accDescr: The visitor reaches a PoP, which applies security and limits and looks in its own cache. On a miss it asks the tier host of its region. The tier host answers from its cache or fetches from the origin. If the tier host does not answer, the PoP asks the origin itself.
    Visitor(["Visitor"]):::outside e1@--> Pop["PoP: security, limits, rules, own cache"]
    Pop e2@-->|Miss| Tier["Tier host of the region: cache, then origin"]
    Tier e3@--> Origin["Origin"]:::outside
    Pop -- Tier does not answer --> Origin
    e1@{ animate: true }
    e2@{ animate: true }
    e3@{ animate: true }
```

## Turn it on

**You need:** edge hosts with the right `region` in the inventory, and the public address of each.

1. Choose one or two well connected hosts per region. Two keep the tier working while one is down, and each holds about half of the files.
2. Add them and deploy:

   ```bash
   scripts/cdnfoundry-fleet cache-tier add fra-1
   scripts/cdnfoundry-fleet cache-tier add sin-1
   scripts/cdnfoundry-fleet cache-tier status
   scripts/cdnfoundry-fleet apply-config
   ```

   In Fleet web, use **Nodes**, **Network**, **Add a host to the regional cache tier**, then deploy.

The first deployment restarts the cells of every edge host once. Until two hosts are both deployed they cannot verify each other, and the PoP asks the origin itself.

**Expected result:** `cache-tier status` lists each region with its hosts. Request a new file through two PoPs of one region: your origin's log shows one request, and the second PoP answers with `HIT`.

A region without a tier host is listed under `regions_without_tier`. Its PoPs ask the origin directly, except for domains that chose another region.

### Fetch through one region only

A domain owner or administrator can choose the region nearest to the origin. All PoPs then ask that region. Open the domain, choose **Settings** on the **Cache** section, and set **Fetch from the origin through**. See [Cache and purge](../guides/cache.md#origin-shield).

### Turn it off

Run `cache-tier remove` for each host, then `apply-config`. Copies already stored stay until they expire. A domain that had chosen a region keeps its choice; without a tier there, its PoPs use the tier of their own region, or the origin.

## What it does

| Subject | Behaviour |
| --- | --- |
| Which tier host is asked | Every PoP computes it from the URL over the tier hosts of the region. All PoPs get the same answer, so each file has one place in the region |
| Security, limits, WAF, rules, usage and logs | Done once, in the PoP the visitor reached. The tier host runs none of them and writes no log line for a PoP's request |
| Origin | The host that contacts the origin applies the origin checks of [Proxy and origins](../guides/proxy-and-origins.md). The origin sees the visitor's address and scheme as before |
| Requests that skip the cache | Requests with `Authorization`, a `Range`, a cookie that is not ignored, an upgrade, or development mode go straight to the origin |
| Cache status | A miss that the tier answered from its cache is reported as that status, for example `HIT`, and is not counted as an origin request |
| Lifetime of copies | A PoP's copy expires no later than the tier's. After the origin confirms an unchanged object, PoPs ask the tier for it again every 10 seconds |
| Purge | Every host applies every purge. The request to the tier carries the PoP's purge counters, and the tier uses the newer of the two, so it cannot put an old object back |
| A tier host as a PoP | It asks another tier host only for files that host owns. A request that came from a PoP is never sent on to another region |

## When the tier does not answer

The PoP asks the origin itself, with the same checks. It does so when:

| What happened | What the PoP does next |
| --- | --- |
| No connection within 1 second | Leaves that host out for 10 seconds |
| No answer within the domain's origin response timeout | After three in a row, leaves that host out for 10 seconds |
| The tier host closes the request: it does not hold the domain, has other cache settings, or cannot reach the origin | Fetches that hostname directly for 10 seconds |

An origin that is down is therefore tried twice for a miss: by the tier host and by the PoP. A tier host that hangs, instead of stopping, can delay the first requests by up to the origin response timeout.

## Security between the hosts

- The connection is HTTPS with a certificate on **both** sides, from an authority that Fleet makes only for the tier. It uses TLS 1.3, or TLS 1.2 with forward secrecy and authenticated encryption when a network device in between does not let TLS 1.3 through. It uses the public addresses of the hosts; no tunnel is needed.
- `firewall.sh` on a tier host admits the other edge hosts of the fleet on TCP `18611` to `18618` and drops everyone else.
- The listener answers only `GET` and `HEAD` for a domain the cell holds. It never proxies to a name the request chooses.
- When an edge host leaves the fleet, the next render replaces the authority. Redeploy every edge host after you remove one.

## Limits and sizing

| Bound | Value |
| --- | --- |
| Regions | 32 |
| Tier hosts in one region | 8 |
| Listener | One per cell, TCP `18610` plus the cell number |
| Which cells share | Cell `N` asks cell `N` of the tier host. A domain placed on another cell there is fetched directly |
| Extra memory per cell | 1 MiB |
| Connections to tier hosts | At most 60 idle connections kept per worker |

A tier host carries the misses of its whole region, in and out. Size its network and its [cache disk](../reference/limits.md#raise-the-cache-size) for that.

## What was tested

In containers with 150 simulated PoPs in six regions, a new object asked for by all of them reached the origin six times, and once for a domain that chose a region. With the tier stopped, all requests were answered. This has not been measured on real hosts in real regions yet.

## Without Fleet

See [Regional cache tier by hand](../deployment/manual/optional-features.md#cache-tier).
