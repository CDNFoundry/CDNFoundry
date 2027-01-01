---
title: Monitoring across regions
description: Add a Prometheus pair per region, an Alertmanager cluster, and copies of Loki and Grafana to a large fleet with Fleet, all optional and off by default.
---

# Monitoring across regions

This page is for operators who have outgrown one monitoring host, or who must keep alerts working when the control region is lost. It is optional and off by default. A fleet without monitoring members is rendered as before: one host runs Prometheus, Alertmanager, Grafana, and, with central logs, Loki.

For example, your monitoring host is in Frankfurt and that whole region goes offline while you also have edges in Singapore. With one monitoring host, nothing evaluates alerts. With a Prometheus pair in Singapore, an Alertmanager member outside Frankfurt, and a [second notification address](#notifications-without-the-control-region), alerts about the Singapore hosts still reach you. If a member stops, DNS and HTTP serving are not affected.

## What you can add

| Member | Runs on | How many | What it does |
| --- | --- | --- | --- |
| Regional Prometheus | A `hub` or `observability` node of that region | 1 or 2 per region | Scrapes the edge, DNS, `dns-edge`, and hub hosts of its region, keeps the detail for 15 days, evaluates the alerts about single hosts and PoPs |
| Central Prometheus | An `observability` node | 1 extra | A second copy of the central Prometheus |
| Alertmanager | An `observability` node | 2 extra, 3 in all | Members share what they already sent, so one alert is notified once |
| Loki | An `observability` node | 2 extra | A second copy of the service and error logs |
| Grafana | An `observability` node | 1 extra | A second Grafana, reachable through an SSH tunnel |

The monitoring host is always the first member of the central Prometheus, Alertmanager, Loki, and Grafana. Request logs never go to Loki, with or without copies.

## How it fits together

With a Prometheus pair in a region:

- The central Prometheus stops scraping the hosts of that region. It reads bounded series from both members of the pair by federation, and records them under their usual names. Dashboards, alerts, and the panels query the same names as before.
- The series that leave a region carry a fixed list of labels. No per-domain or per-client label can reach the central Prometheus.
- A region without a pair is still scraped by the central Prometheus, and so is the control region.
- Alerts about one host or one PoP are evaluated in the region. Every other alert is evaluated centrally. No alert is evaluated in both places.
- Every Prometheus sends its alerts to every Alertmanager. The two members of a pair produce the same labels, so the Alertmanager cluster sends one notification.

The per host detail of a region (per CPU, per disk, per network device) is only in that region's Prometheus. To read it, open a tunnel to a member: `ssh -L 9090:<private address>:9090 <node>`.

## Before you start

- Monitoring is configured (`configure-monitoring`).
- Every member, and the monitoring host, has a private address, and no two share one. Set it with `add-node --private-address` or `update-node --node NAME --private-address ADDRESS`. With the [private network](node-connections.md) on, you enter nothing: Fleet gives each member one address.
- With a [standby control node](set-up-control-plane-ha.md), monitoring must be `dedicated`. Colocated monitoring moves in a failover, so Fleet refuses members there.
- A Loki copy needs central logs (`configure-logs`).
- A Grafana copy needs a PostgreSQL that it can reach from another host. With the database on the control node's internal network (`control-db`), Fleet refuses to render it.

Sizes are on [Hardware requirements](hardware-requirements.md#observability-nodes).

## Add members

Add the hosts as nodes first, then give each one its member. A new member is installed and answering before any other host is pointed at it.

```sh
scripts/cdnfoundry-fleet add-node --node obs-1 --role observability --region global \
  --public-ipv4 192.0.2.20 --private-address 10.20.0.20
scripts/cdnfoundry-fleet node add --node obs-1

scripts/cdnfoundry-fleet monitoring plan --change add --service alertmanager --member obs-1
scripts/cdnfoundry-fleet monitoring add --service alertmanager --member obs-1
```

A regional pair:

```sh
scripts/cdnfoundry-fleet monitoring add --service prometheus --member hub-eu
scripts/cdnfoundry-fleet monitoring add --service prometheus --member obs-eu
```

In Fleet web, **Add a node** offers the `observability` role. Members are added on the [Clusters](fleet-web.md#clusters) page.

**Check the result:**

```sh
scripts/cdnfoundry-fleet monitoring status
scripts/cdnfoundry-fleet doctor
```

`doctor` checks that each Prometheus and Alertmanager member answers and that every Alertmanager sees all the others. [The topology review](review-your-topology.md) names a region with one Prometheus, a cluster of two Alertmanagers, and members that share a location.

A host added to a region later is scraped by that region's pair at the next deploy.

## Notifications without the control region

Alertmanager posts each alert group to the control plane, which sends it to your channels. Members on other hosts use `https://control.<operator domain>/internal/alertmanager`. When the control region is lost, that receiver is gone.

To keep notifications, give Fleet a second webhook address that does not depend on your platform, for example an incoming webhook of your chat or paging service that accepts the Alertmanager webhook format:

```sh
printf '%s' 'https://alerts.example.com/hook' > fallback-url
scripts/cdnfoundry-fleet set-secret --secret alert-fallback-url --from-file fallback-url
rm fallback-url
scripts/cdnfoundry-fleet deploy
```

Every alert except `Watchdog` is then sent to both the control plane and this address, all the time. Alertmanager cannot fail over from one receiver to another, so expect both.

When the control region is lost, this still works:

- The regional Prometheus pairs keep scraping and evaluating host and PoP alerts.
- The Alertmanager members outside the region notify the fallback address.

This stops, for whatever ran in that region:

- The panel and the API, and the notification channels configured in **Settings → Notifications**.
- Alerts about the control plane (`cdnfoundry_*` metrics).
- The central Prometheus, Grafana, ClickHouse, and Loki. Put a central Prometheus, an Alertmanager, and copies of Loki and Grafana in another location to keep them.

Without a fallback address, a lost control region means no notification.

## What reads from where

- The panels and the platform's health checks query the Prometheus of the monitoring host. If it is down, they say the data is unavailable. They do not switch to the second central Prometheus.
- A second Grafana reads the monitoring host's Prometheus for its `Prometheus` data source. Use `ssh -L 3000:127.0.0.1:3000 <node>` to open it. It evaluates the Grafana-managed alerts too, and posts them to every Alertmanager.
- Each log collector sends every line to the log host and to each Loki copy. It keeps one disk buffer per destination, each up to `LOG_BUFFER_BYTES` (2 GiB by default), so allow that much disk on every host for each copy. A copy holds only what arrived after it was added. Grafana lists it as **Loki on NAME**.
- ClickHouse is not copied by these commands.
- To move the monitoring host itself, use [`monitoring move`](node-changes.md#move-the-monitoring-host).

## Change and remove members

| Command | What it does | Refused when |
| --- | --- | --- |
| `monitoring add --service S --member N` | Starts `S` on `N`, then applies the configuration to the other hosts | `N` is not installed, has no private address, or has the wrong role or region |
| `monitoring replace --service S --member N --with-node M` | Starts `M` while `N` still serves, moves the others to `M`, stops `N` | As above |
| `monitoring remove --service S --member N` | Applies the configuration without `N`, then stops it | `N` is the last Prometheus of its region, or the removal would leave one Alertmanager, or the members that stay do not answer |
| `monitoring disable --service S [--region R]` | Returns to one instance. For `prometheus`, the central Prometheus scrapes the region again | |
| `monitoring rollback` | Restores the inventory from before an unfinished change and applies it | |

A failed step restores the previous inventory on its own. Named volumes stay on a host that stops a member. `node remove` refuses a node that is still a member.

After a region moves between a pair and the central Prometheus, its earlier history stays where it was recorded. Alerts that compare with a day or a week ago (`EdgeCacheHitCollapse`, `EdgeEgressAnomaly`, `TlsVersionShareChanged`) need that long to compare again.

## Settings

```sh
scripts/cdnfoundry-fleet monitoring configure --retention-days 15 --retention-gb 50
scripts/cdnfoundry-fleet deploy
```

| Option | Default | Range | Why this default |
| --- | --- | --- | --- |
| `--retention-days` | 15 | 1 to 90 | Two weeks of detail covers a weekly comparison and an incident found late |
| `--retention-gb` | 50 | 1 to 2000 | A hard bound on the disk of a regional member. Prometheus drops the oldest blocks first |
| `--regional-memory-mb` | 4096 | 512 to 65536 | Memory limit of a regional Prometheus |
| `--central-memory-mb` | 2048 | 512 to 65536 | Memory limit of each central Prometheus |

## Ports between hosts

All of these are published on private addresses only, and the Fleet firewall admits only the member that needs each one. See [Services and ports](../reference/services-and-ports.md#monitoring-members).

| Port | Service | Protection besides the firewall |
| --- | --- | --- |
| 9090 | Prometheus | None. Keep the private network private |
| 9093, 9094 (TCP and UDP) | Alertmanager and its cluster | None. The cluster traffic is not encrypted |
| 8444 | Loki copy, push only | TLS with a fleet certificate and the log token |
| 3100 | Loki copy, queries from Grafana and Prometheus | None |

## Alerts of the cluster

`MonitoringMemberDown`, `RegionalMetricsMissing`, `AlertmanagerClusterSplit`, and `LokiCopyDeliveryFailing` exist only with monitoring members. See the [alert reference](../reference/alerts.md) and the [runbooks](runbooks.md#monitoring-member-down).
