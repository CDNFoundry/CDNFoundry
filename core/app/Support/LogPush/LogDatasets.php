<?php

namespace App\Support\LogPush;

/**
 * The only fields a destination can ever receive, per dataset. Each dataset reads one table for one domain. Edge and cell names,
 * internal addresses, node proofs, platform hostnames, other domains' ids, origin error text, and raw query strings are not here:
 * a request carries only its `query_hash`, as stored.
 */
final class LogDatasets
{
    public const HTTP_REQUESTS = 'http_requests';

    public const SECURITY_EVENTS = 'security_events';

    public const DNS_QUERIES = 'dns_queries';

    /** The traced requests, for an OpenTelemetry traces destination only. */
    public const TRACES = 'traces';

    public const ALL = [self::HTTP_REQUESTS => 'HTTP requests', self::SECURITY_EVENTS => 'Security events', self::DNS_QUERIES => 'DNS queries'];

    public const LABELS = [...self::ALL, self::TRACES => 'Traces'];

    private const TRACE_FIELDS = ['request_id', 'hostname', 'method', 'path', 'status', 'bytes_sent', 'cache_status', 'request_time_ms', 'edge_ttfb_ms',
        'upstream_header_ms', 'origin_connect_ms', 'waf_processing_us', 'security_action', 'security_reason', 'client_ip', 'country', 'user_agent',
        'server_protocol', 'scheme', 'trace_id', 'parent_span_id', 'trace_start_ms'];

    private const REQUEST_FIELDS = ['request_id', 'hostname', 'method', 'path', 'query_hash', 'status', 'bytes_in', 'bytes_sent', 'cache_status', 'request_time_ms',
        'client_ip', 'country', 'continent', 'asn', 'user_agent', 'referrer', 'scheme', 'server_protocol', 'ssl_protocol', 'ip_version', 'compression_encoding'];

    private const SECURITY_FIELDS = ['request_id', 'hostname', 'method', 'path', 'status', 'client_ip', 'country', 'continent', 'asn', 'user_agent',
        'security_action', 'security_reason', 'waf_profile', 'waf_action', 'waf_rule_id', 'waf_score', 'waf_body_limit', 'waf_engine',
        'upload_verdict', 'upload_reason', 'upload_engine'];

    private const DNS_FIELDS = ['zone', 'qname', 'qtype', 'rcode', 'client_ip', 'country', 'continent', 'outcome', 'asn'];

    /** @return list<string> the fields a row of this dataset carries, after `occurred_at` */
    public static function fields(string $dataset): array
    {
        return match ($dataset) {
            self::HTTP_REQUESTS => self::REQUEST_FIELDS,
            self::SECURITY_EVENTS => self::SECURITY_FIELDS,
            self::DNS_QUERIES => self::DNS_FIELDS,
            self::TRACES => self::TRACE_FIELDS,
        };
    }

    /** @return list<string> what is read from the store: the fields, and the trace id that links a request's log record to its trace */
    public static function columns(string $dataset): array
    {
        return in_array($dataset, [self::HTTP_REQUESTS, self::SECURITY_EVENTS], true) ? [...self::fields($dataset), 'trace_id'] : self::fields($dataset);
    }

    public static function table(string $dataset): string
    {
        return $dataset === self::DNS_QUERIES ? 'cdnf.dns_events' : 'cdnf.edge_events';
    }

    /**
     * The column that holds the domain. DNSdist's events carry no domain id: ClickHouse stores the domain of the longest served
     * zone that holds the name in served_domain_id as each event is inserted.
     */
    public static function domainColumn(string $dataset): string
    {
        return $dataset === self::DNS_QUERIES ? 'served_domain_id' : 'domain_id';
    }

    /** The extra condition that selects the dataset's rows inside its table. */
    public static function condition(string $dataset): string
    {
        return match ($dataset) {
            self::HTTP_REQUESTS => "event_type != 'tls'",
            // Blocked, challenged or flagged requests only: every row carries an action, and an ordinary one is "allow".
            self::SECURITY_EVENTS => "event_type != 'tls' AND (security_action NOT IN ('', 'allow') OR security_reason != '' OR security_rule != '' OR shadow_rule != ''"
                ." OR waf_rule_ids != '' OR upload_verdict IN ('detected', 'blocked', 'unsupported', 'timed_out', 'failed'))",
            self::DNS_QUERIES => '1',
            self::TRACES => "event_type != 'tls' AND trace_id != ''",
        };
    }

    /** Truncates a client address to its /24 (IPv4) or /48 (IPv6) network. */
    public static function truncateAddress(string $address): string
    {
        $packed = @inet_pton($address);
        if ($packed === false) {
            return '';
        }
        $keep = strlen($packed) === 4 ? 3 : 6;

        return (string) inet_ntop(substr($packed, 0, $keep).str_repeat("\0", strlen($packed) - $keep));
    }
}
