<?php

use App\Rules\PublicHeaderPrefix;

return [
    // What a change replaced is kept so an administrator can return to it: this many per object, for this long.
    'earlier_values' => ['per_object' => 20, 'days' => 90],

    'groups' => [
        'display' => [
            'label' => 'Display',
            'description' => 'Shared date and time presentation for administrator and domain-user panels. Stored timestamps and API values remain UTC.',
            'fields' => [
                'timezone' => ['type' => 'timezone', 'label' => 'Display timezone', 'default' => 'UTC', 'description' => 'One IANA timezone for all panel dates, charts and date/time inputs.', 'rules' => ['required', 'string', 'timezone:all']],
            ],
        ],
        'operations' => [
            'label' => 'Operations and recovery',
            'description' => 'Bounded retention and freshness thresholds used by health checks, alerts, and recovery policy.',
            'fields' => [
                'audit_retention_days' => ['type' => 'integer', 'label' => 'Audit retention (days)', 'default' => 365, 'description' => 'Delete audit events older than this period in bounded daily batches.', 'rules' => ['required', 'integer', 'between:30,3650']],
                'security_event_retention_days' => ['type' => 'integer', 'label' => 'Security event retention (days)', 'default' => 30, 'description' => 'Delete edge-reported security events older than this period in bounded daily batches. Events are kept once per domain, edge, reason, and hour.', 'rules' => ['required', 'integer', 'between:7,365']],
                'operation_retention_days' => ['type' => 'integer', 'label' => 'Finished operation retention (days)', 'default' => 90, 'description' => 'Delete finished operations older than this period in bounded daily batches. Pending and running operations are kept until they are closed as failed after 3 days. Failed operations are deleted 14 days after they finish, acknowledged or not.', 'rules' => ['required', 'integer', 'between:7,3650']],
                'usage_hourly_retention_days' => ['type' => 'integer', 'label' => 'Hourly usage retention (days)', 'default' => 35, 'description' => 'Usage kept per hour is summed into one row per day after this period. The totals do not change.', 'rules' => ['required', 'integer', 'between:8,380']],
                'usage_daily_retention_days' => ['type' => 'integer', 'label' => 'Daily usage retention (days)', 'default' => 365, 'description' => 'Usage kept per day is summed into one row per month after this period. Monthly rows are kept for good.', 'rules' => ['required', 'integer', 'between:90,3650']],
                'edge_task_retention_days' => ['type' => 'integer', 'label' => 'Finished edge task retention (days)', 'default' => 30, 'description' => 'Delete succeeded and failed edge tasks older than this period in bounded daily batches.', 'rules' => ['required', 'integer', 'between:7,365']],
                'cache_purge_retention_days' => ['type' => 'integer', 'label' => 'Finished cache purge retention (days)', 'default' => 90, 'description' => 'Delete finished cache purges, with their URL lists and edge tasks, older than this period in bounded daily batches.', 'rules' => ['required', 'integer', 'between:7,730']],
                'tls_order_retention_days' => ['type' => 'integer', 'label' => 'Finished certificate order retention (days)', 'default' => 180, 'description' => 'Delete finished certificate orders and their challenges older than this period. The newest order of each domain is always kept.', 'rules' => ['required', 'integer', 'between:30,1095']],
                'scheduler_stale_seconds' => ['type' => 'integer', 'label' => 'Scheduler stale threshold (seconds)', 'default' => 180, 'description' => 'Mark scheduler health degraded when its durable heartbeat is older than this threshold.', 'rules' => ['required', 'integer', 'between:60,3600']],
                'clock_drift_warning_seconds' => ['type' => 'integer', 'label' => 'Clock drift warning (seconds)', 'default' => 5, 'description' => 'Maximum accepted host clock offset for external monitoring and qualification.', 'rules' => ['required', 'integer', 'between:1,300']],
                'failed_operations_window_minutes' => ['type' => 'integer', 'label' => 'Failed operations window (minutes)', 'default' => 60, 'description' => 'Failed operations count toward the failed-operations alert and dashboards for this long after they fail, then the alert resolves.', 'rules' => ['required', 'integer', 'between:5,1440']],
                'backup_stale_hours' => ['type' => 'integer', 'label' => 'Backup stale threshold (hours)', 'default' => 26, 'description' => 'Maximum age of the most recent verified encrypted off-host control database backup.', 'rules' => ['required', 'integer', 'between:1,168']],
            ],
        ],
        'telemetry' => [
            'label' => 'Telemetry retention and privacy',
            'description' => 'Bounded raw telemetry, aggregate retention, finalization delay, and client-address masking.',
            'fields' => [
                'raw_retention_days' => ['type' => 'integer', 'label' => 'Raw retention (days)', 'default' => 7, 'description' => 'Maximum time raw request and DNS events remain queryable.', 'rules' => ['required', 'integer', 'between:1,30']],
                'hourly_retention_days' => ['type' => 'integer', 'label' => 'Hourly retention (days)', 'default' => 400, 'description' => 'Retention for hourly operational aggregates.', 'rules' => ['required', 'integer', 'between:30,730']],
                'daily_retention_days' => ['type' => 'integer', 'label' => 'Daily retention (days)', 'default' => 1095, 'description' => 'Retention for compact daily aggregates.', 'rules' => ['required', 'integer', 'between:365,3650']],
                'one_minute_retention_hours' => ['type' => 'integer', 'label' => '1-minute rollup retention (hours)', 'default' => 48, 'description' => 'Retention for the 1-minute rollup that serves live and NOC panels.', 'rules' => ['required', 'integer', 'between:12,168']],
                'prometheus_retention_days' => ['type' => 'integer', 'label' => 'Prometheus retention (days)', 'default' => 30, 'description' => 'Retention of Prometheus metrics. Recording rules keep long-range queries fast.', 'rules' => ['required', 'integer', 'between:7,365']],
                'loki_retention_days' => ['type' => 'integer', 'label' => 'Loki retention (days)', 'default' => 14, 'description' => 'Retention of operational logs in Loki.', 'rules' => ['required', 'integer', 'between:1,90']],
                'disk_minimum_free_percent' => ['type' => 'integer', 'label' => 'Minimum free disk space (percent)', 'default' => 15, 'description' => 'When free space on the ClickHouse disk falls under this share, the oldest telemetry partitions are dropped until it is 5 points higher. Today\'s raw events and the current and previous month of every rollup are kept.', 'rules' => ['required', 'integer', 'between:5,50']],
                'finalization_delay_minutes' => ['type' => 'integer', 'label' => 'Finalization delay (minutes)', 'default' => 15, 'description' => 'Intervals newer than this delay are labelled provisional.', 'rules' => ['required', 'integer', 'between:5,1440']],
                'ipv4_mask_bits' => ['type' => 'integer', 'label' => 'IPv4 display mask', 'default' => 24, 'description' => 'Prefix retained in normal views and exports.', 'rules' => ['required', 'integer', 'between:8,32']],
                'ipv6_mask_bits' => ['type' => 'integer', 'label' => 'IPv6 display mask', 'default' => 48, 'description' => 'Prefix retained in normal views and exports.', 'rules' => ['required', 'integer', 'between:16,64']],
                'mmdb_stale_hours' => ['type' => 'integer', 'label' => 'GeoIP database stale threshold (hours)', 'default' => 48, 'description' => 'Health reports the GeoIP database as stale when the last successful check by the updater is older than this. The nodes refresh it on their own schedule.', 'rules' => ['required', 'integer', 'between:1,720']],
            ],
        ],
        'certificates' => [
            'label' => 'Certificates',
            'description' => 'Managed certificate issuance and renewal. A change applies to the next order, renewal run or health check; certificates already issued are kept.',
            'fields' => [
                'acme_contact_email' => ['type' => 'email', 'label' => 'Certificate authority contact email', 'default' => '', 'description' => 'Contact address of the certificate authority account. Managed issuance stays off while it is empty.', 'rules' => ['nullable', 'email:rfc', 'max:254']],
                'acme_order_budget_per_hour' => ['type' => 'integer', 'label' => 'New orders per hour', 'default' => 20, 'description' => 'Ceiling on new certificate orders per hour for each authority account, shared by all workers.', 'rules' => ['required', 'integer', 'between:1,300']],
                'acme_renew_before_days' => ['type' => 'integer', 'label' => 'Renew before expiry (days)', 'default' => 30, 'description' => 'Hourly maintenance renews a managed certificate inside this window.', 'rules' => ['required', 'integer', 'between:7,60']],
                'acme_challenge_lifetime_minutes' => ['type' => 'integer', 'label' => 'Challenge lifetime (minutes)', 'default' => 30, 'description' => 'How long a published DNS challenge record stays before it expires.', 'rules' => ['required', 'integer', 'between:5,240']],
                'acme_dns_ttl' => ['type' => 'integer', 'label' => 'Challenge record TTL (seconds)', 'default' => 30, 'description' => 'TTL of the temporary DNS challenge records.', 'rules' => ['required', 'integer', 'between:1,300']],
                'acme_initial_jitter_seconds' => ['type' => 'integer', 'label' => 'First order spread (seconds)', 'default' => 300, 'description' => 'A certificate order starts at once while fewer than 5 orders wait to start. With more, each new one starts after a random delay up to this long, so a bulk onboarding does not order everything in one moment.', 'rules' => ['required', 'integer', 'between:0,3600']],
                'tls_expiry_alert_days' => ['type' => 'integer', 'label' => 'Expiry warning (days)', 'default' => 14, 'description' => 'Active certificates that expire inside this window raise the expiring-certificates warning and alert.', 'rules' => ['required', 'integer', 'between:1,60']],
                'acme_authorities' => ['type' => 'choice_list', 'label' => 'Certificate authorities', 'default' => ['primary'], 'description' => 'Authorities that may issue managed certificates, tried in the order primary, ZeroSSL, Google Trust Services. When one fails or its order budget is spent, the next one issues. ZeroSSL and Google Trust Services need an external account binding in the control plane environment; one without it is skipped.', 'rules' => ['required', 'array', 'min:1', 'max:3'], 'options' => ['primary' => 'Primary (the configured ACME directory, Let\'s Encrypt by default)', 'zerossl' => 'ZeroSSL', 'google' => 'Google Trust Services']],
                'acme_accounts_per_authority' => ['type' => 'integer', 'label' => 'Accounts per authority', 'default' => 1, 'description' => 'Each authority counts orders per account, so more accounts raise the hourly total. Domains are spread over the accounts by a stable hash.', 'rules' => ['required', 'integer', 'between:1,10']],
                'acme_ari_enabled' => ['type' => 'boolean', 'label' => 'Use ACME renewal information', 'default' => true, 'description' => 'Ask the authority when to renew each certificate (RFC 9773) and renew inside the window it suggests. An authority that offers none uses the renewal window below.', 'rules' => ['required', 'boolean']],
                'acme_renewal_window_days' => ['type' => 'integer', 'label' => 'Renewal spread window (days)', 'default' => 0, 'description' => 'Renewals start when a certificate is the renew-before number of days from expiry and are spread over this many days after that. The spread is capped so no certificate waits closer than 7 days to expiry. 0 renews every certificate as soon as it enters the renew-before window.', 'rules' => ['required', 'integer', 'between:0,23']],
                'tls_shared_key_sealing' => ['type' => 'boolean', 'label' => 'Seal certificate keys once per certificate', 'default' => false, 'description' => 'Seal each private key once to a rotated key that every enrolled host can open, instead of once per host. Hosts that predate the feature keep receiving per-host envelopes. Revoking or removing a host rotates the key.', 'rules' => ['required', 'boolean']],
                'tls_key_epoch_rotation_days' => ['type' => 'integer', 'label' => 'Shared key rotation (days)', 'default' => 30, 'description' => 'How often the shared sealing key is replaced while sealing is on. Certificates move to the new key the next time a host fetches them.', 'rules' => ['required', 'integer', 'between:1,365']],
            ],
        ],
        'observability' => [
            'label' => 'Observability links',
            'description' => 'Optional administrator-facing links to external observability tools. These links never participate in serving traffic.',
            'fields' => [
                'grafana_explore_url' => [
                    'type' => 'url',
                    'label' => 'Grafana Explore URL',
                    'default' => null,
                    'description' => 'Optional absolute HTTP or HTTPS Grafana Explore address used by the Live Logs navigation item. Leave empty to use GRAFANA_EXPLORE_URL when configured.',
                    'rules' => ['nullable', 'string', 'url:http,https', 'max:2048'],
                ],
            ],
        ],
        'domain_monitoring' => [
            'label' => 'Domain monitoring',
            'description' => 'Scheduled nameserver re-verification and registration expiry checks. Both run in small bounded batches.',
            'fields' => [
                'nameserver_enforcement' => [
                    'type' => 'boolean', 'label' => 'Un-verify domains whose nameservers changed', 'default' => true,
                    'description' => 'When off, changes are only recorded in the audit log and the domain stays active.',
                    'rules' => ['required', 'boolean'],
                ],
                'active_check_hours' => [
                    'type' => 'integer', 'label' => 'Active domain check interval (hours)', 'default' => 12,
                    'description' => 'How often each active domain nameserver delegation is re-checked.',
                    'rules' => ['required', 'integer', 'between:1,24'],
                ],
                'mismatch_confirmations' => [
                    'type' => 'integer', 'label' => 'Confirmed mismatches before un-verifying', 'default' => 3,
                    'description' => 'Consecutive checks that must show a different delegation. A lookup failure never counts.',
                    'rules' => ['required', 'integer', 'between:1,10'],
                ],
                'confirmation_spacing_minutes' => [
                    'type' => 'integer', 'label' => 'Spacing between confirmations (minutes)', 'default' => 60,
                    'description' => 'Time between the checks that confirm a changed delegation.',
                    'rules' => ['required', 'integer', 'between:5,720'],
                ],
                'registration_check_days' => [
                    'type' => 'integer', 'label' => 'Registration expiry check interval (days)', 'default' => 7,
                    'description' => 'How often each domain registration expiry is looked up. Domains close to expiry are checked daily.',
                    'rules' => ['required', 'integer', 'between:1,30'],
                ],
                'registration_warning_days' => [
                    'type' => 'integer', 'label' => 'Registration expiry warning (days)', 'default' => 30,
                    'description' => 'Panels highlight a registration that expires within this many days, and users are reminded.',
                    'rules' => ['required', 'integer', 'between:1,90'],
                ],
            ],
        ],
        'dns_lifecycle' => [
            'label' => 'DNS lifecycle',
            'description' => 'Retention windows for disabled domains and released domain names.',
            'fields' => [
                'deprovision_delay_days' => [
                    'type' => 'integer', 'label' => 'Deprovision delay (days)', 'default' => 7,
                    'description' => 'Days a disabled domain continues serving its last valid DNS and edge state before asynchronous removal begins.',
                    'rules' => ['required', 'integer', 'between:1,365'],
                ],
                'domain_reclaim_cooldown_days' => [
                    'type' => 'integer', 'label' => 'Domain reclaim cooldown (days)', 'default' => 7,
                    'description' => 'Days a fully deprovisioned domain name remains reserved before another account can claim it.',
                    'rules' => ['required', 'integer', 'between:1,365'],
                ],
            ],
        ],
        'revision_history' => [
            'label' => 'Configuration history',
            'description' => 'Bounded retention for derived edge snapshots and artifacts. Revision numbers remain monotonic and are never reused.',
            'fields' => [
                'retention_days' => [
                    'type' => 'integer', 'label' => 'Revision retention (days)', 'default' => 1,
                    'description' => 'Keep every validated edge revision created within this many days.',
                    'rules' => ['required', 'integer', 'between:1,365'],
                ],
                'minimum_revisions_per_domain' => [
                    'type' => 'integer', 'label' => 'Minimum revisions per domain', 'default' => 10,
                    'description' => 'Always keep at least this many recent rollback points per domain, even after the time window expires.',
                    'rules' => ['required', 'integer', 'between:2,100'],
                ],
            ],
        ],
        'notifications' => [
            'label' => 'Notifications',
            'description' => 'Delivery limits for Telegram, Discord, Slack, and webhook notifications sent by the notifier. Administrator channels always work; this group governs domain-user channels and bounds.',
            'fields' => [
                'domain_user_channels' => ['type' => 'boolean', 'label' => 'Domain users can add notification channels', 'default' => true, 'description' => 'When on, a domain user adds Telegram, Discord, or Slack channels and receives events for assigned domains only. When off, existing user channels stop sending and are kept.', 'rules' => ['required', 'boolean']],
                'max_channels_per_user' => ['type' => 'integer', 'label' => 'Channels per user', 'default' => 5, 'description' => 'Maximum notification channels one domain user may keep.', 'rules' => ['required', 'integer', 'between:1,20']],
                'max_platform_channels' => ['type' => 'integer', 'label' => 'Platform channels', 'default' => 20, 'description' => 'Maximum administrator channels for the whole platform.', 'rules' => ['required', 'integer', 'between:1,100']],
                'channel_messages_per_minute' => ['type' => 'integer', 'label' => 'Messages per channel per minute', 'default' => 6, 'description' => 'Further events inside the minute are merged into one digest message sent when the minute ends.', 'rules' => ['required', 'integer', 'between:1,60']],
                'pause_after_failures' => ['type' => 'integer', 'label' => 'Pause after consecutive failures', 'default' => 10, 'description' => 'A channel whose deliveries fail this many times in a row is paused and its owner sees why. Resume it after fixing the destination.', 'rules' => ['required', 'integer', 'between:3,100']],
                'origin_error_percent' => ['type' => 'integer', 'label' => 'Origin error threshold (percent)', 'default' => 20, 'description' => 'A domain whose requests failed at the origin at or above this share over five minutes sends one "origin errors" notification, then waits an hour.', 'rules' => ['required', 'integer', 'between:1,100']],
                'origin_error_min_requests' => ['type' => 'integer', 'label' => 'Origin error minimum requests', 'default' => 100, 'description' => 'A domain needs at least this many requests in the five minutes before its origin error share is judged.', 'rules' => ['required', 'integer', 'between:10,100000']],
                'server_error_percent' => ['type' => 'integer', 'label' => 'Server error threshold (percent)', 'default' => 10, 'description' => 'A domain whose 5xx responses reach this share of its requests over five minutes, and at least double their share over the hour before, sends one "server errors" notification. It does not repeat while the condition lasts.', 'rules' => ['required', 'integer', 'between:1,100']],
                'server_error_min_requests' => ['type' => 'integer', 'label' => 'Server error minimum requests', 'default' => 100, 'description' => 'A domain needs at least this many requests in the five minutes before its server error share is judged.', 'rules' => ['required', 'integer', 'between:10,100000']],
                'response_time_jump_percent' => ['type' => 'integer', 'label' => 'Response time jump (percent)', 'default' => 100, 'description' => 'A domain whose P95 response time over five minutes is this much higher than over the hour before, and at least the minimum below, sends one "response time" notification. It does not repeat while the condition lasts.', 'rules' => ['required', 'integer', 'between:20,1000']],
                'response_time_min_ms' => ['type' => 'integer', 'label' => 'Response time minimum (milliseconds)', 'default' => 500, 'description' => 'A P95 response time below this is never reported, however large the jump.', 'rules' => ['required', 'integer', 'between:50,60000']],
                'response_time_min_requests' => ['type' => 'integer', 'label' => 'Response time minimum requests', 'default' => 100, 'description' => 'A domain needs at least this many timed requests in the five minutes, and in the hour before, before its response time is judged.', 'rules' => ['required', 'integer', 'between:10,100000']],
            ],
        ],
        'request_logs' => [
            'label' => 'Request logs',
            'description' => 'Lets people read stored requests in the Request logs page, through the request log API, and as exported files. The logs are stored either way.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Request logs are available', 'default' => true, 'description' => 'When off, the Request logs page is hidden in both panels, the request log API and exports answer 403, and exports that are waiting fail. Stored events, log push and the other logs are not affected.', 'rules' => ['required', 'boolean']],
            ],
        ],
        'investigate' => [
            'label' => 'Investigate',
            'description' => 'One search for an address, network, AS number, domain, URL or request ID. It reads stored data and changes no traffic.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Investigate is available', 'default' => true, 'description' => 'When off, the Investigate page is hidden in both panels and its API answers 403.', 'rules' => ['required', 'boolean']],
                'searches_per_minute' => ['type' => 'integer', 'label' => 'Searches per user per minute', 'default' => 20, 'description' => 'Each search reads several parts of the stored events. A search over the limit answers 429.', 'rules' => ['required', 'integer', 'between:1,120']],
                'outside_lookups' => ['type' => 'boolean', 'label' => 'Outside domain lookups', 'default' => true, 'description' => 'When on, a user can ask for the registration, DNS and certificate details of a domain. The domain name is sent to DNS, to the registry of its ending and to crt.sh.', 'rules' => ['required', 'boolean']],
                'lookups_per_minute' => ['type' => 'integer', 'label' => 'Outside lookups per user per minute', 'default' => 5, 'description' => 'The platform as a whole runs at most 30 a minute, to stay polite to the outside services.', 'rules' => ['required', 'integer', 'between:1,30']],
            ],
        ],
        'internet' => [
            'label' => 'Internet Intelligence',
            'description' => 'Measures watched addresses from the edges, and shows how the Internet routes them and who holds them. It changes no traffic.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Internet Intelligence is available', 'default' => true, 'description' => 'When on, edges with an origin check worker measure the addresses an administrator watches or asks about. When off, its pages are hidden, its API answers 403 and nothing is measured. Stored results are kept until their age limit.', 'rules' => ['required', 'boolean']],
                'public_sources' => ['type' => 'boolean', 'label' => 'Read public routing and registry data', 'default' => true, 'description' => 'When on, the watched or searched address, network, AS number or domain is sent to RIPEstat, RouteViews, IANA and the registry that holds it. No key or account is used.', 'rules' => ['required', 'boolean']],
                'probes_per_target' => ['type' => 'integer', 'label' => 'Edges per target', 'default' => 3, 'description' => 'How many edges measure one target, chosen from different places. The same edges are kept, so results stay comparable. One edge alone can never confirm where a problem is.', 'rules' => ['required', 'integer', 'between:1,6']],
                'requests_per_minute' => ['type' => 'integer', 'label' => 'Lookups and measurements per administrator per minute', 'default' => 10, 'description' => 'A request over the limit answers 429.', 'rules' => ['required', 'integer', 'between:1,60']],
                'public_questions_per_day' => ['type' => 'integer', 'label' => 'Questions to public sources per day', 'default' => 500, 'description' => 'The whole platform together. Routing is read at most hourly, and less often when many targets share this number.', 'rules' => ['required', 'integer', 'between:50,1000']],
                'confirm_rounds' => ['type' => 'integer', 'label' => 'Rounds before an incident opens', 'default' => 2, 'description' => 'An edge must see the same problem this many times in a row. One observation never opens an incident.', 'rules' => ['required', 'integer', 'between:2,10']],
                'retention_days' => ['type' => 'integer', 'label' => 'History kept (days)', 'default' => 30, 'description' => 'Measurements, routing changes and recovered incidents older than this are deleted once a day.', 'rules' => ['required', 'integer', 'between:1,90']],
            ],
        ],
        'threat_lists' => [
            'label' => 'Public threat lists',
            'description' => 'Lists downloaded to this platform and compared locally, so no searched value or visitor address is sent to a list provider. They label results. A visitor is acted on only when actions are on here and a domain chose one.',
            'fields' => [
                'tor_exits' => ['type' => 'boolean', 'label' => 'Tor exit relays (Tor Project, CC0)', 'default' => true, 'description' => 'Downloaded from onionoo.torproject.org every 6 hours.', 'rules' => ['required', 'boolean']],
                'spamhaus_drop' => ['type' => 'boolean', 'label' => 'Spamhaus DROP (hijacked and criminal networks)', 'default' => false, 'description' => 'Downloaded from spamhaus.org once a day, under the DROP terms, with credit to The Spamhaus Project.', 'rules' => ['required', 'boolean']],
                'phishing_database' => ['type' => 'boolean', 'label' => 'Phishing.Database (phishing domains and links, MIT)', 'default' => false, 'description' => 'Downloaded from phish.co.za once a day, about 15 MB and 450,000 entries kept in the control database.', 'rules' => ['required', 'boolean']],
                'edge_actions' => ['type' => 'boolean', 'label' => 'Let domains act on listed networks', 'default' => false, 'description' => 'Sends the Spamhaus DROP networks to the edges, so each domain can choose to log, challenge or block visitors from them. When off, every such action stops within a few minutes.', 'rules' => ['required', 'boolean']],
                'stale_after_hours' => ['type' => 'integer', 'label' => 'List stale threshold (hours)', 'default' => 72, 'description' => 'A list whose last successful download is older than this is marked as old. It still labels results, and the edges stop acting on it, counted in whole days.', 'rules' => ['required', 'integer', 'between:12,720']],
            ],
        ],
        'log_push' => [
            'label' => 'Log push',
            'description' => 'Lets domain users send the logs of their own domains to an endpoint they control. Central platform logs are not affected.',
            'fields' => [
                'domain_user_log_push' => ['type' => 'boolean', 'label' => 'Domain users can push logs to their own endpoint', 'default' => true, 'description' => 'When off, every push stops within a minute and the destinations are kept.', 'rules' => ['required', 'boolean']],
                'otlp_export' => ['type' => 'boolean', 'label' => 'Domain users can add OpenTelemetry destinations', 'default' => true, 'description' => 'Allows OTLP over HTTPS as a destination type. Domain users also need the switch above. When off, OTLP destinations are kept and stop within a minute.', 'rules' => ['required', 'boolean']],
                'max_destinations_per_domain' => ['type' => 'integer', 'label' => 'Destinations per domain', 'default' => 2, 'description' => 'Maximum log push destinations one domain may have.', 'rules' => ['required', 'integer', 'between:1,5']],
                'max_destinations' => ['type' => 'integer', 'label' => 'Destinations on the platform', 'default' => 2000, 'description' => 'Maximum log push destinations across all domains. It bounds the worker time spent each minute.', 'rules' => ['required', 'integer', 'between:1,20000']],
                'batch_rows' => ['type' => 'integer', 'label' => 'Rows per batch', 'default' => 5000, 'description' => 'Maximum rows in one delivery. A batch is compressed before it is sent.', 'rules' => ['required', 'integer', 'between:100,50000']],
                'max_batches_per_run' => ['type' => 'integer', 'label' => 'Batches per destination per minute', 'default' => 5, 'description' => 'A destination that is behind catches up over several minutes instead of holding the worker.', 'rules' => ['required', 'integer', 'between:1,20']],
                'ingest_margin_seconds' => ['type' => 'integer', 'label' => 'Ingest margin', 'default' => 30, 'description' => 'Seconds each run leaves for rows still on their way into ClickHouse. A larger margin delays delivery by as much.', 'rules' => ['required', 'integer', 'between:5,600']],
                'late_lookback_minutes' => ['type' => 'integer', 'label' => 'Late row lookback', 'default' => 15, 'description' => 'How far behind a destination\'s position a row that reached ClickHouse late is still sent. Later rows are counted as missed on the destination.', 'rules' => ['required', 'integer', 'between:1,1440']],
                'failure_notify_after' => ['type' => 'integer', 'label' => 'Notify after failures', 'default' => 5, 'description' => 'A destination that fails this many deliveries in a row sends one "log push failing" notification.', 'rules' => ['required', 'integer', 'between:1,100']],
            ],
        ],
        'dns_records' => [
            'label' => 'DNS records',
            'description' => 'Which names a DNS record may have.',
            'fields' => [
                'wildcard_records' => ['type' => 'boolean', 'label' => 'Wildcard records', 'default' => true, 'description' => 'Allows names that start with *, such as *.example.com, which answer every name below that point that has no record of its own. A proxied wildcard serves one label only. Turning it off refuses new and changed wildcard records. Existing ones keep serving and can be deleted.', 'rules' => ['required', 'boolean']],
            ],
        ],
        'account_limits' => [
            'label' => 'Account limits',
            'description' => 'Caps that stop one user or one domain from loading the whole platform. Existing items above a lowered cap are kept; only new ones are refused.',
            'fields' => [
                'domains_per_user' => ['type' => 'integer', 'label' => 'Domains per user', 'default' => 100, 'description' => 'Most domains a domain user can hold, claims included. Administrators are not limited.', 'rules' => ['required', 'integer', 'between:1,100000']],
                'pending_domains_per_user' => ['type' => 'integer', 'label' => 'Unverified claims per user', 'default' => 20, 'description' => 'Most domain claims a domain user can have waiting for nameserver verification.', 'rules' => ['required', 'integer', 'between:1,1000']],
                'dns_records_per_domain' => ['type' => 'integer', 'label' => 'DNS records per domain', 'default' => 10000, 'description' => 'Most DNS records in one domain, from the panel, the API, bulk changes and zone imports.', 'rules' => ['required', 'integer', 'between:1,10000']],
                'proxied_records_per_domain' => ['type' => 'integer', 'label' => 'Proxied records per domain', 'default' => 1000, 'description' => 'Most proxied DNS records in one domain. Each proxied record is served by the edges.', 'rules' => ['required', 'integer', 'between:1,10000']],
                'security_rules_per_domain' => ['type' => 'integer', 'label' => 'Firewall rules per domain', 'default' => 1000, 'description' => 'Most firewall rules in one domain, from the panel, the API, presets and imports.', 'rules' => ['required', 'integer', 'between:1,1000']],
                'domain_requests_per_second' => ['type' => 'integer', 'label' => 'Requests per second per domain and cell', 'default' => 1000, 'description' => 'Highest value a domain with the Advanced security profile may set for the requests one cell serves for it each second. The other profiles keep their own value. Raise it for a busy site; a cell serves many domains, so a high value lets one domain use more of it.', 'rules' => ['required', 'integer', 'between:1000,100000']],
                'request_rules_per_type' => ['type' => 'integer', 'label' => 'Request rules per type', 'default' => 50, 'description' => 'Most redirects, URL rewrites, header rules or cache rules in one domain, counted per type.', 'rules' => ['required', 'integer', 'between:1,50']],
                'domain_changes_per_minute' => ['type' => 'integer', 'label' => 'API changes per domain per minute', 'default' => 120, 'description' => 'Most write requests to one domain through the API each minute, across every user and token. A request over the limit answers 429.', 'rules' => ['required', 'integer', 'between:1,5000']],
            ],
        ],
        'protection' => [
            'label' => 'Account protection',
            'description' => 'What a stolen password, session or API token may do to the platform. Everything here is off until an administrator turns it on.',
            'fields' => [
                'require_two_factor' => ['type' => 'boolean', 'label' => 'Require two-factor sign-in for administrators', 'default' => false, 'description' => 'When on, an administrator without two-factor sign-in must set it up before using the panel or the admin API from a browser session. Turning it on needs your own two-factor sign-in.', 'rules' => ['required', 'boolean']],
                'confirm_dangerous_actions' => ['type' => 'boolean', 'label' => 'Ask again before dangerous actions', 'default' => false, 'description' => 'When on, typed overrides, deleting a user, edge or backup, a new full-access token and changes to these settings need your password or code, entered within the last few minutes.', 'rules' => ['required', 'boolean']],
                'confirmation_minutes' => ['type' => 'integer', 'label' => 'A confirmation lasts (minutes)', 'default' => 10, 'description' => 'How long after entering the password or code a dangerous action runs without asking again.', 'rules' => ['required', 'integer', 'between:1,60']],
                'tokens_run_dangerous_actions' => ['type' => 'boolean', 'label' => 'API tokens may run dangerous actions', 'default' => true, 'description' => 'When off, no API token can run a dangerous action; an administrator does it in the panel.', 'rules' => ['required', 'boolean']],
                'backup_protection_days' => ['type' => 'integer', 'label' => 'Backup protection (days)', 'default' => 0, 'description' => 'A backup younger than this cannot be deleted from the panel or the API, and pruning keeps it. 0 protects nothing.', 'rules' => ['required', 'integer', 'between:0,3650']],
                'export_audit_entries' => ['type' => 'boolean', 'label' => 'Copy audit entries to the operational logs', 'default' => true, 'description' => 'Writes each audit entry, with its chain position and hash and without addresses or details, to the application log, so that the log path keeps a copy outside the control database.', 'rules' => ['required', 'boolean']],
            ],
        ],
        'rate_limits' => [
            'label' => 'API rate limits',
            'description' => 'Per-identity request limits that protect interactive and runtime API lanes.',
            'fields' => [
                'login_per_minute' => ['type' => 'integer', 'label' => 'Login attempts per minute', 'default' => 10, 'description' => 'Maximum login attempts per source IP and normalized account identifier each minute.', 'rules' => ['required', 'integer', 'between:1,1000']],
                'account_reads_per_minute' => ['type' => 'integer', 'label' => 'Account reads per minute', 'default' => 600, 'description' => 'Maximum authenticated read requests per user or token each minute.', 'rules' => ['required', 'integer', 'between:1,10000']],
                'account_mutations_per_minute' => ['type' => 'integer', 'label' => 'Account mutations per minute', 'default' => 240, 'description' => 'Maximum authenticated write requests per user or token each minute.', 'rules' => ['required', 'integer', 'between:1,5000']],
                'bulk_per_minute' => ['type' => 'integer', 'label' => 'Bulk requests per minute', 'default' => 12, 'description' => 'Maximum bulk imports or bulk mutation requests per user or token each minute.', 'rules' => ['required', 'integer', 'between:1,1000']],
                'origin_tests_per_minute' => ['type' => 'integer', 'label' => 'Origin tests per minute', 'default' => 20, 'description' => 'Maximum asynchronous origin connectivity tests per user or token each minute.', 'rules' => ['required', 'integer', 'between:1,1000']],
                'edge_registrations_per_hour' => ['type' => 'integer', 'label' => 'Edge registrations per hour', 'default' => 10, 'description' => 'Maximum edge enrollment attempts accepted from one source IP each hour.', 'rules' => ['required', 'integer', 'between:1,1000']],
                'edge_agent_per_minute' => ['type' => 'integer', 'label' => 'Edge agent requests per minute', 'default' => 600, 'description' => 'Maximum authenticated heartbeat and artifact requests per edge identity each minute.', 'rules' => ['required', 'integer', 'between:1,10000']],
            ],
        ],
        'edge_runtime' => [
            'label' => 'Edge runtime',
            'description' => 'Bounds controlling edge health, placement transitions, and generated artifacts.',
            'fields' => [
                'heartbeat_fresh_seconds' => ['type' => 'integer', 'label' => 'Heartbeat freshness (seconds)', 'default' => 45, 'description' => 'An edge whose last heartbeat is older than this is shown as stale and gets no new origin tests or nameserver checks. Silence alone never takes it out of DNS.', 'rules' => ['required', 'integer', 'between:10,300']],
                'placement_drain_seconds' => ['type' => 'integer', 'label' => 'Placement drain time (seconds)', 'default' => 300, 'description' => 'Minimum overlap after a target placement is active before the previous placement may drain.', 'rules' => ['required', 'integer', 'between:30,86400']],
                'promotion_quorum_percent' => ['type' => 'integer', 'label' => 'Promotion quorum (percent)', 'default' => 100, 'description' => 'Share of healthy participating PoPs that must acknowledge a placement before it is promoted. At least one always must.', 'rules' => ['required', 'integer', 'between:1,100']],
                'promotion_grace_seconds' => ['type' => 'integer', 'label' => 'Promotion grace (seconds)', 'default' => 120, 'description' => 'After this long in deploying, a PoP that has not acknowledged is lagging: it stops counting toward the quorum and catches up on its own.', 'rules' => ['required', 'integer', 'between:30,3600']],
                'probe_min_vantage_points' => ['type' => 'integer', 'label' => 'Probe vantage points', 'default' => 2, 'description' => 'Other PoPs that must report on a PoP before failed probes can withdraw it from DNS. A fleet with fewer never withdraws a PoP on probes.', 'rules' => ['required', 'integer', 'between:2,20']],
                'probe_result_max_age_seconds' => ['type' => 'integer', 'label' => 'Probe result age (seconds)', 'default' => 180, 'description' => 'A probe result older than this no longer counts toward the quorum.', 'rules' => ['required', 'integer', 'between:30,3600']],
                'publish_placement' => ['type' => 'boolean', 'label' => 'Publish placement to the change log', 'default' => false, 'description' => 'Write where each domain is placed, and the country of each host, as change log objects, so a host that follows the log can work out its own cells and its country header. Off by default. Turning it on writes every domain once more.', 'rules' => ['required', 'boolean']],
                'acknowledge_by_sequence' => ['type' => 'boolean', 'label' => 'Acknowledge by change log sequence', 'default' => false, 'description' => 'Count a host as having a domain revision when the host has applied the change log up to that revision and refused none of its entries, instead of waiting for the per-host artifact. Hosts that do not apply the log keep using the artifact. Off by default.', 'rules' => ['required', 'boolean']],
                'max_domain_artifact_bytes' => ['type' => 'integer', 'label' => 'Maximum domain artifact bytes', 'default' => 2097152, 'description' => 'Hard byte limit for one canonical per-domain edge artifact before signing and distribution.', 'rules' => ['required', 'integer', 'between:65536,16777216']],
            ],
        ],
        'change_log' => [
            'label' => 'Change log',
            'description' => 'Full snapshots, retention, and how the platform writes every domain to the change log again when the record format changes.',
            'fields' => [
                'recompile_chunk_domains' => ['type' => 'integer', 'label' => 'Recompile chunk (domains)', 'default' => 1000, 'description' => 'Domains one job compiles and writes to the change log in one batch when the record format changes. A larger chunk finishes sooner and holds the log writer longer; a smaller one spreads the work over more workers.', 'rules' => ['required', 'integer', 'between:500,2000']],
                'snapshots_enabled' => ['type' => 'boolean', 'label' => 'Write full snapshots', 'default' => false, 'description' => 'Every 6 hours, and after many changes, write a signed list of every object of the change log at one sequence. A new or far-behind host loads it and then reads only what changed after it. Off by default.', 'rules' => ['required', 'boolean']],
                'retention_enabled' => ['type' => 'boolean', 'label' => 'Remove old change log entries', 'default' => false, 'description' => 'Keep the last 3 revisions of each object and remove older entries that no reader needs: nothing newer than the older of the two kept snapshots or than the position of a connected host. Needs full snapshots. Turn it on only after every edge agent and hub runs a release that loads snapshots. Off by default.', 'rules' => ['required', 'boolean']],
            ],
        ],
        'purge_log' => [
            'label' => 'Purge log',
            'description' => 'Delivers URL and full-cache purges to edges as one signed log that each edge reads, instead of one task for each edge. It is off by default. An edge uses it only when its agent has EDGE_PURGE_MARKERS turned on; every other edge keeps receiving purge tasks.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Deliver purges on the log', 'default' => false, 'description' => 'When on, a purge is written to the purge log, and edges that follow it read it and need no task. When off, every edge gets a task, as before. Turning it off does not remove purges already written.', 'rules' => ['required', 'boolean']],
                'entries_per_response' => ['type' => 'integer', 'label' => 'Purges per response', 'default' => 1000, 'description' => 'The most purges one response to an edge holds. An edge that is behind reads the rest in the next response.', 'rules' => ['required', 'integer', 'between:100,5000']],
            ],
        ],
        'origin_safety' => [
            'label' => 'Origin destination safety',
            'description' => 'Additional network policy applied in both the control plane and edge agent after DNS resolution.',
            'fields' => [
                'private_origin_allowlist' => ['type' => 'cidr_list', 'label' => 'Allowed private origin networks', 'default' => [], 'description' => 'Narrow private IPv4 or IPv6 CIDRs that may be used as origins. This can never allow loopback, link-local, metadata, multicast, or reserved destinations.', 'rules' => ['present', 'array', 'max:128']],
                'blocked_origin_networks' => ['type' => 'cidr_list', 'label' => 'Additional blocked origin networks', 'default' => [], 'description' => 'Additional IPv4 or IPv6 CIDRs rejected as origin destinations on top of the built-in non-bypassable safety policy.', 'rules' => ['present', 'array', 'max:128']],
                'blocked_origin_addresses' => ['type' => 'ip_list', 'label' => 'Additional blocked origin addresses', 'default' => [], 'description' => 'Individual IPv4 or IPv6 addresses rejected as origin destinations in addition to edge and platform listener addresses.', 'rules' => ['present', 'array', 'max:128']],
            ],
        ],
        'origin_monitoring' => [
            'label' => 'Active origin monitoring',
            'description' => 'Scheduled health checks of proxied origins from a few representative edges. A check never replaces the passive failure detection and failover that traffic already drives. An origin is checked only when its record asks for it.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Monitor origins actively', 'default' => true, 'description' => 'When off, no check is scheduled, queued checks are cancelled, no probe leaves an edge, and each origin shows Health check disabled. It overrides every domain and origin setting. Passive detection and failover are not affected.', 'rules' => ['required', 'boolean']],
                'minimum_interval_seconds' => ['type' => 'integer', 'label' => 'Shortest check interval', 'default' => 60, 'description' => 'The shortest time between two scheduled checks of one origin. An origin that asks for less is checked at this interval. Nothing below 30 seconds is accepted.', 'rules' => ['required', 'integer', 'between:30,3600']],
                'max_representatives' => ['type' => 'integer', 'label' => 'Representative edges per origin', 'default' => 3, 'description' => 'How many edges, each from a different probe group, check one origin. More edges do not mean more checks per edge: the number never grows with the fleet.', 'rules' => ['required', 'integer', 'between:1,5']],
                'manual_tests_when_off' => ['type' => 'boolean', 'label' => 'Allow manual tests while monitoring is off', 'default' => true, 'description' => 'When off, a manual origin test is refused while active monitoring is off. A manual test is one probe from one edge, at most one per origin every 30 seconds.', 'rules' => ['required', 'boolean']],
                'domain_probes_per_minute' => ['type' => 'integer', 'label' => 'Probes per domain per minute', 'default' => 300, 'description' => 'The most probes the origins of one domain may start in a minute. A check over the limit is skipped and tried again on the next run.', 'rules' => ['required', 'integer', 'between:1,10000']],
                'account_probes_per_minute' => ['type' => 'integer', 'label' => 'Probes per account per minute', 'default' => 300, 'description' => 'The most probes the origins of all the domains of one account may start in a minute. Creating more domains adds no capacity. A check over the limit is skipped and tried again on the next run.', 'rules' => ['required', 'integer', 'between:1,100000']],
                'worker_slot_seconds_per_minute' => ['type' => 'integer', 'label' => 'Worker budget per minute (slot-seconds)', 'default' => 240, 'description' => 'How much probe time one edge worker may be given in a minute. A probe is charged its measured time; a failing one is charged the full 5 second timeout, so 240 allows 48 dead origins a minute. A worker over its budget is skipped and another worker in the same group is chosen.', 'rules' => ['required', 'integer', 'between:10,3600']],
            ],
        ],
        'crawlers' => [
            'label' => 'Verified crawlers',
            'description' => 'Recognizes real search and AI crawlers by their address. The platform downloads the address lists the operators publish and sends them to the edges. It is off for new installations, and each domain then chooses for itself.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Verify crawlers', 'default' => true, 'description' => 'When off, no list is downloaded, edges receive an empty data set, and every domain behaves as if it had not chosen anything.', 'rules' => ['required', 'boolean']],
                'stale_after_days' => ['type' => 'integer', 'label' => 'List is stale after (days)', 'default' => 7, 'description' => 'A list that could not be read for this long no longer marks a visitor as a false crawler. It still recognizes real crawlers, and it never blocks anyone by being old.', 'rules' => ['required', 'integer', 'between:1,30']],
            ],
        ],
        'virtual_patches' => [
            'label' => 'Virtual patches',
            'description' => 'Narrow rules that stop requests exploiting one known vulnerability (CVE) before the application is updated. The rules ship with each release. It is off for new installations, and each domain then chooses for itself.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Offer virtual patches', 'default' => true, 'description' => 'When off, no patch runs on any domain, whatever the domain chose. Turning it off stops every patch once the edges receive the new configuration.', 'rules' => ['required', 'boolean']],
            ],
        ],
        'load_balancing' => [
            'label' => 'Origin pools (LB)',
            'description' => 'Lets a proxied hostname spread requests over pools of origins. Turning it off makes every hostname use its own origin again and keeps the pools.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Offer origin pools (LB)', 'default' => true, 'description' => 'Lets a domain spread the requests of one hostname over several origins, as a load balancer does. When off, no pool can be created or assigned, and edges receive no pools.', 'rules' => ['required', 'boolean']],
            ],
        ],
        'public_headers' => [
            'label' => 'Public response headers',
            'description' => 'Visitor references, cache decisions and the serving location.',
            'fields' => [
                'enabled' => [
                    'type' => 'boolean', 'label' => 'Send public response headers', 'default' => true,
                    'description' => 'The master switch for public and diagnostic headers. Headers under the prefix from origins and rules, and these headers in a request, are always removed.',
                    'rules' => ['required', 'boolean'],
                ],
                'prefix' => ['type' => 'text', 'label' => 'Header prefix', 'default' => 'cdnf-', 'placeholder' => 'edge-', 'description' => 'Lowercase words joined by hyphens, ending in a hyphen. With edge- the headers are edge-ray, edge-cache-status, edge-pop and edge-mitigated. A change reaches every cell without a restart.', 'rules' => ['required', 'string', PublicHeaderPrefix::class]],
                'show_pop_location' => [
                    'type' => 'boolean', 'label' => 'Show serving PoP location', 'default' => true,
                    'description' => 'Send the serving PoP country code. Private host, cell and pool names stay hidden.',
                    'rules' => ['required', 'boolean'],
                ],
            ],
        ],
        'proxy_defaults' => [
            'label' => 'Proxy defaults',
            'description' => 'Defaults copied into the runtime snapshot when a domain has not supplied an explicit proxy value.',
            'fields' => [
                'enabled' => ['type' => 'boolean', 'label' => 'Proxy enabled by default', 'default' => true, 'description' => 'Enable edge proxy serving by default for active domains with proxied hostnames.', 'rules' => ['required', 'boolean']],
                'redirect_https' => ['type' => 'boolean', 'label' => 'Redirect HTTP to HTTPS', 'default' => true, 'description' => 'Redirect plain HTTP requests to HTTPS by default. A hostname without a valid certificate keeps answering over HTTP.', 'rules' => ['required', 'boolean']],
                'http_versions' => ['type' => 'choice_list', 'label' => 'Default HTTP versions', 'default' => ['1.1', '2'], 'description' => 'HTTP protocol versions advertised and accepted by the edge runtime for domains without an override.', 'rules' => ['required', 'array', 'min:1', 'max:2'], 'options' => ['1.1' => 'HTTP/1.1', '2' => 'HTTP/2']],
                'diagnostic_response_headers' => ['type' => 'boolean', 'label' => 'Diagnostic response headers by default', 'default' => false, 'description' => 'The default for domains whose own diagnostic setting is Inherit. When on, those domains send the diag-origin-status header under the public prefix. A domain can choose on or off for itself, and the public response header master switch overrides everything. The origin role, transitions, errors and rule details are never sent in a header. The edge access log and telemetry are unaffected.', 'rules' => ['required', 'boolean']],
                'localized_error_pages' => ['type' => 'boolean', 'label' => "Error pages in the visitor's language by default", 'default' => false, 'description' => 'The default for domains whose own choice is Inherit. When on, the pages the edge writes itself (such as 403 and 503) and the browser check use the language of the country the visitor comes from. When off, they are in English. A domain can choose for itself.', 'rules' => ['required', 'boolean']],
                'retry_count' => ['type' => 'integer', 'label' => 'Default origin retry count', 'default' => 0, 'description' => 'Retries for a failed idempotent origin connection; bounded to avoid retry amplification.', 'rules' => ['required', 'integer', 'between:0,2']],
            ],
        ],
    ],

    // Read once by the migration that creates the Certificates group and adds the GeoIP threshold, so an upgrade keeps the
    // value an operator had set. After that the stored setting is the only source.
    'environment_seed' => [
        'acme_contact_email' => env('ACME_CONTACT_EMAIL'),
        'acme_order_budget_per_hour' => env('ACME_ORDER_BUDGET_PER_HOUR'),
        'acme_renew_before_days' => env('ACME_RENEW_BEFORE_DAYS'),
        'acme_challenge_lifetime_minutes' => env('ACME_CHALLENGE_LIFETIME_MINUTES'),
        'acme_dns_ttl' => env('ACME_DNS_TTL'),
        'acme_initial_jitter_seconds' => env('ACME_INITIAL_JITTER_SECONDS'),
        'tls_expiry_alert_days' => env('TLS_EXPIRY_ALERT_DAYS'),
        'mmdb_stale_hours' => env('MMDB_STALE_HOURS'),
    ],
];
