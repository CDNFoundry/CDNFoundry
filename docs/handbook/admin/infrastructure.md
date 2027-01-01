---
title: Infrastructure screens
description: Edges, Service pools, DNS primary, and System DNS identity in the admin panel. What each shows, the actions on it, and how a change reaches the servers.
pageClass: cdnf-wide
---

# Infrastructure screens

The **Infrastructure** group of the admin menu (**Topology**, **Edges**, **Service pools**, **DNS primary**, and **System DNS identity**) shows the platform's servers as
the control plane sees them. These screens record what each server should do and
show what it reports. They never log in to a server: Fleet installs and removes
hosts, and each server pulls its configuration from the control plane.

For example, before you take `fra-1` down for maintenance, you drain it here so that visitors are sent to other edges.

## Topology

**Where:** **Infrastructure → Topology**, at `/admin/topology`.
**Who:** administrators.

<Screenshot name="admin-topology" alt="The Topology page: the telemetry row with its event rate on top, then the control plane, DNS clusters, regional hubs, and PoPs in region rows and role columns, with a line legend under the map." caption="Topology. The platform as the control plane records it." />

**Topology** draws the platform from what the control plane already records. The **Telemetry** row at the top shows the path of
analytics events. Below it, rows are regions and columns are roles: the control node and its standby, each DNS cluster,
each regional hub, and each PoP. Each box shows the name, a note, and a dot with its health; the health is also a word in
its details, so color is never the only signal. The name of a region is followed by its number of PoPs and how many are failed
or disabled. The page reads the same bounded graph as the administrator topology API and changes nothing.

A line is drawn only for a relation the control plane records or Prometheus measures:

| Line | Drawn between | It is current when |
| --- | --- | --- |
| **Heartbeat to control** | Control and each PoP or hub | The PoP or hub reported inside the edge heartbeat window |
| **Reads the change log from its hub** | A PoP and the hub its agent reported | The agent reported that source inside the heartbeat window |
| **Zone updates from control** | Control and each DNS cluster | Never: the last health test is shown as **Recorded**, because no freshness window says it is current |
| **Control replication** | The active and the standby control node | The standby reported in the last 5 minutes |
| **Telemetry events** | PoPs and DNS, Vector, and ClickHouse | Events moved in the last 5 minutes |
| **Metrics read by Prometheus** | Vector, ClickHouse, and Loki, each to Prometheus | The last scrape of that service succeeded |

A line is **Current**, **Stale** (reported, but not recently), **Failed**, **Recorded**, or **Not reported**. Each has its own
pattern in the legend. No line moves.

**Heartbeat to control** starts hidden, because one line per PoP would cover the map and the dot of a PoP already says whether
it reports. Select a node to see all of its own lines.

The number on the line between Vector and ClickHouse is the average number of events per minute that Vector sent to ClickHouse
over the last 5 minutes. *Losing 12 events/min* on a failed line means Vector dropped events it could not store. *No events*
means nothing was sent. A box with *Did not answer* failed its health check, which waits at most 2 seconds. Without
Prometheus the row is still drawn, and its lines say **Not reported**.

1. Open **Topology**. The map opens at full width from the top. Drag to see more, or press **Zoom out**.
2. Select a node, or focus it and press **Enter**. The side panel shows its kind, health, version (the agent version of a
   PoP or hub), region, cells, last report, and its lines, and the map dims the lines of other nodes. A PoP, hub, or edge links to its page under **Edges**.
   Select the node again, select an empty part of the map, or press **Close details** or **Escape** to close it.
3. Press **Zoom in**, **Zoom out**, or **Reset view**, or press `+`, `-`, and `0` with the map focused. Drag to pan, or use the
   arrow keys. Hold Ctrl and scroll to zoom with the wheel.
4. Press **Full screen**, or press `f` with the map focused. **Escape** leaves full screen.
5. Select or clear a box under the map to show or hide one kind of line. The selected node shows its own lines either way.

**Expected result:** health and line states update every 10 seconds while the tab is visible and stop while it is hidden. If
a PoP is added or removed, the page says so and offers **Reload the map**. With ClickHouse down the page still loads, and
only the **Telemetry** row shows *Failed*.

