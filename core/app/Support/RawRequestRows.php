<?php

namespace App\Support;

use App\Models\Domain;
use Carbon\CarbonImmutable;

/**
 * Which raw request rows the edges keep for a domain. Every row by default. A sampled domain keeps the row of every error
 * (4xx and 5xx) and every security event, and the given share of the other requests; the edges count all of its requests,
 * so totals stay exact while lists of raw rows are a part of them.
 */
final class RawRequestRows
{
    /** Shares that stand for a whole number of requests each, so an estimate from sampled rows stays unbiased. */
    public const PERCENTAGES = [1, 2, 4, 5, 10, 20, 25, 50];

    public const DEFAULT_PERCENT = 5;

    /** How long ClickHouse keeps raw request rows. */
    public const RETENTION_DAYS = 7;

    public static function sampled(Domain $domain): bool
    {
        return $domain->raw_log_sample_percent !== null;
    }

    /** Whether rows stored for this domain may still be a sample: it is sampled now, or was within the retention. */
    public static function partial(Domain $domain): bool
    {
        return self::sampled($domain) || (bool) $domain->raw_log_sample_ended_at?->isAfter(CarbonImmutable::now()->subDays(self::RETENTION_DAYS));
    }

    /** @param  iterable<Domain>  $domains */
    public static function anyPartial(Domain|iterable|null $domains): bool
    {
        if ($domains === null) {
            return Domain::query()->where(fn ($query) => $query->whereNotNull('raw_log_sample_percent')
                ->orWhere('raw_log_sample_ended_at', '>', CarbonImmutable::now()->subDays(self::RETENTION_DAYS)))->exists();
        }

        return collect($domains instanceof Domain ? [$domains] : $domains)->contains(fn (Domain $domain): bool => self::partial($domain));
    }

    /** @return array{mode: 'all'|'sampled', sample_percent: int|null} */
    public static function forDomain(Domain $domain): array
    {
        return ['mode' => self::sampled($domain) ? 'sampled' : 'all', 'sample_percent' => $domain->raw_log_sample_percent];
    }

    public static function label(Domain $domain): string
    {
        return self::sampled($domain) ? 'Errors, security events and '.$domain->raw_log_sample_percent.'% of the rest' : 'Every request';
    }

    /*
     * Raw row figures in SQL. Where rows may be a sample, each one is weighed by the requests it stands for.
     * Where every row is kept, the statement is the plain count.
     */
    public static function count(bool $weighted, ?string $condition = null): string
    {
        if ($condition === null) {
            return $weighted ? 'sum(sample_weight)' : 'count()';
        }

        return $weighted ? "sumIf(sample_weight, {$condition})" : "countIf({$condition})";
    }

    public static function sum(bool $weighted, string $column): string
    {
        return $weighted ? "sum({$column} * sample_weight)" : "sum({$column})";
    }

    public const ESTIMATE = 'Request rows are sampled, so these counts are estimates.';

    public const ESTIMATE_TIMES = 'Request rows are sampled, so the timings and request counts here are estimates.';

    /** The one sentence a screen that lists raw rows shows when they are sampled. */
    public const NOTICE = 'Request rows are sampled: every error and security event is listed, and only a share of the other requests. Totals in the analytics are exact.';
}
