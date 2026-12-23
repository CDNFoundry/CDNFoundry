---
title: Edge host network mode
description: Let the cells of one edge host listen on the pool addresses themselves, without the gateway relay, and go back.
---

# Edge host network mode

Host network mode is an optional way to run one edge host. The cells listen on the pool service addresses themselves, and the [edge gateway](gateway-ingress.md) holds no listener, so no process copies bytes between a visitor and a cell. It is off by default, and you turn it on for one host at a time.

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

## Check and troubleshoot

- `scripts/cdnfoundry-fleet doctor` adds a **Host network mode** check for each host that has a stage.
- [Review your topology](review-your-topology.md) reports a host that has the mode but no runtime store.
- A cell that cannot take its addresses keeps its previous listeners, logs `could not take its addresses yet`, and retries each second. After 10 seconds the edge agent reports the listener and the gateway as not ready in its heartbeat, and logs `host_listeners_missing`. Check that the host owns the address and that no other program listens on port 80 or 443.
- The gateway metrics stay up and report no listeners. Gateway traffic and connection metrics stop counting on this host; cell metrics and logs continue.

## Limits of this mode

- A cell on the host network shares the host's network namespace. The origin destination rules still refuse loopback, link-local, metadata, private platform, and proxy-loop addresses.
- One cell serves a pool. Draining or restarting that cell interrupts the pool on this host until the next cell of the pool takes the addresses, or until the cell is back.
- A resumed TLS session is not counted by the per-source handshake limit of a cell.
- HTTP/3 is not part of this mode.
