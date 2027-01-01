---
title: Database failover and connection pooling
description: Optional automatic failover of the control database to a synchronous copy, and optional PgBouncer connection pooling. Both are off by default.
---

# Database failover and connection pooling

Two optional parts of the control database, each off by default. A fleet that does not turn them on keeps one PostgreSQL on the control node, as before.

- **Automatic failover** keeps a synchronous copy of the control database on a second host. When the primary is lost, the copy takes over by itself and no committed change is lost.
- **Connection pooling** puts PgBouncer in transaction mode between the application and PostgreSQL on every control and application node.

## The problem it solves

At 14:00 the PostgreSQL data disk on your control host fails. With one database, you restore the last backup and lose every change made since it was taken. With automatic failover, the copy on a second host already holds every committed change and becomes the primary. In a test on one machine, writes paused for about 20 seconds.

Connection pooling solves a different problem. PostgreSQL accepts 100 connections by default, and several application hosts with many workers can use them all. A pooler lets them share a small number.

**When it fails:** if only the copy is lost, writes continue on the primary, but nothing can take over until the copy has caught up. DNS and HTTP traffic never use this database, so visitors are not affected.

**Who needs it:** failover suits a fleet that cannot afford to lose recent changes and can run two more hosts. Pooling suits a fleet that is near the connection limit. A small fleet with good backups needs neither.

