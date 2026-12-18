<?php

namespace App\Ai;

use Carbon\CarbonImmutable;

/**
 * Answers a domain question whose answer is a figure or a state in the evidence, without calling the model: totals,
 * status codes, 502 responses, cache, origin and overall health. The answer is exact, instant and the same as the
 * Session context panel. Anything else returns null and goes to the model.
 */
final class AssistantDirectAnswer
{
    private const HEALTH_WORDS = ['healthy', 'health', 'ok', 'okay', 'fine', 'working', 'problem', 'problems', 'issue', 'issues', 'wrong', 'broken', 'down', 'up'];

    /** Words that ask for an explanation or a procedure, which only the model with the documentation can give. */
    private const HOW_WORDS = ['configure', 'setup', 'set', 'change', 'add', 'remove', 'enable', 'disable', 'turn', 'improve', 'reduce', 'increase'];

    /**
     * @param  array<string, mixed>  $domain  the domain tool output
     * @param  array<string, mixed>|null  $traffic  the traffic tool output
     */
    public static function for(string $question, array $domain, ?array $traffic): ?string
    {
        $words = self::words($question);
        $howTo = in_array('how', $words, true) && array_intersect($words, ['much', 'many']) === [];
        if ($howTo || array_intersect($words, self::HOW_WORDS) !== []) {
            return null;
        }
        $analytics = ($traffic['availability'] ?? null) === 'available' && ($traffic['source'] ?? null) === 'analytics' ? $traffic : null;

        // Which paths, when, or why is an investigation for the model and its tools, not a total.
        if (array_intersect($words, ['why', 'path', 'paths', 'url', 'urls', 'page', 'pages', 'when', 'start', 'started']) !== []) {
            return null;
        }
        $codes = in_array('codes', $words, true) || (in_array('code', $words, true) && in_array('status', $words, true));
        if ($codes) {
            return $analytics === null ? null : self::statusCodes($analytics);
        }
        if (in_array('502', $words, true) || (in_array('bad', $words, true) && in_array('gateway', $words, true))) {
            return $analytics === null ? null : self::badGateway($analytics, $domain);
        }
        $volume = array_intersect($words, ['traffic', 'requests', 'serve', 'served', 'bandwidth', 'visits', 'hits']) !== [];
        if ($volume && ! in_array('why', $words, true)) {
            return ($traffic['availability'] ?? null) === 'available' ? self::volume($traffic) : null;
        }
        if (array_intersect($words, ['cache', 'caching', 'cached']) !== [] && array_intersect($words, ['why', 'hit', 'ratio', 'purge', 'miss', 'misses']) === []) {
            return self::cache($domain);
        }
        if (array_intersect($words, ['origin', 'origins', 'upstream', 'backend']) !== [] && array_intersect($words, self::HEALTH_WORDS) !== [] && ! in_array('why', $words, true)) {
            return self::origin($domain);
        }
        $other = array_intersect($words, ['why', 'dns', 'record', 'records', 'waf', 'firewall', 'rule', 'rules', 'tls', 'certificate', 'cert', 'reachable', 'slow', 'latency', 'error', 'errors']);
        if (array_intersect($words, self::HEALTH_WORDS) !== [] && $other === []) {
            return self::health($domain);
        }

        return null;
    }

    /** @return list<string> */
    private static function words(string $question): array
    {
        $text = mb_strtolower(AssistantContentGuard::lookupQuery($question));

        return preg_split('/[^\p{L}\p{N}]+/u', $text, -1, PREG_SPLIT_NO_EMPTY) ?: [];
    }

    /** @param  array<string, mixed>  $traffic */
    private static function period(array $traffic): string
    {
        $period = __('from :from to :to', ['from' => self::time($traffic['from']), 'to' => self::time($traffic['to'])]);

        return ($traffic['partial'] ?? false) ? $period.' '.__('(recent hours are still being counted)') : $period;
    }

    private static function time(string $value): string
    {
        return CarbonImmutable::parse($value)->utc()->format('Y-m-d H:i').' UTC';
    }

    /** @param  array<string, mixed>  $traffic */
    private static function statusCodes(array $traffic): string
    {
        $rows = $traffic['responses_by_status'];
        if ($rows === []) {
            return __('The domain returned no responses :period.', ['period' => self::period($traffic)]);
        }
        $total = max(1, (int) $traffic['requests']);
        $lines = [__('Responses by status code :period:', ['period' => self::period($traffic)]), ''];
        foreach ($rows as $row) {
            $lines[] = '- **'.$row['status'].'**: '.trans_choice(':count request|:count requests', $row['requests'], ['count' => number_format($row['requests'])])
                .' ('.self::percent($row['requests'] / $total).')';
        }

        return implode("\n", $lines);
    }

