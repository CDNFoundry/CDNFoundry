---
title: Edge host network mode
description: Let the cells of one edge host listen on the pool addresses themselves, without the gateway relay, offer HTTP/3 there, and go back.
---

# Edge host network mode

Host network mode is an optional way to run one edge host. The cells listen on the pool service addresses themselves, and the [edge gateway](gateway-ingress.md) holds no listener, so no process copies bytes between a visitor and a cell. It is off by default, and you turn it on for one host at a time.

## The problem it solves

Normally the gateway accepts each connection and copies every byte between the visitor and the cell. On a busy host `fra-1` that serves large downloads, that copying costs CPU. In host network mode the visitor's connection goes straight to the cell. It is also the only mode that offers [HTTP/3](#http3).

**When it fails:** if turning it on does not work, Fleet returns the host to the gateway path. While it is on, one cell serves a pool on the host, so restarting that cell interrupts the pool there until a cell takes over.

**Who needs it:** hosts that are short of CPU because of the relay, or that should offer HTTP/3. Otherwise keep the gateway path.

## What changes

| | Gateway path (default) | Host network mode |
| --- | --- | --- |
| Who accepts TCP 80 and 443 | The gateway, which relays to a cell over the edge network | The cell of the pool, on the pool's own addresses |
| Pool separation | The gateway routes by address and name | By address: a cell opens only the addresses of its pool |
| Cells that serve a pool | The cells bound to it share its traffic | One cell, the first in slot order. The other cells of the pool hold the same configuration and are standbys |
| Connection limit per source address | The gateway | The host firewall, with the same number, on TCP 80 and 443 |
| TLS handshake limit per source address | The gateway | The cell (an IPv6 source counts per /64) |
| Cell status and control | TCP 9080 on the edge network | A unix socket that only the cell and the edge agent mount, and 127.0.0.1 for the health check |
| Origin name lookups | Docker's resolver | The resolvers in the host's `/etc/resolv.conf` |

No cell binds a fixed public port and no two pools share an address, so traffic for one pool never reaches a worker of another. The edge agent refuses a configuration that binds one address to two pools or one cell to two pools, and keeps the previous generation.

## Before you turn it on

