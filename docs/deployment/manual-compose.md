---
title: Manual production deployment with Compose
description: Install and operate every CDNFoundry host with Docker Compose alone, without Fleet. Where to start, how to choose a layout, and what you take over from Fleet.
---

# Manual production deployment with Docker Compose

## Explain it simply first

CDNFoundry runs on several Linux servers. Fleet, the tool in this repository, normally installs them. You can do the same work by hand: copy a few files to each server, write one environment file there, and run `docker compose`.

For example, you have three servers. One becomes the control host with the panels. One becomes a DNS host that answers for your zones. One becomes an edge host that serves your visitors. [The small installation](manual/small-installation.md) builds exactly this, one command block at a time.

If you make a mistake, the step that fails says so and the hosts that already work keep working. You correct the one value and run the step again.

Do it this way if you cannot run Fleet, or if your own tools already manage your servers. Otherwise use the [production quick start](production-quick-start.md): Fleet does the chores in [the table below](#what-you-take-over-from-fleet) for you, every time.

## Read in this order

| Page | What it covers |
| --- | --- |
| [Small installation](manual/small-installation.md) | Control, DNS, and edge host from empty servers to a working zone |
| [Prepare hosts](manual/prepare-hosts.md) | Requirements, private network, firewall, secrets, certificates, the environment file |
| [Node types](manual/node-types.md) | Files, ports, firewall rules, start order, and a check for every kind of host |
| [Optional features](manual/optional-features.md) | What each optional feature needs and how to turn it on and off |
| [Upgrade, backup, and removal](manual/maintain.md) | Upgrade, roll back, back up, restore, remove a host, fix failures |

Field-by-field settings are in [configuration](../reference/configuration.md).

## Choose a layout

Start small and add hosts. Every host runs `compose.prod.yml` with the profiles of its role.

| Layout | Hosts | Use it for | Pages |
| --- | --- | --- | --- |
| Small | Control, DNS, edge | Learning the manual way, or a first test with real traffic | [Small installation](manual/small-installation.md) |
| Starter production | Control, two combined DNS and edge hosts in separate places | A first real CDN that survives losing one host | The small installation, then repeat its DNS and edge steps |
| Growing | More edge and DNS hosts, a separate monitoring host | More regions and traffic | [Node types](manual/node-types.md) |
| Highly available control | Plus a standby, or database members | Losing the control host for hours is not acceptable | [Control standby](manual/node-types.md#control-standby), [database members](manual/node-types.md#database-members) |

Do not run a single public DNS host in production. The small installation has one so that you can see every step; add a second one before you delegate a real domain to it. See also [choose your installation](choose-installation.md) and the [sizing guide](sizing.md).

Use two unrelated DNS zones:

- an operator zone, such as `ops.example.com`, for the control, Grafana, telemetry, and edge-control names. Keep it at your existing DNS provider: you need these names to reach and repair CDNFoundry itself;
- a platform zone, such as `example.net`, for nameservers and proxied hostnames. You delegate it to CDNFoundry.

## What you take over from Fleet

| Fleet does this | By hand you | Where |
| --- | --- | --- |
| Keeps the inventory of hosts, roles, and addresses | Keep your own record | [Small installation, step 1](manual/small-installation.md) |
| Builds, signs, and verifies release manifests | Take the image digests of a release and record them | [Small installation, step 2](manual/small-installation.md) |
| Creates and encrypts secrets in its vault | Create them and keep them safe | [Prepare hosts](manual/prepare-hosts.md) |
| Runs a private certificate authority and renews certificates | Create the authorities and certificates, watch their expiry, renew them | [Prepare hosts](manual/prepare-hosts.md), [certificates](certificates.md) |
| Bootstraps and tunes hosts, frees port 53 | Install Docker, apply host tuning, turn swap off on edges | [Prepare hosts](manual/prepare-hosts.md) |
| Puts edge keys in memory and restores them after a reboot | Install the unit that restores them | [Keys after a reboot](manual/node-types.md#keys-after-a-reboot) |
| Writes firewall rules and allowlists | Write both | [Prepare hosts](manual/prepare-hosts.md), [node types](manual/node-types.md) |
| Renders each node's files and environment | Write them | [Node types](manual/node-types.md) |
| Runs migrations and starts services in order | Follow the start order | [Node types](manual/node-types.md) |
| Sets the DNS identity, registers the primary, enrolls nodes | Run the commands | [Small installation](manual/small-installation.md) |
| Writes monitoring targets and splits monitoring rules | Write the target files. Regional splitting has no manual way | [Monitoring](manual/node-types.md#monitoring-and-logs) |
| Checks that a backup exists and can be read | Check it yourself and practise a restore | [Back up](manual/maintain.md#back-up) |
| Upgrades in order, with rollback on a failed health check | Do it host by host and decide when to stop | [Upgrade](manual/maintain.md#upgrade) |
| Adds and removes hosts, changes clusters | Do each step | [Remove a host](manual/maintain.md#remove-a-host) |
| Builds peer lists, switches host network mode with checks, confirms the packet filter | Do each, and check after each | [Optional features](manual/optional-features.md) |
| Runs the database failover lifecycle | Change etcd, Patroni, and the router yourself | [Database members](manual/node-types.md#database-members) |
| Switches a node to Octane mode and waits for it | Start it with its two commands and check it | [Octane mode](../operations/octane.md#a-manual-compose-installation) |

The checks that stop one change from taking every site offline are part of the control plane, so you have them without Fleet: see [what protects the platform from a mistake](../operations/safeguards.md).

## Upgrade {#upgrade}

See [upgrade, backup, and removal](manual/maintain.md#upgrade).

## Done when

Your installation is complete when all of these are true, and you have written down the evidence:

- the control host, two DNS hosts, and two enrolled edge hosts run, and telemetry runs if you chose it;
- your records match what is deployed: inventory, firewall rules, DNS and glue records, secret custody, backup and restore, upgrade and rollback;
- health checks, migrations, DNS over UDP and TCP, edge traffic, cache, purge, managed certificates, security rules, a restart of each host, and a restore from an off-host backup all passed on the real hosts;
- stopping monitoring does not stop DNS or HTTP serving.
