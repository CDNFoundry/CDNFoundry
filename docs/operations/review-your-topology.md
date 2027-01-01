---
title: Review your topology
description: Check that a Fleet design survives the loss of a host, a location, or a provider, and add the node that closes the largest gap.
---

# Review your topology

Use the topology review before you build a design, and again after every node you add or remove. To have Fleet propose the design and tell you where each new server goes, see [Choose and build a topology](choose-and-build-a-topology.md). When a chosen design has no PoPs, such as DNS only, the `edge-pops` rule is skipped. It reads the inventory Fleet already holds and tells you which placement rules the design breaks, with the change that fixes each one. It changes nothing.

For example, your two nameserver hosts are both in one data centre. Everything works until that data centre fails, and then no domain resolves. The review finds this beforehand and prints the fix. Run it on any fleet with more than a test machine.

You need:

- an initialized fleet with its nodes in the plan (`add-node`), each with a **region** and **location**;
- optionally, a **provider** label on every node, so that the review also compares providers;
- optionally, the hardware of each host, read with **Read hardware of every host** or `inventory --refresh`;
- optionally, access to the control plane over SSH, so that the review can read the customer nameserver pairs.

## Label your nodes

The review compares labels, so it is only as good as they are. Set them when you add a node, and correct them with `update-node`:

```sh
scripts/cdnfoundry-fleet add-node --node dns-fra-1 --role dns --region eu --location frankfurt \
  --provider example-cloud --public-ipv4 192.0.2.20
scripts/cdnfoundry-fleet update-node --node dns-fra-1 --provider example-hosting
```

- **Region** groups hosts for hubs and routing.
- **Location** is the site that fails as one: a data centre, a city, or a rack row. Two hosts in one location are one failure.
- **Provider** is who owns the host or its network. It is optional. An empty value clears it: `update-node --node dns-fra-1 --provider ""`.

In Fleet web, **Nodes**, **Add a node** has the same three fields. A provider label uses letters, digits, spaces, dots, dashes, and underscores, up to 64 characters.

## Run the review

**Fleet CLI:**

```sh
scripts/cdnfoundry-fleet topology review
```

**Fleet web:** open **Topology** under **Operate**.

The command prints each finding with its rule, the nodes involved, what is wrong, the fix, and a command to run. It then names the **next node** and lists how each role is installed. Add `--json` for scripts and `--offline` to skip reading the control plane.

| Exit code | Meaning |
| --- | --- |
| `0` | Every rule that ran passes. A rule that could not run is listed under **Not checked**, and is not a failure |
| `7` | At least one rule found something |
| `3`, `4`, `5`, `6` | The command itself failed, as for every Fleet command |

**Expected result:** a clean design prints "the design passes every rule that ran" and exits `0`. In Fleet web the **Topology** page shows the same sentence in place of the findings.

## The rules

Each threshold comes from a page of this documentation or from the check Fleet already enforces. The review has no rule for a number that no page defines.

