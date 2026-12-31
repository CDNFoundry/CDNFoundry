<?php

namespace App\Support;

use Illuminate\Support\Collection;

/**
 * Every optional feature an administrator or a domain can turn on: what it is for, whether it acts on requests, what it costs,
 * what it needs, and why its default is what it is. A feature that only reads, waits for somebody to use it, or has no real drawback
 * starts on in a new installation; one that can stop a visitor, lock somebody out, binds you to terms, or costs capacity waits for a decision. FeatureInventoryTest keeps the list complete.
 */
final class FeatureInventory
{
    /** What a feature can do while it is on. */
    public const EFFECTS = [
        'passive' => 'Passive',
        'requests' => 'Changes requests',
        'outside' => 'Contacts outside',
        'operations' => 'Changes operations',
    ];

    /** Platform switches: setting => [effect, cost, needs, reason for the default]. Label, purpose and default come from the setting. */
    private const PLATFORM = [
        'request_logs.enabled' => ['passive', 'Reads stored events, within the analytics budget', 'ClickHouse', 'Read-only, and the events are stored either way.'],
        'investigate.enabled' => ['passive', 'Reads stored events, limited per user', 'ClickHouse', 'Read-only, each user sees only their domains, and the events are stored either way.'],
        'investigate.outside_lookups' => ['outside', 'A few lookups a minute', 'Outbound DNS and HTTPS from the control node', 'It asks only when a user presses the button for one domain name, and says where the name goes.'],
        'internet.enabled' => ['operations', 'A few probes from up to six edges for each target', 'Edges with an origin check worker', 'It measures only addresses an administrator names.'],
        'internet.public_sources' => ['outside', 'At most 500 questions a day unless changed', 'Outbound HTTPS from the control node', 'It asks only about what an administrator watches or searches.'],
        'domain_monitoring.nameserver_enforcement' => ['operations', 'One DNS lookup per domain and interval', 'Outbound DNS from the control node', 'A domain that moved away must not keep serving. It pauses when many domains seem to move at once.'],
        'proxy_defaults.enabled' => ['requests', 'Traffic passes the edges', 'Edges', 'Proxying is what a proxied record asks for.'],
        'proxy_defaults.redirect_https' => ['requests', 'None', 'A valid certificate', 'It keeps visitors off plain HTTP, and starts only once the hostname has a valid certificate. A domain can turn it off.'],
        'proxy_defaults.diagnostic_response_headers' => ['requests', 'One response header', 'Edges', 'It tells every visitor how the origin answered.'],
        'proxy_defaults.localized_error_pages' => ['requests', 'None', 'The country of the visitor', 'English is safe for every site. A site for one country or many can turn it on, here or on the domain.'],
        'public_headers.enabled' => ['requests', 'A few response headers', 'Edges', 'Support needs the request ID and cache status, and they hold no private detail.'],
        'public_headers.show_pop_location' => ['requests', 'One response header', 'Edges with a location', 'Support sees at once which country answered. It names no host and no address.'],
        'origin_monitoring.enabled' => ['operations', 'A few probes a minute for each origin that asks', 'Edge agents', 'Only an origin whose record has a health check is checked.'],
        'origin_monitoring.manual_tests_when_off' => ['operations', 'One probe per test', 'Edge agents', 'A person starts each test, and one origin gets at most one every 30 seconds.'],
        'load_balancing.enabled' => ['requests', 'More health data on the edges', 'Edges of this release', 'Nothing changes until somebody creates a pool and gives it to a record.'],
        'dns_records.wildcard_records' => ['requests', 'None', 'DNS nodes of this release', 'Nothing changes until somebody adds a record that starts with *.'],
        'crawlers.enabled' => ['requests', 'One small download every six hours', 'Outbound HTTPS from the control node', 'It only keeps the address lists ready. Each domain chooses whether a verified crawler may pass a challenge.'],
        'virtual_patches.enabled' => ['requests', 'A few more checks per request', 'Managed WAF on the edges', 'Each domain chooses, and a patch only records requests: blocking is not offered yet.'],
        'threat_lists.tor_exits' => ['outside', 'One small download every six hours', 'Outbound HTTPS from the control node', 'A small list in the public domain. It is a label in Investigate and stops nobody.'],
        'threat_lists.spamhaus_drop' => ['outside', 'One small download a day', 'Outbound HTTPS from the control node', 'The list has terms of its own, so you accept them by turning it on.'],
        'threat_lists.phishing_database' => ['outside', '15 MB a day and 450,000 rows in the control database', 'Outbound HTTPS from the control node', 'It is large, and contacts an outside service.'],
        'threat_lists.edge_actions' => ['requests', 'One lookup per request on domains that use it', 'The Spamhaus DROP list', 'It lets a domain block visitors by a list others maintain.'],
        'notifications.domain_user_channels' => ['outside', 'One message per event', 'Outbound HTTPS from the control node', 'Nothing is sent until a user adds a channel, and only events of that user\'s domains.'],
        'log_push.domain_user_log_push' => ['outside', 'Reads and sends every chosen log row', 'The log pusher', 'Nothing is sent until a user adds a destination, and only the logs of that user\'s domains.'],
        'log_push.otlp_export' => ['outside', 'As log push', 'Log push for domain users', 'One more destination type. Nothing is sent until a user adds one.'],
        'protection.require_two_factor' => ['operations', 'None', 'An authenticator app for every administrator', 'It would lock out an administrator who has not set it up. Turn it on once you have.'],
        'protection.confirm_dangerous_actions' => ['operations', 'None', 'Nothing', 'It adds a password step to daily work.'],
        'protection.tokens_run_dangerous_actions' => ['operations', 'None', 'Nothing', 'Automation of earlier releases depends on it.'],
        'protection.export_audit_entries' => ['operations', 'One log line per change', 'A log path you keep', 'A copy outside the database shows later changes to the trail. It holds no addresses and no details.'],
        'certificates.acme_ari_enabled' => ['operations', 'One question per certificate', 'An authority that offers it', 'It renews in time when an authority must revoke early. Without an answer, your renewal window applies.'],
        'certificates.tls_shared_key_sealing' => ['operations', 'Less work with many edges', 'Edges of this release', 'One key then opens every certificate on every edge, so a stolen host reveals more.'],
        'edge_runtime.publish_placement' => ['operations', 'More change log entries', 'Hosts that follow the change log', 'Only an edge that follows the change log reads it.'],
        'edge_runtime.acknowledge_by_sequence' => ['operations', 'Fewer writes with many edges', 'Hosts that follow the change log', 'It changes how a deployment is counted as finished.'],
        'change_log.snapshots_enabled' => ['operations', 'One signed list every six hours', 'The change log', 'Useful with many edges, and disk space without them.'],
        'change_log.retention_enabled' => ['operations', 'Frees disk space', 'Full snapshots', 'It removes entries, so it needs a decision.'],
        'purge_log.enabled' => ['operations', 'Fewer tasks with many edges', 'Edges with purge markers', 'It changes how a purge reaches the edges.'],
    ];