Both run from one image, `control-db`, which holds [Patroni](https://github.com/patroni/patroni), [HAProxy](https://www.haproxy.org/), and [PgBouncer](https://www.pgbouncer.org/) on the same PostgreSQL image as the single database. etcd runs from its own image. All are free open source.

::: info What failover protects, and what it does not
Failover protects the database: its process, its volume, and its host if that host is a database node. It does not protect the control node's gateway, Valkey, or local files. If the whole control host is lost, the database moves to the standby and no data is lost, but the panels and the API stay down until you bring the control node back or build a new one.
:::

## How it works

```mermaid
flowchart LR
  accTitle: Automatic database failover
  accDescr: The application on the control node connects to a router that takes the control-db name. The router sends each connection to whichever PostgreSQL member says it is the primary, either on the control node or on the standby database node. Both members and a witness node hold a three-member etcd that decides which member is the primary.
  app[Application] --> router[control-db router]
  router --> a[PostgreSQL on the control node]
  router --> b[PostgreSQL on the standby node]
  a -- synchronous copy --> b
  a -.-> etcd[(etcd: control node, standby, witness)]
  b -.-> etcd
```

| Part | Where it runs | Job |
| --- | --- | --- |
| `database-member` | Control node, standby, replica | PostgreSQL under Patroni. The control node's member uses the existing `control-db` volume |
| `etcd` | Control node, standby, witness | Three votes. Two must agree on which member is the primary |
| `control-db` (router) | Control node | HAProxy. Sends every connection to the member that answers as primary, and closes the connections to the others |
| `db-pooler` | Control and application nodes, with pooling on | PgBouncer in transaction mode |

The primary waits for the standby to confirm every commit. Only a member that holds every committed transaction can be promoted. If the standby is gone, the primary carries on alone and the standby cannot be promoted until it has caught up again. Writes therefore continue, and if the primary is lost at that moment the cluster waits for it instead of promoting an old copy.

A primary that loses touch with etcd stops accepting writes before the standby is promoted.

## Measured failover

`tests/e2e/control_db_failover.py` breaks a disposable cluster while a writer commits rows, on one machine. With the settings Fleet uses (leader lease 20 s):

| Fault | Time without a commit | Committed rows lost |
| --- | --- | --- |
| Primary killed, three runs | 21 to 23 s | 0 |
| Primary frozen, three runs | 23 s | 0 |
| Primary cut off from the cluster network, three runs | 21 to 22 s | 0 |
| One etcd member lost, then the primary | 23 s | 0 |
| Standby lost, then the primary | Writes stopped until the old primary returned | 0 |

`tests/e2e/control_db_cluster.py` runs the changes themselves on containers, with the bundles Fleet renders. It measured these pauses in writes, with no committed row lost:

| Change | Pause in writes |
| --- | --- |
| `database enable` | 13 s |
| Primary killed | 19 s |
| `database switchover` | 2 s |
| Witness replaced | None |
| `database disable` | 14 s |

These are figures from containers on one host with a small database. They are not a measurement across two sites.

## Requirements

- The control database is the bundled one. An external PostgreSQL (`DB_URL`, or a `DB_HOST` other than `control-db`) has its own failover.
- No [two-node control plane](control-plane-high-availability.md). The two ways of keeping the database exclude each other.
- Two more hosts with Docker: a **standby**, which holds a copy, and a **witness**, which holds no data and only votes. A third, optional **replica** host keeps an asynchronous copy, for example in another region. A replica is never promoted by itself.
- A private path between the control node and the database nodes. With the [private network](node-connections.md) on, Fleet chooses or builds it; with it off, you provide a private network or VPN. Replication, etcd, and the health checks are encrypted only inside a tunnel, so turn [encryption between hosts](node-connections.md#encrypt-data-between-hosts) on before you turn failover on. Fleet admits only the cluster's own addresses on ports 2379, 2380, 5440, and 8008.
- Put the standby in a second failure domain: another host, power feed, and switch. Keep the round trip to it short, because every commit waits for it.
- A current backup. See [Backup and recovery](backup-and-recovery.md).

## Turn automatic failover on

1. Turn the private network on with `cdnfoundry-fleet network apply` ([How nodes connect](node-connections.md)), and leave out every `--private-address` below. Without it, set the control node's private address.

   ```bash
   cdnfoundry-fleet update-node --node control-1 --private-address 10.20.0.1
   ```

2. Add the database nodes. They hold nothing until the next steps.

   ```bash
   cdnfoundry-fleet add-node --node db-1 --role database --database-member standby --public-ipv4 192.0.2.61 --private-address 10.20.0.21
   cdnfoundry-fleet add-node --node db-2 --role database --database-member witness --public-ipv4 192.0.2.62 --private-address 10.20.0.22
   ```

   Save an SSH login for each with `node-ssh`, as for any node.

3. Read the plan.

   ```bash
   cdnfoundry-fleet database plan --change enable
   ```

4. Turn it on.

   ```bash
   cdnfoundry-fleet database enable
   ```

PostgreSQL restarts once, as a Patroni member on the same volume. Writes stop while it restarts: 13 seconds in the test on one machine with a small database. The data is not copied or moved on the control node.

Check the result. `protected` is `true` when the standby streams synchronously and etcd is healthy.

```bash
cdnfoundry-fleet database status
```

If `database enable` stops part way, `database status` shows the unfinished change. Do not repeat it yet: run `cdnfoundry-fleet database rollback`, which returns to the single database, then fix the cause and enable again.

`database rollback` removes the database nodes' copies only when the control node's member is confirmed to be the primary, or when no standby had joined yet. If the standby has joined and the control node's member is down or is not the primary, it removes nothing. Start the control node's member, then run `database disable`.

## Change the cluster

| Task | Command | Effect |
| --- | --- | --- |
| Move the primary | `database switchover` | Writes pause for seconds. No committed row is lost |
| Add a replica | `add-node --role database --database-member replica ...`, then `database add-replica --node db-3` | Nothing else restarts |
| Remove a replica | `database remove-replica --node db-3` | Its copy is removed |
| Replace a dead standby or witness | `add-node ... --disabled`, then `database replace --node db-2 --with-node db-4` | The other two votes keep the majority. A new standby copies the database, and the router restarts |
| Turn failover off | `database disable` | Moves the primary to the control node, stops the database nodes, removes their copies, and restarts PostgreSQL once as the single database |

A `database disable` or `database rollback` that stops while the control database is being restored is resumed: run either command again. The journal records how far the return got, and the change is not marked finished until it is complete. Until then `database enable` is refused.

`database disable` is the only supported way to remove the standby or the witness for good. A database node holds copies and votes only, so Fleet removes its volumes. It never removes the control node's database volume.

## Query the database by hand

With failover on, `control-db` is the router and holds no database. Connect over TCP, which reaches the primary:

```bash
docker compose --env-file .env.prod exec control-db psql -h 127.0.0.1 -U cdnf -d cdnf
```

`psql` asks for the control database password.

## Upgrades

A rollout changes the database nodes before the control node, one host at a time. When a start would recreate the member that is the primary, the start script first hands the primary to the synchronous standby. Writes pause for seconds instead of for a failover. Without a healthy standby nothing is handed over.

A change of the PostgreSQL major version is not covered by this handover.

## Connection pooling

Turn it on or off without touching failover:

```bash
cdnfoundry-fleet database pooler --mode enabled
```

The application services restart. Each control and application node then runs `db-pooler`, and `core`, `horizon`, `scheduler`, and the other application services connect to it. Migrations, backups, and restores keep a direct connection to PostgreSQL.

| Setting | Value |
| --- | --- |
| Pool mode | Transaction |
| Server connections for one node | 20, plus a reserve of 5 |
| Client connections accepted on one node | 1,000 |
| Prepared statements | The application sends unnamed statements (`DB_POOLED=true`) |

PostgreSQL accepts 100 connections by default. Three nodes with pooling use at most 75 of them.

## Ports

| Port | On | Admitted from |
| --- | --- | --- |
| 5440 | Control node, standby, replica | Cluster members |
| 8008 (Patroni health) | Control node, standby, replica | Cluster members |
| 2379, 2380 (etcd) | Control node, standby, witness | Cluster members |

Each port is bound to the node's private address only.

## Limits

- The control node stays a single point of failure for the gateway, Valkey, the PowerDNS primary and its database, and local files.
- etcd has no password or TLS. The tunnel or private network and the firewall protect it.
- The standby and the router are fixed: a replica is not a failover target.
- Failover across two real sites, and the time it takes there, is not measured.
- Fleet web adds database nodes and shows and changes the cluster on its [Databases](fleet-web.md#databases) page.

## Related pages

- [Return the database to any minute](./database-recovery.md): failover keeps the database running; this returns it to
  a moment before a mistake. With both on, the primary stores the log and takes the backups.

- [Application nodes](application-nodes.md)
- [Two-node control plane](control-plane-high-availability.md)
- [Fleet command reference](../reference/fleet-cli.md)
