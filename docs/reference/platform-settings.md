---
title: Platform settings reference
description: Reference every PostgreSQL-backed CDNFoundry platform policy field, default, and bound.
---

# Platform settings reference

<Screenshot name="admin-platform-settings" alt="The Platform settings page in the admin panel." />

A platform setting is a rule for the whole platform that an administrator can change without a restart. For example, **New orders per hour** limits how many certificates the platform orders.

::: warning Settings are durable product policy
These values live in PostgreSQL, are audited, and may queue global runtime
reconciliation. An environment variable does not replace a setting, and a
runtime change is incomplete until affected targets acknowledge it.
:::

Platform settings are groups of typed fields. The groups and their limits are
defined in `core/config/platform.php`. CDNFoundry stores the values in the
`system_settings` table in PostgreSQL and checks every value against its bounds
before saving. Only administrators can change them.

You can manage them in three ways:

- The admin panel page at `/admin/platform-settings`.
- The API at `/api/admin/system/settings`. Use `GET` to read and `PATCH` to change.
- The commands `cdnf:platform:settings:show` and `cdnf:platform:settings:set`.

Updating `edge_runtime`, `origin_safety`, `proxy_defaults`, or `public_headers` queues an
asynchronous global edge reconcile operation. Other groups apply to later
requests or scheduled work. They do not rewrite every domain.

Each table below lists the field name used in the API and commands, the default,
and the allowed range. Ranges are inclusive. The API group names are `display`,
`operations`, `telemetry`, `certificates`, `observability`, `dns_lifecycle`, `domain_monitoring`, `notifications`, `request_logs`, `investigate`, `internet`, `threat_lists`, `log_push`, `revision_history`,
`dns_records`, `account_limits`, `protection`, `rate_limits`, `edge_runtime`, `origin_safety`, `proxy_defaults`, `origin_monitoring`, `crawlers`, and `public_headers`.

The platform DNS zone and its nameservers have their own settings endpoint,
`/api/admin/system/settings/dns`. This page does not cover it.

## Assistant provider

The [assistant guide](../guides/assistant.md) covers turning it on, asking
questions, what leaves the platform, and troubleshooting. This section lists the
settings, limits, and qualification commands.

Open **Settings → Assistant settings** in the admin panel. The assistant and
both role switches start disabled. Enter one OpenAI-compatible HTTPS base URL,
including its API path such as `/v1`, in **Endpoint URL**. Enter the model ID
and API key, then save. Leave the key blank on later saves to keep the key for
the same endpoint. Private services may accept connections without an API key.

**Test saved connection** queues a synthetic prompt on Horizon's dedicated
`assistant` queue. The test sends no domain data and stores only status and
latency. A successful test of the current provider configuration is required
before enabling the assistant. Public inference also requires the external
data-sharing switch. Changes to the endpoint, model, key, or timeout require a
new test.

The endpoint must implement the OpenAI-compatible `POST /chat/completions`
API relative to the configured base URL. For a public endpoint, the worker
checks that every DNS answer is public and pins TLS to a validated address.
For a private endpoint, enter its exact RFC1918 IPv4 or IPv6 unique-local
address in **Private IP address**. The worker verifies the certificate for the configured hostname and
declines redirects in both cases. There is no default inference URL.

Administrators upgrading from environment-based configuration must save the
endpoint in the panel. Saving the same URL and address retains its API key.
An endpoint change
requires a new test and clears the previous API key unless a replacement is
entered. Administrators can turn off the assistant if the configured URL
becomes unavailable.

To qualify a real model without changing a deployed platform, run
`python3 tests/e2e/assistant_live_provider.py --endpoint BASE_URL --model MODEL_ID --conversation`.
For private inference, pass `--private-address IP`. The test uses disposable SQLite
and Valkey and reports status and latency. Supply the test key through
`CDNF_ASSISTANT_TEST_API_KEY` in the process environment.

### Conversation qualification

