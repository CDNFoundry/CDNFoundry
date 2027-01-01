---
title: How nodes connect
description: Fleet connects the nodes of a fleet over a private network when one works, and otherwise over a WireGuard tunnel that it installs and maintains.
---

# How nodes connect

Some of your servers have to talk to each other. The **private network** is an optional part of the Fleet tool that connects each two that need it, over your own private network when one works, and otherwise through an encrypted tunnel that Fleet sets up. You add servers and say what each one does. You do not edit a network file and you do not copy a key.

A **tunnel** here is a WireGuard connection: two servers encrypt what they send each other and carry it over the internet. Each server gets one extra address that only its tunnel peers can use.

## An example: two control servers with public addresses only

You run a control server, `control-1`, in Singapore at `203.0.113.10`. You want a standby copy, `control-2`, in Frankfurt at `198.51.100.20`. The standby needs a live copy of the databases, so it must reach `control-1`. The two datacenters share no private network, and a database must not be reachable from the internet.

With the private network on, Fleet does this:

1. It asks both hosts which private addresses they have, and tries them. None answers, so this pair needs a tunnel.
2. It installs WireGuard on both. Each host makes its own private key, and the key stays on that host.
3. It gives each host a tunnel address. In a fleet with only these two, `control-1` gets `10.213.0.1` and `control-2` gets `10.213.0.2`.
4. Each host sends its tunnel traffic to the other's public address on **UDP port 51830**.
5. It sends test data both ways. Only then does the database copy use `10.213.0.1` and `10.213.0.2`.

**Your provider firewall**, if you have one, must allow this, because Fleet cannot change it:

| On | Allow inbound | From |
| --- | --- | --- |
| `control-1` | UDP 51830 | `198.51.100.20` |
| `control-2` | UDP 51830 | `203.0.113.10` |

Do not open the database ports. They travel inside the tunnel. `network plan` prints the port of each host; it differs from 51830 only when that port is already taken.

## When a tunnel stops

Say the route between Singapore and Frankfurt fails for an hour.

- Visitors see no change. DNS and edge servers keep serving what they already have, and `control-1` keeps running. Fleet reaches its hosts over SSH, not through the tunnel.
- `control-2` stops receiving changes. `control-1` keeps them on its disk and sends them when the tunnel returns, which it does by itself. A very long outage can fill that disk, so do not leave it broken.
- While it is behind, `control-2` lacks the newest changes. Promoting it then loses them.
- `cdnfoundry-fleet network status` and `doctor` name the broken pair.

What stops on another link is whatever that link carries: for example, the monitoring host cannot read a node's metrics, or an application server cannot reach the databases and fails its health check.

## Who needs it

| Your setup | Turn it on? |
| --- | --- |
| One server | No. Nothing needs to connect |
| Several servers with no private network between some that must talk, such as a standby, database members, or application servers in different datacenters | Yes |
| Several servers on private networks that you already manage and trust | Optional. Fleet then finds the private paths for you, so you enter no private addresses |

It is off until you accept a plan. A fleet with it off renders the same bundles as before.

## Which path a pair gets