- The [runtime store](runtime-generations.md#the-runtime-store) is on for the host, deployed, and checked. Both Fleet and the edge agent refuse the mode without it.
- The host runs a release that has the mode. An older cell image fails to start in this mode, and Fleet returns the host to the gateway path.
- Every other configuration change is deployed, and no rollout in waves is held.
- Each pool has enough capacity on one cell. Raise `EDGE_CELL_MEMORY`, `EDGE_CELL_CPUS`, and `EDGE_WORKER_CONNECTIONS` with `update-node --extra-env` if the default limits of a cell are too small for the traffic of a whole pool.
- The kernel offers the `connlimit` match of iptables. The firewall script stops if it does not.

## Turn it on

<div class="steps">

1. Turn on the runtime store: `scripts/cdnfoundry-fleet update-node --node NAME --extra-env EDGE_RUNTIME_STORE=true`, then `scripts/cdnfoundry-fleet apply-config`. Check the PoP.
2. Run `scripts/cdnfoundry-fleet host-network enable NAME`.
3. Fleet first moves the cells to the host network, where they listen only on loopback ports that the gateway already targets. The gateway keeps serving.
4. Fleet then tells the edge agent to give the cells their addresses. The gateway releases its listeners and finishes the connections it already relays.
5. Read the result: `scripts/cdnfoundry-fleet host-network status NAME` shows the stage `active`, `gateway_listeners` as `0`, and the cells that hold addresses.

</div>

New connections to the host are refused for a few seconds while the gateway hands the addresses over (about 3 seconds in the local test). Run it at a quiet time, or [drain the PoP](../handbook/admin/index.md) first. Turning the mode off causes the same kind of gap, under 1 second in the local test.

Fleet checks each step. If a step fails, or a public port that answered before stops answering, it returns the host to the gateway path and says why.

## Turn it off

Run `scripts/cdnfoundry-fleet host-network disable NAME`. The cells release the addresses, the gateway takes them back, and only then do the cells return to their container networks. The edge agent needs the control plane for the hand-back. If the control plane cannot be reached, the command fails and the cells keep serving on the addresses; run it again later.

Turn the mode off before you roll the host back to a release that does not have it, and before you turn the runtime store off.

## HTTP/3 {#http3}

HTTP/3 is a newer way for a browser to talk to a website. It sends the same requests and gets the same pages as HTTP/2, over UDP (a protocol called QUIC) instead of TCP.

The problem it solves: a visitor opens `www.example.com` on a phone and the mobile network loses some packets. The page loads many files over one connection. With HTTP/2, one lost packet makes every file behind it wait until the packet is sent again. With HTTP/3, only the file that lost the packet waits, and the others keep arriving. Opening the first connection takes about as long as with HTTP/2, because this setup first checks the visitor's address.

If UDP 443 is blocked, at the visitor's office or in a firewall you forgot, the browser uses HTTP/2. Nothing breaks and the visitor sees the same page.

Turn it on when your visitors are often on mobile or unreliable networks. Leave it off if you cannot open UDP 443, or if your visitors are mostly servers and scripts, which rarely use HTTP/3. The port that must be open is UDP 443, for IPv4 and IPv6, in addition to TCP 80 and 443.

A host in this mode serves HTTP/3 on UDP 443 of the same pool addresses as HTTP/2. It is off by default, and only a host in the `active` stage can offer it, because the gateway carries no UDP.

### Turn HTTP/3 on

<div class="steps">

1. Allow UDP 443 to the pool addresses, IPv4 and IPv6, in every firewall in front of the host: cloud security groups, provider filters, and the host's own rules.
2. Run `scripts/cdnfoundry-fleet host-network enable-http3 NAME`. The cells of the host restart, so connections on this host are cut once.
3. Read the result: `scripts/cdnfoundry-fleet host-network status NAME` shows `"http3": true`.
4. From outside, request a site of this host with an HTTP/3 client, for example `curl --http3-only -sI https://www.example.com/`. The status line is `HTTP/3 200`.

</div>

Fleet returns the host to TCP only when nothing listens on UDP 443 after the change, for example because the release on the host is older or another program holds the port. It cannot test UDP from outside, so step 4 is yours.

Turn it off with `scripts/cdnfoundry-fleet host-network disable-http3 NAME`. `host-network disable` turns it off too.

### What visitors see

- A response over TLS carries `Alt-Svc: h3=":443"; ma=300`. A browser that reads it uses HTTP/3 for later requests, for at most five minutes without a new one.
- After you turn HTTP/3 off, no response carries the header. A browser that still remembers it finds UDP 443 closed and uses HTTP/2.
- A drained cell answers with `Alt-Svc: clear`.
- A client whose network blocks UDP stays on HTTP/2.
- A domain that allows HTTP/2 also allows HTTP/3. A domain limited to HTTP/1.1 in its proxy defaults gets no `Alt-Svc` header and answers HTTP/3 with `505`.
- Request logs and dashboards show the protocol as `h3`.
- One connection carries 1000 requests. Then NGINX tells the client to open a new one (`GOAWAY`), as it does for HTTP/2. Requests already on their way at that moment are not processed. The protocol lets the client send them again, and browsers do. A load tool that does not retry counts a few failed requests here, and the cell logs none of them.

### What protects it

Certificate selection, the `Host` and SNI check, the WAF and its score, request and rate-limit rules, bans, the request and connection limits, header and body limits, and usage accounting are the same as over HTTP/2, because the same runtime handles the request. In addition:

| Protection | Over QUIC |
| --- | --- |
| Address validation | Always on (`Retry`). A new client spends one more round trip before the handshake; a spoofed source never starts one |
| Amplification | Before validation NGINX sends at most three times what it received |
| 0-RTT | Off |
| Handshakes per source | The cell counts them per domain, as for TLS over TCP (an IPv6 source counts per /64) |
| Connections per source | The host firewall drops a new UDP 443 flow from a source that already holds as many as the TCP limit (`EDGE_GATEWAY_MAX_CONNECTIONS_PER_ADDRESS`, 256). A flow stays counted until the kernel forgets it, up to two minutes after the connection ends |
| Streams per connection | 64 |
| Packet filter | The [packet filter](fleet-engine.md#packet-filter) counts every QUIC packet in its UDP rate per source |

Behind carrier-grade NAT many visitors share one address. Raise the limit or the packet filter's UDP rate when they are refused.

### Reloads, routing, and several hosts

- A cell reloads only when its pool addresses change. A reload **can cut HTTP/3 transfers that are in progress**, and until the old NGINX workers exit **many new HTTP/3 connections can fail**; browsers then use HTTP/2. It does not happen on every reload: in testing, some runs lost every HTTP/3 transfer and most of the new connections, and others lost nothing. Plan for the worse case. The old workers exit when their last HTTP/1.1 or HTTP/2 connection ends, so one long download or WebSocket keeps that state for as long as it lasts. HTTP/2 transfers finish and new HTTP/2 connections work throughout. NGINX keeps QUIC connections across a reload only with its `quic_bpf` option, which needs the `BPF` and `NET_ADMIN` capabilities and more on a container that shares the host's network. The cells do not use it and get no extra capability for HTTP/3.
- For the same reason a client that changes its address or port in the middle of a connection, for example when a phone moves from Wi-Fi to a mobile network, opens a new connection.
- With one address per host, which DNS hands out, adding a host to a PoP moves no existing connection.
- With one address shared by several hosts through ECMP, a router spreads packets by address and port. Adding or removing a host can move packets of existing connections to a host that does not know them, and those connections break. TCP has the same limit. Resilient hashing on the router reduces it. CDNFoundry has no connection-ID aware load balancer.

## Check and troubleshoot

- `scripts/cdnfoundry-fleet doctor` adds a **Host network mode** check for each host that has a stage. For a host with HTTP/3 it also checks that something listens on UDP 443.
- HTTP/3 clients fail while HTTP/2 works: UDP 443 is blocked on the path. Check every firewall in front of the host.
- [Review your topology](review-your-topology.md) reports a host that has the mode but no runtime store, and a packet filter whose UDP rate is below the default on an HTTP/3 host.
- A cell that cannot take its addresses keeps its previous listeners, logs `could not take its addresses yet`, and retries each second. After 10 seconds the edge agent reports the listener and the gateway as not ready in its heartbeat, and logs `host_listeners_missing`. Check that the host owns the address and that no other program listens on port 80 or 443.
- The gateway metrics stay up and report no listeners. Gateway traffic and connection metrics stop counting on this host; cell metrics and logs continue.

## Limits of this mode

- A cell on the host network shares the host's network namespace. The origin destination rules still refuse loopback, link-local, metadata, private platform, and proxy-loop addresses.
- One cell serves a pool. Draining or restarting that cell interrupts the pool on this host until the next cell of the pool takes the addresses, or until the cell is back.
- A resumed TLS session is not counted by the per-source handshake limit of a cell.
- WebSocket stays on HTTP/1.1: a browser opens it over TCP also for a site it loads over HTTP/3.
