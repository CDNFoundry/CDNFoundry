---
title: Watch how addresses are reached and routed
description: Internet Intelligence measures addresses from your edges, reads their public routing, and says where a problem probably is.
---

# Watch how addresses are reached and routed

Internet Intelligence answers three questions about an address, a network or a name: can it be
reached from your edges, how does the Internet route it, and who holds it.

**The problem it solves:** visitors in Singapore say that `shop.example.com` is down, but it opens
from your desk. You open the target and see that the edges in Frankfurt and Ashburn get an answer
over IPv4 and IPv6, that both Singapore edges get none, and that their paths end at the same
router. RIPE RIS and RouteViews still see the network. So the server works, and the problem is on
the way from Singapore. You call the network provider, not the owner of the server.

**When it fails:** nothing that serves visitors depends on it. If an edge does not answer, its
measurement is missing and is never shown as an unreachable address. If a public source does not
answer, the page shows its state and the age of the last answer.

**Who needs it:** administrators who run their own network or who must explain an outage. Leave
it off if you only want to know whether an origin is healthy:
[active origin monitoring](proxy-and-origins.md) does that. In a new installation the pages are on and nothing is
measured until you name an address. An upgrade leaves it off. Domain users never see it.

## Turn it on

You need at least one edge that runs the **origin health-check worker**, a small container beside
the edge agent. A measurement runs there, never in the part that serves visitors.

