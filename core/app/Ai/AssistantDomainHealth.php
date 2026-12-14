<?php

namespace App\Ai;

use Carbon\CarbonImmutable;

/**
 * One reading of a domain's state, shared by the Session context panel and the assistant's answers, so the two can
 * never disagree. It reads the output of the domain tool.
 */
final class AssistantDomainHealth
{
    /** Origin states that mean a check found a fault. Stale, unknown and pending only mean there is no recent check. */
    public const ORIGIN_FAULTS = ['unhealthy', 'degraded'];

    /**
     * @param  array<string, mixed>  $data
     * @return list<array{key: string, label: string, value: string, tone: string}>
     */
    public static function facts(array $data): array
    {
        $conditions = $data['conditions'];
        $lifecycle = (string) $data['lifecycle'];
        $facts = [[
            'key' => 'status', 'label' => __('Status'), 'value' => self::label($lifecycle),
            'tone' => $lifecycle === 'active' ? 'success' : 'warning',
        ]];

        $expiresAt = self::expiresAt($data);
        $facts[] = ['key' => 'certificate', 'label' => __('Certificate')] + match (true) {
            $expiresAt === null => ['value' => __('None active'), 'tone' => 'neutral'],
            in_array('active_certificate_expired', $conditions, true) => ['value' => __('Expired'), 'tone' => 'danger'],
            in_array('active_certificate_expiring', $conditions, true) => ['value' => __('Expires :when', ['when' => $expiresAt->diffForHumans()]), 'tone' => 'warning'],
            default => ['value' => __('Valid, expires :when', ['when' => $expiresAt->diffForHumans()]), 'tone' => 'success'],
        };

        $facts[] = ['key' => 'origin', 'label' => __('Origin')] + match (self::origin($data)) {
            'faulty' => ['value' => __('Needs attention'), 'tone' => 'warning'],
            'none' => ['value' => __('No proxied records'), 'tone' => 'neutral'],
            'healthy' => ['value' => __('Healthy'), 'tone' => 'success'],
            default => ['value' => __('Not checked recently'), 'tone' => 'neutral'],
        };

        $cache = (bool) $data['configured_cache']['enabled'];
        $facts[] = ['key' => 'cache', 'label' => __('Cache'), 'value' => $cache ? __('On') : __('Off'), 'tone' => $cache ? 'success' : 'neutral'];
        $security = (string) $data['configured_security']['state'];
        $facts[] = ['key' => 'security', 'label' => __('Security'), 'value' => self::label($security), 'tone' => $security === 'normal' ? 'success' : 'warning'];
        $records = count($data['dns_records']);
        $facts[] = ['key' => 'records', 'label' => __('DNS records'), 'value' => $data['dns_records_truncated'] ? $records.'+' : (string) $records, 'tone' => 'neutral'];

        return $facts;
    }

    /**
     * What needs attention, in the words the panel shows.
     *
     * @param  array<string, mixed>  $data
     * @return list<string>
     */
    public static function problems(array $data): array
    {
        $messages = [
            'origin_needs_attention' => __('Recent origin health signals show a problem.'),
            'active_certificate_expired' => __('The active TLS certificate has expired.'),
            'active_certificate_expiring' => __('The active TLS certificate is approaching expiry.'),
            'cache_policy_review' => __('Caching is disabled. Review whether eligible proxied routes could benefit from caching.'),
            'security_state_active' => __('This domain is outside its normal security state.'),
        ];

        return array_values(array_intersect_key($messages, array_flip($data['conditions'])));
    }

    /**
     * healthy: at least one proxied record passed its last check and none failed; faulty: a check failed; unchecked:
     * proxied records exist but none has a recent check; none: nothing is proxied.
     *
     * @param  array<string, mixed>  $data
     * @return 'healthy'|'faulty'|'unchecked'|'none'
     */
    public static function origin(array $data): string
    {
        $states = array_values(array_filter(array_column($data['dns_records'], 'origin_status')));

        return match (true) {
            in_array('origin_needs_attention', $data['conditions'], true) => 'faulty',
            $states === [] => 'none',
            in_array('healthy', $states, true) => 'healthy',
            default => 'unchecked',
        };
    }

    /** @param  array<string, mixed>  $data */
    public static function expiresAt(array $data): ?CarbonImmutable
    {
        $expiresAt = $data['tls']['expires_at'] ?? null;

        return $expiresAt === null ? null : CarbonImmutable::parse($expiresAt);
    }

    public static function label(string $state): string
    {
        return __(ucfirst(str_replace('_', ' ', $state)));
    }
}