To exercise both panel roles with synthetic accounts and a disposable SQLite
database, run `CDNF_BROWSER_ASSISTANT=true tests/browser/run.sh assistant.spec.ts`.
The [assistant guide](../guides/assistant.md#ask) describes how people use the
page, the evidence for each topic, and the changes it offers.

The administrator settings page shows UTC-day reserved request and token
budgets, failed or cancelled requests, connection test duration, and the latest
completed reply duration from queue entry to completion. The scheduler records
platform-wide counts and reserved tokens for completed UTC days in the
[ClickHouse usage rollup](telemetry-schema.md#assistant-usage). PostgreSQL
receipts enforce current budgets independently of rollup availability.
Run `python3 tests/e2e/assistant_provider.py --queue` for a disposable HTTPS
transport and queue check. Run `python3 tests/e2e/assistant_traffic_outage.py`
to check traffic isolation, outage fallback, and usage rollup recovery on
disposable ClickHouse and PostgreSQL. Use the live-provider command above to qualify a specific model. From a running
development checkout with its provider configured, run
`tests/browser/run-assistant-live.sh` to submit synthetic questions through
both panels and the assistant queue.

| Limit | Default | Allowed |
| --- | --- | --- |
| Request timeout | 15 seconds | 3–30 seconds |
| Requests per UTC day | 100 | 1–10,000 |
| Requests per user per UTC day | 10 | 1 up to the daily request limit |
| Tokens per UTC day | 100,000 | 1,024–10,000,000 |

Connection probes reserve 1,024 tokens against the daily budget. Queued
conversation replies reserve 12,288 tokens and share the same request and
per-user limits. One reply makes at most three model calls; **Request timeout**
applies to each call, and the whole reply must finish within 60 seconds. See
[How it investigates](../guides/assistant.md#investigates). Since 2.4.1 the assistant settings alone decide who sees the
page on a deployed platform. Production fleet qualification is still open.

## Display

| Field | Default | Allowed |
| --- | --- | --- |
| `timezone` | `UTC` | IANA timezone, such as `Asia/Singapore` |

The administrator picks one display timezone for both panels. It applies to
date and time fields, tables, charts, and analytics views. API timestamps,
exports, and database values stay in UTC. Changing this group is audited and
queues no edge operation. It does not change the timezone of an external Grafana.

## Operations

| Field | Default | Allowed |
| --- | --- | --- |
| `audit_retention_days` | 365 | 30–3,650 |
| `security_event_retention_days` | 30 | 7–365 |
| `operation_retention_days` | 90 | 7–3,650 |
| `usage_hourly_retention_days` | 35 | 8–380 |
| `usage_daily_retention_days` | 365 | 90–3,650 |
| `edge_task_retention_days` | 30 | 7–365 |
| `cache_purge_retention_days` | 90 | 7–730 |
| `tls_order_retention_days` | 180 | 30–1,095 |
| `scheduler_stale_seconds` | 180 | 60–3,600 |
| `clock_drift_warning_seconds` | 5 | 1–300 |
| `backup_stale_hours` | 26 | 1–168 |
| `failed_operations_window_minutes` | 60 | 5–1,440 |

- `audit_retention_days`: a daily job deletes audit events older than this, in small batches.
- `security_event_retention_days`: a daily job deletes edge-reported security events older than this. The control plane keeps one row per domain, edge, reason, and hour, so a flood of reports cannot grow the table faster than that.
- `operation_retention_days`: a daily job deletes finished operations older than this. Failed operations are deleted sooner, 14 days after they finished, and operations still pending or running after 3 days are first closed as failed. See [operation cleanup](../concepts/revisions-and-operations.md#operation-cleanup).
- `usage_hourly_retention_days`, `usage_daily_retention_days`: a daily job sums hourly usage into days, and days into months, after these periods. Totals are unchanged.
- `edge_task_retention_days`, `cache_purge_retention_days`: a daily job deletes succeeded and failed edge tasks, and finished cache purges with their URL lists, older than these. Pending and running ones are kept.
- `tls_order_retention_days`: a daily job deletes finished certificate orders and their challenges older than this. The newest order of every domain is kept, and certificates are never deleted.
- `scheduler_stale_seconds`: health turns degraded when the scheduler heartbeat is older than this.
- `clock_drift_warning_seconds`: the largest host clock offset that monitoring and qualification accept.
- `backup_stale_hours`: the largest accepted age of the newest verified off-host control database backup.
- `failed_operations_window_minutes`: how long a failed operation counts toward the `cdnfoundry_operations_failed_recent` gauge and the `CDNFoundryFailedOperations` alert. The alert resolves once the last failure is older than the window.

## Telemetry

| Field | Default | Allowed |
| --- | --- | --- |
| `raw_retention_days` | 7 | 1–30 |
| `one_minute_retention_hours` | 48 | 12–168 |
| `hourly_retention_days` | 400 | 30–730 |
| `daily_retention_days` | 1,095 | 365–3,650 |
| `prometheus_retention_days` | 30 | 7–365 |
| `loki_retention_days` | 14 | 1–90 |
| `disk_minimum_free_percent` | 15 | 5–50 |
| `finalization_delay_minutes` | 15 | 5–1,440 |
| `ipv4_mask_bits` | 24 | 8–32 |
| `ipv6_mask_bits` | 48 | 16–64 |
| `mmdb_stale_hours` | 48 | 1–720 |

`mmdb_stale_hours` is how long after the updater last verified the GeoIP
database the health page reports it as degraded. The updater rewrites the file
only when its content changes, so the check reads the time of the last
successful check from the `.last-update` file beside it. It replaces the `MMDB_STALE_HOURS` environment
variable; an upgrade keeps the value the environment held when it was valid.

The masking and finalization fields are active application policy.
`finalization_delay_minutes` labels intervals newer than the delay as
provisional. The mask fields set how many leading bits of a client address stay
visible in normal views and exports.

`disk_minimum_free_percent` is the emergency bound beside retention. Every five
minutes `cdnf:telemetry:enforce-disk-budget` reads free space on the ClickHouse
disk, counting parts already waiting for removal. When it is under this share,
the oldest telemetry partitions are dropped until free space is 5 points above
it. ClickHouse's own logs go first, then raw events and the 1-minute rollups,
then the hourly rollups, then the daily rollups. Today's raw events and the
current and previous month of every rollup are never dropped, because the usage
build and 95th-percentile billing read them. Finalized usage in PostgreSQL is not
affected. The free space is that of the whole filesystem ClickHouse writes to, so
other files filling the host also shorten telemetry history. See
[Telemetry disk budget](../operations/runbooks.md#telemetry-disk-budget).

The shipped ClickHouse schema has fixed TTLs (time-to-live deletion rules).
Changing a retention value does not migrate ClickHouse tables, Prometheus, or
Loki. Each default below matches the shipped schema and Compose files, and a
contract test fails if they drift.

### Retention tiers

| Tier | Holds | Retention | Setting |
| --- | --- | --- | --- |
| Raw events | Every request, security, TLS, and DNS event | 7 days | `raw_retention_days` |
| 1-minute rollup | Live and NOC panels, split by PoP, protocol, and status | 48 hours | `one_minute_retention_hours` |
| Hourly rollup | Traffic with latency quantiles, 5-minute usage for billing | 400 days | `hourly_retention_days` |
| Daily rollup | The same traffic at day resolution | 3 years | `daily_retention_days` |
| Prometheus | Metrics, recorded SLO and dashboard series | 30 days | `prometheus_retention_days` |
| Loki | Operational logs | 14 days | `loki_retention_days` |

The 5-minute usage rollup (`edge_usage_5m`) is kept as long as the hourly
rollup, because 95th-percentile billing needs every 5-minute interval of a
month.

## Certificates

| Field | Default | Allowed |
| --- | --- | --- |
| `acme_contact_email` | empty | A valid email address, up to 254 characters, or empty |
| `acme_order_budget_per_hour` | 20 | 1–300 |
| `acme_renew_before_days` | 30 | 7–60 |
| `acme_challenge_lifetime_minutes` | 30 | 5–240 |
| `acme_dns_ttl` | 30 | 1–300 |
| `acme_initial_jitter_seconds` | 300 | 0–3,600 |
| `tls_expiry_alert_days` | 14 | 1–60 |
| `acme_authorities` | `primary` | Any of `primary`, `zerossl`, `google`; at least one |
| `acme_accounts_per_authority` | 1 | 1–10 |
| `acme_ari_enabled` | on in a new installation; an upgrade keeps your choice | On or off |
| `acme_renewal_window_days` | 0 | 0–23 |
| `tls_shared_key_sealing` | off | On or off |
| `tls_key_epoch_rotation_days` | 30 | 1–365 |

- `acme_contact_email`: the contact address of the certificate authority
  account. Managed issuance reports itself unavailable while it is empty. The
  ingress proxy keeps its own certificate account, which still reads the
  `ACME_CONTACT_EMAIL` environment variable.
- `acme_order_budget_per_hour`: the ceiling on new certificate orders per hour
  for each authority account, shared by all workers. With one authority and one
  account it is the ceiling on all new orders.
- `acme_renew_before_days`: hourly maintenance renews a managed certificate that
  expires inside this window.
- `acme_challenge_lifetime_minutes` and `acme_dns_ttl`: how long a published DNS
  challenge record stays, and the TTL of its TXT record. An order that outlives
  the challenge lifetime by 30 minutes, or 60 minutes at the least, fails.
- `acme_initial_jitter_seconds`: an order starts at once while fewer than 5
  orders wait to start. With more, each new one starts after a random delay up to
  this long. For example, one new hostname orders immediately, and 200 hostnames
  added together are spread over 5 minutes.
- `acme_authorities`: the authorities that may issue managed certificates, tried
  in the order `primary`, `zerossl`, `google`. `primary` is the directory in
  `ACME_DIRECTORY_URL` (Let's Encrypt by default). `zerossl` and `google` (Google
  Trust Services) are free, and each needs an external account binding from its
  operator in the control plane environment (`ACME_ZEROSSL_EAB_KID` and
  `ACME_ZEROSSL_EAB_HMAC_KEY`, `ACME_GOOGLE_EAB_KID` and `ACME_GOOGLE_EAB_HMAC_KEY`);
  one listed without both values is skipped. When an authority is unreachable,
  answers 5xx or rate limits an order, the order moves to the next authority and
  the failed one is left alone for 15 minutes. The default lists only `primary`,
  which behaves as before.
- `acme_accounts_per_authority`: each authority counts new orders per account, so
  more accounts raise the hourly total. A stable hash of the order picks the
  account, and the next account takes over when one has spent its budget. Set the
  budget at or below the authority's published limit for one account.
- `acme_ari_enabled`: ask the issuing authority for its renewal window (ACME
  Renewal Information, RFC 9773) once a day, renew at a stable point inside it,
  and name the old certificate in the new order. An authority that offers no
  renewal information, or cannot be reached, leaves the spread window below in force.
- `acme_renewal_window_days`: renewals of certificates issued together are spread
  over this many days, starting at the **Renew before expiry** threshold, by a
  stable hash of the certificate id. The spread never leaves a certificate
  closer than 7 days to expiry, so with 30 days before expiry it holds at most 23.
  0 renews every certificate on the threshold day, as before. Certificates issued
  before the spread was turned on receive their renewal time on the next
  maintenance run.
- `tls_shared_key_sealing`: seal each certificate private key once to a shared
  key that every enrolled host can open, instead of once per host. Hosts that
  predate the feature, and any host while the setting is off, keep receiving
  keys sealed to their own identity. Revoking or removing a host rotates the
  shared key at once, so that host can open no key sealed afterwards. See
  [Managed TLS](../guides/tls.md#spreading-renewals-and-authorities).
- `tls_key_epoch_rotation_days`: how often the shared key is replaced. A
  certificate moves to the new key the next time a host fetches it, and a shared
  key no certificate uses any more is removed.
- `tls_expiry_alert_days`: active certificates that expire inside this window
  raise the administrator notification, the expiring-certificates count on the
  health page and `cdnfoundry_tls_certificates_expiring`.

These replace the environment variables `ACME_ORDER_BUDGET_PER_HOUR`,
`ACME_RENEW_BEFORE_DAYS`, `ACME_CHALLENGE_LIFETIME_MINUTES`, `ACME_DNS_TTL`,
`ACME_INITIAL_JITTER_SECONDS` and `TLS_EXPIRY_ALERT_DAYS`. The migration that
adds the group copies each value the environment held when it was valid, else the
default above, so an upgrade changes nothing. After that the stored setting is
the only source, and the environment variables are ignored. The directory URL,
TLS verification and the DNS probe server stay in the environment. See
[Managed TLS](../guides/tls.md).

## Observability links

| Field | Default | Allowed |
| --- | --- | --- |
| `grafana_explore_url` | empty | absolute `http` or `https` URL, up to 2,048 characters, or empty |

The admin panel uses this URL for the **Live Logs** link. When it is empty,
CDNFoundry falls back to the `GRAFANA_EXPLORE_URL` environment variable, see the
[configuration reference](configuration.md). The link never takes part in
serving traffic.

## DNS lifecycle

| Field | Default | Allowed |
| --- | --- | --- |
| `deprovision_delay_days` | 7 | 1–365 |
| `domain_reclaim_cooldown_days` | 7 | 1–365 |

- `deprovision_delay_days`: a deleted domain keeps serving its last valid DNS and edge state for this long. Removal then starts asynchronously.
- `domain_reclaim_cooldown_days`: a fully removed domain name stays reserved for this long before another account can claim it.

## Domain monitoring

| Field | Default | Allowed |
| --- | --- | --- |
| `nameserver_enforcement` | on | on or off |
| `active_check_hours` | 12 | 1–24 |
| `mismatch_confirmations` | 3 | 1–10 |
| `confirmation_spacing_minutes` | 60 | 5–720 |
| `registration_check_days` | 7 | 1–30 |
| `registration_warning_days` | 30 | 1–90 |

- `nameserver_enforcement`: when on, an active domain whose nameservers changed is un-verified. When off, the change is only recorded in the audit log and the domain stays active.
- `active_check_hours`: how often each active domain's delegation is re-checked.
- `mismatch_confirmations` and `confirmation_spacing_minutes`: the number of consecutive checks that must show a different delegation, and the time between them, before a domain is un-verified. A failed lookup never counts.
- `registration_check_days`: how often each registration expiry is looked up. A domain within the warning window is checked daily.
- `registration_warning_days`: panels highlight an expiry inside this window, and users get a reminder when it starts and again at 14, 7, 1, and 0 days.

## Notifications

| Field | Default | Allowed |
| --- | --- | --- |
| `domain_user_channels` | on in a new installation; an upgrade keeps your choice | on or off |
| `max_channels_per_user` | 5 | 1–20 |
| `max_platform_channels` | 20 | 1–100 |
| `channel_messages_per_minute` | 6 | 1–60 |
| `pause_after_failures` | 10 | 3–100 |
| `origin_error_percent` | 20 | 1–100 |
| `origin_error_min_requests` | 100 | 10–100,000 |
| `server_error_percent` | 10 | 1–100 |
| `server_error_min_requests` | 100 | 10–100,000 |
| `response_time_jump_percent` | 100 | 20–1,000 |
| `response_time_min_ms` | 500 | 50–60,000 |
| `response_time_min_requests` | 100 | 10–100,000 |

- `domain_user_channels`: lets domain users add Telegram, Discord, and Slack channels for their assigned domains. When turned off, user channels stop sending within a minute and are kept.
- `channel_messages_per_minute`: further events inside the minute are merged into one digest message.
- `pause_after_failures`: a channel whose deliveries fail this many times in a row is paused until its owner resumes it.
- `origin_error_percent` and `origin_error_min_requests`: a domain whose origin errors reach this share of at least this many requests over five minutes sends one notification, then waits an hour. See [Notifications](../guides/notifications.md).
- `server_error_percent`, `server_error_min_requests`: a domain whose 5xx share over five minutes reaches this percentage, is at least double the share over the hour before, and covers at least this many requests sends one `server.errors_high` notification. It sends no other while the condition lasts, and the condition ends after 15 minutes without it.
- `response_time_jump_percent`, `response_time_min_ms`, `response_time_min_requests`: a domain whose P95 response time over five minutes is at least this many percent above the hour before, and at least this many milliseconds, sends one `response_time.high` notification, with the same repeat rule. Both periods need this many timed requests.

## DNS records

| Field | Default | Allowed |
| --- | --- | --- |
| `wildcard_records` | on in a new installation, off after an upgrade that adds it | on or off |

- `wildcard_records`: lets users add [wildcard records](dns-records.md#wildcard-records), such as `*.example.com`, to the domains assigned to them. When turned off, the panel, the API, and zone imports refuse new and changed wildcard records. Records that already exist keep serving and can be deleted. A [proxied wildcard](dns-records.md#proxied-wildcards) also needs every enabled edge to run a release that serves it.

## Request logs

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | on | on or off |

- `enabled`: when turned off, the **Request logs** page is hidden in both panels, `GET /api/domains/{domain}/logs/requests` and `GET /api/admin/logs/requests` answer 403, and requests for an export and for the file answer 403. Exports that are waiting fail with `request_logs_disabled`. Stored events, log push, the error, security and DNS logs, and Analytics are not affected. Turning it on again restores everything. See [Request logs](../guides/logs.md).

## Investigate

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | on in a new installation, off after an upgrade that adds it | on or off |
| `searches_per_minute` | 20 | 1 to 120, per user |
| `outside_lookups` | on in a new installation, off after an upgrade that adds it | on or off |
| `lookups_per_minute` | 5 | 1 to 30, per user; 30 for the platform as a whole |

See [Investigate](../guides/investigate.md). While `enabled` is off the page is hidden and the API answers 403.

## Internet Intelligence

The group is `internet`.

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | on in a new installation, off after an upgrade that adds it | on or off |
| `public_sources` | on in a new installation, off after an upgrade that adds it | on or off |
| `probes_per_target` | 3 | 1 to 6 edges |
| `requests_per_minute` | 10 | 1 to 60, per administrator |
| `public_questions_per_day` | 500 | 50 to 1,000, for the platform as a whole |
| `confirm_rounds` | 2 | 2 to 10 |
| `retention_days` | 30 | 1 to 90 |

While `enabled` is off the pages are hidden, the API answers 403 and nothing is measured. While `public_sources` is off
nothing is asked outside the platform. `confirm_rounds` is how often in a row an edge must see a problem before an
incident opens. `retention_days` deletes old measurements, routing changes and recovered incidents once a day; open
incidents and the newest route of each source stay. See [Internet Intelligence](../guides/internet-intelligence.md).

## Public threat lists

The group is `threat_lists`.

| Field | Default | Allowed |
| --- | --- | --- |
| `tor_exits` | on in a new installation, off after an upgrade that adds it | on or off |
| `spamhaus_drop` | off | on or off |
| `phishing_database` | off | on or off |
| `edge_actions` | off | on or off |
| `stale_after_hours` | 72 | 12 to 720 |

A list that is on is downloaded in the background and only labels [Investigate](../guides/investigate.md#public-threat-lists) results.

`edge_actions` sends the Spamhaus DROP networks to the edges, so a domain can log, challenge or block visitors from them. It needs
`spamhaus_drop` as well. While it is off, the edges hold no list and every domain behaves as if it had not chosen. See
[Listed networks](../guides/security.md#listed-networks).

## Log push

| Field | Default | Allowed |
| --- | --- | --- |
| `domain_user_log_push` | on in a new installation; an upgrade keeps your choice | on or off |
| `otlp_export` | on in a new installation; an upgrade keeps your choice | on or off |
| `max_destinations_per_domain` | 2 | 1–5 |
| `max_destinations` | 2,000 | 1–20,000 |
| `batch_rows` | 5,000 | 100–50,000 |
| `max_batches_per_run` | 5 | 1–20 |
| `ingest_margin_seconds` | 30 | 5–600 |
| `late_lookback_minutes` | 15 | 1–1,440 |
| `failure_notify_after` | 5 | 1–100 |

- `domain_user_log_push`: lets domain users push the logs of their own domains to an endpoint they control. When turned off, every push stops within a minute and the destinations are kept. Central platform logs are not affected. See [Log push](../guides/log-push.md).
- `otlp_export`: lets domain users add [OpenTelemetry destinations](../guides/log-push.md#opentelemetry-logs). It also needs `domain_user_log_push`. When turned off, OTLP destinations are kept and stop within a minute.
- `max_destinations`: bounds the worker time spent each minute across all domains.
- `batch_rows` and `max_batches_per_run`: one delivery carries at most this many rows, and a destination that is behind sends at most this many deliveries a minute, so it catches up over several minutes.
- `ingest_margin_seconds`: each run leaves this many seconds for rows still on their way into ClickHouse. A larger margin delays every delivery by as much.
- `late_lookback_minutes`: a row that reaches ClickHouse after a destination passed it is still sent when it is at most this much older than the destination's position. Older ones are counted as missed on the destination. See [Log push](../guides/log-push.md#rows-that-arrive-late).
- `failure_notify_after`: a destination that fails this many deliveries in a row sends one "log push failing" notification.

## Revision history

| Field | Default | Allowed |
| --- | --- | --- |
| `retention_days` | 1 | 1–365 |
| `minimum_revisions_per_domain` | 10 | 2–100 |

CDNFoundry keeps every validated edge revision from the last `retention_days`
days. It also always keeps the newest `minimum_revisions_per_domain` revisions of
each domain as rollback points. Revision numbers keep rising and are never reused.

## Account limits

These caps stop one user or one domain from loading the whole platform. They
apply in the panels, the API, bulk changes, presets, and imports alike. A
change that would go past a cap is refused: the panel shows the reason on the
form, and the API answers `409` with the code `account_limit_reached`,
`details.limit` (the field name below) and `details.maximum`. Lowering a cap
removes nothing: a domain already above it keeps its items and can still change
or delete them, but cannot add more.

| Field | Default | Allowed | What it counts |
| --- | --- | --- | --- |
| `domains_per_user` | 100 | 1–100,000 | Domains a domain user holds, claims included. Administrators are not limited |
| `pending_domains_per_user` | 20 | 1–1,000 | Claims of one domain user still waiting for nameserver verification |
| `dns_records_per_domain` | 10,000 | 1–10,000 | DNS records in one domain |
| `proxied_records_per_domain` | 1,000 | 1–10,000 | Proxied DNS records in one domain |
| `security_rules_per_domain` | 1,000 | 1–1,000 | Firewall rules in one domain |
| `domain_requests_per_second` | 1,000 | 1,000–100,000 | The highest value a domain with the **Advanced** security profile may set for **Requests per second for the domain**: the requests one cell serves for it each second. Raising it changes no domain by itself. See [Security profiles](limits.md#security-profiles) |
| `request_rules_per_type` | 50 | 1–50 | Redirects, URL rewrites, header rules, or cache rules in one domain, per type |
| `domain_changes_per_minute` | 120 | 1–5,000 | API write requests to one domain each minute, across every user and token. Over the limit the API answers `429` with `Retry-After`. Reads and administrators are not counted |

## Account protection

API group `protection`. What each does: [Account protection](../guides/account-protection.md).

| Field | Label | Default | Allowed |
| --- | --- | --- | --- |
| `require_two_factor` | Require two-factor sign-in for administrators | `false` | `true` or `false`. Refused while you have no second factor |
| `confirm_dangerous_actions` | Ask again before dangerous actions | `false` | `true` or `false` |
| `confirmation_minutes` | A confirmation lasts (minutes) | `10` | 1 to 60 |
| `tokens_run_dangerous_actions` | API tokens may run dangerous actions | `true` | `true` or `false` |
| `backup_protection_days` | Backup protection (days) | `0` | 0 to 3650. 0 protects nothing |
| `export_audit_entries` | Copy audit entries to the operational logs | on in a new installation; an upgrade keeps your choice | `true` or `false` |

## API rate limits

Each limit applies per identity, counted over one minute unless the name says
`per_hour`. A user or API token is one identity. `login_per_minute` counts per
source IP address and account name. `edge_registrations_per_hour` counts per
source IP address.

| Field | Default per identity | Allowed |
| --- | --- | --- |
| `login_per_minute` | 10 | 1–1,000 |
| `account_reads_per_minute` | 600 | 1–10,000 |
| `account_mutations_per_minute` | 240 | 1–5,000 |
| `bulk_per_minute` | 12 | 1–1,000 |
| `origin_tests_per_minute` | 20 | 1–1,000 |
| `edge_registrations_per_hour` | 10 | 1–1,000 |
| `edge_agent_per_minute` | 600 | 1–10,000 |

## Edge runtime

| Field | Default | Allowed |
| --- | --- | --- |
| `heartbeat_fresh_seconds` | 45 | 10–300 |
| `placement_drain_seconds` | 300 | 30–86,400 |
| `promotion_quorum_percent` | 100 | 1–100 |
| `promotion_grace_seconds` | 120 | 30–3,600 |
| `publish_placement` | Off | On or off |
| `acknowledge_by_sequence` | Off | On or off |
| `probe_min_vantage_points` | 2 | 2–20 |
| `probe_result_max_age_seconds` | 180 | 30–3,600 |
| `max_domain_artifact_bytes` | 2,097,152 | 65,536–16,777,216 |

- `heartbeat_fresh_seconds`: how old an edge's last heartbeat may be before the panel, the metrics and the alerts call it stale. A stale edge gets no new origin tests or nameserver checks. It is **not** taken out of DNS for silence alone: see [How a PoP leaves DNS](../operations/health-probes.md).
- `placement_drain_seconds`: the minimum overlap after a new placement is active before the old one may drain.
- `promotion_quorum_percent`: the share of healthy PoPs that must acknowledge a placement before it is promoted. At least one must always acknowledge.
- `promotion_grace_seconds`: a PoP that has not acknowledged after this long in deploying counts as lagging. It stops counting toward the quorum and catches up on its own.
- `publish_placement`: **Publish placement to the change log**. Writes where each domain is placed, and each host's country and cells, as [change log objects](../architecture/change-log.md#placement-in-the-log). Turn it on only after every edge agent runs this release: an older agent skips objects it does not know.
- `acknowledge_by_sequence`: **Acknowledge by change log sequence**. Counts a host as having a domain revision when its cells serve the change log up to that revision and it withheld nothing that could affect the domain. It needs `publish_placement`. A host that does not apply the log is still judged by its artifact.
- `probe_min_vantage_points`: how many other PoPs must report on a PoP before failed probes can withdraw it from DNS. A fleet with fewer never withdraws a PoP on probes.
- `probe_result_max_age_seconds`: a probe result older than this no longer counts.
- `max_domain_artifact_bytes`: the hard size limit for one per-domain edge artifact before signing.

Existing rows may still contain the older telemetry quorum, maximum-age, and
future-skew values. Current workers ignore those three stored fields. Updates
keep them for mixed-version compatibility, and the API does not accept them as
new input. Other unknown stored fields still fail validation.

## Change log

| Field | Default | Allowed |
| --- | --- | --- |
| `recompile_chunk_domains` | 1,000 | 500–2,000 |
| `snapshots_enabled` | Off | On or off |
| `retention_enabled` | Off | On or off |

- `recompile_chunk_domains`: how many domains one job compiles and writes to the [change log](../architecture/change-log.md) in one batch when the record format changes. A larger chunk finishes sooner and holds the log writer longer. A smaller chunk spreads the work over more workers. A change applies to the next recompile plan, not to one in flight. Saving it changes no runtime state.
- `snapshots_enabled`: **Write full snapshots**. Every 6 hours, and after many changes, writes a signed [full snapshot](../architecture/change-log.md#full-snapshots) that a new or far-behind host starts from.
- `retention_enabled`: **Remove old change log entries**. Keeps the last 3 revisions of each object and [removes older history](../architecture/change-log.md#retention) that no reader needs. It does nothing unless snapshots are on. Turn it on only after every edge agent and hub runs a release that loads snapshots.

## Purge log

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | false | true or false |
| `entries_per_response` | 1,000 | 100–5,000 |

- `enabled`: **Deliver purges on the log**. Edges whose agent has `EDGE_PURGE_MARKERS` on read purges from the signed [purge log](../architecture/change-log.md#the-purge-log) and get no task. Every other edge keeps receiving tasks. Turning it off returns every edge to tasks.
- `entries_per_response`: **Purges per response**. The most purges one response holds. An agent asks for at most 1,000 at a time, so a higher value has no effect on the shipped agent.

## Origin safety

| Field | Default | Allowed |
| --- | --- | --- |
| `private_origin_allowlist` | empty | up to 128 private IPv4/IPv6 CIDRs |
| `blocked_origin_networks` | empty | up to 128 IPv4/IPv6 CIDRs |
| `blocked_origin_addresses` | empty | up to 128 IPv4/IPv6 addresses |

Both the control plane and the edge agent apply these lists after DNS
resolution. The allowlist cannot override the rejection of unspecified,
loopback, link-local, metadata, multicast, reserved, platform, edge-service, or
proxy-loop destinations. The blocked lists add to the built-in rules.

## Proxy defaults

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | true | boolean |
| `redirect_https` | on in a new installation; an upgrade keeps your choice | boolean |
| `http_versions` | `1.1`, `2` | one or both |
| `retry_count` | 0 | 0–2 |
| `diagnostic_response_headers` | false | boolean |
| `localized_error_pages` | false | boolean |

`enabled`, `redirect_https`, `http_versions`, and `retry_count` are copied into the
edge snapshot only when a domain has no explicit value of its own. `retry_count`
applies to failed idempotent origin connections. `redirect_https` answers a plain HTTP request with a 308 to the same
address over HTTPS. A hostname without a valid certificate keeps answering over HTTP, so a new domain works while its
certificate is being issued.

`diagnostic_response_headers` is the platform default for diagnostic headers. A
domain chooses **Inherit** (the default), **On** or **Off** in its Proxy defaults,
and **Send public response headers** in the Public response headers group is
the master switch: turning it off suppresses public and diagnostic headers for every domain. The result is one decision per domain, carried
in the signed snapshot. When it is on, the response carries `cdnf-diag-origin-status`
(the HTTP status the origin returned); when it is off, that header is suppressed.
The `Server` header stays suppressed in both cases. The origin role, its transitions, errors and the security reason
are never sent in a header: they stay in the authenticated interfaces and the edge
log. A new domain inherits, and an existing platform value that was on stays on as
the default. A rollback restores the domain's previous choice. Changing a value
queues a global edge reconciliation, so it reaches every edge as one signed revision.
The `Server` header never shows a version, whatever the setting.

`localized_error_pages` is the platform default for the language of the pages the edge writes itself, such as `403`, and of the
browser check. When it is on, a visitor reads them in the language of their country. When it is off, they are in English. A domain
chooses **Inherit the platform default** (the default), **English**, or **Language of the visitor's country** in its Proxy defaults. See
[Show the pages in the language of a country](../guides/proxy-and-origins.md#show-the-pages-in-the-language-of-a-country).

## Active origin monitoring

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | on in a new installation; an upgrade keeps your choice | boolean |
| `minimum_interval_seconds` | 60 | 30–3600 |
| `max_representatives` | 3 | 1–5 |
| `manual_tests_when_off` | on in a new installation; an upgrade keeps your choice | boolean |
| `domain_probes_per_minute` | 300 | 1–10,000 |
| `account_probes_per_minute` | 300 | 1–100,000 |
| `worker_slot_seconds_per_minute` | 240 | 10–3,600 |

Active monitoring is the scheduled health check of a proxied origin. It is on in a new installation, and an
origin is checked only when its record has a health check. An upgrade keeps your choice. An administrator can turn it off
at any time.

`enabled` is a platform switch that overrides every domain and origin setting. When it is off, no check is
scheduled, every queued or running check is stopped in the same transaction, no probe leaves an edge, and each
origin shows its active signal as **Health check disabled**. A domain's own switch works only while the platform
allows it. Passive failure detection and runtime failover are not affected: an unhealthy passive report is still
shown, and traffic still fails over.

A manual origin test is refused while monitoring is off unless `manual_tests_when_off` is on. `minimum_interval_seconds`
is a floor: an origin that asks for a shorter interval is checked at the floor. `max_representatives` and
`domain_probes_per_minute` bound the checks of one origin and of one domain. Independently of the settings, one destination (an address and a port) receives at most 8 probes a minute, confirmations included, however many domains or records point at it, and a manual test of an origin is refused for 30 seconds after the last one.

`account_probes_per_minute` bounds the probes of all the domains one account is assigned to, so adding domains adds no probe capacity. `worker_slot_seconds_per_minute` is the probe time one edge worker may be given in a minute: a probe is charged its measured time (at least half a second), and a failing or unanswered probe is charged the full 5-second timeout, so the default 240 allows 48 dead origins a minute. A worker over its budget is skipped and another worker of the same reachability group takes the probe. Probes that test the same thing (same address and port, host header, SNI, scheme, TLS policy and health path, from the same reachability groups) are one probe: a scheduled check that finds a result no older than the minimum interval copies its facts (reachable or not, from which groups, how fast) to its own record instead of probing again, and it does not copy which edge probed. A manual test is never merged. The agent runs a probe task once: a task id it already ran is answered as replayed, without contacting the origin.

## Verified crawlers

Recognizes real search and AI crawlers by their address. See [Verified crawlers](../guides/security.md#verified-crawlers).

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | on in a new installation, off after an upgrade that adds it | `true` or `false` |
| `stale_after_days` | 7 | 1–30 |

With `enabled` on, the platform downloads the operators' address lists at once and then every six hours, on the
`bulk_maintenance` queue. The control node needs outbound HTTPS to `www.bing.com`, `search.developer.apple.com`,
`duckduckgo.com`, `openai.com`, and `www.perplexity.ai`. Edges fetch the data set within about a minute. With `enabled` off,
nothing is downloaded, edges drop the data set, and a domain's choice has no effect.

`stale_after_days` is how long a list that could not be read again may still mark a false crawler. A stale list still verifies
real crawlers, and never blocks anyone by being old.

The group shows **Address lists** while the feature is on: each crawler, its number of networks, when its list was read,
**(stale)**, and why the last try was refused. A refused file keeps the list held. The same facts are at `GET /api/admin/crawlers`,
and `POST /api/admin/crawlers/refresh` queues a download now.

If a list really did become much smaller or larger, check it at the operator, then accept it with
`cdnf:crawlers:refresh --accept-size-change=<crawler>`, such as `--accept-size-change=bingbot`.

## Virtual patches

Narrow rules against known vulnerabilities. See [Virtual patches](../guides/security.md#virtual-patches).

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | on in a new installation, off after an upgrade that adds it | `true` or `false` |

With `enabled` off, no patch runs on any domain, whatever the domain chose. A change sends new configuration to the edges. The
domain's choice is kept and applies again when you turn the switch on.

## Origin pools (LB)

API group `load_balancing`. LB stands for load balancer.

Offers [origin pools](../guides/proxy-and-origins.md#origin-pools) to domains.

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | on in a new installation, off after an upgrade that adds it | `true` or `false` |

With `enabled` off, no pool can be created or assigned, edges receive no pools, and
every hostname uses its own origin. Pools and choices are kept. Changing the field
starts one platform-wide edge reconcile. Upgrade the edges first: an edge without
this release keeps using the hostname's own origin.

## Public response headers

| Field | Default | Allowed |
| --- | --- | --- |
| `enabled` | true | boolean |
| `prefix` | `cdnf-` | lowercase words joined by hyphens, ending in a hyphen, at most 24 characters |
| `show_pop_location` | on in a new installation; an upgrade keeps your choice | boolean; send the serving PoP country code |

With the default prefix a proxied response carries up to four short headers:

| Header | Value |
| --- | --- |
| `cdnf-ray` | The reference of this request: 32 hexadecimal characters, new for every response (a cache hit included) and equal to the `request_id` stored in the edge log. Quote it to find the request. |
| `cdnf-cache-status` | The cache decision: `HIT`, `MISS`, `EXPIRED`, `STALE`, `REVALIDATED`, `UPDATING` or `BYPASS`. Not sent on a response the edge itself refuses. |
| `cdnf-pop` | The serving PoP country code, such as `DE`, when `show_pop_location` is enabled. Each PoP uses its own configured country; no private infrastructure name is sent. |
| `cdnf-mitigated` | `1`, only on a response the edge itself refused. It names no rule and no reason. |

No address, host name, cell, version, revision, rule detail or credential appears
in any of them. The edge removes every header under the prefix that an
origin or a response rule supplies, so a visitor cannot be shown a forged value,
and a response rule cannot name a header under the prefix. From a request it removes the
headers of the table and `cdnf-diag-origin-status`, so an origin never receives a value that a client invented. This holds while the
headers are switched off as well. The prefix must not start a name that HTTP, a
cache, a browser policy, authentication, cookies or the platform own (`x-`,
`content-`, `cache-`, `set-`, `sec-` and similar), and the internal control
namespace is fixed and cannot be chosen.

Changing a field queues a global edge reconciliation and reaches every cell in one
signed revision, without a restart. A cell that still runs a snapshot without these
fields sends no public header and removes nothing, so during a rolling change the
old behavior stays until the cell receives the new revision. The earlier
`X-CDNF-Cache`, `X-CDNF-Origin`, `X-CDNF-Origin-Transition`, `X-CDNF-Error` and
`X-CDNF-Security-Reason` response headers are gone from every response of a cell that
runs the new snapshot: read `cdnf-cache-status`, and use the operations and request
views for the origin role and errors.

## API examples

A `PATCH` of `edge_runtime`, `origin_safety`, `proxy_defaults`, or `public_headers` returns
`202 Accepted` with an operation ID you can follow. Send a new `Idempotency-Key` for each change.

Read all groups:

```sh
curl --fail \
  --header "Authorization: Bearer ${CDNF_TOKEN}" \
  https://control.example.com/api/admin/system/settings
```

Update one group:

```sh
curl --fail --request PATCH \
  --header "Authorization: Bearer ${CDNF_TOKEN}" \
  --header "Idempotency-Key: 8d90bd25-afcb-40df-89e1-61087b85ca91" \
  --header "Content-Type: application/json" \
  --data '{"values":{"heartbeat_fresh_seconds":45}}' \
  https://control.example.com/api/admin/system/settings/edge_runtime
```

The header-controls migration preserves an existing disabled or forced-off policy
by disabling the master switch. It retires the fleet-wide text label and leaves
location visibility off. When proxied records exist, migration queues a bounded
global reconciliation after commit. Subsequent changes through the admin panel
or API also queue signed artifacts; do not edit runtime files. Changing
a PoP country also queues a bounded reconciliation of its assigned domains.
