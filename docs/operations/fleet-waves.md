---
title: Roll a release out in waves
description: Move a large fleet to a new release or configuration in canary waves with bounded parallelism, a halt on error rate, latency or lag, and a resume or rollback.
---

# Roll a release out in waves

A rollout in waves moves a release to many hosts without putting a bad release on all of them. Fleet changes one canary
host first, then the rest of its PoP, then more hosts in steps, and checks the hosts it changed before it goes on. When a
step fails or a limit is passed, Fleet stops and every later host keeps the release it runs.

For example, you have 50 edge hosts and the new release answers errors on real traffic. With monitoring on, Fleet upgrades one host, waits, and reads its error rate. The rate is above the limit, so Fleet returns that host to the old release and leaves the other 49 as they were.

**Who needs it:** fleets with many hosts, where upgrading one host at a time takes too long. A small fleet can keep the default, `serial`, which changes one host at a time.

This is a Fleet feature. It never edits CDN state. Domains, DNS records, pools, and TLS stay in the panels.

**You need:** a running fleet, a signed release as for any [upgrade](../deployment/upgrade.md), and the Fleet tool on your
own machine. Monitoring on the fleet is optional but gives the waves their error rate, latency, and lag limits.

## How the waves are made

Fleet takes the hosts the release changes and splits them in this order:

| Wave | Hosts |
| --- | --- |
| `canary` | One host. An edge host by default; choose another with `--canary HOST`. |
| `first-pop` | The other changed hosts of the canary's PoP, or the next PoP when the canary's PoP has no other host. |
| `5-percent` | More hosts, one PoP at a time in turn, until 5 percent of the serving hosts have changed. |
| `25-percent` | The same, until 25 percent have changed. |
| `rest` | Every other serving host. |
| `control-and-state` | The usage database, the object store nodes, control, and monitoring, one host at a time. A control standby goes before its active node, with the planned switchover. |

The serving hosts are the DNS, DNS and edge, edge, and hub hosts. A wave with no host is left out. Every host is in exactly
one wave.

A PoP is a group of hosts at one site. Record it with `--pop` on `add-node` and `update-node`. An inventory written before
PoPs were recorded loads with each host as its own PoP, so a first rollout works without grouping, but then "the rest of
the canary's PoP" is empty. List what Fleet sees with `cdnfoundry-fleet rollout groups`. **Inventory** in Fleet web shows
the same list under **Regions and PoPs**.

## The bounds

Hosts of one wave run side by side within two bounds. Both come from the rollout settings.

