---
title: One cache per PoP
description: Let the edge hosts of one PoP share their caches, so an object is fetched and stored once per PoP instead of once per host.
---

# One cache per PoP

The edge servers in one location can share what they have stored. A file is then fetched from your web server and stored once for the whole location, not once on every server.

Words used on this page:

- **Origin:** your own web server, where the files come from.
- **Edge host:** one server that answers visitors.
- **PoP** (point of presence): the edge hosts in one location.
- **Cache:** the copy of a file that an edge host keeps, so it does not ask the origin again.

## The problem, with an example

You have three edge hosts in Frankfurt: `fra-1`, `fra-2`, and `fra-3`. Visitors are spread over all three. One visitor after another asks for `photo.jpg`.

| | Without this option | With this option |
| --- | --- | --- |
| Visitor at `fra-1` | `fra-1` fetches the photo from the origin and stores it | `fra-1` asks `fra-2`, the owner of this photo. `fra-2` fetches it and stores it |
| Visitor at `fra-2` | `fra-2` fetches it again and stores it | `fra-2` already has it |
| Visitor at `fra-3` | `fra-3` fetches it again and stores it | `fra-3` asks `fra-2`, which has it |
| Result | 3 fetches from the origin, 3 stored copies | 1 fetch from the origin, 1 stored copy |

The origin gets fewer requests, and the three hosts have room for about three times as many different files. A file that is asked for very often is also copied to the host that is asked, so that host can answer it alone.

### How a host knows the owner

No host keeps a list of which host has which file, and there is no central server to ask. Each host calculates the answer:

1. It combines the address of the photo with the name of each host, one at a time. Each combination gives a number.
2. The host with the highest number is the owner.

All three hosts do the same calculation with the same names, so they get the same answer. Different files get different owners, so the work is spread. The only thing each host needs is the names and private addresses of the hosts in its PoP, which Fleet gives it. With the [private network](node-connections.md) on, Fleet also chooses those addresses, so you enter none.

### If a host stops

Say `fra-2` stops. `fra-1` and `fra-3` notice within about a second. Each of the files that `fra-2` owned gets a new owner from the same calculation; the other files keep their owner. The next visitor for the photo gets it from the new owner or directly from the origin. The visitor sees no error, only a slower answer the first time. When `fra-2` comes back, it takes its own files back.

### Who needs it

| Use it when | Leave it off when |
| --- | --- |
| A PoP has two or more edge hosts | A PoP has one edge host |
| The hosts share a fast private network | The hosts are joined only by a slow or costly link: the misses of the PoP cross it |
| The files do not fit well in one host's cache, or your origin is slow or costly | All your popular files already fit in one host's cache and the origin is not busy |