1. In Fleet, allow the worker. A fleet made with 2.12.0 or later already allows it. An older one does not until you run:

   ```sh
   cdnfoundry-fleet configure-origin-probe --mode enabled
   ```

   In Fleet web it is **Features → Origin health-check worker**. Without Fleet, start the worker as described in
   [Manual Compose: origin checks](../deployment/manual/optional-features.md#scanner-and-probe) and skip step 4.
2. After an upgrade only: in the admin panel, open **Settings → Platform settings → Internet Intelligence**, turn on
   **Internet Intelligence is available**, and choose **Save changes**. The menu gets a group **Internet**.
3. After an upgrade only: turn on **Read public routing and registry data** if you also want routing and registry data. Read
   [What leaves the platform](#what-leaves-the-platform) first.
4. Start the worker. Fleet runs it only while a platform setting needs it, so do this after step 2:

   ```sh
   cdnfoundry-fleet reconcile-origin-probe
   ```

5. Open **Internet → Internet overview**. After a minute, **Edges that measure** counts your edges.

If it stays at zero, see [No edge measures](#no-edge-measures).

To stop, turn the setting off. The pages disappear, the API answers 403, and nothing is measured.
Stored results stay until their age limit.

## Watch a target

**Example.** You want to know when an origin of your customers cannot be reached.

1. Open **Internet → Watched targets** and choose **Watch a target**.
2. Under **What to watch**, enter one of these:

   | You enter | Example | What happens |
   | --- | --- | --- |
   | Host name | `www.example.com` | Edges measure its IPv4 and its IPv6 address. Routing of its address is read |
   | Address | `198.51.100.7`, `2001:db8::7` | Edges measure it. Routing of its network is read |
   | Network | `2001:db8::/32` | Routing only |
   | AS number | `AS64500` | Routing only: the networks it announces and its neighbours |

3. Choose the checks, the port, and how often to measure: every 15 minutes to once a day.
4. For your own network, enter its **Expected origin AS numbers**. You then get an incident when
   somebody else announces it.
5. Choose **Watch target**. The first results appear on the target within about two minutes.

Several edges measure one target, 3 unless you change it. They are taken from different places first, and
the same edges measure it again, so that today's numbers can be compared with yesterday's.

## The checks

| Check | What the edge does | What it tells you |
| --- | --- | --- |
| Ping | 10 echo requests | Latency, jitter, and loss |
| TCP | Opens 5 connections to the port | Whether the service accepts connections, also where ping is blocked |
| Path | Asks up to 30 routers on the way | Where the path goes and where it stops |
| Path MTU | Sends packets that may not be split | The largest packet that gets through. A small value explains pages that hang after the first bytes |
| DNS | Asks the edge's own resolver for both address types | The answer code, the addresses, and whether the resolver validated DNSSEC |
| HTTP and TLS | One `GET /`, without following a redirect | The status code, the time to the first byte, and whether the certificate is valid |

How to read them:

- **No answer to ping alone is not an outage.** Many servers ignore ping. An address counts as
  not answering only when a connection also fails, or when ping and path both stay silent.
- **Loss at one router in the path is not loss.** Routers answer such questions with low
  priority. Look at the last line.
- **Refused** means that something at the address answered: the address is reachable and the port is closed.
- **No route on this edge** means that the edge has no network of that address family. It says nothing
  about the target.
- **Not validated** under DNSSEC means that the edge's resolver did not check the signatures, or the
  zone has none. **Invalid** means that the check failed.
- A host name with several addresses is measured on one IPv4 and one IPv6 address.

## Routing

With public sources on, the platform reads how other networks see the target from two independent
collections, [RIPE RIS](https://ris.ripe.net/) and [RouteViews](https://www.routeviews.org/). It reads them once an
hour, and less often when many targets share the daily number of questions.

| Word | Meaning |
| --- | --- |
| Origin AS | The network that announces the address range to the Internet |
| Upstreams | The networks through which most observers reach it |
| Seen by | How many observers have a route to it. RouteViews does not say how many could have one |
| RPKI **Valid** | A signed record (ROA) of the holder allows this origin AS |
| RPKI **Invalid** | A ROA exists and does not allow it. Networks that check RPKI drop the route |
| RPKI **No ROA** | The holder published no record. Common, and not an error |

**Routing changes** lists what is different from the last reading: announced, withdrawn, another
origin AS, other upstreams, more specific networks, another RPKI state, and a route that changes often. A change
shorter than the time between two readings is not seen. An empty answer counts as a withdrawal only when the source was
current. The two collections listen at different places, so small differences between them are normal.

## Incidents

The platform compares the results every minute and opens an incident when fixed rules match.

| Incident | Opens when |
| --- | --- |
| Unreachable | No edge gets an answer |
| Unreachable from some places | Some edges get an answer and others do not |
| One address family fails | It answers over IPv4 and not over IPv6, or the other way round |
| Name does not resolve | The resolver of an edge gives no usable answer, or DNSSEC fails |
| TLS fails | The certificate is expired, has the wrong name or is not trusted, or the handshake fails |
| Slower than usual | An edge measures more than twice its usual latency, and at least 30 ms more. It needs ten earlier results of the last seven days |
| Not announced | Every collection that answered lately sees no route where there was one |
| Unexpected origin AS | An AS number outside your expected list announces the network |
| RPKI invalid | A collection sees a route that the ROAs do not allow |

- An edge must see the same problem in 2 rounds in a row (a setting). One observation never opens an incident from
  measurements.
- **What was measured** lists facts with the edge or the source that saw them. **Likely cause** is a
  conclusion from them, and can be wrong.
- **Confidence** is high when several edges or both collections agree, and low when only one
  saw it.
- A routing change of the last 90 minutes is named beside a problem as a lead, not as the cause.
- An incident recovers only when new results show that the problem is over. Without new results it stays
  open.

A new incident and its recovery are sent as the event **Internet incident** to the platform
[notification channels](notifications.md), unless you turn off **Notify about incidents** for the target.

## Ask once

**Internet → Look up and measure** works for any public value, without watching it.

- **Measure** sends the chosen checks from the edges now. It takes up to two minutes.
- **Look up** shows the registry entry (the holder, the country, the dates) from the five regional
  registries, or the registration of a domain, and the routing as both collections see it now. It is
  shown when public sources are on. Contact persons in registry entries are not read or stored.

Both are written to the [audit log](../handbook/admin/security-and-access.md#audit-logs) with the value.

## What leaves the platform

| Goes to | What | When |
| --- | --- | --- |
| The target itself | Test packets from the addresses of your edges | Every round, and when you choose **Measure** |
| RIPEstat and RouteViews | The address, network or AS number | Every reading, and when you choose **Look up**. Only with public sources on |
| IANA and the registry that holds it | The address, network, AS number or domain | When you choose **Look up**. Only with public sources on |

No key, account, visitor address or domain list is sent. The control node asks the public sources, over
HTTPS. The edges never contact them.

Measure only addresses that you run or may test. To the other side the packets come from your edges.

## What is refused

Loopback, link-local, metadata, multicast, reserved and private addresses, internal names, and the
platform's own names and addresses are refused. A name is resolved again before every round, and each of its addresses
is checked again.

There are two exceptions. A domain that is proxied by this CDN resolves to your own service addresses. It can be
measured on ports 80 and 443, the ports visitors use, and is refused on any other port.

A **watched** address may be private when it is inside **Platform settings → Origin
destination safety → Allowed private origin networks**. It is then measured and never named to a public source.

## Through the API

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" -H "Content-Type: application/json" \
  -d '{"value": "www.example.com", "checks": ["ping", "tcp", "http"], "interval_minutes": 30}' \
  https://panel.example.com/api/admin/internet/targets

curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" -H "Content-Type: application/json" \
  -d '{"q": "198.51.100.7"}' https://panel.example.com/api/admin/internet/diagnostics
```

The first call answers `201` with the target. The second answers `202` with an `operation_id`: read
`GET /api/operations/{operation_id}` until it ends, then the results under
`GET /api/admin/internet/measurements`. Every call needs an administrator. See the
[API reference](../reference/api/endpoints.md).

## Limits

- At most 50 watched targets. An edge measures one address at a time, for at most 45 seconds.
- The view is that of your edges and of two collections, not of the whole Internet. With one edge, a problem near that
  edge cannot be told apart from a problem at the target.
- There is no measurement from places where you have no edge.
- History is kept for 30 days (a setting).

All numbers are in the [limits reference](../reference/limits.md), and all settings in
[Platform settings](../reference/platform-settings.md#internet-intelligence).

## No edge measures

| You see | Do this |
| --- | --- |
| **No edge can measure**: no edge is connected | Open **Edges** and bring one back. An edge must have sent a heartbeat lately |
| **No edge can measure**: no edge runs the worker | Do steps 1 and 4 of [Turn it on](#turn-it-on). The edge must run 2.12.0 or later |
| **Not measured**: this is an IPv6 address | No measuring edge has IPv6. Measure the IPv4 address or the host name, or give an edge IPv6 |
| Your servers run without Fleet | Start the worker on each edge host: `dc --profile edge --profile origin-probe up -d --wait`. See [Manual Compose](../deployment/manual/optional-features.md) |
| Fleet did not start the worker | The setting was still off when you deployed. Run `cdnfoundry-fleet reconcile-origin-probe` |
| **No route on this edge** for IPv6 | The edge host has no IPv6 network, or its containers do not. See [Edge host network](../operations/edge-host-network.md) |
| **Not possible on this edge** for ping or path MTU | The host does not let containers send ping. TCP and HTTP still work |
| **Did not answer** at a public source | The control node needs outbound HTTPS. The next reading tries again |
| **Daily question limit reached** | Raise **Questions to public sources per day**, or watch fewer targets |

## Related

- [Internet screens](../handbook/admin/internet.md) in the Admin handbook
- [Investigate](investigate.md), for the traffic of an address on your platform
- [Proxy and origins](proxy-and-origins.md), for origin health checks
