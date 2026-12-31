# Documentation diagram inventory, 2026-12-21

This record lists every Mermaid diagram in the published documentation, the code it was checked against, and what
was done. It is the working record of the diagram review. The published pages carry only the result: each diagram has
a text alternative and a `Code path:` line.

## Count

The roadmap said 100 diagrams on 60 pages. The source holds **50 diagrams on 30 pages**: 39 flowcharts, 6 sequence
diagrams, 4 state diagrams, and 1 entity diagram. The earlier figure counted every diagram twice. A search over
`docs/` also reads the Markdown copy of each page that the build writes under `docs/.vitepress/dist`, and that copy
doubles both numbers. The built-site check always counted 50, because it reads the source pages and the rendered
pages once each.

## Result

| Result | Count |
| --- | --- |
| Checked and correct (title and code path added) | 18 |
| Fixed | 28 |
| Merged into another diagram (removed) | 4 |
| Removed because no code to check against | 0 |
| Added for a missing flow | 6 |
| **Diagrams after the review** | **52** (30 + 2 pages) |

Fixed, merged, and added diagrams are at their final place below. The original number is the order in which the
diagrams appeared in the source (page path order).

## Original diagrams

| # | Page | Type | Code checked | Result |
| --- | --- | --- | --- | --- |
| 1 | architecture/data-flows, Authoritative DNS | sequence | `docker/dnsdist/dnsdist.conf`, `docker/pdns/pdns.conf`, `GeoDnsCompiler.php` | Fixed: optional packet cache, client subnet added by DNSdist when missing, dnstap only after a PowerDNS answer. Now plays in step mode |
| 2 | architecture/data-flows, Customer HTTP and HTTPS | sequence | `edge-gateway/main.go` `handle`; `runtime.lua` `select_certificate`, `access`, `origin_access`; `docker/nginx/edge-runtime.conf` | Fixed: redrawn in the order the code runs (certificate, host and limits, firewall, rate limits, WAF, challenge, limits, redirects, cache, origin). Step mode |
| 3 | architecture/data-flows, Runtime mutation | flowchart | `ReconcileDnsZone.php`, `ReconcileEdgeDomain.php` | Correct |
| 4 | architecture/data-flows, Managed TLS | sequence | `IssueManagedCertificate.php` | Fixed: the DNS challenge removal and the edge revision are dispatched together, not one after the other. Step mode |
| 5 | architecture/data-flows, Operator observability | flowchart | `docker/grafana/provisioning/datasources/datasources.yml`, `docker/alertmanager/alertmanager.yml` | Correct |
| 6 | architecture/data-model | entity | `core/database/schema/pgsql-schema.sql` | Fixed: `edge_artifacts` has no foreign key to `edge_revisions`. It belongs to an edge and a domain |
| 7 | architecture/index | flowchart | `compose.prod.yml`, `docker/pdns/primary.conf` | Fixed: arrows now point from the side that opens the connection (DNSdist to PowerDNS, secondary pulls from the primary, Grafana reads) |
| 8 | architecture/plan-nameservers-and-dns-nodes | flowchart | concept, no runtime path | Correct |
| 9 | architecture/production-reference-architectures A | flowchart | `docker/pdns/primary.conf`, `edge-control.conf` | Correct |
| 10 | production-reference-architectures B | flowchart | same | Correct |
| 11 | production-reference-architectures C | flowchart | `EvaluateEndpointPublication.php`, `PlatformDnsZone.php` | Correct |
| 12 | production-reference-architectures D (Anycast) | flowchart | `edge-agent` (outbound only) | Fixed: the control plane never connects to an edge. The agents report readiness |
| 13 | concepts/cdn-fundamentals | flowchart | overview of #1 and #2 | Correct (overview, links to the home pages) |
| 14 | concepts/desired-state | state | `ReconcileDnsZone.php`, `ReconcileEdgeDomain.php`, `edge_revisions.status` | Correct. Home for the states of a change |
| 15 | concepts/domains-and-dns | state | `DomainLifecycleState.php`, `DomainController.php` `disable` and `destroy`, `DeprovisionDnsZone.php` | Fixed: the delay starts when a domain is deleted, not when it is disabled. Pages and setting text corrected too |
| 16 | concepts/edges-and-cells | flowchart | `EdgePoolController.php`, `SecurityOperationsController.php` | Fixed: pool names are examples, not fixed names |
| 17 | concepts/how-cdnfoundry-works, objects | flowchart | models | Correct |
| 18 | concepts/how-cdnfoundry-works, DNS workflow | sequence | same as #40 | Merged into #40 (the DNS guide is the home) |
| 19 | concepts/how-cdnfoundry-works, states | state | same as #14 | Merged into #14 |
| 20 | concepts/revisions-and-operations | flowchart | `IdempotentRequest.php`, `operations.status` | Fixed: the conflict code is `idempotency_conflict` |
| 21 | concepts/the-four-flows, DNS query | flowchart | overview of #1 | Correct (overview, links to the home) |
| 22 | the-four-flows, HTTP request | flowchart | overview of #2 | Correct (overview, links to the home) |
| 23 | the-four-flows, configuration change | flowchart | `PowerDnsClient.php` | Fixed: the worker writes to the hidden primary, not to "PowerDNS" |
| 24 | the-four-flows, telemetry | flowchart | overview of #38 | Correct (overview, links to the home) |
| 25 | deployment/production-fleet-config-reference | flowchart | `render.py`, `actions.py` `ROLE_ORDER` | Fixed: eight roles, not four. "Telemetry" is the monitoring role |
| 26 | deployment/production-fleet-operator-guide | flowchart | same as #25 | Merged into #25 |
| 27 | deployment/production-fleet, topology | flowchart | `compose.prod.yml` | Fixed: the secondary pulls from the primary |
| 28 | production-fleet, Geo-Unicast selection | flowchart | `EvaluateEndpointPublication.php`, `PlatformDnsZone.php` | Correct |
| 29 | production-fleet, edge request flow | sequence | same as #2 | Merged into #2 (link) |
| 30 | production-fleet, monitoring | flowchart | `docker/vector/operational.yaml` | Fixed: Prometheus scrapes, hosts push logs |
| 31 | production-fleet, certificate trust | flowchart | `certs.py` | Fixed: one node certificate per host serves edge-control and the edge listener |
| 32 | production-fleet, startup order | flowchart | `render.py` `start_order` | Correct (hub and object-store hosts are not in the order, noted on the page) |
| 33 | production-fleet, upgrade and rollback | flowchart | `actions.py` `plan_upgrade`, `_run`, `_rollback` | Fixed: image pre-pull step added |
| 34 | deployment/production-quick-start-multi-region | flowchart | as #27 | Fixed: pull direction |
| 35 | deployment/production-quick-start | flowchart | as #27 | Fixed: pull direction |
| 36 | getting-started/private-cdn-design, concept | flowchart | overview | Correct |
| 37 | private-cdn-design, two PoPs | flowchart | as #27 | Fixed: pull direction |
| 38 | guides/analytics | flowchart | `docker/vector/vector.yaml`, `docker/clickhouse/init.sql`, `AnalyticsStore.php`, `BuildUsageRollups.php` | Fixed: node secret check, per-table disk buffers that drop the newest events, 7 day raw retention, aggregates by materialized view. Home for the telemetry flow |
| 39 | guides/cache | flowchart | `runtime.lua` `request_cache_key` and the `cache_purge` control action, `DispatchCachePurge.php`, `edge-agent/cache_purges.go` | Fixed and split: a purge does not delete files, it raises the epoch or the URL generation in the key. Now a lookup flowchart plus a purge sequence in step mode |
| 40 | guides/dns | flowchart | `ReconcileDnsZone.php`, `PowerDnsClient.php` | Fixed: now the one DNS publication sequence, with the failure branch and retry. Step mode |
| 41 | guides/domains | flowchart | as #15 | Fixed: activate and delete paths |
| 42 | guides/edges | sequence | `ReconcileEdgeDomain.php`, `PlanDomainEdgeCells.php` | Correct |
| 43 | guides/geo-dns | flowchart | `GeoDnsCompiler.php` | Correct |
| 44 | guides/proxy-and-origins | flowchart | `runtime.lua` `origin_access`, `balance`, `origin_done` | Fixed: it mixed the request path with the origin hop. Now the origin selection flowchart, and a failover sequence (step mode) |
| 45 | guides/security | flowchart | `runtime.lua` `access` | Correct (order confirmed against the code) |
| 46 | guides/tls | state | `EnsureManagedCertificates.php`, `IssueManagedCertificate.php` | Fixed: states are now the order statuses the code uses |
| 47 | guides/users-and-access | flowchart | `Domain::resolveRouteBinding`, `DomainPolicy.php` | Fixed: an unassigned domain returns 404, a denied action returns 403 |
| 48 | operations/dns-nodes, default distribution | flowchart | `edge-agent/dns_sync.go`, `primary.conf` | Fixed: the node pulls |
| 49 | operations/dns-nodes, Lightning Stream | flowchart | `dns_distribution.py` | Fixed: the node reads the object store |
| 50 | security/index | flowchart | `edge-control.conf`, `PowerDnsClient.php`, `runtime.lua` `control` | Fixed: the agent connects out, the link is not two-way |