    /** Choices of each domain: [name, what it does, effect, cost, needs, default, reason, the domain page row that sets it]. */
    private const DOMAIN = [
        ['Cache', 'Keeps copies of static responses at the edges.', 'requests', 'Disk on the edges', 'A proxied record', 'On', 'It is what a CDN is for, and it follows the origin\'s own cache headers.'],
        ['Traffic limits', 'Bounds requests and connections per client and domain.', 'requests', 'Counters in memory', 'A proxied record', 'On, Standard profile', 'Without limits one client can use up an edge.'],
        ['Firewall (WAF)', 'Inspects requests for known attacks.', 'requests', 'CPU on every inspected request', 'A pool that can run it', 'Off', 'It can block a real visitor. Start with Observe.'],
        ['Firewall rules', 'Block, challenge, log or allow what you describe.', 'requests', 'A few checks per request', 'A proxied record', 'No rules', 'Only you know what to stop.'],
        ['Upload scanning', 'Checks uploaded files for viruses.', 'requests', 'Memory and CPU on the edges', 'The scanner on the edges', 'Off', 'It delays uploads and can refuse a file.'],
        ['Security alert', 'Notifies you when many requests are blocked.', 'passive', 'One count per period', 'A notification channel', 'Off', 'Only you know how many is too many.'],
        ['Credential check', 'Marks sign-ins that use a leaked password.', 'requests', 'Reads the body of sign-in requests', 'The addresses of your sign-in pages', 'Off', 'It reads passwords in passing, so you decide.'],
        ['Sensitive data', 'Marks responses that hold card numbers or keys.', 'passive', 'CPU on every inspected response', 'What to look for', 'Off', 'It reads your responses and costs CPU.'],
        ['AI protection', 'Scores prompts sent to your AI endpoints.', 'requests', 'Reads the body of those requests', 'The addresses of your endpoints', 'Off', 'It reads what your visitors write.'],
        ['Verified crawlers', 'Lets real search and AI crawlers pass a challenge.', 'requests', 'One lookup per request', 'Verify crawlers on the platform', 'Off', 'It lets a client skip a challenge.'],
        ['Listed networks', 'Logs, challenges or blocks visitors from listed networks.', 'requests', 'One lookup per request', 'Listed networks on the platform', 'Off', 'It can stop a real visitor.'],
        ['Virtual patches', 'Narrow rules against known vulnerabilities.', 'requests', 'A few checks per request', 'Virtual patches on the platform', 'Off', 'A patch can block a request.'],
        ['API schema', 'Marks requests your API description does not allow.', 'requests', 'Checks on API requests', 'An OpenAPI file', 'Off', 'It needs your API description.'],
        ['JWT validation', 'Checks the tokens of your API requests.', 'requests', 'One signature check per request', 'Your public keys', 'Off', 'It needs your keys.'],
        ['Client-side', 'Reports which scripts run on your pages.', 'requests', 'One header and small reports', 'A proxied record', 'Off', 'It adds a header, and browsers send reports.'],
        ['Platform reputation', 'Compares clients with what other domains saw.', 'passive', 'A little storage', 'Other domains that take part', 'Off', 'It gives the platform the addresses that attacked your domain.'],
        ['Origin shield', 'Lets one region ask the origin for all others.', 'requests', 'Traffic between regions', 'A regional cache tier', 'Off', 'It adds a hop between the visitor and the origin.'],
        ['Under attack mode', 'Challenges every visitor for a limited time.', 'requests', 'None', 'A proxied record', 'Off', 'It slows down every visitor.'],
    ];

    /** @return list<array{key: string, name: string, purpose: string, effect: string, cost: string, needs: string, default: string, reason: string, state: string, group: string}> */
    public static function platform(PlatformSettings $settings): array
    {
        return array_values(Collection::make(self::PLATFORM)->map(function (array $row, string $key) use ($settings): array {
            [$group, $field] = explode('.', $key);
            $definition = $settings->definition($group)['fields'][$field];
            [$effect, $cost, $needs, $reason] = $row;

            return [
                'key' => $key, 'name' => $definition['label'], 'purpose' => $definition['description'], 'effect' => $effect, 'cost' => $cost, 'needs' => $needs,
                'default' => $definition['default'] ? 'On' : 'Off', 'reason' => $reason,
                'state' => $settings->valueOrDefault($group, $field) ? 'On' : 'Off', 'group' => $settings->definition($group)['label'],
            ];
        })->all());
    }

    /** @return list<array{name: string, purpose: string, effect: string, cost: string, needs: string, default: string, reason: string}> */
    public static function domain(): array
    {
        return array_map(fn (array $row): array => array_combine(['name', 'purpose', 'effect', 'cost', 'needs', 'default', 'reason'], $row), self::DOMAIN);
    }
}