The page reads the same payload as `GET /admin/system/topology`, at most 15 seconds old for the telemetry row. Each node carries `id`, `kind` (`control`, `dns`, `hub`,
`edge`, `cell`, or `telemetry`), `label`, `status`, `detail`, `version`, `region`, `cells`, `reported_at`, and `url`. Each link
carries `from`, `to`, `kind` (`heartbeat`, `changelog`, `zone`, `replication`, `cells`, `telemetry`, or `metrics`), `status`,
`activity` (`live`, `stale`, `failed`, `recorded`, or `unknown`), and `label` (the event rate, or null). Cells are in the API payload but are counted in their PoP
on the page, not drawn.

The map draws at most 60 nodes. A column in one region shows the first 6 nodes and one dashed box such as *+5 more pops*,
whose health is the worst of the nodes it holds and whose side panel lists their names. The graph holds at most 200 PoPs
and 50 hubs. Hardware such as processor and memory is read by Fleet and is shown on its [Topology page](../../operations/fleet-web.md#fleet-map), not here, because
the control plane does not record it.

## Edges

**Where:** **Infrastructure → Edges**, at `/admin/edges`.
**Who:** administrators.

<Screenshot name="admin-edges" alt="The Edges list in the admin panel, showing each PoP and regional hub with its kind, status, serving state, where it reads the change log from, location, heartbeat, and version drift." caption="Edges. One row per point of presence and per regional hub." />

An edge is one point of presence: a host that serves traffic through up to
eight cells. The list also shows each [regional hub](../../architecture/regional-hubs.md),
which relays the change log and serves no traffic, and each
[DNS-only node](../../operations/dns-nodes.md#add-a-node), which answers DNS and
serves no HTTP. **Kind** says *PoP*, *Hub* or *DNS node*, and the **Kind** filter
narrows the list to one of them. The list shows
each edge's **Status**, where it **Reads from**, its **Location**, when the
**Control last heard** from it, whether other PoPs see it **Serving**, and
**Version drift** between the versions it runs and the ones it
should run. **Agent** and **Cells** are off until you turn them on with the columns button.

| Column | Healthy looks like |
| --- | --- |
| **Kind** | *PoP* for a host that serves traffic, *Hub* for a regional hub, *DNS node* for a host that serves DNS only |
| **Identity authority** | Shown only while the [identity authority is being replaced](../../operations/identity-authority.md). *New* when the host has an identity from the next authority, *Old* when it has not moved yet, *Not enrolled* when it has none |
| **Reads from** | The hub's name when a hub answers, *Control* after a fallback to the control plane. *Not reported* until the agent sends its first source, and *Unknown* when it names a host that is not an enrolled hub. A hub or DNS node shows *Not applicable* here and under **Serving** |
| **Status** | *Active* |
| **Control last heard** | Seconds or a minute ago. An edge that stops sending heartbeats becomes stale and is taken out of new placements |
| **Serving** | *Serving*: other PoPs reach it. *Not serving* or *Unknown* needs a look, whatever the heartbeat says |
| **Version drift** | None |

**Reconcile all domains**, above the list, queues a rebuild of every domain's
edge configuration. Use it after a platform-wide change that did not start one
by itself; follow it under **Operations**.

### The page of one edge

Select an edge to open it.

<Screenshot name="admin-edge-view" alt="An edge's page with live edge status, gateway readings, versions, identity expiry, and the cells and pool endpoints tables." caption="An edge's page. The tables below list its cells and the pool endpoints it publishes." />

It shows the agent and runtime versions it reports and should run, the
**Traffic listener** (*Ready*, *Updating* while the gateway loads a change made
less than two minutes ago, or *Not ready*), the gateway's listeners, routes, and
connections, the latest deployment rejection, the upload
scanner, and when its identity certificate expires. Below are its **Cells** and
**Pool endpoints**.

**Served log sequence** and **Behind the log** matter for an edge that
[fills its store from the change log](../../operations/runtime-generations.md#fill-the-store-from-the-change-log).
The first is the last change log sequence its cells serve. The second counts the
published entries after it. For example, after you change a platform setting,
`fra-1` may read *1 entry* for a few seconds and then *Up to date*.

| Value | Meaning |
| --- | --- |
| *Up to date* | The edge serves everything published |
| *1 entry*, *12 entries* | Entries it has not applied yet. A number that stays or grows needs a look: see the agent log |
| *More than 1,000 entries* | It is far behind. The count stops there |
| *Not serving from the log*, *Not applicable* | The log does not hold this host's location yet, so it serves from its per-host files |
| *Not reported* | The agent has not sent a sequence. This is normal with the mode off |

The edge API (`GET /admin/edges/{edge}`) returns the same numbers in
`change_log_position`: `served_sequence`, `published_sequence`,
`entries_behind` (at most 1,000), and `more_behind`.

In **Cells**, **Cache size** is the disk the cell's content cache may use, as the
cell reports it. It reads *Not reported* until the edge runs 2.8.1 or later. To
raise it, set `EDGE_CACHE_MAX_SIZE` on the edge's node with Fleet; see
[Raise the cache size](../../reference/limits.md#raise-the-cache-size).

**Enrollment instructions** at the top shows how to enroll the agent of a new
edge. The **More** menu holds the actions. Each asks for confirmation, and the
confirmation of **Drain** and **Disable** shows how many domains it reaches and
what keeps serving:

| Action | Does | Undo |
| --- | --- | --- |
| **Drain** | Takes the edge out of new placements and moves its domains elsewhere, target first | **Undrain** |
| **Disable** | Stops using the edge | **Enable** |
| **Rotate identity** | Issues a new bootstrap token, shown once, for a host that must enroll again | Enroll the agent with the new token |
| **Remove** | Deletes the edge row and its cells, once the edge is drained and disabled. Retire the host itself with Fleet | None |

If nothing else would serve those domains, the confirmation adds **Type the
name exactly as shown.** Enter the edge's name to go ahead, or cancel. The same
applies to **Drain** and **Unassign service pool** on a cell and to a pool
endpoint you switch off. See
[Protection from mistakes](../../operations/safeguards.md).

**Edit** sets the name, **Country**, **Continent**, **Region**, and **Probe
group**. **Region** is the Fleet region of the host. Fleet sets it when it
enrolls the host and offers each PoP the hubs of its region; leave it empty to
group by continent.

**How you know a change took effect:** the edge's **Status** changes, and on a
domain moved off a drained edge the **Latest change** card no longer lists it.
Procedures: [Edges and placement](../../guides/edges.md).

### DNS nodes

Select a DNS node to open its page. It has no cells, pool endpoints or serving
state, and no **Edit**, **Drain** or identity rotation. **Location** says *Not
set*. The **DNS node report** shows what its agent last sent:

| Field | What it means |
| --- | --- |
| **Control last heard** | When the agent last reported. It reports every few seconds |
| **Agent version** | The version of the DNS agent |
| **Zone changes applied** | The last zone change this node serves |
| **Newest zone change** | The newest change the control plane knows. A healthy node's applied number equals it |
| **Zones waiting** | Zones the node has not pulled yet. Healthy is 0 |
| **Last error** | Why the last synchronization failed, if it did |

To remove a DNS node, use Fleet: see [Remove a DNS node](../../operations/node-changes.md#remove-a-dns-node).

### Hubs

Select a hub to open its page. A hub has no cells, pool endpoints, or serving
state, so its page shows these instead.

<Screenshot name="admin-hub-view" alt="A regional hub's page with its report: control last heard, agent version, verified sequence, newest published segment, cache use, cached segments and objects, upstream errors, and the tab of edges that read from it." caption="A hub's page. The report is what the hub last sent; the tab lists the edges that read from it now." />

| Field | What it tells you |
| --- | --- |
| **Verified sequence** | The last change log sequence the hub has checked against the platform signature |
| **Newest published segment** | The last sequence of the newest segment the control plane has published. A healthy hub reaches it within minutes |
| **Cache use**, **Cached segments**, **Cached objects** | What the hub holds, as of its last report |
| **Upstream errors** | Failed reads from the control plane since the hub started. A count that keeps rising means the hub cannot reach the control plane |

The **Edges reading from this hub** tab lists those PoPs one page at a time,
with cursor paging. A PoP leaves the tab when its
heartbeat is no longer fresh or names another source.

**Needs attention** appears above the tabs and lists only problems:

| Row | Meaning and fix |
| --- | --- |
| **Hub is behind the change log** | The hub has not verified a segment that was published more than two minutes ago. A hub reports every 30 seconds, so this allows a few missed reports. Read the hub log for a refused segment or an upstream failure; see [Run a regional hub](../../operations/regional-hubs.md#when-something-fails) |
| **No edge reads from this hub** | The hub is enabled, and an enabled PoP exists in its region, but no PoP names it as its source. The region is the hub's **Region**, the Fleet region it was enrolled with; a hub without one uses its continent. Check the hub list Fleet gave those PoPs and the hub address |

The actions **Drain** and **Undrain** do not apply to a hub. To remove a hub,
disable it here, then run `node remove` in Fleet; see
[Add, remove, or re-role a node](../../operations/node-changes.md#add-or-remove-a-hub).
The panel only reads which hub an edge uses. Fleet owns each edge's hub list.

## Service pools

**Where:** **Infrastructure → Service pools**, at `/admin/edge-pools`.
**Who:** administrators.

<Screenshot name="admin-edge-pools" alt="The Service pools list with each pool's kind, routing mode, cells, status, and profiles." caption="Service pools. A domain is placed on one pool, and the pool's cells serve it." />

The page title reads **Edge Pools**. A pool is a set of cells, one or more on
each edge, that serve the domains placed on it. Its kind is *shared*,
*reserved*, *quarantine*, or *dedicated*. Choose **New edge pool** to add one,
or open a pool to edit it. The **Route state** column reads *ready* (every
service endpoint is ready), *degraded* (some are), *unavailable* (none is, or
the pool has none), *disabled*, or *withdrawn*.

<Screenshot name="admin-edge-pool-edit" alt="A service pool's edit page with its name, kind, replicas per edge, minimum ready cells, routing mode, anycast addresses, cache and compression profiles, and managed WAF and upload scanning switches." caption="A pool's settings. The name becomes a runtime name and cannot change once cells exist." />

| Setting | Means |
| --- | --- |
| **Kind** | *Shared* for normal service, *Reserved* for controlled capacity, *Dedicated* for single-tenant isolation, *Quarantine* for risky traffic only |
| **Replicas per edge** | Cells of this pool on each edge: normally one; up to three for reserved or dedicated pools |
| **Minimum ready cells** | Ready cells an edge needs before DNS publishes the pool on that edge |
| **Maximum domains per cell** | Placement stops adding domains to a cell that holds this many and uses another cell |
| **Routing mode** | *Geo-Unicast* (per-edge addresses) or *Simple Anycast* (one address pair, **Anycast IPv4** and **Anycast IPv6**, that every attached edge binds). CDNFoundry never announces BGP routes; your network does |
| **Cache profile**, **Compression profile** | Per-cell cache ceilings and the compression level. Changing either reconciles the domains on the pool |
| **Offer managed WAF protection**, **Offer upload scanning** | Whether domains on this pool may turn these on. Neither turns anything on for a domain |

The **More** menu has **Maintenance** and **End maintenance**, **Disable** and
**Enable**, **Withdraw** and **Restore** (take the pool's routing out of the
platform DNS, or put it back), and **Delete**. Enabling a pool provisions its cells in the background.
**Disable**, **Maintenance**, and **Withdraw** show how many domains they reach.
On a *Simple Anycast* pool, clearing **Anycast IPv4** or **Anycast IPv6** takes
that family away on every edge: the form then shows what is lost and asks for the
pool's name.
When the pool would be left with nothing serving it, they ask for the pool's
name. **Earlier values** at the top of a pool's page lists what the settings held
before each change and returns to one; see
[Going back](../../operations/safeguards.md#going-back).

Procedures: [Multi-cell pools](../../operations/multi-cell-pools.md) and
[Pool service endpoints](../../operations/pool-service-endpoints.md).

## DNS primary

**Where:** **Infrastructure → DNS primary**, at `/admin/dns-clusters`.
**Who:** administrators.

<Screenshot name="admin-dns-clusters" alt="The DNS primary list with the cluster's name, location, enabled state, and health." caption="DNS primary. The hidden PowerDNS server that holds the master copy of every zone." />

The DNS primary is the private PowerDNS server that holds every zone. DNS nodes
copy zones from it; the public only ever reaches DNSdist on the nodes. The page
title reads **DNS Primaries**; **New DNS primary** adds one by hand. The list
also shows **Last health at** and **Last reconciled revision**. Open the row to
edit it.

<Screenshot name="admin-dns-cluster-edit" alt="The DNS primary edit page with the API URL, transfer endpoint, API key, server ID, nameservers, zone capacity, and operational notes." caption="The DNS primary's connection settings and the nameservers it publishes." />

| Field | Means |
| --- | --- |
| **API URL** | The private PowerDNS API address, for example `http://pdns-primary:8081` |
| **Transfer endpoint** | The address and port DNS nodes pull zones from |
| **API key** | The PowerDNS API key. Shown only as set or not set |
| **Server ID** | Normally `localhost` |
| **Nameservers** | The names published for zones on this cluster, at least two |
| **Zone capacity** | How many zones it may hold |
| **Enabled**, **Health** | Whether new zones go here, and the latest health check |

On the edit page, **Test connection** checks the API URL and key; enable the
primary only after the test succeeds. **Reconcile all zones**, above the list,
sends every zone to the DNS nodes again.

Turning **Enabled** off for the only enabled primary shows what it stops and
asks for the primary's name.

A domain can verify only while at least one enabled DNS primary is healthy.
Procedures: [DNS nodes](../../operations/dns-nodes.md) and
[First domain](../../getting-started/first-domain.md#register-the-dns-primary-first).

## System DNS identity

**Where:** **Infrastructure → System DNS identity**, at
`/admin/system-dns-identity`.
**Who:** administrators.

<Screenshot name="admin-system-dns-identity" alt="The System DNS identity page with the platform domain, SOA values, the platform nameservers with their glue addresses, and the customer nameserver pairs." caption="System DNS identity: the platform's own zone and the nameserver pairs customers delegate to." />

This page sets the platform's own DNS: the **Platform domain** and **Proxy
hostname**, the **Nameservers** with their **IPv4** and **IPv6** glue (**Add
nameserver** adds one), the **Customer nameserver pairs** that new domains are
delegated to (**Add pair** adds one), the **Hidden primary**, and the SOA values
(**SOA primary**, **SOA mailbox**, **SOA refresh**, **SOA retry**, **SOA
expire**, **SOA minimum TTL**, **Default TTL**).

1. Change the values.
2. Choose **Validate and preview**. A review window shows the result, with a
   **Before you save** warning; nothing is saved yet. **Return to editing**
   goes back.
   Every new nameserver address is checked by an edge. One that has not
   answered is listed under **Some nameserver addresses have not answered**:
   choose **Return to editing** and preview again in a moment, or type the
   platform domain to save anyway.
3. Choose **Save DNS identity and queue update**. The platform zone is then
   rebuilt and sent to every DNS node in the background.
4. Check the update under **Operations**, then query a DNS node for the platform
   zone's SOA to see the new serial.

Each address of a nameserver and of a customer pair has a routing choice,
**IPv4 routing** and, once an IPv6 address is entered, **IPv6 routing**:

- **Unicast**, the default: one DNS node answers on the address.
- **Anycast**: the same address is served from several places, by routing that
  you or your network provider run.

For example, `ns1` has `198.51.100.53` on DNS nodes in Frankfurt and Singapore,
and your provider announces it from both: choose **Anycast**. If its IPv6 address
exists only in Frankfurt, leave **IPv6 routing** on **Unicast**. The review window
shows the choice in the **Routing** column.

The choice changes nothing in DNS and announces no route. It tells Fleet that the
address is not one node's own, so Fleet can let a node leave while two others
still serve the address. After you choose Anycast, record the serving nodes with
[`node nameservers --address`](../../operations/node-changes.md#shared-nameserver-addresses).

The identity API takes `ipv4_routing` and `ipv6_routing` (`unicast` or `anycast`)
on every nameserver and pair entry. The older `shared` flag still works: without
a routing value, `shared: true` means Anycast for both addresses. An address that
was marked **Shared address** in an earlier release shows as Anycast.

**Earlier values** at the top of the page returns to an earlier identity. The
earlier addresses are new again, so they are checked like any others.

Offer at least two customer pairs: every competing claim on a name needs a pair
different from the current delegation. Changing the platform domain or the
nameservers changes what every customer must set at their registrar, so plan it
as a migration. See [First domain](../../getting-started/first-domain.md) and
[Nameserver pairs](../../guides/domains.md#nameserver-pairs).
