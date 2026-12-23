---
title: How nodes connect
description: Fleet connects the nodes of a fleet over a private network when one works, and otherwise over a WireGuard tunnel that it installs and maintains.
---

# How nodes connect

Some nodes talk to each other: a standby copies the control databases, an application node uses them, database members vote and replicate, and the monitoring host reads every node. The **private network** is the optional Fleet feature that chooses the path for each of these pairs and sets it up. You add servers and their roles. You do not edit a network file and you do not copy a key.

It is off until you accept a plan. A fleet with it off renders the same bundles as before.

## Which path a pair gets

| Path | When |
| --- | --- |
| `entered` | Both nodes have an address you entered for this link (`--private-address`, or the replication addresses of a standby), or they reach each other over a WireGuard interface you made by hand |
| `private` | Each node answered the other over a private address. Fleet starts a one-time listener on the intended host and accepts the path only when that host returns the token it was given. Two sites that use the same private range are therefore not taken for one network |
| `tunnel` | Every other pair. WireGuard from the Linux kernel, over the public IPv4 addresses, or over IPv6 when IPv4 does not carry the tunnel |

Only pairs that talk are connected. There is no full mesh.

A database cluster, an object-store cluster, and the monitoring members advertise one address for each member. If their members cannot all use the same private network, every pair of that cluster uses the tunnel.

The private path is not encrypted by CDNFoundry. Use this feature only on private networks you trust, the same rule as for an address you enter.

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

An address you entered for a link is kept. An object-store cluster that existed before stays on its public addresses, because its members know each other by them. A node with a specific `bind_ipv4` or a `monitor_ipv4` is scraped as before.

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
- `network disable` moves the services back and removes the interfaces. Fleet refuses while a service has no other address, for example an application node without `--private-address`.

## Limits

- The tunnel's MTU is the smallest uplink MTU of the node and its peers less 80, between 1280 and 1420. TCP segments of containers are clamped to it.
- A host without systemd or OpenRC keeps its tunnel only until it reboots, and `network apply` says so.
- The dedicated monitoring host still needs you to make the control database reachable, as described in [Install a fleet](../deployment/production-fleet.md). The network gives the address to use, but does not publish PostgreSQL.
- Fleet web shows the link status. To set the network up or change it, use the command line.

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
