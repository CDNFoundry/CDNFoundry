---
title: Choose and build a topology
description: Compare designs in Fleet, keep one as a list of places, and fill the places with servers one at a time.
---

# Choose and build a topology

## Explain it simply first

You know what you want: a CDN in two cities that survives the loss of one. You do not know how many servers that takes, which role goes where, or which to install first. Fleet proposes a design, you choose it, and it becomes a list of **places**. A place says which role a server should have and in which city. You add servers when you get them, and Fleet tells you which place each one fits best.

**Worked example.** You want small production in Frankfurt and Amsterdam. Fleet proposes four places: one control node in Frankfurt, one DNS and edge host in each city, and an optional monitoring host. You rent a server in Amsterdam with 4 CPU cores and 8 GB of memory and tell Fleet. It proposes the Amsterdam DNS and edge place and says why. You accept. Fleet adds the node to the plan. Nothing runs on the server until you install it with the usual command.

**When it fails.** If a server is too small for a place, Fleet says so and puts that place last. If Fleet cannot read the hardware, you type the CPU cores and memory yourself. If an install fails, the place stays **Assigned** and you run the same command again. A new design or a removed design never touches an installed node.

**Who needs it.** Anyone planning a new fleet, or adding a city or a spare to a running one. **Who does not.** A single test server, or a fleet you already plan by hand and check with [Review your topology](review-your-topology.md).

::: warning The server counts are proposed
The counts in the designs are not yet confirmed. Numbers marked as estimates come from the sizing calculator (see [Sizing](../deployment/sizing.md)) or from container limits, not from a load test. Check the hardware against [Hardware requirements](hardware-requirements.md) before you buy.
:::

## What Fleet will not do

- It never installs, moves, or removes a node because of a design. Installation is the same `node add` and `deploy` path as always.
- It does not buy or price servers, and it does not set up BGP or routing.
- It never edits domains, DNS records, or any other CDN setting.

## The designs

| Design | For |
| --- | --- |
| Test (`test`) | One or a few servers. Not for production |
| Small production (`small`) | One control node and two hosts that serve DNS and sites, in two locations |
| One region, highly available (`regional-ha`) | A spare for each role that would otherwise stop the platform, in one region |
| Several regions (`multi-region`) | PoPs in many cities, regional hubs, and a control region with a standby |
| Many domains (`many-domains`) | Application nodes, database failover, a ClickHouse cluster and object storage first, PoPs second. It needs at least three cities |
| Anycast (`anycast`) | Shared addresses that your own routing announces. CDNFoundry never announces a route |
| DNS only (`dns-only`) | Nameservers in several locations, without PoPs |
| Expand what I have (`expand`) | Starts from your running fleet: another city, another region, more capacity, or a spare for a role that has none |

Every design is checked with the same rules as the [topology review](review-your-topology.md). A finished production design passes it. The Test design accepts three findings, and DNS only has no PoP rule.

## Compare and choose

**Fleet CLI:**

```sh
scripts/cdnfoundry-fleet topology suggest --design small --regions eu:frankfurt,amsterdam
scripts/cdnfoundry-fleet topology choose --design small --regions eu:frankfurt,amsterdam
```

`--regions` lists each region, a colon, and its cities. Separate regions with a semicolon: `"eu:frankfurt,amsterdam;asia:singapore"`. Other questions have defaults:

| Option | Question | Default |
| --- | --- | --- |
| `--survive` | The failure the platform must survive: `host`, `location`, or `provider` | `location` |
| `--domains` | Expected number of domains | 100 |
| `--peak-rps` | Peak requests per second | 500 |
| `--waf-share` | Share of requests with the WAF on, 0 to 1 | 0.5 |
| `--dns-qps` | Peak DNS queries per second | 1000 |
| `--servers-total` | Servers you will have at most. With fewer than the design needs, some hosts get two roles | No limit |
| `--add-hosts` | With `expand`: edge hosts to add | 0 |