## Added diagrams

| Page | Type | Code | Why |
| --- | --- | --- | --- |
| architecture/data-flows, certificate selection | flowchart, main path | `runtime.lua` `select_certificate` | TLS selection had no diagram |
| guides/cache, purge | sequence, steps | `DispatchCachePurge.php`, `edge-agent`, `runtime.lua` | Purge flow |
| guides/proxy-and-origins, failover | sequence, steps | `runtime.lua` `origin_access`, `origin_done` | Origin failover flow |
| architecture/regional-hubs | sequence, steps | `PublishChangeLogSegments.php`, `ChangeLogDeliveryController.php`, `edge-agent/hub.go`, `change_log_follow.go` | Configuration sync through the change log and hubs |
| operations/control-plane-high-availability | sequence, steps | `control_cli.py`, `ControlPlane.php`, `deploy/production/ha/promote.sh` | Control-plane high availability |
| operations/fleet-rollouts | flowchart | `AdvanceFleetRollout.php` | Release rollouts and their gates |

## Home page of each flow

| Flow | Home | Other pages |
| --- | --- | --- |
| Request and response | architecture/data-flows, Customer HTTP and HTTPS | the-four-flows, cdn-fundamentals, security guide (order of checks only), proxy-and-origins (origin hop) link to it |
| DNS query and Geo-DNS | data-flows, Authoritative DNS; guides/geo-dns for selection | the-four-flows, production-fleet link |
| DNS publication | guides/dns, Reconciliation | how-cdnfoundry-works, data-flows link |
| TLS selection and issuance | data-flows, Managed TLS | guides/tls (order states) links |
| Origin failover | guides/proxy-and-origins | |
| Configuration sync | architecture/regional-hubs, with data-flows linking | |
| Cache purge | guides/cache | |
| Telemetry | guides/analytics | data-flows, the-four-flows link |
| Release deployment and rollouts | production-fleet (host upgrade), operations/fleet-rollouts (edge rollouts) | |
| Control-plane high availability | operations/control-plane-high-availability | |

