# Staging qualification sequences

The staging sequences the project owner ran to close implementation checkpoints. Moved from Production qualification; not published with the documentation.

## Owner staging sequence for Phases 0 to 10

After local implementation, run these steps in order on one signed release
candidate. Keep generated test tenants separate from customer data and retain
logs, commit, image digests, topology, address families, counts, durations and
failure/recovery results. Keep every unexecuted check open in the roadmap.

1. **Prepare and verify.** Preserve PostgreSQL, application encryption/signing
   keys, externally stored TLS material and a previous signed release. Verify
   backups by restoring to an isolated replacement. Validate the candidate's
   artifacts, configuration, evidence bundle and browser results.
2. **DNS and cache foundations.** Run authoritative DNS records, negative
   answers, UDP truncation/TCP fallback, IPv4/IPv6, replacement serials and
   control/queue outage recovery. Exercise cache methods, authentication,
   cookies, Vary/encoding, ranges, validators, stale responses, concurrent
   fills, object limits, temporary storage pressure and purge-key parity.
3. **Distribution and rollback.** Check assigned versus unassigned domains and
   certificates, replay/expiry/stale acknowledgements, resolved versus current
   rejection evidence, per-PoP public location and master-header precedence,
   target-before-source movement, corrupt candidates, drift and last valid state. Keep independent
   HTTP/S and DNS comparison traffic running during each failure.
4. **Client fairness and limits.** Repeat the single-client and 500-client
   escalation case, million-key IPv4/IPv6 pressure and 200-domain heartbeat
   rotation. Measure healthy-tenant thresholds, shared-memory exhaustion and
   bounded degradation. Run the timed multi-PoP long-window aggregation,
   mitigation publication, clock/queue delay and overlay-expiry chain.
5. **Policy and datasets.** Change and revoke named lists and rules. Compare
   active cell fingerprints, shadow decisions, rule expiry and rollback while
   control is unavailable. Do not enable optional platform datasets without
   separate admission and a documented update/revocation source.
6. **Challenge and application protection.** Prove challenge pool-key overlap,
   rotation/retirement, cross-PoP tokens, replay and prefix binding. Repeat schema
   and JWT positive/negative cases, key retirement and redaction with IPv4/IPv6.
   Measure representative detection, false positives and p95/p99 cost. Keep
   shadow reputation visibly shadow-only and deferred classifiers unavailable.
7. **Telemetry and user evidence.** Compare independent request counts with
   traces, paging, episodes, per-episode alerts and false-positive candidates.
   Exercise loss, duplicates, lag, disk-buffer limits and ClickHouse outage;
   serving must continue. Run the complete panel suite with visual and
   accessibility checks against disposable seeded state.
8. **HA and host budgets.** Run both address families through standby creation,
   replication, fencing, promotion, rejoin, switchover and key mismatch. Measure
   the full recorded topology at cold start, steady load, burst, soak,
   saturation and recovery, with control, DNS, cells and telemetry competing
   for the actual host limits. Retain recovery headroom measurements.
9. **Release gate.** Upgrade from the retained signed release, run comparison
   traffic, deliberately fail a canary, roll back, restore and reconcile on a
   replacement host. Record implementation, documentation, automated/runtime
   and browser results separately. Only passing mandatory gates close Phases
   0–10; the subsequent admitted roadmap work remains separate.

## Owner staging sequence before Phase 11

The owner will run staging qualification after the remaining implementation in
[the roadmap](roadmap.md)
is present. This list does not close those implementation checkpoints. Use
generated test credentials and seeded domains; retain the previous signed
release and recovery keys outside the fleet. Record the same commit, image
digests, topology and address families for every step.

On the seeded development stack, run the Grafana harness with
`--clickhouse-cost` and a new `--evidence` path to measure one default-range
refresh per dashboard. Each ClickHouse target is matched to its completed
query log entry by a unique SQL marker. The report includes rows and bytes
read, backend duration and peak memory. The command uses the development
ClickHouse container's existing credentials for the query log and grants
Grafana no additional permissions.

```bash
evidence_dir=$(mktemp -d)
python3 tests/e2e/grafana_observability.py --clickhouse-cost --evidence "$evidence_dir/grafana-cost.json"
```

1. **Narrow Fleet activation (E).** Keep HTTP, HTTPS and DNS comparison traffic
   running over IPv4 and IPv6. Apply an identical bundle, an allowlist edit, a
   dashboard edit, a Prometheus rule edit and a change to one service. Record
   container IDs, start times and restart counts before and after. Only the
   planned service may change. Exercise Loki, DNSdist, PowerDNS and ClickHouse
   restarts, each migration/provisioning tool, and a deliberately failed narrow
   step followed by file rollback. Preserve migration state; never reverse SQL
   or remove volumes to make a retry pass.
2. **Origin probes (G).** Supply real region/network labels and origin-facing
   address families. Check the platform switch, worker deployment and stop,
   primary/backup origins, invalid and expired leases, worker restart, queue
   saturation, synchronized startup, representative loss and at least 100
   edges. Run `tests/e2e/origin_probes.py`, `origin_probe_worker.py` and
   `edge_cell_benchmark.py` with the documented options. Record probe budgets,
   worker CPU/RSS/PIDs and serving headroom; worker failure must not become an
   unhealthy-origin verdict. Check per-region latest state and historical
   observations once their implementation is present.
3. **Storage and accounting (B).** Measure rows, indexes, JSON and WAL at 100,
   10,000 and 100,000 seeded domains. Repeat at ten times the request rate.
   Compare independent edge/DNS counts with ClickHouse and stored summaries;
   exercise gaps, late delivery, duplicate delivery, corrections, ownership
   changes, finalization and backup/restore. Stop ClickHouse and verify both
   panels retain management, stored totals, age and completeness states within
   their query budgets. Do not treat usage as invoice-grade without passing the
   independent reconciliation experiments.
4. **Observability (A).** Populate the deterministic expected-value fixtures,
   run `python3 tests/e2e/grafana_observability.py --evidence /tmp/cdnf-grafana-qualification.json`
   with a new output path, and compare every panel and filter. The evidence
   contains the provisioned dashboard and library models, default-range
   queries, seeded filter queries, Grafana response times, and result row
   counts. Record backend query costs and budgets separately. Capture the
   seven-day Loki searches and the rendered dashboards, including unavailable
   and stale states.
5. **Edge pages and headers (C/D).** Run the anonymous-page and public-header
   fixtures, capture the 503 page and exercise stale `HEAD`. Remove legacy
   header names only after inventory proves that no old cell remains.
6. **Failure isolation (J and earlier foundations).** Run signed-artifact,
   assignment, replay, stale-acknowledgement, drift, security-dataset and
   telemetry-buffer tests. Repeat the outage matrix below with the control
   plane, queue, telemetry and a PoP unavailable. Include WAF, challenge, JWT,
   address-list, rate-limit, reputation and overlay expiry/revocation guarantees.
   Complete the remaining Phase 0 DNS, cache, HA and resource-budget matrix.
7. **Integrated gate (K).** Run the complete agent-owned browser suite with
   visual and accessibility checks on the same candidate. Upgrade from the
   previous signed release, roll back on real staging hosts, then run the
   production-like integrated load, recovery and accounting experiments. Keep
   separate implementation, documentation, automated/runtime and browser
   results in the roadmap. Phase 11 starts only when every mandatory earlier
   checkpoint passes; unexecuted checks stay open.