| Rule | It reports when | Severity | Source of the number |
| --- | --- | --- | --- |
| `dns-node-count` | Fewer than 2 enabled `dns` or `dns-edge` nodes | Error | [Plan nameservers and DNS nodes](../architecture/plan-nameservers-and-dns-nodes.md#how-fleet-protects-the-names): Fleet keeps at least two DNS nodes |
| `nameservers-locations` | The nodes behind `ns1` and `ns2` are all in one location (error), or all have the same provider label (warning) | Error or warning | [Check your plan](../architecture/plan-nameservers-and-dns-nodes.md#check-your-plan) |
| `customer-pair-locations` | The two names of a customer pair are in one location or with one provider | Error or warning | The same checklist. It needs the control plane |
| `shared-address-locations` | An anycast nameserver address is announced from fewer than 2 locations | Warning | The same checklist: with anycast, announce each address from at least two locations |
| `edge-pops` | Fewer than 2 PoPs with an edge host, or all of them in one location | Warning | [Place each role](../architecture/production-reference-architectures.md#place-each-role): 2 or more PoPs, each in its own location |
| `hub-per-region` | A region that has PoPs has fewer than 2 hubs in service. Only checked when the fleet has a hub | Warning | [Run a regional hub](regional-hubs.md): run two hubs per region |
| `hub-not-on-pop` | A hub shares its PoP label with an edge host | Warning | Place each role: a hub is in the region, not on a PoP host |
| `monitoring-off-edge` | The monitoring host or the central log host is an edge or `dns-edge` node | Warning | Place each role: monitoring is not on an edge |
| `monitoring-pair` | With [monitoring members](monitoring-cluster.md): a region has one Prometheus, the Alertmanager cluster has two members, or the members of one group share a location | Warning | [Monitoring across regions](monitoring-cluster.md): a pair per region and three Alertmanagers |
| `clickhouse-spare` | With the [ClickHouse cluster](clickhouse-cluster.md): a shard has one replica, both replicas of a shard share a location, or two Keeper members share a location | Warning | [Telemetry through hubs and a ClickHouse cluster](clickhouse-cluster.md): two replicas and three Keeper members, each in its own location |
| `control-standby-location` | A control standby is in the location of the active node (error) or has its provider (warning). Only checked when high availability is on | Error or warning | [Control plane high availability](set-up-control-plane-ha.md) |
| `host-network-store` | A host has [host network mode](edge-host-network.md) without the runtime store | Error | The mode needs the store |
| `http3-packet-filter` | A host serves [HTTP/3](edge-host-network.md#http3) and its packet filter allows fewer UDP packets per source than the default | Warning | Every QUIC packet counts |
| `database-member-location` | With database nodes: the standby is in the location of the control node (error), the witness shares a location with one of them, or the standby has the provider of the control node (warning) | Error or warning | [Database failover](database-failover.md) |
| `object-store-nodes` | A distributed object store has fewer than 3 enabled nodes (error), or all its nodes are in one location (warning) | Error or warning | [The object store](object-store.md): three nodes for two copies |
| `private-link-down` | The last `network status` found a link with a problem. Run it again after the fix: the review reads no host itself | Error | [How nodes connect](node-connections.md) |
| `unencrypted-data-path` | Two hosts exchange database, cache, or application data and Fleet knows no WireGuard path between them. Not reported after you chose `--encrypt off` | Warning | [Encrypt data between hosts](node-connections.md#encrypt-data-between-hosts) |
| `peer-cache` | A PoP with [one cache per PoP](peer-cache.md) on has fewer than 2 enabled edge hosts, or, with the private network off, a host without a private peer address | Warning | [One cache per PoP](peer-cache.md): at least two hosts, each with a private address that you enter or the private network chooses |
| `hardware-minimum` | A host has fewer CPU cores or less memory than the minimum to start for its role | Warning | The **Minimum to start** column of [Hardware requirements](hardware-requirements.md): 4 vCPU and 8 GB for control, monitoring, observability, edge, and `dns-edge`; 2 vCPU and 2 GB for DNS and hub; 2 vCPU and 4 GB for `object-store`, usage, `application`, and `database` |

Notes on the rules:

- A host reports a little less memory than its installed size, so the review rounds to whole gigabytes: 7.8 GB passes an 8 GB minimum.
- The `hub`, `object-store`, `usage`, and `application` minimums are estimates from their container limits, not load tests. The review checks disk size for none of the roles, because installed and usable sizes differ.
- A `dns-edge` host runs both services and is held to the edge minimum.
- An address that is not one of your DNS nodes, for example a load balancer, cannot be placed. The review skips that pair rather than guess.
- An anycast address counts every node you recorded with `node nameservers --address`. See [Anycast nameserver addresses](node-changes.md#shared-nameserver-addresses).

## When the control plane cannot be read

The customer nameserver pairs live in the control plane, not in Fleet. The review reads them with the same command Fleet runs before a DNS node leaves (`cdnf:dns:nameserver-addresses` on the active control node).

If that read fails, the review says so under **Not checked**, skips only `customer-pair-locations`, and runs every other rule. It never guesses at the pairs. The same happens with `--offline`. In Fleet web, **Read the nameserver pairs** reads them on demand; opening the page does not read the control plane. A host whose hardware Fleet has not read is listed under **Not checked** for `hardware-minimum`.

## The next node

When a rule finds a gap that a new node closes, the review names one **next node**: its role, region, and location, and the two commands that install it. It picks the node that closes the most open gaps. Findings that ask for the same role, region, and location add their gaps together, so one DNS node that fixes both "too few DNS nodes" and "ns1 and ns2 in one location" outranks a single missing PoP. On a tie, the finding that is an error comes first.

The location is one the fleet already uses and the finding does not rule out. When the fleet has no such location, the suggestion leaves it for you to choose.

## How each role is installed

Every role can be installed with Fleet. Eight roles go through `add-node` and then `node add` (or **Add a node** and the node's page in Fleet web). Two do not:

| Role | Installed with | Why |
| --- | --- | --- |
| `control` | `setup` and `deploy`, then `control add-standby <address>` for the second node | The first control node starts the control plane. A second one is a warm standby that Fleet copies and switches over, so `node add` refuses it |
| `usage` | `add-node`, then `bootstrap --node NAME`, then `configure-database` | A usage node holds a database. `node add` refuses it, and Fleet does not move its data |
| `edge`, `dns-edge` | `add-node`, then `node add --country CC --continent XX` | The country and continent place the PoP in Geo-DNS |
| `dns` | `add-node`, then `node add` | Serves DNS only. Fleet enrolls and starts its DNS agent |
| `hub` | `add-node --draining`, then `node add` | Draining keeps the hub out of the edges' lists until it holds the change log |
| `object-store` | `add-node`, then `node add` (which runs `object-store add`) | |
| `application` | `add-node`, then `node add`. With the [private network](node-connections.md) off, also `--private-address` on the new node and on the control node | A new application node is held out of the gateway until it answers its health check |
| `monitoring` | `add-node`, then `monitoring move --member NAME` | Save the login with `node-ssh` first. See [Move the monitoring host](node-changes.md#move-the-monitoring-host) |
| `observability` | `add-node --private-address`, then `node add`, then `monitoring add` | The host runs nothing until it has a [monitoring member](monitoring-cluster.md) |
| `clickhouse` | `add-node --private-address`, then `node add`, then `clickhouse add` | The host runs nothing until it holds a copy of a [shard](clickhouse-cluster.md) |
| `clickhouse-keeper` | `add-node --private-address`, then `node add`, then `clickhouse enable` | The host runs nothing until the cluster names it as a Keeper member |

The review prints this table too, so a design that needs a second control node or a usage node tells you which command to use. See [Add, remove, or re-role a node](node-changes.md) for the plan and the refusals of each change.

## Fix a finding

1. Read the finding's **Fix** and run its command. It is an `add-node` line with your own address in place of the placeholder, or a command that records a change you made in the panel and at your registrar.
2. Install the node with the second command. Fleet shows the plan first and refuses any change that would break a safe minimum.
3. Run the review again. The finding is gone, or the next one is on top.

If a finding is a trade you accept, for example one location in a lab, leave it. The review is advice: it blocks no Fleet command.

## If something looks wrong

| You see | Meaning and action |
| --- | --- |
| A finding for `ns1` and `ns2` in one location, but your DNS nodes are in two sites | The **location** labels say otherwise. Fix them with `update-node --location` and run the review again |
| **Not checked** lists hardware | Fleet has not read that host. Run `inventory --refresh` or press **Read hardware of every host** |
| **Not checked** lists the nameserver pairs | The control plane did not answer. Check the SSH login of the control node with `test-connection`, then press **Read the nameserver pairs** |
| Every rule passes but you expect a problem | The review checks only the rules above. See [Plan nameservers and DNS nodes](../architecture/plan-nameservers-and-dns-nodes.md) and [Production reference architectures](../architecture/production-reference-architectures.md) for the design choices it cannot see |

## Related pages

- [Choose and build a topology](choose-and-build-a-topology.md)
- [Plan nameservers and DNS nodes](../architecture/plan-nameservers-and-dns-nodes.md)
- [Production reference architectures](../architecture/production-reference-architectures.md)
- [Fleet web guide](fleet-web.md#topology)
- [Fleet CLI reference](../reference/fleet-cli.md)
