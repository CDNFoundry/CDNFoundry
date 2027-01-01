---
title: Telemetry through hubs and a ClickHouse cluster
description: Send telemetry through the regional hubs and run ClickHouse as a replicated, sharded cluster, both optional and off by default.
---

# Telemetry through hubs and a ClickHouse cluster

## What it does

CDNFoundry stores request logs and traffic counts in ClickHouse, a database made for this. This page covers two options that change how those records travel and where they are kept:

- **Telemetry through hubs.** Each edge sends its records to a hub, a helper server in its own region. The hub collects them and writes them to ClickHouse in large groups.
- **A ClickHouse cluster.** Several ClickHouse servers hold the data instead of one. Each piece of data is kept on more than one server, and a growing amount of data can be split between servers.

Both are off by default. You can turn on either one without the other.

## The problem, with one example

A visitor in Singapore opens a page on your domain. The edge server in Singapore answers, and writes one log line about that request.

With one ClickHouse server in Frankfurt and neither option, the edge sends that line across the world itself. So does every other edge, each with its own small writes. If the link from Singapore is slow or cut, the line waits on the edge's disk. There is only one copy of the stored data: if the disk of that one server fails, the request logs and traffic history are gone, apart from the usage rollups in your backups. When your traffic grows, one server's disk and processor become the limit, and there is no second server to share the work.

With both options, the same line travels like this:

1. The edge in Singapore hands the line to a hub in its region. The connection is encrypted and both sides prove who they are.
2. The hub confirms it only after the line is safely on the hub's disk.
3. The hub groups it with up to about 100,000 other lines, or whatever arrived in the last 5 seconds, and writes the group to ClickHouse.
4. ClickHouse picks a part of the cluster, called a **shard**, by the domain of the request. Every server of that shard, called a **replica**, keeps its own copy.
5. When you open the domain's analytics, the panel asks all shards and adds the answers.

Serving the visitor never waits for any of these steps.

## What happens when something stops

| What stops | What happens to the records | What the panels and Grafana show | The visitor |
| --- | --- | --- | --- |
| One hub | The other hub of the region takes over in a few seconds. What the stopped hub had saved on its disk is sent when it returns | Normal, the saved part appears late | Nothing changes |
| Every hub of a region | Records wait on each edge's disk and are sent when a hub returns | The newest traffic of that region is missing until then | Nothing changes |
| One replica of a shard | The other replica takes all writes and reads. The stopped one copies what it missed when it returns | Normal | Nothing changes |
| Every replica of a shard | Records wait on the hubs' and edges' disks | Analytics and request logs say the data is unavailable. The API answers 503 `analytics_unavailable`. The rest of the panels works | Nothing changes |
| One Keeper member | Nothing: the other two agree without it | Normal | Nothing changes |
| Two Keeper members | New records cannot be stored and wait on disk | Stored data can still be read; new traffic is missing | Nothing changes |

**Keeper** is a small service that lets the replicas agree on what has been written. A cluster has exactly three members, so that two can still agree when one is lost.