It is off by default. With it off, the cells, the runtime files and the generated bundles are the same as without the feature. To turn it on, you need the same `pop` label on the hosts in the Fleet inventory, and either the private network or a private address that you enter for each. See [Turn it on](#turn-it-on).

A **cell** is one of the web server containers on an edge host. The diagram follows one request.

```mermaid steps
flowchart LR
    accTitle: A miss with one cache per PoP
    accDescr: The visitor reaches one host, which applies security and limits and looks in its own cache. On a miss for a key another host owns, it asks that host over the private network. The owner answers from its cache or fetches from the origin. If the owner does not answer, the first host asks the origin itself.
    Visitor(["Visitor"]):::outside e1@--> Receiver["Receiving host: security, limits, rules, own cache"]
    Receiver e2@-->|Miss, key owned by another host| Owner["Owning host: cache, then origin"]
    Owner e3@--> Origin["Origin"]:::outside
    Receiver -- Owner does not answer --> Origin
    e1@{ animate: true }
    e2@{ animate: true }
    e3@{ animate: true }
```

## What it does

| Subject | Behaviour |
| --- | --- |
| Which host owns an object | Every cell computes it from the scheme, host and normalized URL, over the hosts of the PoP that answer a health check. A host that leaves gives up only its own objects and takes only those back |
| Security, limits, WAF, rules, usage and logs | Done once, on the host the visitor reached. The owner runs none of them and writes no log line for a peer's request |
| Origin | The host that contacts the origin applies the origin checks of [Proxy and origins](../guides/proxy-and-origins.md). The origin sees the visitor's address and scheme as before |
| Requests that skip the cache | Requests with `Authorization`, a `Range`, a cookie that is not ignored, an upgrade, or development mode never take the hop |
| Copies on the receiving host | An object is also stored where the visitor arrived once that host has been asked for it five times, each request at most a second after the one before (`EDGE_PEER_HOT_REQUESTS`, default 5). Such a copy expires no later than the owner's, except after the origin confirmed an unchanged object, when it lasts at most 10 seconds |
| Cache status | A miss that the owner answered from its cache is reported as that status, for example `HIT`, in the response header, the logs, analytics and usage. It is not counted as an origin request |
| Row sampling | A request is counted once, on the host the visitor reached |
| Purge | Every host applies every purge, as without the option. The request to the owner carries the epoch and URL purge generation of the asking host, and the owner uses the newer of the two, so a host that has not applied a purge cannot put the old object back |
| Two hosts with different cache settings | The owner refuses and the receiving host asks the origin itself, until both hold the same snapshot |

## When a host does not answer

The receiving host asks the origin itself, with the same checks, and the visitor sees no error. It does so when the owner:

- cannot be connected to within 300 ms, is drained, or fails its health check (one check a second),
- does not answer within the origin response timeout of the domain,
- does not have the domain, holds different cache settings, or cannot reach the origin.

The last case means an origin that is down is tried twice for a key another host owns: by the owner and then by the receiving host. A host that is hung rather than stopped can delay the requests that reach it by up to the origin response timeout until the health check marks it down.

## Security between the hosts

- The hop is HTTPS with a certificate on **both** sides. It uses TLS 1.3. When a network device between the hosts does not let TLS 1.3 through, it uses TLS 1.2 with forward secrecy and authenticated encryption; older suites are refused. Each PoP has its own certificate authority, made by Fleet. A certificate of another PoP is refused.
- When a host leaves a PoP, the next render replaces that PoP's authority. Redeploy every host of the PoP after you remove one.
- The listener is published on the host's private address only, and `firewall.sh` admits the other hosts of the PoP and drops everyone else.
- The listener answers only `GET` and `HEAD` for a domain the cell holds. It never proxies to a name the request chooses.
- Headers a visitor sends under `X-CDNF-Peer-` are removed before any request leaves the edge.

## Turn it on

1. Give the hosts the same `pop` label (see [Review your topology](review-your-topology.md)).
2. Turn the shared cache on for the PoP and deploy.

With the [private network](node-connections.md) on, that is all:

```bash
scripts/cdnfoundry-fleet peer-cache enable sin
scripts/cdnfoundry-fleet apply-config
```

`apply-config` first gives every two hosts of the PoP a path: a private network that both can prove, otherwise the encrypted tunnel. The tunnel and the firewall admit TCP `18601` to `18608` between those hosts only. A host that you add to the PoP gets its paths in the same way. A host that you remove or move to another PoP loses them, with its ports. `network plan` shows the paths before anything changes.

Without the private network, record each host's address on your own private network. IPv4, IPv6, or both; all hosts of the PoP need one family in common.

```bash
scripts/cdnfoundry-fleet peer-cache address sin-1 --ipv4 10.10.0.11 --ipv6 fd00:10::11
scripts/cdnfoundry-fleet peer-cache address sin-2 --ipv4 10.10.0.12 --ipv6 fd00:10::12
scripts/cdnfoundry-fleet peer-cache enable sin
scripts/cdnfoundry-fleet apply-config
```

An address you entered wins, also with the private network on. An installation that entered every address keeps them, and turning the private network on changes nothing for its shared cache. If some hosts of a PoP have an entered address and others none, the network joins the others, and a host tries the entered address first. To let the network choose for a host again, run `peer-cache address` with its name and no address.

An entered address must be private (for example RFC 1918 or `fd00::/8`). The cells of each host restart once. Hosts that are deployed at different moments cannot verify each other until both are done; in that time each asks the origin itself.

The private network refuses to turn off (`network disable`) while a shared cache uses it. Enter the addresses, or turn the shared cache off, first.

If the path between two hosts fails, each asks the origin itself, as in [When a host does not answer](#when-a-host-does-not-answer). `network status` names the broken pair.

**Expected result:** `scripts/cdnfoundry-fleet peer-cache status` lists the PoP as enabled with no problem and the addresses of each host, and on each host the container of each cell publishes TCP `18601` to `18608`. An object requested from two hosts is fetched from the origin once and the second response says `HIT`.

To turn it off, run `peer-cache disable sin`, then `apply-config`. Copies already stored stay until they expire.

The **Topology** review reports `peer-cache` when an enabled PoP no longer has two hosts, or, without the private network, a host has no address. The hosts then render without the option.

## With host network mode

A host in [host network mode](edge-host-network.md) can share its cache too. No port is published by Docker: the cell of number `N` itself listens on the host's private address, TCP `18600` plus `N`, and `firewall.sh` filters those ports on the input path. The private address must exist on the host when the cell starts. If it does not, the cell serves without the shared cache until it is restarted.

## Sizing and limits

| Bound | Value |
| --- | --- |
| Hosts in one PoP | 16 |
| Listener | One per cell, TCP `18600` plus the cell number |
| Which cells share | Cell `N` of a host asks cell `N` of the owner. A domain placed on another cell of the owner is fetched from the origin, not shared |
| Extra disk | None: copies use the four cache areas of the cell |
| Extra memory per cell | 8 MiB for the counts of repeated requests and 64 KiB for peer health |
| Connections to peers | At most 30 idle connections kept per worker |
| Added latency | One round trip on the private network plus the owner's lookup, for a miss of a key another host owns |

Several requests that arrive together for one object the receiving host does not keep can wait up to half a second on each other, as requests for one object that is not yet cached do.

The private network now carries the misses: size it for the cache miss traffic of the PoP, not only for control traffic.

To fetch a file once for all PoPs of a region, add a [regional cache tier](cache-tier.md).

## Without Fleet

A cell turns the option on with `EDGE_PEER_CACHE=true` (on the host network it also needs `EDGE_PEER_LISTEN` with its own private address and port) and reads `/run/peer-cache` (see [Configuration](../reference/configuration.md)). The directory holds `ca.crt`, `node.crt` and `node.key` (both server and client use, with the name `peer.cdnfoundry.internal`) and `peers.json`:

```json
{"schema_version": 1, "self": "sin-1", "members": [
  {"name": "sin-1", "addresses": ["10.10.0.11"], "port": 18601},
  {"name": "sin-2", "addresses": ["10.10.0.12"], "port": 18601}
]}
```

The list is read again every five seconds. A list that cannot be read or is refused leaves the previous one in use. A cell with a missing or refused certificate starts and serves without the option and says so in its log.