| Setting | Default | Range | Meaning |
| --- | --- | --- | --- |
| `parallel_total` | 12 | 1 to 64 | Most hosts changed at the same time. |
| `pop_share_percent` | 34 | 1 to 50 | Most of one pool changed at the same time. A pool is the hosts of one role in one PoP, or the hubs of one region. A pool of two or more never loses its last host. |
| `drain` | on | on or off | Take each PoP out of DNS for its restart. See [PoPs leave DNS](fleet-engine.md#pops-leave-dns). |
| `soak_seconds` | 120 | 0 to 3600 | Wait after each wave before Fleet reads the limits. |
| `error_rate_percent` | 2 | 0.1 to 100 | Halt when the share of 5xx answers of the changed hosts is above this. |
| `p95_latency_ms` | 2000 | 50 to 60000 | Halt when the 95th percentile request time of the changed hosts is above this. |
| `store_lag_seconds` | 120 | 5 to 3600 | Halt when the lag of the changed hosts is above this. |

Set them with `cdnfoundry-fleet configure-rollout --parallel-total 20 --soak-seconds 60`, or on the Fleet web
[Rollout](fleet-web.md#rollout) page. A value outside its range is refused. The rollout mode, `serial` (one host at a time, the default) or
`waves`, decides what `upgrade` does when you give neither `--waves` nor `--no-waves`.

A host of a pool of one is the only host of its role at that PoP. It still changes alone, and the plan shows it.

## Run a rollout

<div class="steps">

1. Show the plan: `cdnfoundry-fleet upgrade --waves --plan-only`. It prints the usual plan and then the waves, with the
   hosts of each. In Fleet web, **Upgrade → Show the plan** lists the waves in a **Waves** table.
2. Run it: `cdnfoundry-fleet upgrade --waves`. In Fleet web, keep **Roll out in waves** checked and choose **Upgrade the
   fleet**.
3. Watch the log. Each wave prints its hosts, the soak, and the reading. A reading looks like `Wave reading: error rate
   0.2, 95th percentile 310, store lag 4: within limits`.

</div>

**Expected result:** every wave ends `passed` and the action ends "Finished". `cdnfoundry-fleet rollout status` then says
that no rollout is held.

Release images are pulled by each host before it changes, as in any upgrade. Fleet still deploys only digest-pinned,
signed release manifests.

## What the limits read

After a wave and its soak, Fleet asks the Prometheus of the monitoring host about the hosts of that wave only:

- the error rate, from `cdnf_edge_requests_total` (`status_class="5xx"` against all answers);
- the 95th percentile, from `cdnf_edge_request_duration_seconds_bucket`;
- the lag, from `cdnfoundry_edge_heartbeat_age_seconds`, the age of the last heartbeat of the host's edge agent. It stands
  for the store lag until the edge agent publishes its own.

A value that Prometheus does not have passes: a wave with no traffic has no error rate. A reading that fails (Prometheus
does not answer) halts the rollout, because an unreadable gate is not a passed gate. With monitoring off, Fleet says so
in the log and the per-host gate of every host is the only check. Every host also passes its own gate (containers
healthy, DNS answering, ports open) before the next one starts.

## When a rollout halts

Fleet halts in two cases and says which in `rollout status`:

- **A step failed on a host.** Fleet stops starting hosts, lets the running hosts finish, and returns the failed host to its
  previous bundle. Hosts that finished stay on the new release.
- **A limit was passed.** Fleet returns the hosts of the wave that passed it to the previous bundle. Earlier waves stay on
  the new release.

In both cases no later host is touched, and the recorded release stays as it was. While a rollout is held, Fleet refuses
another release, `apply-config`, and a whole-fleet `rollback`. A held configuration rollout refuses the same.

<div class="steps">

1. Read why: `cdnfoundry-fleet rollout status`. In Fleet web, the **Upgrade** page shows the waves and the reason.
2. Fix the cause, or decide the release is bad.
3. To continue with the same release, run `cdnfoundry-fleet rollout resume`, or choose **Resume the rollout**. Hosts that
   finished and waves that passed are skipped.
4. To go back, run `cdnfoundry-fleet rollout rollback`, or choose **Return the changed hosts** and type `ROLLBACK`. Fleet
   returns every host the rollout changed, side by side within the same bounds, and ends the rollout.

</div>

**Expected result:** after a resume, the remaining waves run and the rollout ends. After a rollback, `rollout status` says no
rollout is held and the hosts run the previous release.

## Deploy a configuration change in waves

`apply-config` can run the same waves, with the same bounds, soak, limits, and halt rules. A wrong setting then reaches one
host before it reaches the fleet. For example, a changed edge limit makes the canary answer errors: Fleet returns the
canary to the bundle it ran before, and every other host keeps its bundle.

It follows the rollout mode. In `serial`, the default, it changes one host at a time, as before. In `waves`, or with
`apply-config --waves`, it runs the waves. `apply-config --no-waves` keeps one host at a time for one run. Add
`--plan-only` to see the waves first. In Fleet web, **Config → Show the plan** lists the **Waves**, and **Deploy the
changes** runs them when the rollout mode is waves.

A configuration change does not take PoPs out of DNS.

Only the hosts whose bundle changed are in the waves. **Changes that activate themselves keep one host at a time:** adding
or removing a node, the object store, database, ClickHouse and monitoring lifecycles, the private network, host network
mode, the packet filter, and rotating a secret in Fleet web.

A halted configuration rollout is read, resumed, and returned with the same `rollout` commands as a release. Returning
hosts does not undo the change in the inventory, so the next `apply-config` offers it again. To give it up, set the
value back first.

## Change a node while waves run

The rules of [changing any node](fleet-engine.md#adding-a-node) hold. Waves never take more than the pool share of a
role in a PoP out of service. The control plane changes one host at a time with the standby first. Object store nodes keep
their replica rules because they change one at a time in the last wave. Hubs are in the serving waves, and a region keeps
at least one hub while another hub of that region changes.

## Measured on a simulated fleet

`python3 tests/e2e/fleet_rollout_330.py` drives the real engine over 330 fake hosts (323 serving hosts in 150 PoPs, and
seven hosts that hold state). Each fake step sleeps for the time it takes on a real host, scaled down 50 times. With the
other defaults the release reached all 330 hosts in 89 minutes, against 87 minutes from the model. That run had `drain` off. With it on, the
default, the release took 297 minutes, because each PoP first waits about 6 minutes for resolvers. To shorten a large
rollout, raise `parallel_total`, or use `--no-drain`. A failing canary, a failing
host in the first PoP, and an error rate over the limit each halted with no host changed beyond the canary and its PoP.
The step times are assumptions, so this shows the scheduling, not the speed of real hosts. Timing on real
hardware is not measured yet.