## Defects found while reviewing

None of these was drawn as intended behavior.

1. **Documentation defect, corrected.** Four pages said that disabling a domain starts the deprovision delay. The code starts
   it when the domain is deleted (`DomainController::destroy`); `disable` only changes the state. Fixed in the lifecycle
   diagram, the domain guide, the concepts page, and the setting description.
2. **Code defect, fixed on 25 December 2026: both limits are applied.** At the time of the review, `minimum_ready_percent` and `maximum_error_percent` of a fleet rollout are validated and
   stored, but `AdvanceFleetRollout` never reads them. A wave advances only when every earlier edge succeeded, and any
   failed edge pauses the rollout. The pages list the fields as inputs and do not claim an effect. The fields need a
   decision: apply them, or remove them.
3. **Code observation, open.** `creating` is listed as an open managed-certificate order state in
   `EnsureManagedCertificates` and `DomainDeliveryStatus`, but no code assigns it and `IssueManagedCertificate` does
   not handle it. The state diagram leaves it out.
4. **Not verified, not drawn.** Whether DNSdist writes a dnstap event for an answer served from its packet cache
   (response actions do not always run for cache hits). The DNS diagram shows the event only after a PowerDNS answer.

## Mermaid upgrade decision

Decision: stay on Mermaid 11.16.1. Both newer lines passed the trial, so the bump is a separate, small change.

Each candidate was installed in a scratch copy of `docs/` with its own copy of `node_modules` (the shared one was not touched), built, and checked.

| Candidate | Built | `check_built_site.py` | 32 diagram pages render, no fallback, no console error | Total JavaScript | Mermaid chunk | Theme chunk |
| --- | --- | --- | --- | --- | --- | --- |
| 11.16.1 (pinned) | yes | passed, 52 diagrams | yes | 16,904,398 bytes | 639,038 bytes | 67,498 bytes |
| 11.17.2 (newest 11.x) | yes | not run on this copy | yes | 16,899,513 bytes (-0.03 percent) | 699,854 bytes (+9.5 percent) | 67,498 bytes |
| 13.0.0 | yes | passed, 52 diagrams | yes | 16,192,975 bytes (-4.2 percent) | chunk renamed, total is the comparison | 67,484 bytes |

Why it stays on 11.16.1: every visual snapshot, the step and animation checks, and the bundle numbers in this record were taken on 11.16.1, and the shared install in the checkout is 11.16.1. A bump needs a fresh install, a rerun of `documentation.spec.ts` with recaptured snapshots, and a look at the four flow snapshots. 13.0.0 met the rule (renders the same, check passes, bundle smaller) on the pages and the one large view that was compared by eye, but the layout was not compared pixel by pixel. That bump is an open gate.

The component and theme added 7,104 bytes (11.8 percent) to the theme chunk, 0.56 percent to total JavaScript; the Mermaid chunk is unchanged.

## Test record

Documentation spec (`playwright.docs.config.ts`, four projects): 52 passed. Built-site check: passed, 52 diagrams on 32 pages. The first runs failed on a pre-existing strict-mode selector in the request-rules test (the screenshot dialog holds a second image), on page-wide axe findings outside diagrams, and on long inline paths widening a phone page. The selector, axe scope (`.cdnf-diagram`), and an inline-code wrap rule were corrected; no test was loosened for the diagrams themselves.
