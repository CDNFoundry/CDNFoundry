---
title: Application nodes
description: Run the panels, the API and the queue workers on more than one host behind the control node's gateway, with one elected scheduler.
---

# Application nodes

An application node is an optional host that runs the panels, the API, and the queue workers next to the control node. Use it when the control host runs out of CPU, or when the loss of one PHP host must not stop the panels and the API. A fleet without an application node runs as before.

To add or remove one, see [Add, remove, or re-role a node](node-changes.md#add-an-application-node).

## The problem it solves

Your control host `control-1` is at full CPU every morning, when many users open the panel and scripts call the API. You add `app-1`. Both hosts now answer the panel and the API behind the same address, so users see no difference apart from shorter waits.

**When it fails:** if `app-1` stops, the gateway notices within a few seconds and sends requests to `control-1`. A change that was running on `app-1` at that moment can fail, and you repeat it. If `control-1` stops, the panels and the API stop too, because the databases are there. Visitors of your sites are served in both cases.

**Who needs it:** a fleet whose control host is short of CPU, or where losing one PHP host must not stop the panel. A small fleet with a quiet panel does not. It works together with [a two-node control plane](control-plane-high-availability.md#application-nodes-beside-the-pair).

## What runs where

| Service | Control node | Application node |
| --- | --- | --- |
| `caddy` gateway, `edge-control` | Running | Not run |
| PostgreSQL, both Valkey instances, the PowerDNS primary | Running | Not run |
| `core`, `web`, `horizon`, `scheduler` | Running | Running |
| `octane` | Only in [Octane mode](octane.md) | Only in [Octane mode](octane.md) |
| `notifier`, `log-pusher` | Running | Not run |
| `application-listeners` | Running while an application node exists | Not run |
| `mmdb-updater`, `node-exporter` | Running | Running |

Every node runs the same release. An application node reaches PostgreSQL, Valkey, and the other private services on the control node's private address. On the control node, `application-listeners` publishes those services on that address alone, and the firewall admits the application nodes only. The control node's firewall also lets no other host reach them.

Fleet chooses those addresses when the [private network](node-connections.md) is on: add the node with its role and public address, and leave the private address out. With it off, you enter a private address for the control node and for each application node.

::: warning A private path is not encrypted unless you turn it on
Traffic between the gateway and an application node, and between an application node and the databases, is plain TCP and HTTP. [Encrypt data between hosts](node-connections.md#encrypt-data-between-hosts) sends it through a tunnel. Without that, use a network that you trust. Fleet refuses an entered address that is not private.
:::

## How requests are spread

The control node's gateway sends each request to the node with the fewest open connections, the control node included. It checks `/api/health` on every node each 3 seconds and stops using a node that fails. A request that reaches no node, or a read that fails on one, is retried on another for up to 10 seconds. A change that was already running on a node when that node was lost can fail; repeat it with the same `Idempotency-Key`.

Sessions, the cache, and locks are in the shared Valkey, so a signed-in user stays signed in on every node.

Log export downloads and report downloads always go to the control node, because the files are on its disk.

## One scheduler

Every node runs `scheduler`. A lease in Valkey elects one of them, and only that one starts due tasks. The lease lasts 45 seconds and each scheduler tries to take or renew it every 10 seconds. When the holder is lost, another node takes the lease within about a minute, and due tasks run again from the next minute. In the two-node test on one host, the lease moved after 41 seconds and the first task ran 102 seconds after the loss.

While application nodes exist, the minute commands run as queued jobs on the `scheduled` lane, one at a time for each command. A command that is still queued or running is not queued again.

## Workers

Each node runs Horizon with its own lanes, so bulk work on one lane does not take the workers of interactive work. An application node does not run the `bulk-maintenance` and `log-exports` lanes: backups, report builds, and log exports need files on the control node. Each node adds its workers to the fleet's capacity and to the connections PostgreSQL and Valkey serve.

## Files on a node's disk

| Data | Where it is |
| --- | --- |
| Log exports and reports | On the control node. Only its workers write them, and the gateway reads them there |
| Backups | On the control node, or in the backup repository |
| Sessions, cache, locks, queues | In Valkey, shared |
| Change log | In PostgreSQL or the object store, shared |
| Compiled views and framework caches | Each node builds its own |

## Limits

- The control node is still a single point of failure for the databases, Valkey, the gateway, and the local files. Application nodes add PHP capacity and survive the loss of a PHP host, not the loss of the control node.
- Valkey has no automatic failover. The database can have it: see [Database failover](database-failover.md).
- Edge agents reach `edge-control` on the control node only.
- With [a two-node control plane](control-plane-high-availability.md#application-nodes-beside-the-pair), the application nodes move to the promoted node as part of `control promote`. A node Fleet cannot reach is left out of the gateway until `control follow`.
- Fleet does not size Horizon for you. The lane limits are the same on every node. With application nodes, the idle Horizon
  of the control node uses about 2.1 GiB of its 3 GiB limit (`HORIZON_MEMORY`).

## Related pages

- [Add, remove, or re-role a node](node-changes.md)
- [Hardware requirements](hardware-requirements.md)
- [Services and ports](../reference/services-and-ports.md)