`suggest` shows up to three designs side by side: the servers of each role, what happens when one host or one location is lost, what is not covered, and where each number comes from. It changes nothing.

**Expected result:** `choose` prints "Chose Small production: 4 places" and "Nothing was installed, moved, or removed". If your fleet already has nodes, Fleet puts them in the places they fit.

**Fleet web:** open **Design** under **Nodes**. Fill in the questions, press **Compare designs**, and press **Choose** under the design you want. Replacing a chosen design asks you to type `REPLACE`.

## Fill the places

Each place has a state: **Free**, **Assigned**, **Installing**, **In service**, or **Skipped**. The design also has three stages:

1. **Smallest set that serves.**
2. **Spares and shared services.**
3. **More locations and capacity.**

```sh
scripts/cdnfoundry-fleet topology status
```

`status` lists the stages, what the platform can do after each, what is still missing, and the install commands for each assigned place.

### Ask where a server fits

```sh
scripts/cdnfoundry-fleet topology propose --location amsterdam --region eu --cores 4 --memory-gb 8
```

```text
Best place: dns-edge-amsterdam-1. DNS and edge in amsterdam is the first open place in stage 1; the server is in
amsterdam; its 4 CPU cores and 8 GB of memory meet the minimum of 4 and 8 GB.
Other free places: dns-edge-frankfurt-1, monitoring-frankfurt-1.
```

With `--address` instead of `--cores` and `--memory-gb`, Fleet reads the hardware over SSH. Add the Fleet key to the server first. For a node already in the plan, use `--node NAME`. `propose` changes nothing.

The same input always gives the same answer. Fleet prefers, in this order: a host that is large enough, the server's own city, a needed place before an optional one, the earliest stage, another provider than its partner when you chose to survive a provider, the least unused memory, and the order of the design.

### Put it there

```sh
scripts/cdnfoundry-fleet topology assign --place dns-edge-amsterdam-1 --node pop-ams-1 --public-ipv4 192.0.2.30
```

```text
pop-ams-1 fills dns-edge-amsterdam-1. Nothing is installed yet.
Install it with:
  scripts/cdnfoundry-fleet deploy
```

A name that is not in the plan is added, as `add-node` would. Add `--ssh-user` to save the login and pin the host key now; the server must answer. Without it, set the login before the install with `ssh-defaults` or `node-ssh`. A control standby is added and installed in one step with `control add-standby`, and Fleet prints that command.

**Fleet web:** under **Place a new server**, enter **Node name**, **Public IPv4 address**, **Location**, and **Region**. Keep **Read its hardware and save its login over SSH** ticked, or untick it and type **CPU cores** and **Memory in GB**. Press **Propose a place**, choose the **Place**, and press **Add to this place**.

### Install

Run the command that `status` or `assign` shows. The first install is `setup` and `deploy`, as in [Choose your installation](../deployment/choose-installation.md). Later servers use `node add` (see [Add, remove, or re-role a node](node-changes.md)). If an install stops, run the same command again. The design is kept in the Fleet vault, so it is still there after Fleet restarts, and the vault backup includes it.

**How you know it took effect:** the place reads **In service**, and `status` shows the stage counts. When every needed place is in service it says so. Run `scripts/cdnfoundry-fleet topology review` to check the finished fleet.

## Change your mind

- **Skip a place:** `topology skip --place ID`. Take it back with `--undo`. In Fleet web, **Skip** and **Take back** on the place. Only a free place can be skipped.
- **Choose another design:** run `choose` again. Fleet shows how many places are added and removed, and asks you to confirm. Installed nodes without a place keep running.
- **Forget the design:** `topology choose --remove`, or **Remove the design** and type `REMOVE`. The free places are forgotten; no node is touched.

## Related pages

- [Review your topology](review-your-topology.md)
- [Production reference architectures](../architecture/production-reference-architectures.md)
- [Fleet web guide](fleet-web.md#design)
- [Fleet CLI reference](../reference/fleet-cli.md)
