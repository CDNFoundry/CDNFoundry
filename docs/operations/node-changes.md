---
title: Add, remove, or re-role a node
description: Use Fleet to add a PoP, DNS node, or hub, remove one, or change a node's role while visitors and the control plane keep working.
---

# Add, remove, or re-role a node

Fleet changes one node at a time with the `node` commands, or from the node's page in [Fleet web](fleet-web.md#change-a-node-without-interrupting-traffic). Each change follows the same order:

1. Fleet shows the plan. It runs nothing yet.
2. Fleet starts the new service and waits until it works.
3. Fleet takes the old service out of DNS or out of the hub lists, and waits until clients stop using it.
4. Fleet stops the old service last.

For example, you replace an old edge host in Frankfurt. Fleet brings the new one into service before it takes the old one out, so visitors are not left without a host. Use this page when your set of servers changes.

Run [`topology review`](review-your-topology.md) first to see which node the design needs next. Fleet refuses a change that would leave a role below its safe minimum. A refusal changes nothing. If a step fails after the change started, Fleet puts the previous inventory back and activates it again.

You need:

- a Fleet checkout with the vault unlocked, and SSH access to every node;
- an enabled control node: it publishes DNS for the PoPs and keeps their state;
- the new node in the plan before you add it (`add-node`), with the [Fleet SSH key](fleet-web.md#add-and-install-a-node) on the host.

This page covers PoPs (`edge` and `dns-edge`), DNS nodes (`dns`), regional hubs (`hub`), and [application nodes](application-nodes.md) (`application`). The [object store](object-store.md) has its own commands, and `node` hands an `object-store` node to them. A second control node goes through [control plane high availability](set-up-control-plane-ha.md).

## Show the plan first

```sh
./scripts/cdnfoundry-fleet node plan --change add --node edge-tokyo
```

**Expected result:** Fleet prints `Plan: add edge-tokyo` and the numbered steps, or `Refused: add edge-tokyo` and the reason. A refusal ends with exit code 3. Run `plan` with `--change remove` or `--change change-role --role dns-edge` to see the other changes.

## Add a PoP

<div class="steps">

1. Add the host to the plan:

   ```sh
   ./scripts/cdnfoundry-fleet add-node --node edge-tokyo --role edge --region asia --location tokyo \
     --public-ipv4 192.0.2.80 --public-ipv6 2001:db8::80
   ```

2. Show the plan, then run it with the country and continent codes of the PoP. They place it in Geo-DNS.

   ```sh
   ./scripts/cdnfoundry-fleet node add --node edge-tokyo --country JP --continent AS
   ```

</div>

Fleet installs the node and enrolls it with its service endpoint withdrawn, so DNS does not publish it yet. It waits until the PoP reports with ready cells and has acknowledged every domain placed on it. For `dns-edge`, it also waits until the node's DNS holds every zone. Then Fleet releases the endpoint: the gateway binds the addresses first, and DNS publishes the PoP after that.

**Expected result:** the command prints `{"added": "edge-tokyo", "role": "edge"}`. `node status --node edge-tokyo` shows `listener_ready: true`, `domains_pending: 0`, and the endpoint with `published: true`.

## Remove a PoP

```sh
./scripts/cdnfoundry-fleet node remove --node edge-tokyo
```

Fleet drains the PoP in the control plane, so DNS stops publishing its addresses while its gateway keeps serving. It waits until the routing records are published, then for their TTL plus 30 seconds. Use `--drain-seconds 600` to wait longer, for example when your resolvers keep answers past the TTL. Then Fleet runs `./stop.sh` on the host, removes the node from the inventory, applies the configuration to the other nodes, and retires the edge in the control plane last. The named volumes on the host stay.

If you announce the PoP's addresses with [Simple Anycast](simple-anycast.md), withdraw the route before you run the command. Fleet does not control your routers.

**Expected result:** the command prints `"removed": "edge-tokyo"` and a reminder to wipe the host before you reuse it. The edge is gone from **Infrastructure → Edges**.

## Add a DNS node

<div class="steps">

1. Add the host with the `dns-edge` role, as for [a PoP](#add-a-pop), then run `node add --node dns-3 --country JP --continent AS`. To give an existing PoP DNS, run `node change-role --node edge-tokyo --role dns-edge`.
2. Fleet installs it and waits until the node holds every zone and is ready to serve.

</div>

A host with DNS only uses the `dns` role: add it with `add-node --role dns`, then run `node add --node dns-3`. It needs no country. With the default zone transfers, Fleet also enrolls the host's DNS agent on the control node and starts it, and the host then shows under **Infrastructure → Edges** with the kind *DNS node*. See [DNS nodes](dns-nodes.md#add-a-node).

A new DNS node does not take over `ns1` or `ns2`. Fleet keeps both names on the nodes that hold them. To move a name to the new node, see [Move ns1 or ns2](#move-ns1-or-ns2).

**Expected result:** `dig @<new address> <platform domain> SOA` returns the same serial as the other DNS nodes.

## Remove a DNS node

```sh
./scripts/cdnfoundry-fleet node remove --node dns-3
```

Fleet keeps at least two DNS nodes. It refuses to remove a node that answers for `ns1` or `ns2`, and a node that held one of those names during the last 48 hours, because resolvers can still hold its glue address. Before it stops anything, Fleet also asks the control plane for the addresses of every platform nameserver and every customer nameserver pair under System DNS identity, and refuses while one of them is the node's address. It refuses too when the control plane does not answer. The same checks apply when a role change drops DNS from a node. A node behind a [anycast address](#shared-nameserver-addresses) may leave while two others still serve it. Withdraw any anycast route to the node first.

## Anycast nameserver addresses {#shared-nameserver-addresses}

A nameserver address that several DNS nodes announce, for example by anycast that you route, belongs to no single node. Set its routing to **Anycast** in the System DNS identity (see [System DNS identity](../handbook/admin/infrastructure.md#system-dns-identity)), then tell Fleet which DNS nodes serve it:

```sh
./scripts/cdnfoundry-fleet node nameservers --address 198.51.100.53 --nodes dns-3,dns-4,dns-5
```

Fleet asks the control plane first and refuses an address that is not marked Anycast. It also refuses a node that is not an enabled DNS node, and fewer than two nodes. Running the command again with another list replaces the record. `node status --node dns-4` and the node page in Fleet web list the anycast addresses the node serves.

A node may leave while at least two other enabled nodes still serve each anycast address it is part of. `node remove`, and a role change that drops DNS, refuse when fewer would remain, and the message names the address. Fleet also refuses when the control plane marks an address Anycast, the address is the node's own, and you have not recorded the nodes that serve it. A Unicast address behaves differently: any node whose own address a nameserver or pair uses stays.

Fleet records what you tell it. It does not announce or withdraw a route and does not check who announces the address. Stop announcing the address from the node before you remove it. When you no longer use an anycast address, take it out of the System DNS identity, then run:

```sh
./scripts/cdnfoundry-fleet node nameservers --address 198.51.100.53 --forget
```

A node that leaves the fleet or stops being a DNS node is dropped from the record.

## Move ns1 or ns2

The glue records at your registrar and the System DNS identity in the admin panel name the address of each nameserver. Fleet cannot change your registrar.

<div class="steps">

1. At your registrar, change the glue address of the name to the address of the new DNS node.
2. In the admin panel, change the same nameserver address under the System DNS identity.
3. Record the change in Fleet:

   ```sh
   ./scripts/cdnfoundry-fleet node nameservers --ns1 dns-1 --ns2 dns-3
   ```

</div>

Fleet checks that public DNS already returns the new node's addresses for the moved name, then records it. It refuses while the old answer is still returned.

**Expected result:** the command prints the new holders and the released node. `node status --node dns-2` shows `glue_wait_seconds` counting down from 48 hours. Remove the old node after that.

## Add or remove a hub

<div class="steps">

1. Add the hub held out of service, so edges do not use it before it holds the change log:

   ```sh
   ./scripts/cdnfoundry-fleet add-node --node hub-eu-1 --role hub --region eu --location frankfurt \
     --public-ipv4 192.0.2.50 --draining
   ./scripts/cdnfoundry-fleet node add --node hub-eu-1 --country DE --continent EU
   ```

2. Fleet installs and enrolls the hub, waits until it has verified the change log up to the newest segment, then clears **draining** and applies the configuration. The edges of the region list it in `EDGE_HUBS`.

</div>

`node remove --node hub-eu-1` marks the hub draining, applies the configuration so every edge stops listing it, waits one heartbeat, then stops and retires it. An edge moves to its other hub, or to the control region. See [Run a regional hub](regional-hubs.md).

## Add an application node

Read [Application nodes](application-nodes.md) first. With the [private network](node-connections.md) on, skip step 1 and leave out `--private-address`: Fleet connects the new host itself. With it off, you need a private network or VPN between the control node and the new host.

<div class="steps">

1. Set the control node's private address once. Deploy the change.

   ```sh
   ./scripts/cdnfoundry-fleet update-node --node control-1 --private-address 10.20.0.10
   ```

2. Add the host to the plan. An application node starts held out of the gateway.

   ```sh
   ./scripts/cdnfoundry-fleet add-node --node app-1 --role application --region eu --location frankfurt \
     --public-ipv4 192.0.2.90 --private-address 10.20.0.11
   ```

3. Show the plan, then run it.

   ```sh
   ./scripts/cdnfoundry-fleet node add --node app-1
   ```

</div>

Fleet opens the listeners on the control node, installs the node, waits until it answers its health check, and only then puts it behind the gateway. When it is the first application node, the control node then restarts its application services so that one scheduler is elected across the nodes. The new node serves meanwhile.

**Expected result:** the command prints `{"added": "app-1", "role": "application"}`. The panel still shows you signed in.

## Remove an application node

```sh
./scripts/cdnfoundry-fleet node remove --node app-1
```

Fleet first checks that the control node answers. It takes the node out of the gateway, waits at least 60 seconds for its requests (`--drain-seconds` for longer), and runs `./stop.sh` on it; running jobs finish first. When it was the last application node, the control node returns to a single scheduler before anything stops, and the listeners close.

**Expected result:** the command prints `"removed": "app-1"`. The named volumes on the host stay.

## Change a node's role

Fleet changes these roles in place:

| From | To | What happens |
| --- | --- | --- |
| `edge` | `dns-edge` | Fleet drains the PoP, starts the DNS services, waits until DNS holds every zone, then undrains it |
| `dns-edge` | `edge` | Fleet drains the PoP, stops the DNS services, then undrains it |
| `dns` | `dns-edge` | Fleet enrolls the node as a PoP with its endpoint withdrawn, starts the edge services, waits until it is ready, then releases it |
| `dns-edge` | `dns` | Fleet drains the PoP, stops the edge services, and retires the PoP |

```sh
./scripts/cdnfoundry-fleet node change-role --node edge-tokyo --role dns-edge
```

A change between `dns` and `dns-edge` enrolls the host again. Its agent replaces the stored identity once the control plane confirms that the old one is retired; you do not remove any volume.

Only the services of that node change. Any other role change is a remove and an add: add the new node first, then remove the old one.

## Move the monitoring host

The monitoring host runs Prometheus, Alertmanager, Grafana, ClickHouse, and Loki. It has its own command, because its
services hold history. For example, you move monitoring off the control node to a new host, `monitoring-1`:

```sh
./scripts/cdnfoundry-fleet add-node --node monitoring-1 --role monitoring --region eu --location fra --public-ipv4 203.0.113.40
./scripts/cdnfoundry-fleet node-ssh --node monitoring-1 --host 203.0.113.40
./scripts/cdnfoundry-fleet monitoring plan --change move --member monitoring-1
./scripts/cdnfoundry-fleet monitoring move --member monitoring-1
```

A dedicated monitoring host also needs a PostgreSQL that it can reach, see [Set up a dedicated monitoring host](../deployment/production-fleet.md#set-up-a-dedicated-monitoring-host). The plan refuses the move, and says why, while that is missing.

`--member` names a `monitoring` node, or the control node to share its host again. The command does this:

1. It installs the stack on the new host, or starts it there. The old host keeps serving.
2. It checks that Prometheus, Alertmanager, Grafana, Loki, and ClickHouse answer on the new host.
3. It waits for you. Point `grafana.<operator domain>` and `telemetry.<operator domain>` at the new host in DNS. Then run the same command again. Fleet checks both names in the public resolver and that the new host serves a certificate for `telemetry`. With names that are not public, add `--dns-ready`.
4. It applies the configuration to the other hosts, so collectors, firewall rules, and scrape targets use the new host.
5. It checks the new host again, then removes the monitoring containers from the old host.

While it waits, do not run other monitoring changes. They are refused until the move is finished or rolled back.

**History is not copied.** These stay in the named volumes on the old host, and Fleet does not delete them:

| Stays on the old host | What you see on the new host |
| --- | --- |
| Prometheus metrics and Alertmanager silences | Graphs and alerts that compare with earlier days start again |
| Grafana's own database: users you added, and dashboards made in Grafana | The provisioned dashboards and the administrator account |
| Loki logs | Only new log lines |
| ClickHouse request, security, and DNS events and their rollups | Traffic analytics in the panels start empty |

Usage totals, domains, and settings are in PostgreSQL and are not affected. With a [ClickHouse cluster](clickhouse-cluster.md), the events are on the cluster servers and stay readable. A monitoring host that is itself a cluster server is refused: take it out first with `clickhouse replace`. Copies of Loki and Grafana on [observability nodes](monitoring-cluster.md) keep what they have.

Events that arrive during the switch wait in the collectors' disk buffers, within their limits.

**Check the result:** `monitoring status` names the new host, and Grafana answers on its name. Then retire the old host with `node remove`, or `remove-node`. Delete its volumes only when you no longer need the history.

**Go back:** before the move has finished, run `monitoring rollback`. It starts the old host again, applies the earlier inventory, and then stops the new host's services. After a finished move, move back with `monitoring move --member OLD`: the old host's volumes are used again. In both cases, point the two DNS names back.

A step that fails rolls back by itself, and the command says so. If it was interrupted, run the same command again. It continues where it stopped.

**A dead monitoring host:** add `--failed`. Fleet disables the node and does not contact it. There is then nothing to roll back to, so if a step fails, fix the cause and run the command again. A dead control node is handled by [control plane high availability](set-up-control-plane-ha.md).

## Undo an unfinished change

Fleet writes each change to a journal. When a step fails, Fleet rolls back by itself and prints the cause. If the rollback could not finish, or Fleet stopped in the middle, the next change is refused until you run:

```sh
./scripts/cdnfoundry-fleet node rollback
```

It restores the inventory from before the change, activates it, starts the services it stopped, and puts the PoP back to its earlier drain state.

## If Fleet refuses

The message names the reason. See [Fleet refuses a node change](../troubleshooting/by-symptom.md#fleet-refuses-a-node-change).

## Limits

- A DNS node counts as ready when its platform zone SOA serial matches a serving DNS node. Fleet does not compare every zone.
- Fleet does not withdraw anycast routes. Withdraw them before a remove.
- ClickHouse and Loki on the monitoring host are not separate Fleet roles. They move with [`monitoring move`](#move-the-monitoring-host).
- An application node cannot be added while a control standby exists.
- A node that holds the usage database, or the monitoring or logs host, cannot be removed until that work moves to another node.
