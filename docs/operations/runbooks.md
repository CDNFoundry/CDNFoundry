---
title: Incident runbooks
description: Recover DNS, edge, origin, TLS, cache, telemetry, and security incidents without losing last-valid state.
---

# Incident runbooks

Use this page when something is failing. Find the section that matches the symptom, then follow its steps. Each alert in Grafana links to its section in [Alert runbooks](#alert-runbooks). Most runbooks tell you to open a screen in the admin panel, such as **Infrastructure → Edges**, or a Grafana dashboard.

For example, the `CDNFoundryCertificateExpiry` alert fires. Find it under [Alert runbooks](#alert-runbooks), read what to check, and follow the steps. Keep this page at hand if you are on call.

::: danger Preserve the last valid state
During diagnosis, do not delete the agent identity, reset revisions, edit derived runtime files, remove zones by hand, or erase named volumes. Capture evidence. Then repair the desired state or the failed external dependency.
:::

## Control node lost

DNS and HTTP keep serving from the last valid state; nothing in the data plane needs
action. Without a standby, restore from backup. With a standby, follow
[Control-plane high availability](./control-plane-high-availability.md):
confirm the node is down, run `cdnfoundry-fleet control promote --old-active-is-powered-off`,
apply the two record changes it prints, and keep the old node isolated until
`control rejoin`. A `promote` refusal means the old node still answers as active:
run `control demote` on it, or confirm that it is powered off.

## Stale edge map or endpoint mismatch

1. Open **Infrastructure → Edges**. Record the edge, desired endpoint revision,
   gateway revision, last heartbeat, and candidate-rejection reason.
2. Confirm the edge agent and gateway are healthy. Do not withdraw unrelated
   pools.
3. Correct the candidate or connectivity failure and run bounded edge
   reconciliation. A bad candidate must leave the previous map serving.
4. Escalate if the revision remains mismatched for two minutes after a healthy
   heartbeat.

## Cell cache or compression pressure

1. Identify the exact edge, pool, cell, resource, and ratio from the alert.
2. Confirm whether memory, connections, or temporary storage exceeded 80%. Keep
   a comparison pool under traffic. The `cache` ratio is the cell's counter
   memory, which fills by design, so it never raises this alert. To give a cell
   more content cache, see [Raise the cache size](../reference/limits.md#raise-the-cache-size).
3. Drain only the affected cell if it cannot recover. Never create a replacement
   container dynamically.
4. Add a pre-provisioned slot or capacity only after recording saturation.

## Paused fleet rollout

1. Fetch the rollout and record its wave, pause reason, failed edge, desired and
   current immutable digests, readiness, revision, and capacity.
2. `edge_upgrade_failed` cannot be resumed while the failures are over the limit:
   start rollback to the recorded compatible release. For `edge_not_ready` and
   `too_few_ready_edges`, correct readiness, then resume.
3. Confirm the canary or rollback wave is healthy before later waves proceed.
4. Verify unrelated edges continue serving during the mixed-version window.

## DNS cluster failure

1. Check DNSdist backend state and query UDP and TCP directly.
2. Inspect the cluster health result and failed deployment without revealing its API key.
3. Leave healthy clusters enabled; do not replace their zones.
4. Repair TLS trust, allowlist, API URL, key, PowerDNS, or PostgreSQL.
5. Run the cluster test, enable only after success, then reconcile DNS.
6. Verify SOA serial monotonicity and active checksum.

With the Lightning Stream distribution, a `DNSLightningStreamLag` alert means a node is behind the primary's newest snapshot. Follow [a DNS node serves old data](../troubleshooting/dns.md#a-dns-node-serves-old-data-with-the-lightning-stream-distribution). The node keeps answering its last valid data meanwhile.

Do not publish PowerDNS port 8081 or copy drift from PowerAdmin.

## Edge or cell failure

1. Check edge heartbeat, listener readiness, cell status, and capacity.
2. Drain the affected cell or edge so new DNS publication excludes it.
3. Keep healthy siblings serving.
4. Inspect last rejection, agent identity, status token, runtime file, memory,
   cache, temporary storage, and origin failures.
5. Restart only the affected cell through its durable task where possible.
6. Undrain after a fresh ready heartbeat and acknowledged revision.

If local state is lost, use full snapshot recovery. Do not copy another edge's
identity.

## Origin failure

1. Read the recorded origin health and stable failure reason.
2. Re-run the bounded asynchronous test.
3. Check DNS resolution from the edge, unsafe-address policy, SNI, certificate,
   host header, port, and timeouts.
4. Use stale content only inside the configured grace.
5. Correct desired origin state and wait for a new revision.

Do not allow a broad private CIDR to bypass built-in unsafe ranges.

## ACME failure

1. Inspect the latest order and challenge state.
2. Confirm the domain is active, delegated, verified, and proxied.
3. Verify challenge TXT acknowledgement on every DNS target, then query each
   configured authoritative nameserver directly for the exact TXT value with
   the `aa` flag. DNSdist's supported configuration has no packet cache.
4. Check CA directory access, account contact, clock, order budget, and names.
5. Repair the dependency, then use renew or reissue.

Keep any valid active certificate. Maintenance cleans expired challenge state.

## Cache purge failure

1. Inspect the purge and per-edge task status.
2. Confirm the target edge is enabled, fresh, and owns the domain's pool.
3. Check agent-to-cell status token and control endpoint.
4. Retry the same durable task or global purge reconciliation.
5. Verify epoch or exact keys on all cells.

Never scan or delete a cache volume for a normal full purge.

### Cache pressure or volume loss

1. Identify the affected cell, its pool profile, cache used/free bytes,
   temporary usage, IOPS, admissions, evictions, and unrelated-cell health.
2. If minimum free space is reached, keep traffic serving: new objects bypass
   or older/inactive objects evict. Do not delete individual domain paths; none
   exist.
3. Reduce admission pressure or select a smaller object/variant policy. A pool
   profile change is revisioned and reconciled asynchronously. Storage quota
   changes remain an operator deployment action.
4. For a corrupt/lost disposable cache volume, drain only that cell, replace
   only its named volume, start it, verify last-valid runtime restoration, then
   undrain. Content rebuilds from origins; PostgreSQL and purge epochs remain
   authoritative.
5. Escalate when temporary storage grows beyond its quota, resident HITs begin
   bypassing, an unrelated cell is affected, or origin load exceeds its bounded
   budget. Record the stable reason, revision, cache epoch, and time window.

## ClickHouse or Vector outage

1. Confirm DNS and HTTP still serve.
2. Expect analytics HTTP 503 and visible partial/outage labels.
3. Inspect Vector buffer bytes, discarded events, and delivery errors. A disk buffer writes 128 MiB data files and never starts one that
   could pass its maximum, so it stops accepting events at its maximum minus 128 MiB: about 896 MiB of the 1 GiB edge buffer, and only
   128 MiB of the 256 MiB security, DNS and origin-probe buffers. Events refused after that are lost **without** a discard metric or a log
   line (measured: 62,500 of 100,000 events in a saturation run, `tests/e2e/telemetry_buffer_saturation.py`). `TelemetryBufferNearLimit`
   and `TelemetryBufferFull` read the usable capacity for this reason; `TelemetryEventsDropped` cannot see this loss.
4. Repair ClickHouse first; restart Vector only if delivery does not resume.
5. Confirm backlog drains without resource starvation.
6. Record the telemetry-loss interval; do not invent missing usage.

## ClickHouse cluster member lost {#clickhouse-cluster-member}

1. Run `scripts/cdnfoundry-fleet clickhouse status` and `scripts/cdnfoundry-fleet doctor`.
2. One replica or one Keeper member down: nothing else stops. Restart the host or container. A returning replica copies what it missed; wait until `status` shows no read-only table and every replica active.
3. A dead host: add a new node, then `scripts/cdnfoundry-fleet clickhouse replace --member OLD --with-node NEW --failed`.
4. Every replica of a shard down: analytics answer 503 `analytics_unavailable` and records wait on disk. Bring one replica back first. If both disks are lost, that shard's history is gone; restore the usage rollups from a [backup](backup-and-recovery.md).
5. Two Keeper members down: inserts fail and stored data stays readable. Restore one of them; do not start a new, empty Keeper set.

## Hub telemetry stopped {#hub-telemetry}

1. On an edge, `docker compose --env-file .env.prod ps` must show `telemetry-relay` and `vector` healthy.
2. On each hub of the region, `telemetry-hub` must be healthy. Its log names the reason when it cannot write to ClickHouse or refuses a certificate.
3. A full hub buffer means ClickHouse does not accept writes: repair ClickHouse first.
4. To go back to sending direct, follow [the two steps](clickhouse-cluster.md#turn-on-telemetry-through-hubs).

## Log lines lost {#log-lines-lost}

**Open:** the Telemetry pipeline dashboard, then the node the alert names.

**Likely causes:** A flood sent log lines faster than the node's log pipeline read them, or the host's receive buffer limit is still the kernel default.

**First action:** On the node, run `sysctl net.core.rmem_max`. It must be 16777216; a Fleet upgrade sets it, and the pipeline reads it when it starts. If it is already set, the pipeline had too little CPU during the flood: it is limited to `VECTOR_CPUS` (1.5 by default), so that it cannot take the CPU that serves visitors. Raise that only on a host with CPU to spare. Traffic and usage counters are counted in the cells and are not affected. Record the interval: the lost lines cannot be recovered.

## Loki or operational-log collector outage

1. Confirm DNS, HTTP, edge activation, queues, and reconciliation continue; do
   not restart those services to repair observability.
2. Check Loki `/ready`, telemetry-gateway TLS/source allowlists, collector
   `component_id="loki"` failures, buffer ratio, non-intentional drops, and host
   filesystem usage.
3. If one host collector failed, preserve its `operational-vector-data` volume,
   repair only that collector, and confirm its stable `collector_id` did not
   change. If the host itself failed, logs not durably buffered before failure
   are unavailable.
4. If Loki failed, preserve `loki-data`, repair disk/permissions/configuration,
   and wait for `/ready`. Do not delete the volume to recover availability.
5. Confirm the bounded oldest-first buffers drain, new logs appear in Explore,
   and error/drop alerts clear. Events dropped after the 2 GiB buffer filled are
   irrecoverable; record the exact interval.
6. Verify compactor retention succeeds and the retention boundary advances (`LOKI_RETENTION_PERIOD`, 14 days in production). The
   standard control backup does not restore Loki.

## Security incident

1. Identify the smallest affected scope and its reason codes.
2. For one domain, use **Under attack mode**, **Maintenance**, or
   **Quarantine**. Quarantine moves target-first to the quarantine pool.
3. For one unhealthy cell or edge, use **Drain**; restart only the affected
   cell when required.
4. Use pool **Maintenance** only when every domain on that pool should return
   HTTP 503. It requires an automatic expiry.
5. Use pool **Withdraw** only when the whole pool must leave gateway and DNS
   publication. Coordinate BGP separately with the network provider.
6. Confirm unrelated cells, pools, and domains remain healthy.
7. Recover with **Return to normal**, **End maintenance**, **Undrain**, or
   **Restore**, and observe domain `recovering` before `normal`.

Volumetric saturation requires upstream provider or network mitigation.

## Queue backlog

1. Identify which queue lane is deep or old. The lanes and their bounds are listed in [Limits](../reference/limits.md#queue-lanes). A deep `change_log_recompile` lane during a recompile is expected; it alerts only when a chunk has waited more than an hour. Read its progress with `php artisan cdnf:change-log:recompile --status`.
2. Inspect failed jobs and oldest operation types.
3. Repair the dependency before retrying.
4. Add workers only for that lane and within database/external API capacity.
5. Confirm bulk work is not starving runtime or interactive work.

## Alert runbooks

Every alert links here. To find a runbook from an alert's name, look it up in the [alert reference](../reference/alerts.md). Each section names the Grafana dashboard to open, the likely causes, and the first action. Grafana shows the dashboard folder in the alert.

## Watchdog stopped {#alerting-heartbeat}

**Open:** Now.

**Likely causes:** The alert pipeline is broken: Prometheus down, Alertmanager down, or the webhook unreachable.

**First action:** Open Prometheus and Alertmanager health first. Fix the notifier before anything else, because no other alert can be trusted until the heartbeat returns.

## Stale edge heartbeat {#stale-edge-heartbeat}

**Open:** PoP fleet.

**Likely causes:** The edge agent stopped, the host lost its route to the control plane, or the host is down. DNS still publishes the PoP.

**First action:** Check whether the PoP still serves (Synthetic probes). If it does not, drain it; if it does, restart only the agent.

## Edge route withdrawn {#edge-route-withdrawn}

**Open:** PoP fleet. The reason is on the `cdnfoundry_edge_route_withdraw_reason` metric and in the agent log (`route_health_changed`).

**Likely causes:** A [route health](simple-anycast.md#route-health) check fails on the host: a cell or the gateway does not answer, the store is behind, a disk is nearly full, or the uplink is saturated.

**First action:** Confirm with your router that the site's prefixes are withdrawn and that other sites carry the traffic. Then fix the named reason. The host says `serve` again by itself after it has been healthy for the hold time.

## Every edge route withdrawn {#every-edge-route-withdrawn}

**Open:** PoP fleet, then the reason of each host.

**Likely causes:** A fault that reached every host together, such as a bad release, a bulk change that no host can apply in time (`store_stale`), or saturation during an attack.

**First action:** Check whether your routers still announce the prefixes. If hosts still serve and only the check is wrong, hold the announcements on the router or stop the route speaker's use of the check. For `store_stale` during a bulk change, raise `EDGE_ANYCAST_STORE_LAG_SECONDS` or set it to `0`.

## Runtime store writes failing {#runtime-store-writes-failing}

**Open:** PoP fleet, then the agent log of the host.

**Likely causes:** The [runtime store](../architecture/runtime-store.md) volume is full or damaged, its map size is reached, or an older copy of the store was restored.

**First action:** Read the refusal in the agent log. The cells keep serving the last records that were written. If the store is too large, raise `EDGE_STORE_SIZE` (the volume) or `EDGE_STORE_MAP_BYTES`. The store is derived data, so a damaged one can be removed with the agent stopped; the agent builds it again.

## Runtime store nearly full {#runtime-store-nearly-full}

**Open:** PoP fleet. The ratio is on the `cdnfoundry_edge_store_used_ratio` metric.

**Likely causes:** The host carries more domains and certificates than the store volume or the map was sized for.

**First action:** Raise `EDGE_STORE_SIZE`, the size of the store volume (default `2g`), or `EDGE_STORE_MAP_BYTES` when that is the smaller of the two. The volume takes its new size only when it is created again, so drain the edge, stop the agent and the cells of the host, remove the `edge-store-memory` volume and deploy; the agent builds the store again. A full store refuses writes and the cells keep what they have.

## Runtime store records refused {#runtime-store-records-refused}

**Open:** PoP fleet, then the log of the named cell (`runtime store:`).

**Likely causes:** A damaged page or record, a store replaced under a running cell, or a store the cell cannot open.

**First action:** The cell serves the last record it verified, or none for that hostname, and never another name's record. Drain the cell if requests fail. Remove the store with the agent stopped so that it is built again, and check the disk and memory of the host.

## WAF scoring failing {#waf-scoring-failing}

**Open:** Fleet → Edges → the edge → Cells, then the cell's container log.

**Likely causes:** The cell's loopback scoring listener is overloaded, restarting or misconfigured, or answered with something that is not a score.

**First action:** Check the cell's CPU and restarts. Traffic is still inspected: the cell's inline engine checks each failed request and leaves out the rules the domain turned off, set to log only, or excluded for that address. Requests with bodies that cannot be read are refused, not passed. The second inspection costs CPU, so an overloaded cell gets slower. If its CPU is at the limit, raise `EDGE_CELL_CPUS` or add an edge host: an uncached request costs about three times the CPU with the WAF on. `EDGE_WAF_SCORE_TIMEOUT_MS` (5000 by default) sets how long a request waits for its score; raise it only when the cell has CPU to spare and still answers late.

## Upload scanner unavailable {#upload-scanner-unavailable}

**Open:** Admin → Edges → the edge. **Upload scanner** reads Unavailable or Not reported.

**Likely causes:** The scanner is not turned on in Fleet for an edge whose pool offers upload scanning, it is still loading its signatures after a start, it ran out of memory, or the edge runs a release that does not report the scanner.

**First action:** On the edge host, check `docker compose --env-file .env.prod --profile upload-scanner ps upload-scanner` and its log. Domains in Block mode refuse uploads with `503` until it answers; other traffic is not affected. If the pool should not offer scanning, move its domains off first, then turn **Offer upload scanning** off.

## Upload signatures stale {#upload-signatures-stale}

**Open:** Admin → Edges → the edge. **Virus signatures** shows when the database in use was published.

**Likely causes:** The edge cannot reach the ClamAV update servers, the update servers are limiting the address, or the signature volume is full.

**First action:** Read the scanner log for `freshclam` messages. Scanning continues with the old signatures, so recently published threats pass. Restore outbound HTTPS from the host, then restart the scanner to check at once.

## Packet filter not attached {#packet-filter-not-attached}

**Open:** on the operator's machine, `cdnfoundry-fleet packet-filter status NODE`. The host keeps serving; it only lacks the [early packet filter](fleet-engine.md#packet-filter).

**Likely causes:** The kernel or the network driver refused the program, another XDP program already holds the interface, a named interface does not exist or the host has no default route, a newly enabled filter was not confirmed in time, or the loader container stopped.

**First action:** Read the reason in the status, then the log with `docker compose --env-file .env.prod --profile '*' logs packet-filter` on the host. After fixing the cause, run `cdnfoundry-fleet packet-filter enable NODE` again. To stop the alert without the filter, run `cdnfoundry-fleet packet-filter disable NODE`. The counters are the `cdnf_packet_filter_*` series of the host's node metrics.

## Update failed or stalled {#update-failed}

**Open:** Admin → Security updates, then the Fleet log on the operator's machine.

**Likely causes:** A host failed its health check during the upgrade, Fleet was interrupted, or Fleet could not reach the control node to report the result.

**First action:** Check the running release with `cdnfoundry-fleet status`. After fixing the cause, run `cdnfoundry-fleet upgrade --request REQUEST_ID --image REPOSITORY@sha256:DIGEST` again for a failed request. A request that shows **Canary on** a host is waiting for you to [promote or abandon it](security-updates.md#canary). A request stuck in **Deploying** after a finished upgrade can be closed on the control node with `php artisan cdnf:updates report REQUEST_ID --status=succeeded`. An administrator can dismiss a failed request.

## Cell rule set differs {#cell-ruleset-differs}

**Open:** Fleet → Service pools, column **Rule set**, then Fleet → Edges → the edge → Cells, column **Rule set**.

**Likely causes:** The cell runs an older or locally built edge-runtime image, or its image predates version reporting.

**First action:** Roll the edge to the current signed release with Fleet. Traffic is not affected; the cell keeps serving its own rule set until then.

## Pool serving the last published set {#pool-serving-last-published-set}

**Open:** PoP fleet.

**Likely causes:** Every endpoint of a pool looks unhealthy, so DNS keeps the last set instead of publishing nothing.

**First action:** Find out whether the endpoints or the health signal are wrong (PoP fleet, then Synthetic probes). Repair the endpoints; do not remove the pool.

## Edge identity certificate expiring {#edge-identity-certificate-expiring}

**Open:** PoP fleet.

**Likely causes:** Renewal failed for an edge, usually because the agent cannot reach the control plane.

**First action:** Check the agent log on that PoP and the control address list. Renewal happens on the next successful heartbeat.

## Control-plane metrics unavailable {#control-plane-metrics-unavailable}

**Open:** Control plane.

**Likely causes:** The web container is down, the metrics token changed, or Prometheus cannot reach the control node.

**First action:** Open the control plane dashboard and the Caddy and web logs. Confirm the token in the Prometheus secret matches the control plane.

## Component unhealthy {#component-unhealthy}

**Open:** Control plane.

**Likely causes:** A dependency or reconciliation component reports degraded. The component name is on the alert.

**First action:** Open the component in Control plane, read its reason, and follow the runbook for that component.

## Origin probes backlogged {#origin-probes-backlogged}

**Alert:** `OriginProbesBacklogged`. Active origin monitoring is on and an origin probe task has waited ten minutes for an edge.

1. Open the Origin health dashboard and the PoP fleet dashboard. A stale heartbeat or an unready gateway on the edges in the affected group explains a task nobody takes.
2. Check the edge agent logs in the Logs explorer (`edge agent` template) for `edge_task_started` lines with the `operation_id`. A worker that takes tasks but is over its probe-time budget is skipped for new probes and is expected to clear.
3. If the whole fleet is affected, the control plane is not delivering tasks: follow [Queue backlog](#queue-backlog).
4. To stop all probing while you work, turn off **Active origin monitoring** in Platform settings. Queued probes fail in the same transaction, passive failure detection and failover keep working, and origins read **Health check disabled**.

**Expected result:** the oldest waiting probe is younger than a minute interval and the alert clears.

## Usage coverage {#usage-coverage}

**Alerts:** `UsageCoverageIncomplete`, `UsageFinalizationStale`.

- **Incomplete hours.** An hour in which edges exist and no telemetry arrived for the whole fleet is stored as incomplete and is never counted as zero usage. Restore telemetry first ([ClickHouse or Vector outage](#clickhouse-or-vector-outage)). The finalizer retries incomplete hours for 24 hours and then keeps them marked incomplete; usage reports and the `meta.coverage` of the usage API say so.
- **Finalizer behind.** `cdnf:usage:finalize` builds every hour without coverage, 48 per run. Check that the scheduler runs and that the `usage` queue is not backed up. A run after an outage catches up on its own.

**Expected result:** the incomplete hours either turn final after telemetry returns or stay visibly incomplete; the newest built hour is less than three hours old.

## Usage counters disagree {#usage-counters}

**Open:** the alert and `meta.coverage` of the usage API.

**What it means:** each hourly usage row can hold two measurements. The analytics path (cells, Vector, ClickHouse) fills `requests`, `bytes_in`, `bytes_out` and `cache_hits`. The counter path (cells, edge agent, PostgreSQL) fills the `counted_*` columns from sequenced five-minute reports. When the counters cover the whole hour and agree within 1 percent the row becomes `reconciled`. When they differ the row keeps its analytics values, records the measured ratio in `reconciliation`, and stays `finalized`: nothing is resolved silently.

**Likely causes:** a cell restart (its first bucket is partial and the bucket before it is lost), a cell whose [counter memory is full](../guides/edges.md#usage-counters) (it logs `usage memory is full`, and the domains that do not fit are unattributed), events dropped by a full telemetry buffer ([ClickHouse or Vector outage](#clickhouse-or-vector-outage)), a gateway or kernel refusal that only one path sees, or a retried delivery counted twice by the analytics path. Hours built before the `edge_usage_hourly` rollup existed read the general hourly rollup, which also counts blocked requests, so a domain with blocked requests in those hours shows the analytics value higher by exactly its blocked requests. A Vector that still runs a pipeline from before an upgrade can also write events into `edge_events` that the current pipeline keeps out (origin probe results, for example); restart that Vector.

**First action:** read `reconciliation.differences` on the row. If `counter_state` is `partial` the counters cannot prove the hour and nothing was compared. `cdnfoundry_usage_counter_open_gaps` above zero for a long time means a producer never delivered some sequences; check the edge agent journal and the control plane reachability. Usage stays an operational measure, not an invoice-grade record.

## Control backup stale {#backup-stale}

**Open:** Backups and recovery.

**Likely causes:** The backup job failed, the repository is unreachable, or the integrity check failed.

**First action:** Run the backup by hand and read the error. Do not delete the repository. See [Backup and recovery](./backup-and-recovery.md).

## Database log not stored {#database-log-storage}

**Open:** Backups and recovery.

**Likely causes:** The backup repository does not answer, its keys were changed, or the `database-backup` service is stopped.

**First action:** Run `cdnfoundry-fleet database-recovery status` and read `error`. The database keeps serving. Repair the
repository; a new backup is taken by itself and closes the gap. See [Return the database to any minute](./database-recovery.md#when-the-repository-does-not-answer).

## Database backup copy too old {#database-backup-copy}

**Open:** Backups and recovery.

**Likely causes:** A backup fails, or one runs for longer than an hour.

**First action:** Run `cdnfoundry-fleet database-recovery backup` and read the error. Do not delete the repository.

## Database trial restore failed {#database-trial-restore}

**Open:** Backups and recovery.

**Likely causes:** A damaged or missing file in the repository, or too little free disk on the database host.

**First action:** Run `cdnfoundry-fleet database-recovery trial` and read `trial_error`. If a file is damaged, take a full
backup with `database-recovery backup --type full`, then try again. The daily encrypted dump is a separate second copy.

## Failed operations {#failed-operations}

**Open:** Control plane.

**Likely causes:** One or more operations failed inside the failed-operations window. The alert clears when the window passes.

**First action:** Open **Operations**, filter by failed, and read the stable error code. Repair the dependency the code names, then retry. A failure that a later run already fixed resolves by itself; for one you have reviewed and accepted, use **Acknowledge** so it stops raising Degraded (the record stays).

## Certificate expiring {#certificate-expiry}

**Open:** TLS posture.

**Likely causes:** A managed certificate was not renewed, or an uploaded certificate is near its end.

**First action:** Open TLS posture for the domain and names. Renew a managed certificate; ask the owner to upload a new one otherwise.

## Gateway candidate rejected {#gateway-candidate-rejected}

**Open:** PoP detail.

**Likely causes:** The gateway refused a new routing map. The previous map keeps serving.

**First action:** Read the rejection reason on the edge. Correct the desired state that produced the candidate.

## Host clock {#host-clock}

**Open:** Hosts and containers.

**Likely causes:** NTP is stopped or the host is far from the time source. Signed artifacts and certificates depend on time.

**First action:** Fix time synchronization on that host before restarting any CDNFoundry service.

## Operational error logs {#operational-error-logs}

**Open:** Logs explorer.

**Likely causes:** A service logs errors faster than usual, or a service that normally logs went silent.

**First action:** Open Logs explorer for that service and read the first error. A silent service is down or cannot ship logs.

The silence alert watches `edge-agent`, `edge-gateway`, `pdns-auth`, and `loki`, because they write lines all the time. It does not watch `core` and `dnsdist`: a healthy one can write nothing for hours, and other alerts tell you when they stop.

The Logs explorer also holds one saved template for each class of event (errors, control plane, jobs, edge agent, gateway and cells, origin and TLS, DNS, certificates, WAF, challenge, rate limits and reputation, deployment and revision mismatch, telemetry delivery, database and queue, backup and recovery, and one for a request, operation or task identifier). Narrow a template with the filters at the top: environment, host, domain, edge, cell, request ID, operation ID, task ID, revision, event type and free text. The identifiers are read from the structured line, not from labels, so a filter that matches nothing shows an empty panel, and a stopped Loki shows the data source as unavailable instead.

## Host filesystem pressure {#host-filesystem-pressure}

**Open:** Hosts and containers.

**Likely causes:** Docker volumes, Loki, or ClickHouse data fill the root filesystem.

**First action:** Find the volume that grew (Hosts and containers). Add disk or lower the retention setting. Never delete a named volume. On the ClickHouse host, the oldest telemetry is dropped on its own once free space falls under `disk_minimum_free_percent`; see [Telemetry disk budget](#telemetry-disk-budget).

## Telemetry disk budget {#telemetry-disk-budget}

**Alerts:** `TelemetryDroppedForDiskSpace`, `TelemetryDiskBudgetExhausted`, `TelemetryDiskBudgetNotChecked`.

**Open:** Telemetry pipeline, and Hosts and containers for the ClickHouse host.

**What it means:** free space on the ClickHouse disk fell under `disk_minimum_free_percent` (Platform settings, Telemetry retention and privacy), so `cdnf:telemetry:enforce-disk-budget` dropped the oldest telemetry partitions. Analytics and logs now reach back less far than their retention. Serving is not affected, and finalized usage in PostgreSQL is kept. **Exhausted** means only the kept floor is left (today's raw events and the current and previous month of rollups) and the disk is still short. **Not checked** means the command has not reached ClickHouse for over an hour.

**First action:**

1. Find what fills the disk on Hosts and containers. The budget measures the whole filesystem, so Docker images, Loki, Prometheus or backups can be the cause and telemetry pays for them.
2. Read the dropped partitions in the Logs explorer: event `telemetry_partition_dropped`, with the table and partition in `error_code`.
3. Add disk, move the cause, or lower a retention setting. Never delete a named volume.
4. For **Not checked**, follow [ClickHouse or Vector outage](#clickhouse-or-vector-outage) and check that the scheduler runs.

**Expected result:** free space is above the minimum, no partition is dropped in the next hour, and the alerts clear.

## Control-plane metrics snapshot stale {#metrics-snapshot-stale}

**Alerts:** `ControlPlaneMetricsSnapshotStale`.

**Open:** Control plane.

**What it means:** the control plane's `/metrics` endpoint does not compute its health gauges on each scrape. The command `cdnf:metrics:snapshot` computes them once a minute and stores the result, and the endpoint serves that stored copy with `cdnfoundry_metrics_snapshot_age_seconds`. The alert fires when the copy is older than five minutes or none exists. Alerts built on the gauges (component health, queue depth, edges stale and others) then read old values. Serving is not affected.

**First action:**

1. Check that the scheduler runs: `docker compose exec core php artisan schedule:list` shows `cdnf:metrics:snapshot` every minute.
2. Run `docker compose exec core php artisan cdnf:metrics:snapshot`. It prints the number of lines stored, or says it could not compute them.
3. When it cannot, read the Logs explorer for event `metrics_snapshot_failed`. The `error_class` field names the cause, usually the control database or the cache being down. Follow the runbook for that service.

**Expected result:** `cdnfoundry_metrics_snapshot_age_seconds` is below 90, `cdnfoundry_metrics_snapshot_failed_builds` is 0, and the alert clears.

## 5xx ratio high {#edge-5xx-ratio-high}

**Open:** Global traffic.

**Likely causes:** An origin is failing, a PoP is unhealthy, or a release broke a path.

**First action:** Split 5xx by PoP and by domain on Global traffic. A single PoP means drain it; a single domain means check its origin.

## Cache hit ratio collapsed {#cache-hit-collapse}

**Open:** Cache.

**Likely causes:** A purge, a cache-key change, a disk or volume loss, or cache abuse.

**First action:** Check recent purges and settings changes on the annotations, then cache fill and eviction.

## Egress anomaly {#egress-anomaly}

**Open:** Global traffic.

**Likely causes:** A large download, a viral object, an attack, or lost traffic.

**First action:** Open top domains by bandwidth. Compare with the same hour last week before acting.

## PoP traffic dropped {#pop-traffic-dropped}

**Open:** PoP fleet.

**Likely causes:** DNS stopped steering to the PoP, its gateway is down, or the collector stopped delivering.

**First action:** Check the PoP's heartbeat and probes. If probes pass, the cause is DNS or telemetry.

## Synthetic probe failing {#synthetic-probe-failing}

**Open:** Synthetic probes.

**Likely causes:** The PoP, the nameserver, or the network path to the monitoring host is down.

**First action:** Check the same target from the second vantage. If both fail, treat it as a PoP failure.

## WAF block spike {#waf-block-spike}

**Open:** WAF.

**Likely causes:** An attack, a new rule, or a client release that trips a managed rule.

**First action:** Open WAF, find the top rule and domain, and check whether the matched requests are legitimate before adding an exclusion.

## Request flood {#request-flood}

**Open:** L7 attack and flood.

**Likely causes:** A layer-7 flood on a PoP or domain.

**First action:** Open the domain's top client networks, ASNs, and paths. Turn on under attack mode for that domain. Volumetric saturation needs the network provider.

## Domain request limit reached {#domain-request-limit}

**Open:** L7 attack and flood.

**Likely causes:** A domain receives more requests each second than one cell may serve for it, so some of its visitors get `429`. The site became busier than its security profile allows, or the domain is under a flood.

**First action:** In the Admin panel open the request logs, filter on the reason `domain_rate_exceeded`, and note the hostname. Then decide which case it is:

- **Real visitors** (many networks, normal paths): open the domain's security settings, choose the **Advanced** profile, and raise **Requests per second for the domain**. If the value you need is above the highest allowed, raise **Requests per second per domain and cell** under Platform settings, Account limits, first.
- **A flood** (few networks, one path, strange user agents): keep the limit and turn on under attack mode for the domain.

**Example:** A shop on the Standard profile may serve 1,000 requests a second on each cell. During a sale one cell gets 1,400. About 400 visitors' requests a second get `429` until the limit is raised to, for example, 3,000.

**Done when:** `domain_rate_exceeded` no longer appears in the request logs of the domain and the alert clears.

## Cache abuse detected {#cache-abuse}

**Open:** L7 attack and flood.

**Likely causes:** Clients send requests that try to fill the cache with unique keys.

**First action:** Open the domain's top paths and query counts. Tighten the cache limits for the domain.

## Emergency mode on {#emergency-mode}

**Open:** Security overview.

**Likely causes:** An operator switched emergency mode on for a domain, pool, or the platform.

**First action:** Confirm it was intended. End it with **Return to normal** once the incident is closed.

## DNS flood {#dns-flood}

**Open:** DNS abuse.

**Likely causes:** A random-subdomain or NXDOMAIN flood, or a client hitting its response limit.

**First action:** Open DNS abuse for the zone and client networks. Rate limits already bound the load; confirm authoritative capacity holds.

## TLS handshake failures {#tls-handshake-failures}

**Open:** TLS posture.

**Likely causes:** A scanner, a client with old protocols, or a missing or expired certificate.

**First action:** Group by reason. `unknown_sni` is usually a scanner; `certificate_expired` or `certificate_unavailable` for a real domain needs action.

## Failed login burst {#failed-login-burst}

**Open:** Access and audit.

**Likely causes:** Password guessing or a misconfigured integration.

**First action:** Open Access and audit and group by account and network. Rate limits already apply; disable the account if it is targeted.

## Administrator login from a new network {#admin-login-from-new-network}

**Open:** Access and audit.

**Likely causes:** An administrator traveling, a new VPN, or a stolen credential.

**First action:** Contact the administrator. If unconfirmed, disable the account and revoke its tokens.

## Many destructive actions {#many-destructive-actions}

**Open:** Access and audit.

**Likely causes:** A planned cleanup or script, or a stolen administrator account.

**First action:** Ask the administrator named in the audit log. If nobody planned it, follow [An administrator account was stolen](#stolen-administrator-account).

## Account protection weakened {#account-protection-weakened}

**Open:** Access and audit.

**Likely causes:** An administrator changed an account protection setting or raised the sign-in limit. The audit entry **Account protection weakened** names the fields.

**First action:** Ask who did it and why. If nobody did, follow [An administrator account was stolen](#stolen-administrator-account).

## Edge identity used from a new address {#edge-identity-new-address}

**Open:** Access and audit.

**Likely causes:** The host changed its address, its provider changed the route, or someone copied its identity files and uses them elsewhere. What a host uses in its first day, the addresses it serves visitors on, and addresses it used in the last 30 days never raise this alert.

**For example:** the edge in Singapore always connects from `203.0.113.10`. Today its identity is also used from `198.51.100.7`.

**First action:** Read the address in the audit entry **Edge identity used from a new address**. If it is not an address of that host, [rotate the edge identity](../deployment/certificates.md#rotate-an-edge-identity): the copied one stops working at once and the host keeps serving.

## Edge identity refused {#edge-identity-refused}

**Open:** Access and audit.

**Likely causes:** A host still uses an identity that was rotated or has expired, a server restored from an old copy is running, or someone tries a stolen identity. `cdnfoundry_edge_identity_refusals_total` counts the requests; `mismatch` means the serial number is right and the certificate is not.

**First action:** Find a host with an old heartbeat under **Infrastructure → Edges** and enroll it again with [Rotate an edge identity](../deployment/certificates.md#rotate-an-edge-identity). If every host is connected, look for the client address in the log of the `edge-control` container and block it in the host firewall.

## Internal certificate expiring {#internal-certificate-expiring}

**Open:** TLS posture.

**Likely causes:** Nobody deployed for a long time, or an installation without Fleet has no reminder. The alert names the certificate: `edge-control` is what edges check when they connect, `server-authority` signs it, and `identity-authority` signs the identities of edges. When one ends, edges keep serving and receive no more changes.

**First action:** For `edge-control`, run `scripts/cdnfoundry-fleet apply-config`: in the last 30 days Fleet issues a new certificate for every host that needs one. Without Fleet, [issue and replace it](../deployment/certificates.md#rotate-a-server-certificate-or-a-ca). For `identity-authority`, follow [Replace the identity authority](identity-authority.md). For `server-authority`, give every host the new authority before you replace the certificate.

## Share of TLS versions changed {#tls-version-share}

**Open:** TLS posture.

**Likely causes:** A network between visitors and one PoP interferes with TLS 1.3, a large client or bot with an old TLS library started or stopped, or the TLS setting of a busy domain changed.

**First action:** Open TLS posture and compare the versions per domain. One domain points to its clients or its settings. Every domain at one PoP points to the network there: test it from outside and, if visitors fail, drain the PoP.

## Administrator signed in without a second step {#admin-sign-in-without-second-step}

**Open:** Access and audit.

**Likely causes:** An administrator has no two-factor sign-in, and the platform does not require it.

**First action:** Turn on **Require two-factor sign-in for administrators**. See [Account protection](../guides/account-protection.md#two-factor-sign-in).

## Audit chain broken {#audit-chain-broken}

**Open:** Access and audit.

**Likely causes:** Someone changed or removed audit entries in the database, or the database was restored under another application key. A backup restored with its own `APP_KEY`, an upgrade, audit retention, and several application nodes do not report a break.

**First action:** Treat it as an intrusion until you know otherwise. [Freeze every change](../guides/account-protection.md#freeze-every-change) from the control host, run `php artisan cdnf:audit:verify`, and compare the entry it names with the copy in Loki or in a backup. When you have the explanation, run `cdnf:audit:verify --accept-break="reason"`. Pruning of the audit log stops until then.

## An administrator account was stolen {#stolen-administrator-account}

Work from the control host: the panel may be in the intruder's hands. Traffic keeps serving throughout.

1. Freeze every change:

   ```sh
   docker compose --env-file .env.prod -f compose.prod.yml exec core php artisan cdnf:platform:freeze --reason="account taken"
   ```

2. Shut the account and set a new password. This revokes its API tokens and ends its browser sessions:

   ```sh
   docker compose --env-file .env.prod -f compose.prod.yml exec core php artisan cdnf:admin:recover admin@example.com --disable --password
   ```

3. Read **Audit logs** for that account and for new users, promoted users, changed passwords, new API tokens, and weakened protection. Run `php artisan cdnf:audit:verify`.
4. Run the same recovery command for every other account the intruder could have touched.
5. Change back what was changed. **Earlier values** covers platform settings, the DNS identity, pools, and platform rulesets. For deleted data, [restore a backup](backup-and-recovery.md).
6. Lift the freeze on the control host: `php artisan cdnf:platform:unfreeze`.
7. Enable the account with `--enable`, have its owner set up two-factor sign-in, and turn on [account protection](../guides/account-protection.md#turn-it-on).

If the control host itself may be taken, this is not enough: rebuild it from a backup and replace the keys.

## Telemetry integrity {#telemetry-integrity}

**Open:** Telemetry integrity.

**Likely causes:** Vector rejected events: forged events, malformed events, or a version mismatch.

**First action:** Open Telemetry integrity to see the source. Counts here mean the dashboards may be incomplete.

## Control-plane latency {#control-plane-latency}

**Open:** Control plane.

**Likely causes:** Database load, a slow queue, or a slow external call in a request.

**First action:** Open API latency by route and find the slow route. Check PostgreSQL and Valkey.

## Edge availability budget {#edge-availability-burn}

**Open:** SLOs.

**Likely causes:** Probes from the monitoring host fail for one or more PoPs.

**First action:** Open SLOs and the Synthetic probes dashboard, then follow the synthetic-probe runbook.

## Edge 5xx budget {#edge-5xx-burn}

**Open:** SLOs.

**Likely causes:** Sustained 5xx responses are using the error budget.

**First action:** Follow the 5xx ratio runbook. Page-level burn means act now.

## Edge latency budget {#edge-latency-burn}

**Open:** SLOs.

**Likely causes:** More than 5 percent of requests take over 500 ms.

**First action:** Open Edge latency and split by PoP and by origin share.

## Propagation budget {#propagation-burn}

**Open:** SLOs.

**Likely causes:** Purges or configuration reach PoPs slower than the target.

**First action:** Open Config and purge propagation and find the slowest PoP. Check its agent and the edge task queue.

## DNS answer budget {#dns-answer-burn}

**Open:** SLOs.

**Likely causes:** Authoritative servers return SERVFAIL.

**First action:** Open DNS authoritative and check backend health and the PowerDNS logs.

## Telemetry delivery budget {#telemetry-delivery-burn}

**Open:** SLOs.

**Likely causes:** Events are dropped before ClickHouse.

**First action:** Open Telemetry pipeline. Repair ClickHouse first, then check Vector buffers.

## One domain returns 5xx {#domain-5xx-ratio-high}

**Open:** Domain overview.

**Likely causes:** The domain's origin fails or its configuration is wrong.

**First action:** Open Domain overview for the hostname. Check origin health and recent configuration changes.

## Request flood on a domain {#domain-request-flood}

**Open:** L7 attack and flood.

**Likely causes:** A flood or a viral event on one domain.

**First action:** Open the domain's top client networks and paths. Turn on under attack mode if the traffic is hostile.

## One network sends most of a domain's traffic {#domain-single-network-share}

**Open:** L7 attack and flood.

**Likely causes:** One client network or ASN is responsible for most requests.

**First action:** Check whether it is a known customer, monitor, or crawler before blocking. Block by network rule if hostile.

## Origin failover {#origin-failover}

**Open:** Origin health.

**Likely causes:** The primary origin failed and traffic moved to the backup. With [origin pools](../guides/proxy-and-origins.md#origin-pools), every origin of the visitor's pool is failing: the event reads `pool_fallback` when another pool served, and `pool_down` when no pool could.

**First action:** Repair the failing origin or pool. Traffic returns when it is healthy.

## Monitoring member down {#monitoring-member-down}

**Open:** Telemetry pipeline.

**Likely causes:** The host of a [monitoring member](monitoring-cluster.md) is down, its container stopped, or the private network or firewall no longer admits the port.

**First action:** Run `scripts/cdnfoundry-fleet doctor`. It names the member that does not answer. The other member of the pair or cluster keeps working. If the host is lost, run `monitoring replace` with a new node.

## Regional metrics missing {#regional-metrics-missing}

**Open:** Telemetry pipeline, then the region in the alert's `federated` label.

**Likely causes:** Both Prometheus members of the region are down, or the central Prometheus cannot reach them on port 9090 over the private network.

**First action:** Check the members with `scripts/cdnfoundry-fleet doctor`. Serving is not affected. While the members run, they still raise the region's host and PoP alerts, but global alerts and dashboards do not see that region.

## Alertmanager cluster split {#alertmanager-cluster-split}

**Open:** Telemetry pipeline.

**Likely causes:** Members cannot reach each other on port 9094, TCP and UDP, over the private network.

**First action:** Run `scripts/cdnfoundry-fleet doctor` and check the private network between the members. Until they see each other, one alert can be notified more than once. No alert is lost.