| Path | When |
| --- | --- |
| `entered` | Both nodes have an address you entered for this link (`--private-address`, or the replication addresses of a standby), or they reach each other over a WireGuard interface you made by hand |
| `private` | Each node answered the other over a private address. Fleet starts a one-time listener on the intended host and accepts the path only when that host returns the token it was given. Two sites that use the same private range are therefore not taken for one network |
| `tunnel` | Every other pair, and every pair that carries data while [encryption](#encrypt-data-between-hosts) is on. WireGuard from the Linux kernel, over the public IPv4 addresses, or over IPv6 when IPv4 does not carry the tunnel |

The hosts of a PoP that [share a cache](peer-cache.md) need no entered address. A pair whose entered peer addresses already share an address family is left as it is.

Only pairs that talk are connected. There is no full mesh.

A database cluster, an object-store cluster, and the monitoring members advertise one address for each member. If their members cannot all use the same private network, every pair of that cluster uses the tunnel.

The [ClickHouse cluster and hub telemetry](clickhouse-cluster.md) get their paths the same way. Each ClickHouse server and Keeper member, each host that reads telemetry, and each host that sends it to a hub has its own path to the other side, so one cluster may use a private network for some pairs and the tunnel for others.

## Encrypt data between hosts

PostgreSQL, Valkey, ClickHouse, and the application servers speak plain TCP or HTTP. Inside one host that is fine. Between two hosts, anyone who can read the private network, for example through a wrongly configured switch or a shared provider network, can read sessions, queues, and customer data.

**Example.** `control-1` and the application server `app-1` are on one LAN. Without encryption, a packet capture on that LAN shows each Valkey command as text. With encryption on, the same traffic goes through the WireGuard tunnel between the two hosts, and the capture shows nothing readable.

```sh
cdnfoundry-fleet network plan --encrypt on     # look first
cdnfoundry-fleet network apply --encrypt on
```

**Expected result:** every pair that carries data says `tunnel`, and no line of the plan ends with `not encrypted`. Connections between the moved hosts restart once. `--encrypt off` returns them to the private path, and so does `network rollback` when it was the last change.

| Carries data, so it uses the tunnel | Keeps its private path |
| --- | --- |
| A standby control node, application servers, database cluster members, ClickHouse servers and Keeper members | Metrics, logs, hub connections, the shared cache of a PoP, and the object store |

- **New network:** encryption is on when you accept your first plan. Use `--encrypt off` if your network already encrypts, for example with IPsec.
- **Network that was on before this option existed:** nothing changes until you choose. `topology review` names the pairs that are not encrypted ([`unencrypted-data-path`](review-your-topology.md#the-rules)).
- **A WireGuard interface you made by hand** counts as encrypted and is kept.
- **Nothing expires.** The tunnel uses keys, not certificates. Renew them with [`network rotate`](#keys).
- **It costs a little time per command.** Between two test hosts on one machine, a Valkey `PING` took 0.2 ms on the private path and 0.8 to 0.9 ms through the tunnel. Measure it between your own hosts when an application server is far from the control node.

A running standby and a running database cluster know each other by address, so they keep their path when you turn encryption on or off. The plan says so and how to move them:

| Service | To move it into the tunnel |
| --- | --- |
| Standby control node | `control remove-standby`, `network apply`, then [add the standby again](set-up-control-plane-ha.md) without replication addresses. There is no standby in between |
| Database cluster | `database disable`, `network apply`, then [turn failover on again](database-failover.md#turn-automatic-failover-on). There is no automatic failover in between |

With encryption off, or for a path in the right column above, CDNFoundry does not encrypt a private path. Use only private networks you trust, the same rule as for an address you enter.

## Before you start

- Every node has SSH access stored (`node-ssh` or `ssh-defaults`).
- Hosts that need a tunnel run Linux 5.6 or later with the `wireguard` kernel module. Fleet installs `wireguard-tools` with the host's package manager, and refuses a host that cannot create an interface.
- At least one node of each tunnel pair has a public address that the other can reach. Two hosts behind one NAT with no private network between them are refused.
- A provider firewall or security group, if you use one, must allow the tunnel's UDP port between the public addresses of the two nodes. Fleet cannot change it.
- The tunnel ranges, `10.213.0.0/16` and `fd4e:c3f1:9a20::/64` by default, do not overlap any address or route of a host. Fleet checks this and asks for `--range4` or `--range6` when they do.

## Turn it on

1. See the plan. This reads the hosts and changes nothing else:

   ```sh
   cdnfoundry-fleet network plan
   ```

   **Expected result:** one line for each pair with `private`, `tunnel`, or `entered`, and the hosts on which WireGuard is installed.

2. Accept it:

   ```sh
   cdnfoundry-fleet network apply
   ```

   Fleet installs what is missing, brings each tunnel up, and sends 1 MiB through it in both directions. Only then does it record the paths and deploy the changed bundles. If a tunnel carries nothing, or a service does not start on the new address, the earlier paths stay in use.

3. Check it:

   ```sh
   cdnfoundry-fleet network status
   ```

   **Expected result:** `OK` for every pair, with the age of the last handshake for tunnels. The exit code is not zero when a link has a problem. `doctor` and `topology review` report the same problems; `topology review` shows what the last `network status` found.

Once it is on, `deploy`, `bootstrap`, `apply-config`, `node add`, `database`, and `control add-standby` give a new node or role its path before they render anything. Adding, removing, or replacing a node changes the peers of its neighbours only, and no interface is restarted. You no longer need `--private-address` or replication addresses.

## What moves to the new path

| Link | Ports on the receiving node |
| --- | --- |
| Standby control node | 5432, 5433, 6379 |
| Application nodes and the control node | 8080 on the application node; the private listeners on the control node |
| Database cluster | 5440, 8008, 2379, 2380 |
| Object-store cluster formed while the network is on | The store ports of [Services and ports](../reference/services-and-ports.md) |
| Usage database | 5432 |
| Monitoring host, or the region's Prometheus pair, to every node | 9100, and 9105, 9598, 8083, 8500, or 9599 by role |
| [Monitoring members](monitoring-cluster.md) to each other and to the monitoring host | The ports each member publishes, such as 9090, 9093, 9094, and 3100 |
| Every node to the monitoring or log host | 8444 |
| Edge hosts to their regional hubs | 8443 |
| Edge hosts of one PoP that [share a cache](peer-cache.md), both ways | 18601 to 18608 |

An address you entered for a link is kept, unless [encryption](#encrypt-data-between-hosts) moves that link into the tunnel. An object-store cluster that existed before stays on its public addresses, because its members know each other by them. A node with a specific `bind_ipv4` or a `monitor_ipv4` is scraped as before.

Monitoring members use one address each: a private network that all of them share, otherwise the tunnel.

Zone transfers from the control node to DNS nodes, the edge agents' connection to `edge-control`, and log shipping to a second Loki copy stay on their public addresses. All three are authenticated, and none is moved by this feature. SSH from Fleet never uses the tunnel.

## The firewall of the tunnel

On every node with a tunnel Fleet filters the interface, both for services on the host and for ports Docker publishes:

- each peer reaches only the ports of the table above that its link needs, and answers to connections this node opened; everything else on the interface is dropped, SSH included;
- the UDP port accepts only the public addresses of the peers;
- the tunnel address does not answer on any other interface.

On a private path the existing host firewall rules apply, and the peer's private address is admitted to the same ports.

The interface is `cdnf0`, or the next free name when the host already has one. The UDP port is 51830, or the next free one. Fleet never changes an interface or configuration file that it did not create. The service `cdnfoundry-network` brings the tunnel up at boot, before Docker.

## Keys

Each private key is made on its host, stored there in `/etc/cdnfoundry/network/private.key` with mode 0600, and never leaves it. Fleet keeps public keys only, so a vault restore does not restore private keys: run `network apply` and each host reports its own.

```sh
cdnfoundry-fleet network rotate            # every node with a tunnel, one at a time
cdnfoundry-fleet network rotate --node dns-2
```

The node and its peers switch at the same moment. Open connections stay open; packets sent during the switch are sent again. If a peer does not answer with the new key, the old key is restored.

## Undo

- `network rollback` returns to the configuration from before the last change. Use it also after an interrupted change, or run `network apply` again to finish it.
- `network disable` moves the services back and removes the interfaces. Fleet refuses while a service has no other address, for example an application node without `--private-address`, or a shared cache whose hosts have no entered addresses.

## Limits

- The tunnel's MTU is the smallest uplink MTU of the node and its peers less 80, between 1280 and 1420. TCP segments of containers are clamped to it.
- A host without systemd or OpenRC keeps its tunnel only until it reboots, and `network apply` says so.
- The dedicated monitoring host still needs you to make the control database reachable, as described in [Install a fleet](../deployment/production-fleet.md). The network gives the address to use, but does not publish PostgreSQL.
- Fleet web shows the link status on its **Topology** page. Set the network up or change it on its [Network](fleet-web.md#network) page.

## When a link is down

| What `network status` says | Do this |
| --- | --- |
| `no recent handshake` | Allow the UDP port between the two public addresses at the provider, and check that the clocks of both hosts are right |
| `the tunnel interface is down` | On that host run `systemctl restart cdnfoundry-network`, then read its journal |
| `did not answer ... over this path` | The private network or its firewall changed. Run `network apply`; a pair without a private path moves to the tunnel |
| `no path yet` | Run `network apply` |

The control plane, edges, and DNS keep serving their last valid state while a link is down. What depends on the link stops: replication, the application node, scrapes, or log delivery.

## Related pages

- [Set up control-plane HA step by step](set-up-control-plane-ha.md)
- [Application nodes](application-nodes.md)
- [Database failover and pooling](database-failover.md)
- [Services and ports](../reference/services-and-ports.md)
