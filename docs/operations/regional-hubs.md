---
title: Run a regional hub
description: Add a hub to a region, point edge hosts at it, and know what happens when it fails.
---

# Run a regional hub

A hub relays the signed [change log](../architecture/change-log.md) to the edge hosts of its region, so the control region serves a few hubs instead of every host. Read [Regional hubs](../architecture/regional-hubs.md) first for what a hub is and what it is not.

For example, you have 40 edge hosts in Singapore and your control node is in Frankfurt. Without a hub, all 40 fetch every change across the world. With a hub in Singapore, they read it nearby. A small fleet, or one close to its control node, does not need a hub.

Run two hubs per region. One hub works, and an agent falls back to the control region when it fails, but a second hub keeps delivery close.

## What a hub needs

| Item | Value |
| --- | --- |
| Host | Any Linux host Fleet can reach over SSH, with Docker. It needs no public service address and no GeoIP data |
| Memory and CPU | 512 MiB and one CPU by default (`EDGE_HUB_MEMORY`, `EDGE_HUB_CPUS`) |
| Disk | The cache bound, 8 GiB by default (`EDGE_HUB_CACHE_MAX_BYTES`), plus the index. Use fast local disk |
| Network | Outbound to the control plane. Inbound TCP 8443 from the fleet's addresses only. Fleet's firewall step admits the fleet and drops everyone else |
| Image | The edge agent image of the release, run with `--hub` |

## Add a hub

1. Add a node with the `hub` role, a region, and its addresses. `--draining` holds it out of the edges' hub lists until it holds the change log:

   ```bash
   scripts/cdnfoundry-fleet add-node --node hub-eu-1 --role hub --region eu --location frankfurt \
     --hostname hub-eu-1.example.net --public-ipv4 192.0.2.50 --draining
   ```

2. Add it with its country and continent codes:

   ```bash
   scripts/cdnfoundry-fleet node add --node hub-eu-1 --country DE --continent EU
   ```

   Fleet installs the node and enrolls it with `cdnf:edges:enroll --hub`, which creates a hub identity with no cells and no pool. The node starts one `hub` container, registers, and reads the log. When it has verified the newest segment, Fleet clears **draining** and applies the configuration to the edges.
3. Repeat for the second hub of the region.

Fleet gives each edge host the enrolled hubs of its region first, then the others, at most two, in `EDGE_HUBS`. A hub that is not yet enrolled, or that is draining, is not offered. To remove a hub, run `node remove --node hub-eu-1`: Fleet takes it out of every edge's list before it stops. See [Add, remove, or re-role a node](node-changes.md#add-or-remove-a-hub).

Adding the first hub turns on the optional single-node [object store](object-store.md) in `auto` mode. Run `configure-object-store --mode disabled` to keep the log in PostgreSQL only.

With the [private network](node-connections.md) on, edge hosts reach their hubs over the path Fleet chose.

## Check that it works

In the admin panel, open **Infrastructure → Edges**. A hub has a **Hub** badge under **Kind**, and the **Kind** filter set to *Hub* lists only hubs. For each PoP, **Reads from** names the hub it last read the change log from, or *Control* after a fallback. It reads *Not reported* until the agent sends its first heartbeat that names a source, and *Unknown* when the agent names a host that is not an enrolled hub.

Open a hub to see its report: the **Verified sequence** against the **Newest published segment**, **Cache use**, and **Upstream errors**. The **Edges reading from this hub** tab lists the PoPs that named this hub within the last heartbeat freshness window. The hub's page lists under **Needs attention** a hub that is more than two minutes behind a published segment, and a hub with no reader while an enabled PoP of its region exists. Fleet sends each host's region when it enrolls it, the same region that decides `EDGE_HUBS`; a hub enrolled without one is matched by continent. See [Infrastructure screens](../handbook/admin/infrastructure.md#hubs).

The same facts as stored values:

- The control plane records each hub's heartbeat and the last sequence it verified in `edges.change_log_verified_sequence`. A hub that has verified the log reports the sequence of the newest published segment.
- An agent logs `change_log_source_changed` with the source it reads from, `hub <hub id>` while a hub answers and `control` after a fallback. It also reports that source as `change_log_source` in its heartbeat, stored in `edges.change_log_source`.
- An agent records its last verified sequence in `change-log-position.json` in its state directory and reports it as `change_log_verified_sequence` in its heartbeat. An agent that [applies the log](runtime-generations.md#fill-the-store-from-the-change-log) also reports `change_log_applied_sequence`, which is stored in `edges.change_log_applied_sequence` and never exceeds the verified sequence.

## When something fails

| Symptom | Meaning and action |
| --- | --- |
| `change_log_source_failed` for a hub | The agent could not reach that hub. It reads from the next source and tries the hub again after 30 seconds, doubling to 5 minutes. Check the hub container and the firewall |
| `change_log_segment_refused` | A source sent a segment that failed verification. The agent set that source aside and read from another. Check the named source: a stale cache, a damaged disk, or tampering. To rebuild a hub, stop it, remove its `hub-cache` volume, and start it |
| `hub_upstream_failed` on a hub | The hub cannot read the log from the control plane. It keeps serving what it verified. Check control reachability and the hub's identity |
| A hub's reported sequence stops advancing | Compare it with the newest published segment on the control plane. If the control plane publishes and the hub does not, read the hub log for a refused segment |
| An agent refuses every source with a broken chain | The agent's recorded position does not belong to this log, for example after the control plane was rebuilt from nothing. Stop the agent and remove `change-log-position.json` from its state directory |

## What a hub holds

A hub's state volume holds its edge identity, including a private key, in the agent's state directory with mode 0600. The key proves the hub to the control plane and to agents. It signs nothing that anyone trusts, because content is signed by the platform key. The cache volume holds public, signed change log content only. Replace a hub the same way as any edge host: remove its node and add a new one.

## Limits

See [Limits](../reference/limits.md#regional-hubs) and the [configuration reference](../reference/configuration.md).

## Telemetry through the hubs

A hub can also collect the telemetry of the edges in its region and write it to ClickHouse. This is a separate option, off by default. See [Telemetry through hubs and a ClickHouse cluster](clickhouse-cluster.md).