The waiting space on disk is limited. When it is full, the newest records are dropped and the [log lines lost](runbooks.md#log-lines-lost) alert fires. [Limits](#limits) lists the sizes.

## Who needs it

| Your fleet | Recommendation |
| --- | --- |
| One or a few servers, traffic history that you can afford to lose with that server | Leave both off. One server is simpler |
| Edges far from the storage server, or many edges | Turn on telemetry through hubs, if you already run hubs |
| Request logs and analytics must survive the loss of a server | Turn on the cluster with two replicas in two locations |
| One server's disk or processor is no longer enough | Turn on the cluster, then add a second shard |

A cluster costs more: at least two ClickHouse servers, three Keeper hosts, a private network between them, and more work to operate. See [hardware requirements](hardware-requirements.md#clickhouse-cluster-and-keeper).

## Before you start

- Monitoring is configured (`configure-monitoring`). The host it names is the ClickHouse server you have today.
- Telemetry through hubs needs at least one [regional hub](regional-hubs.md), and two per region for failover. Every such hub has a private address, or the [private network](node-connections.md) is on.
- The cluster needs a private path between the monitoring host, each ClickHouse node, and each Keeper node. With the [private network](node-connections.md) on, Fleet chooses the path and you enter no address. Without it, give each of these hosts an address on a private network they share, with `add-node --private-address` or `update-node --node NAME --private-address ADDRESS`.
- With a [standby control node](set-up-control-plane-ha.md), monitoring must be `dedicated`.
- Take a [backup](backup-and-recovery.md) first. The conversion keeps every row in place, and a backup is still the only answer to a lost disk on a single server.

The Keeper protocol and the copying between replicas are not encrypted. The firewall admits only the named fleet hosts. Turn the private network on with [encryption between hosts](node-connections.md#encrypt-data-between-hosts), which sends both through a tunnel, or run them on a private network that you control.

## Turn on telemetry through hubs

```sh
scripts/cdnfoundry-fleet configure-hub-telemetry --mode enabled
scripts/cdnfoundry-fleet apply-config
```

Each edge and DNS host now sends to the hubs of its own region first, at most two of them. A host in a region without a hub uses a hub of another region. Edges are updated before hubs, so for a short time their records wait on disk until the hubs listen.

To check it, open **Domains**, a domain, **Analytics**, and confirm that new requests appear.

Turning it off takes two steps, so that nothing the hubs hold is lost:

```sh
scripts/cdnfoundry-fleet configure-hub-telemetry --mode draining
scripts/cdnfoundry-fleet apply-config
# wait until the hubs have delivered what they hold, then
scripts/cdnfoundry-fleet configure-hub-telemetry --mode disabled
scripts/cdnfoundry-fleet apply-config
```

With `draining`, edges send straight to ClickHouse again while the hubs deliver the rest. Before the second step, check that `vector_buffer_events` of the hub collector is 0 (port 9598 of each hub).

## Turn on the cluster

Add three Keeper hosts, install them, and look at the plan before you run it. With the [private network](node-connections.md) on, leave out `--private-address`:

```sh
scripts/cdnfoundry-fleet add-node --node ck-1 --role clickhouse-keeper --region eu \
  --public-ipv4 192.0.2.21 --private-address 10.20.0.21
scripts/cdnfoundry-fleet node add --node ck-1
# the same for ck-2 and ck-3, each in its own location

scripts/cdnfoundry-fleet clickhouse plan --change enable --keeper ck-1 --keeper ck-2 --keeper ck-3
scripts/cdnfoundry-fleet clickhouse enable --keeper ck-1 --keeper ck-2 --keeper ck-3
```

Fleet starts the Keeper members, closes your ClickHouse server to other hosts, turns its tables into replicated tables where they are, and opens it again. No row is copied or rewritten. While the server is closed, new records wait on disk and analytics say they are unavailable. The time depends on the machine; on a loaded test machine the conversion of an almost empty database took a few minutes.

After this step the cluster has one server: the one you had. Add a second replica in another location:

```sh
scripts/cdnfoundry-fleet add-node --node ch-1 --role clickhouse --region eu \
  --public-ipv4 192.0.2.11 --private-address 10.20.0.11
scripts/cdnfoundry-fleet node add --node ch-1
scripts/cdnfoundry-fleet clickhouse add --member ch-1
```

The new server copies the data of its shard before anything reads from it.

To split the data over two shards, add two more servers with `--shard 2`:

```sh
scripts/cdnfoundry-fleet clickhouse add --member ch-2 --shard 2
scripts/cdnfoundry-fleet clickhouse add --member ch-3 --shard 2
```

Existing rows stay on shard 1. New rows are spread by domain. DNS records, which carry no domain number when they arrive, are spread evenly.

## Check it

```sh
scripts/cdnfoundry-fleet clickhouse status
scripts/cdnfoundry-fleet doctor
scripts/cdnfoundry-fleet topology
```

`status` lists each server with its shard and replication state, each Keeper member, and whether you can still return to one server. `doctor` fails when a table is read only or a replica is missing. `topology` warns about a shard with one replica and about replicas or Keeper members that share a location.

## Go back to one server

While there is one shard and your first server is still a member, you can return to the single server without losing a row:

```sh
scripts/cdnfoundry-fleet clickhouse disable
```

The other servers stop and keep their volumes. **Adding a second shard is the point of no return**: from then on, part of the rows exist only on shard 2, and Fleet refuses `disable`.

## Remove or replace a member

```sh
scripts/cdnfoundry-fleet clickhouse remove --member ch-1
scripts/cdnfoundry-fleet clickhouse replace --member ch-1 --with-node ch-4
scripts/cdnfoundry-fleet clickhouse replace --member ck-2 --with-node ck-4
```

A removed server first stops receiving reads and writes, then waits until another replica holds all of its rows. Fleet refuses to remove the only replica of a shard, and refuses to remove a Keeper member: replace it instead. When a host is dead, add `--failed`: Fleet disables it and does not try to reach it.

If a step fails, Fleet restores the inventory from before the change and activates it. If that also fails, fix the cause and run `scripts/cdnfoundry-fleet clickhouse rollback`.

Some changes pass a point after which going back would lose rows or leave a member that cannot write. From there, Fleet keeps the change and finishes it, and its message says so:

| Change | Point after which it only goes forward |
| --- | --- |
| `add` | The hosts are told to read and write the new server |
| `remove` | Another replica holds every row, and Keeper is told to forget the server. With `--failed`, as soon as the dead host is disabled |
| `replace` of a server | The same two points, one for the new server and one for the old |
| `replace` of a Keeper member | The old member has left the quorum |
| `disable` | The tables of your first server start to turn back |

For example, if the connection to a host drops while `add` is telling the hosts about `ch-2`, the server stays a member and `clickhouse rollback` completes the remaining steps.

## Cold storage for old data

A replica can keep parts older than 30 days on an S3 compatible object store, which costs less than server disk. Each replica keeps its own copy under its own prefix.

```sh
scripts/cdnfoundry-fleet set-secret --secret clickhouse-cold-access-key --from-file access.key
scripts/cdnfoundry-fleet set-secret --secret clickhouse-cold-secret-key --from-file secret.key
scripts/cdnfoundry-fleet clickhouse cold-storage --cold-mode enabled \
  --endpoint https://s3.example.test/telemetry --after-days 30
```

Only tables that keep rows longer than `--after-days` use it. Turn it off with `--cold-mode disabled`, which first moves every part back to the servers' disks: check that they have the room.

## What changes elsewhere

| Area | With the cluster |
| --- | --- |
| Panels, APIs, Grafana, exports, Log Push, usage | The same queries and names. Each control, application, hub, and monitoring host reaches the servers through a small local relay, `clickhouse-router`, which skips a server that does not answer |
| Schema upgrades | `clickhouse-migrate` applies a new migration on one server of each shard and then brings the others up to date |
| Backups | The usage rollup export reads the cluster. A restore writes through it |
| Disk budget | The server with the least free space decides, and a dropped partition leaves every shard. For this, its account can read all columns of `system.disks` and `system.parts`, which describe disks and stored parts and hold no rows of your tables |
| Retention | Unchanged. See [telemetry schema](../reference/telemetry-schema.md) |

## Exact counts

Request counts, traffic totals, and usage stay exact through retries and failures with one exception:

- A replica recognises a group of records that it already stored and ignores it, so a repeated write does not count twice. For that, the collector gives every record its own id, so two records that only look the same are both counted.
- When a hub is lost after it saved a group on its disk but before the edge got the answer, the edge sends the group to the other hub. When the first hub returns, that group is stored a second time. This needs a failure within the fraction of a second between saving and answering.

Request rows, security events, and DNS events are delivered at least once, as on a single server. The server records when each row arrived, so a batch that is sent again looks new and is stored again. That happens when a server or a shard fails in the middle of a write. You may then see a request twice in **Logs** or a Log Push file, with the same event id, and DNS query totals can be a little high for that batch. Request counts and usage come from the count records and are not affected.

## Limits

| What | Limit |
| --- | --- |
| Records waiting on an edge or DNS host | The collector's disk buffers, about 1.4 GB usable across the five streams; then the newest are dropped, without a discard counter (see [ClickHouse or Vector outage](runbooks.md#clickhouse-or-vector-outage)) |
| Records waiting on a hub | 4 GB request events, 2 GB DNS events, 1 GB each for counts, security events, and probe results. When full, the hub stops accepting and edges keep the records |
| Group written by a hub | About 100,000 records, 32 MB, or 5 seconds, per table |
| Memory | Hub collector 2 GB; each ClickHouse server 4 GB by default (`clickhouse configure --memory-mb`); each Keeper member 1 GB |
| Shards and replicas | At most 16 shards with at most 3 replicas each; exactly 3 Keeper members |

Ports and firewall rules are in [services and ports](../reference/services-and-ports.md#clickhouse-cluster-and-hub-telemetry), and settings in [configuration](../reference/configuration.md#clickhouse-cluster-and-hub-telemetry).
