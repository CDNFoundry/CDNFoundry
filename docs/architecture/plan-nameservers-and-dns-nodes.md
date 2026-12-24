---
title: Plan nameservers and DNS nodes
description: Decide how many nameserver names, customer pairs, and DNS nodes to run, and where to place them, from two DNS nodes to more than sixteen.
---

# Plan nameservers and DNS nodes

Use this page before you add DNS nodes or change **System DNS identity**. It explains what a customer delegates to, how many names you can offer, and how to spread DNS nodes so that losing a host or a location never stops a domain from resolving.

The procedures live elsewhere: [DNS nodes](../operations/dns-nodes.md) to run them, [Add, remove, or re-role a node](../operations/node-changes.md) to change them with Fleet, and [System DNS identity](../handbook/admin/infrastructure.md#system-dns-identity) for the screen.

## What a customer delegates to

Every customer domain is delegated to exactly **two names**, one customer nameserver pair. Adding DNS nodes never gives a domain more names. It adds capacity and places behind the names it already has.

| Setting | Limit | What it is for |
| --- | --- | --- |
| **Nameservers** | 2 to 8 | The platform domain's own NS records and glue |
| **Customer nameserver pairs** | 1 to 8 pairs | The pairs new domains are delegated to |
| Addresses per name | One IPv4, one optional IPv6 | The glue at the registrar and the A and AAAA records in the platform zone |

When a domain is claimed, a worker picks one free pair for it. It spreads domains across the free pairs by a hash of the domain name, so each pair carries a similar number of domains. A competing claim on the same name always gets a different pair, which is why you need at least two pairs. See [Nameserver pairs](../guides/domains.md#nameserver-pairs).

More names would not help: a resolver only ever asks the two names of the domain it is resolving. So you cannot reach 20 DNS nodes by adding 20 names. You get there by putting several DNS nodes behind each address.

## Two ways to put nodes behind a name

```mermaid
flowchart LR
    accTitle: Two ways to put nodes behind a name
    accDescr: With unicast, each nameserver address leads to one DNS node. With anycast, each address leads to several nodes in different locations.
    subgraph Unicast["Unicast: one address, one node"]
      A1["ns1 address"] --> N1["DNS node in location A"]
      A2["ns2 address"] --> N2["DNS node in location B"]
    end
    subgraph Shared["Anycast: one address, several nodes"]
      B1["ns1 address"] --> M1["node in A"]
      B1 --> M2["node in C"]
      B2["ns2 address"] --> M3["node in B"]
      B2 --> M4["node in D"]
    end
```

- **Unicast.** Each address reaches one DNS node, or one load balancer in front of several nodes at the same site. This needs nothing from your network. Each address is a single place, so put the two names of every pair in different locations.
- **Anycast.** You announce the same address from several DNS nodes with BGP, and the network sends each resolver to the nearest one. One name then has many nodes in many places, and losing a node moves its resolvers to the next one. CDNFoundry does not announce or withdraw routes. You need your own address range, routing partners who accept it, and the route evidence described in [Simple Anycast](../operations/simple-anycast.md) applied to your DNS addresses.

## Pick a layout

| DNS nodes | Layout | Names and pairs |
| --- | --- | --- |
| 2 | Unicast, the two nodes in different locations or providers | `ns1` and `ns2` on the two nodes. One pair is the same two names; add a second pair on the same two nodes with other names so that competing claims work |
| 3 to 16 | Unicast, one address per node | Keep `ns1` and `ns2` on two nodes in different locations. Give each customer pair two nodes in different locations. Eight pairs reach at most 16 nodes |
| More than 16, or many locations | Anycast | Keep two to four names. Announce each address from several nodes in different locations, and announce `ns1` and `ns2` from different sets of nodes so one routing fault never takes both |

With unicast, a node carries the queries of the domains whose pair includes it. If one node of a pair fails, resolvers retry the other name and the domain keeps resolving at half that pair's capacity. Two nodes of the same pair in one location fail together, so never pair them.

With anycast, size each address for the queries of every domain on it, because a resolver can reach any announcing node. Measure your nodes before you rely on a figure: see [DNS host](../operations/hardware-requirements.md#dns-host) and the measurements in [DNS nodes](../operations/dns-nodes.md).

## Which DNS role to use

| Role | Runs | Use it when |
| --- | --- | --- |
| `dns` | DNSdist and PowerDNS only | DNS needs its own hosts, addresses, or maintenance window. Needs the [Lightning Stream distribution](../operations/dns-nodes.md#distribute-zones-with-lightning-stream) |
| `dns-edge` | DNS and the edge runtime on one host | A PoP host has room for both. DNS and HTTP then share the host's limits and fail together |

A small fleet usually runs `dns-edge` on two PoPs. Move to `dns` nodes when DNS load or maintenance conflicts with serving HTTP. `node change-role` moves a host between the two without stopping traffic. With the default zone transfers, stay with `dns-edge`: the edge agent on the host sets up its zones.

## How Fleet protects the names

Fleet refuses a change that would leave a delegated name with nothing behind it:

- it keeps at least two DNS nodes;
- it does not remove a node, or drop its DNS role, while `ns1`, `ns2`, or any customer pair name points at its address, and for 48 hours after you moved `ns1` or `ns2` away;
- adding a DNS node never moves `ns1` or `ns2`.

Fleet compares names with each node's own public addresses. For an anycast address, mark it **Shared address** in the System DNS identity and record the nodes that announce it with `node nameservers --address`. Fleet then lets a node leave while at least two others still serve the address, and refuses the removal that would leave fewer. See [Shared nameserver addresses](../operations/node-changes.md#shared-nameserver-addresses). Fleet takes your word for who announces an address and never changes a route: withdraw the node's route yourself before you remove it.

## Check your plan

- [ ] Every customer pair's two names are in different locations or providers.
- [ ] `ns1` and `ns2` are in different locations or providers.
- [ ] You offer at least two customer pairs.
- [ ] Every address has an IPv6 address too when you serve IPv6, and both families were tested from outside your network.
- [ ] With anycast, each address is announced from at least two locations, and you tested a withdrawal.
- [ ] You know which domains each pair carries before you move a name: moving one changes what every domain on it must set at its registrar.

Run `scripts/cdnfoundry-fleet topology review` to check most of this list against your inventory. It tests the placement of `ns1` and `ns2`, the customer pairs, and the shared addresses, and names the next DNS node to add. See [Review your topology](../operations/review-your-topology.md).

For the other roles (control, hubs, monitoring, object store), see [Production reference architectures](production-reference-architectures.md).
