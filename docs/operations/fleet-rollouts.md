---
title: Bounded fleet rollouts
description: Upgrade the edge runtime image set in canary waves through the API, and pause, resume, or roll back when an edge is unhealthy.
---

# Bounded fleet rollouts

A fleet rollout upgrades the edge runtime on many PoPs in small, checked waves. Here a PoP (point of presence) means one edge host. You start with a few canary edges, and later waves start only when the earlier ones are healthy.

For example, you have 20 edge hosts and a new cell image that fails to start. A rollout sends it to the canary edge first. That edge does not report success, the rollout pauses, and the other 19 keep the image they run.

**Who needs it:** teams that drive edge image updates through the API and run their own installer on each edge. To upgrade hosts with Fleet, use [Fleet rollouts in waves](fleet-waves.md) instead.

**You need:** an administrator account or API token, four image references that each end in a registry digest, and the IDs of the edges you want to upgrade.

::: danger Rollout intent is not remote execution
The edge agent accepts only the four fixed image references and writes an intent file for a separate privileged installer. The agent never runs a supplied command and has no container-engine socket. Do not add one.
:::

## What a rollout changes

A rollout manages exactly four image references: gateway, agent, normal cell, and WAF cell. Each one must contain a registry digest (`@sha256:...`). The API rejects tags, shell commands, other component names, and extra slots.

Do not confuse this with a Fleet tool release. The Fleet tool deploys its own signed release manifests to hosts. A rollout is the control plane's API for moving edges between image sets. Both are described in [Fleet engine](./fleet-engine.md).

## Start a rollout

Rollouts have no panel screen. Use the API. Both calls need administrator access and an `Idempotency-Key` header.

<div class="steps">

1. Create the release. Send `name`, `gateway_image`, `agent_image`, `normal_cell_image`, `waf_cell_image`, `minimum_compatible_version`, and `maximum_compatible_version` to `POST /api/admin/fleet/releases`. Expect `201` and the release record. The minimum version cannot be above the maximum.
2. Create the rollout with `POST /api/admin/fleet/rollouts`. Send:
   - `fleet_release_id`, and optionally `previous_release_id` (needed for rollback);
   - `edge_ids`, 1 to 200 edge UUIDs;
   - `canary_edge_ids`, 1 to 20 edges that must also appear in `edge_ids`;
   - `wave_size` and `maximum_parallel`, each 1 to 20;
   - `minimum_ready_percent` (50 to 100) and `maximum_error_percent` (0 to 25);
   - `mixed_version_window_minutes`, 5 to 1,440.

   Expect a record with an operation ID.

</div>

Canary edges always form wave 1. Later edges follow in deterministic waves.

The two percentages are limits for the whole rollout:

- **`maximum_error_percent`** is how many of the rollout's edges may fail before it pauses. With 40 edges and a limit of 5, two failed edges are allowed and the third one pauses the rollout. A failed canary, or a failed edge during a rollback, always pauses it. With fewer than 20 edges, a limit of 5 means that the first failure pauses.
- **`minimum_ready_percent`** is how many of the rollout's edges must be ready before the next edge is upgraded. An edge is ready when it reported in the last 30 seconds, its listener is ready, and it is not drained. While an upgrade is running, the rollout waits. If nothing is running and too few edges are ready, it pauses.

## Waves and gates

```mermaid
flowchart TD
    accTitle: Fleet rollout waves
    accDescr: A rollout dispatches one wave at a time, at most the parallel limit at once. An edge must have a recent heartbeat, a ready listener, and not be drained, or the rollout pauses. Too few ready edges, more failed edges than the limit, a failed canary, or an exceeded mixed-version window also pause it. The next wave starts only when every earlier edge has finished, and the rollout succeeds when every edge has.
    Start["Rollout created: pending"] --> Wave["Take the lowest wave with pending edges"]
    Wave --> Earlier{"Every earlier wave finished?"}:::decision
    Earlier -- No --> Wait["Wait for the running edges"]
    Earlier -- Yes --> Ready{"Edge heartbeat under 30 s, listener ready, not drained?"}:::decision
    Ready -- No --> Pause1["Paused: edge_not_ready"]:::fault
    Ready -- Yes --> Enough{"Enough ready edges in the rollout?"}:::decision
    Enough -- No --> Pause4["Wait for a running upgrade, or paused: too_few_ready_edges"]:::fault
    Enough -- Yes --> Dispatch["Dispatch one runtime_upgrade task, up to maximum_parallel"]
    Dispatch --> Report["Edge reports its digests: succeeded or failed"]
    Report --> Done{"Every edge finished?"}:::decision
    Done -- Yes --> Success["Rollout succeeded"]:::healthy
    Done -- No --> Wave
    Dispatch -. "a canary fails, or failures pass the limit" .-> Pause2["Paused: edge_upgrade_failed"]:::fault
    Dispatch -. "window exceeded" .-> Pause3["Paused: mixed_version_window_exceeded"]:::fault
```

Code path: `core/app/Jobs/AdvanceFleetRollout.php` (wave order, the readiness check, and the pause reasons) and `core/app/Http/Controllers/Admin/FleetRolloutController.php` (the start, resume, and rollback calls).

## What happens on each edge

1. The control plane queues one typed intent for the edge.
2. The unprivileged agent checks all four digests and writes `desired-runtime.json` in one atomic step.
3. A separately installed installer with a fixed purpose applies the intent.
4. After the restart, the agent reports its current digests, listener readiness, and revision. Only then does the edge count as upgraded.

## Check progress

Call `GET /api/admin/fleet/rollouts/{id}`. It returns the rollout with its release and per-edge state. A rollout that ends as `succeeded` can still hold failed edges within the limit: look for `failed` in the edge list and fix those edges. In the admin panel, open an edge in **Edges** and compare **Current runtime versions** with **Desired runtime versions**. The edge list shows a **Version drift** column.

## If a rollout pauses

A stale or unready edge pauses the rollout. So do too few ready edges, a failed canary, and more failed edges than `maximum_error_percent` allows. Other edges keep serving during the mixed-version window.

1. Read the rollout and note the pause reason and the failed edge.
2. Fix the cause on that edge, such as readiness or connectivity.
3. Resume with `POST /api/admin/fleet/rollouts/{id}/resume`. The call is refused while more edges are failed than the limit allows.
4. To go back, call `POST /api/admin/fleet/rollouts/{id}/rollback`. It needs a recorded previous release and uses the same wave gates.

Prometheus exposes version drift, edge, cell, and endpoint state, revision mismatch, bounded cell-capacity ratios, and paused-rollout counts. See the [incident runbook](runbooks.md#paused-fleet-rollout).