    /**
     * @param  array<string, mixed>  $traffic
     * @param  array<string, mixed>  $domain
     */
    private static function badGateway(array $traffic, array $domain): string
    {
        $count = (int) $traffic['responses_502'];
        $period = self::period($traffic);
        if ($count === 0) {
            $answer = __('No requests returned 502 :period.', ['period' => $period]);
            $errors = (int) $traffic['origin_errors'];

            return $errors === 0 ? $answer : $answer.' '.trans_choice(':count request had an origin error.|:count requests had an origin error.', $errors, ['count' => number_format($errors)]);
        }

        $share = self::percent($count / max(1, (int) $traffic['requests']));
        $lines = [
            trans_choice(':count request (:share of all requests) returned 502 :period.|:count requests (:share of all requests) returned 502 :period.', $count, ['count' => number_format($count), 'share' => $share, 'period' => $period]),
            '',
            '- **'.__('Origin health').'**: '.self::originState($domain),
            '- **'.__('Origin errors').'**: '.number_format((int) $traffic['origin_errors']),
        ];
        if ($traffic['origin_response_average_ms'] !== null) {
            $lines[] = '- **'.__('Average origin response time').'**: '.number_format((float) $traffic['origin_response_average_ms'], 1).' ms';
        }
        $lines[] = '';
        $lines[] = __('A 502 means the edge could not get a valid response from the origin. Open **Request logs** and filter on status 502 to see which paths and times fail.');

        return implode("\n", $lines);
    }

    /** @param  array<string, mixed>  $traffic */
    private static function volume(array $traffic): string
    {
        $requests = (int) $traffic['requests'];
        $answer = trans_choice('The domain served :count request :period.|The domain served :count requests :period.', $requests, ['count' => number_format($requests), 'period' => self::period($traffic)]);
        if (($traffic['source'] ?? null) !== 'analytics') {
            return $answer.' '.__('Analytics is unavailable, so this is the partial hourly accounting total.');
        }

        $previous = (int) $traffic['previous_24_hours']['requests'];
        if ($previous > 0) {
            $change = ($requests - $previous) / $previous;
            $answer .= ' '.match (true) {
                abs($change) < 0.005 => __('That is about the same as the 24 hours before.'),
                $change > 0 => __(':share more than the 24 hours before (:count).', ['share' => self::percent($change), 'count' => number_format($previous)]),
                default => __(':share fewer than the 24 hours before (:count).', ['share' => self::percent(-$change), 'count' => number_format($previous)]),
            };
        }

        return implode("\n", [
            $answer, '',
            '- **'.__('Data sent').'**: '.self::bytes((int) $traffic['bytes_out']),
            '- **'.__('Cache hit ratio').'**: '.self::percent((float) $traffic['cache_hit_ratio']),
            '- **'.__('Blocked by security').'**: '.number_format((int) $traffic['security_blocks']),
        ]);
    }

    /** @param  array<string, mixed>  $domain */
    private static function cache(array $domain): string
    {
        return $domain['configured_cache']['enabled']
            ? __('Caching is on for this domain.')
            : __('Caching is off for this domain, so every request goes to the origin.');
    }

    /** @param  array<string, mixed>  $domain */
    private static function origin(array $domain): string
    {
        return match (AssistantDomainHealth::origin($domain)) {
            'faulty' => __('No. Recent origin health signals show a problem with at least one proxied record.'),
            'none' => __('This domain has no proxied records, so the platform does not check an origin.'),
            'healthy' => __('Yes. The latest origin health checks passed.'),
            default => __('The origin has no recent health check, so its state is not known. Nothing reports a fault.'),
        };
    }

    /** @param  array<string, mixed>  $domain */
    private static function originState(array $domain): string
    {
        return match (AssistantDomainHealth::origin($domain)) {
            'faulty' => __('needs attention'),
            'none' => __('no proxied records'),
            'healthy' => __('healthy at the last check'),
            default => __('not checked recently'),
        };
    }

    /** @param  array<string, mixed>  $domain */
    private static function health(array $domain): string
    {
        $problems = AssistantDomainHealth::problems($domain);
        $lifecycle = (string) $domain['lifecycle'];
        if ($lifecycle !== 'active') {
            array_unshift($problems, __('The domain is :state, not active.', ['state' => mb_strtolower(AssistantDomainHealth::label($lifecycle))]));
        }
        if ($problems !== []) {
            return implode("\n", [__('The domain needs attention:'), '', ...array_map(fn (string $problem): string => '- '.$problem, $problems)]);
        }

        $expiresAt = AssistantDomainHealth::expiresAt($domain);
        $certificate = $expiresAt === null ? __('it has no active certificate') : __('its certificate is valid until :date', ['date' => $expiresAt->utc()->format('Y-m-d').' UTC']);

        return match (AssistantDomainHealth::origin($domain)) {
            'healthy' => __('Yes. The domain is active, its origin passed the latest checks, and :certificate.', ['certificate' => $certificate]),
            'unchecked' => __('No problem is reported. The domain is active and :certificate, but its origin has no recent health check, so the origin state is not known.', ['certificate' => $certificate]),
            default => __('Yes. The domain is active and :certificate. It has no proxied records, so no origin is checked.', ['certificate' => $certificate]),
        };
    }

    private static function percent(float $ratio): string
    {
        return number_format($ratio * 100, 1).'%';
    }

    private static function bytes(int $bytes): string
    {
        $units = ['B', 'KB', 'MB', 'GB', 'TB'];
        $unit = 0;
        $value = (float) $bytes;
        while ($value >= 1000 && $unit < count($units) - 1) {
            $value /= 1000;
            $unit++;
        }

        return ($unit === 0 ? (string) $bytes : number_format($value, 1)).' '.$units[$unit];
    }
}
