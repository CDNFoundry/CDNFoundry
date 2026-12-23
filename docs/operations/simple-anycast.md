---
title: Simple Anycast pools
description: Operate pool-owned service pairs without giving CDNFoundry control of BGP.
---

# Simple Anycast pools

You will set up a service pool that uses one public IPv4 address, and optionally one IPv6 address, on several edges (PoPs). You need an address pair that your network operator or provider has approved, and at least one enrolled edge with free cell slots. Anycast means several locations share one IP address. The network routes each client to a nearby location.

For example, edges in Frankfurt and Singapore both use `198.51.100.50`. Your network announces that address from both places, and a visitor in Asia is usually routed to Singapore.

**When a location fails:** DNS keeps publishing the same address while another location is ready. Your network must stop announcing the address from the failed one, by hand or with [route health](#route-health).

**Who needs it:** operators who own or are allowed to announce an address range and control its routing. Everyone else uses [one address per PoP](pool-service-endpoints.md).

Simple Anycast lets an approved service pool use one public IPv4 address and
optional IPv6 address across several explicitly attached edges or POPs. The
pool owns the pair in PostgreSQL. Each edge endpoint is only a participation,
readiness, revision, and withdrawal record; it does not duplicate the pair.

::: danger CDNFoundry is not a BGP controller
CDNFoundry maps the advertised service addresses to local gateway addresses that you provision. It publishes the service addresses in authoritative DNS.
CDNFoundry never installs FRR or BIRD, stores router credentials,
runs arbitrary network commands, announces a prefix, or withdraws a BGP route.
The network operator or provider must approve the prefix and independently
advertise, steer, withdraw, restore, monitor, and record routing changes.
:::

## Provision a pool

One distinct Anycast IPv4 and optional IPv6 pair equals one service pool. Two different address pairs require two
pools. Choose `shared` for normal CDN traffic. `reserved`, `dedicated`, and
`quarantine` change workload isolation only; they do not change Anycast routing,
select edges, or reserve cells automatically.

Pool and edge creation consume no cells. Every cell and participating edge is
an explicit operator choice. With eight slots on an edge, one pool may use any
chosen number of those slots. More than eight pools may exist, but an eight-slot
edge can participate in at most eight pools when each uses one cell. Pools that
do not participate on that edge consume zero slots there.

<div class="steps">

1. In **Infrastructure → Service pools**, create a bounded pool and select
   **Simple Anycast**. Creation only saves the disabled pool and address pair.
2. Enter the approved public IPv4 address and, when routed, IPv6 address. At
   least one family is required. Private, special-purpose, management, existing
   Geo-Unicast, and other Anycast addresses are rejected.
3. On each intended edge, use **Cells → Assign service pool** to assign at
   least `minimum_ready_cells` slots to the pool. Assign more only when that
   edge should give the pool more local capacity. Assigning the first cell
   automatically creates that edge's participation and inherits the pool pair;
   there is no Anycast endpoint form.
4. Confirm the automatically created participation row shows the pool's IPv4
   and optional IPv6 pair. Additional cells on the same edge reuse that row.
5. Enable the pool after all intended endpoints and cell assignments exist. Confirm the
   same pair appears in each edge gateway candidate and becomes `ready` only
   after local gateway acknowledgement.
6. On each edge, assign distinct local addresses, configure the approved
   routing or layer-4 translation, and map every service address through
   `EDGE_GATEWAY_ADDRESS_MAP`. The public Anycast pair is never a host bind.
7. Have the network operator advertise the approved prefix. Verify routes and
   real HTTP/HTTPS traffic from independent external vantage points before
   assigning production domains.

</div>

Routing mode cannot change while a pool is enabled or has endpoints. Withdraw
and remove endpoint participation first. Pool address edits increment endpoint
candidates and return them to `pending` until gateways acknowledge the new
revision.

There is no fleet-wide reconcile or automatic assignment step. Creating a new
edge also leaves all of its slots unassigned. Automation is limited to the
selected edge: assigning its first Anycast cell creates participation, and
unassigning its final cell while the pool is disabled removes participation.

To delete a pool, disable it, move away every domain, and unassign every cell.
For Geo-Unicast, also withdraw and remove its manual endpoints. The guarded
**Delete** action then removes the empty pool.

## Check status and failure behavior

`ready` means every attached endpoint is locally ready. `degraded` means at
least one is ready and at least one attached POP is not. `withdrawn` means the
pool is disabled/withdrawn or no attached endpoint is ready. DNS publishes the
pair while at least one endpoint remains ready, so one POP failure does not
rewrite the pair or corrupt another POP's local state.

CDNFoundry withdrawal removes gateway candidates and DNS publication; it does
not withdraw the external route. Coordinate this with the operator/provider,
record timestamps and route evidence, then verify withdrawal and restoration
from multiple external networks. Never infer BGP health solely from the
control-plane `ready` signal.

## Route health {#route-health}

An edge host can tell your route speaker whether it should be announced. This is optional and off by default. The edge agent writes a small signed statement that says `serve` or `withdraw`. Your speaker (for example BIRD or ExaBGP) reads it and announces or withdraws the site's prefixes. CDNFoundry still never runs BGP and never changes a route.

The statement is one line and its signature:

```text
v1 state=serve issued=1760000000 expires=1760000005 edge=<edge id> reasons=-
<base64 ECDSA P-256 signature of the line above>
```

The agent writes it every second and it expires after five seconds. A missing, expired, altered, or unsigned statement means withdraw, so a stopped or hung agent withdraws the host.

### When a host says withdraw

| Reason | Meaning | Returns when |
| --- | --- | --- |
| `requested` | The edge is drained or disabled in the control plane, or someone ran `--route-withdraw` on the host | The request is removed |
| `not_synced` | The host has no activated runtime yet | It activates one |
| `cells_not_ready` | For one service address, no cell that serves it answers as ready. With no domains yet, no cell at all is ready | A cell answers |
| `gateway_not_ready` | The edge gateway does not report ready (only when `EDGE_GATEWAY_STATUS_URL` is set and the host does not use [host network mode](edge-host-network.md)) | It reports ready |
| `store_stale` | The host stayed behind newer state for longer than `EDGE_ANYCAST_STORE_LAG_SECONDS` while the control plane or hub was answering | It catches up |
| `disk_full` | Free space on the agent state, runtime, or store filesystem is under `EDGE_ANYCAST_DISK_MIN_FREE_PERCENT` | Free space is twice that share |
| `uplink_saturated` | Received or sent traffic stayed above `EDGE_ANYCAST_UPLINK_SATURATED_PERCENT` of `EDGE_ANYCAST_UPLINK_MBPS` for 10 seconds | Traffic is 15 points under that share |
| `recovering` | Every check passes but the hold time has not ended | The hold ends |

Three failed checks in a row, one second apart, withdraw the host. A request withdraws at once. The host says `serve` again only after every check has passed for the whole hold time (`EDGE_ANYCAST_HOLD_SECONDS`), so a flapping service does not move the route back and forth. A restarted agent keeps a `serve` that is under one minute old.

In [host network mode](edge-host-network.md) one cell holds each service address. That cell must be ready and hold the address, or the host says `cells_not_ready`. A change of addresses has 10 seconds to finish.

One broken cell does not withdraw a host while another cell serves the same address. Moving a whole site because of one cell could move the same fault to every site in turn.

### A control-plane outage never withdraws a host

A host that serves its last valid state stays announced when the control plane or a hub is unreachable. `store_stale` counts time only while the source answers and names state newer than the host holds. The count starts when the host first learns of the newer state, or at most 3 seconds earlier. Time spent in an outage is not counted, also when the outage starts while the host is behind. A host that was already stale stays withdrawn until it catches up. A change that the host rejects as invalid is not counted either, because every host would reject it at the same moment.

::: warning A shared fault can withdraw every host
A large change that no host can apply within the lag limit, or saturation that reaches every site, can make every host say `withdraw` at once. Decide what your routers do then, for example keep the last announcement when no site is left. Raise `EDGE_ANYCAST_STORE_LAG_SECONDS`, or set it to `0`, before a very large bulk change. The alert **EveryEdgeRouteWithdrawn** reports this case.
:::

### Turn it on for one host

1. On the control node, run `cdnfoundry-fleet update-node --node NAME --extra-env EDGE_ANYCAST_HEALTH=true`, then deploy the node. A manual Compose install sets the same variable in the host's `.env.prod` and recreates `edge-agent`.
2. Set `EDGE_ANYCAST_ADDRESSES` to the local gateway addresses of the anycast pools (the right-hand side of `EDGE_GATEWAY_ADDRESS_MAP`; in host network mode, the service addresses the cells hold), separated by commas. A problem in another pool, such as a quarantine pool, then does not withdraw the site. Empty means every address counts.
3. To watch the uplink, set `EDGE_ANYCAST_UPLINK_MBPS` to the link speed and `EDGE_ANYCAST_UPLINK_SOURCE` to `/sys/class/net/<interface>/statistics` of the host's public interface.
4. Find the statement on the host: `docker volume inspect <project>_edge-route-health` and read `Mountpoint`. That directory holds `route-health` and `route-health.pub`.
5. Copy `route-health.pub` once to a place only your route speaker's administrator can write, such as `/etc/cdnfoundry/route-health.pub`. The key stays the same across agent restarts and identity renewals.
6. Check it: `route-health-check.sh <directory>/route-health /etc/cdnfoundry/route-health.pub` exits `0` for serve and another status for withdraw. The script is in `deploy/production/anycast/` and needs only `openssl`.

The change took effect when the check exits `0` on a healthy host and the metric `cdnfoundry_edge_route_withdrawn` shows the host.

### Connect your route speaker

`deploy/production/anycast/route-speaker-bird.sh` is an example for BIRD 2. It enables two static protocols while the check passes and disables them otherwise. Define them disabled in your BIRD configuration:

```text
protocol static anycast4 { disabled; ipv4; route 192.0.2.10/32 blackhole; }
protocol static anycast6 { disabled; ipv6; route 2001:db8::10/128 blackhole; }
```

```sh
route-speaker-bird.sh <directory>/route-health /etc/cdnfoundry/route-health.pub anycast4 anycast6
```

Export those protocols to your router. BIRD keeps its last state if the script dies, so also run `birdc disable` for both protocols when your service manager stops the script (for systemd, `ExecStopPost=`). ExaBGP users call the same check from their health process. The statement is short-lived, so keep the host clock synchronized.

### Maintenance

A Fleet or panel drain of the edge withdraws it: the agent learns it from its next heartbeat and keeps the instruction through a control outage. To withdraw one host without the control plane, run `docker compose exec edge-agent /usr/local/bin/edge-agent --route-withdraw`, and `--route-restore` to give it back. Draining every anycast edge withdraws every site, because the control plane does not refuse that for anycast pools.

## Capacity and DDoS boundary

Anycast can distribute reachable traffic only while routes, transit, uplinks,
gateway capacity, and healthy cells remain available. CDNFoundry provides no
upstream volumetric scrubbing and cannot protect an already saturated physical
uplink. Set provider alerts and accepted saturation thresholds, retain
Geo-Unicast comparison traffic, and rehearse provider-operated withdrawal.
