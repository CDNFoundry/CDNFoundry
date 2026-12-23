<?php

namespace App\Support;

use App\Models\Domain;
use App\Models\User;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\SoftDeletingScope;
use Illuminate\Support\Str;
use Throwable;

/**
 * Turns the stored JSON of an audit record or operation into labelled, readable rows for an expanded list row.
 * Values are bounded, names replace domain and user IDs, and anything that looks like a credential is hidden.
 */
final class RecordDetail
{
    private const MAX_FIELDS = 40;

    private const MAX_VALUE = 500;

    private const MAX_ITEMS = 10;

    private const HIDDEN = '/(?:^|_)(?:token|secret|password|passphrase|private_key|api_key|key)$/';

    /** Keys whose short snake_case values are states or reasons, shown as words. */
    private const WORDED = ['reason', 'cause', 'state', 'kind', 'type', 'surface', 'verification', 'profile', 'placement_state',
        'status', 'code', 'group', 'from', 'to', 'mode', 'task', 'format', 'action', 'source'];

    private const ACRONYMS = ['dns' => 'DNS', 'tls' => 'TLS', 'ip' => 'IP', 'ipv4' => 'IPv4', 'ipv6' => 'IPv6', 'id' => 'ID', 'ids' => 'IDs',
        'url' => 'URL', 'urls' => 'URLs', 'waf' => 'WAF', 'ttl' => 'TTL', 'soa' => 'SOA', 'acme' => 'ACME', 'api' => 'API', 'sha256' => 'SHA-256',
        'ms' => '(ms)', 'ns' => 'NS', 'geo' => 'Geo', 'http' => 'HTTP', 'https' => 'HTTPS'];

    /** @var array<string, ?string> */
    private static array $names = [];

    /** Forget the names read so far. A long-lived worker does this between requests, so a name is never stale or another user's. */
    public static function forget(): void
    {
        self::$names = [];
    }

    /**
     * One detail row in the shape the shared detail section renders.
     *
     * @return array{label: string, value: mixed, kind: string, badge: null, help: null, copy: bool, action: null}
     */
    public static function row(string $label, mixed $value, string $kind = 'text', bool $copy = false): array
    {
        return ['label' => $label, 'value' => $value, 'kind' => $kind, 'badge' => null, 'help' => null, 'copy' => $copy, 'action' => null];
    }

    /**
     * Rows for every stored value. Empty values are left out: they say nothing.
     *
     * @param  array<array-key, mixed>|null  $data
     * @return list<array<string, mixed>>
     */
    public static function rows(?array $data): array
    {
        $rows = [];
        foreach (array_slice($data ?? [], 0, self::MAX_FIELDS, true) as $key => $value) {
            if ($value === null || $value === '' || $value === []) {
                continue;
            }
            [$shown, $kind] = self::value((string) $key, $value);
            $rows[] = self::row(self::label((string) $key), $shown, $kind, $kind === 'code');
        }
        if (count($data ?? []) > self::MAX_FIELDS) {
            $rows[] = self::row('More', (count($data) - self::MAX_FIELDS).' more values not shown');
        }

        return $rows;
    }

    public static function label(string $key): string
    {
        $key = match ($key) {
            'domain_id' => 'domain',
            'user_id', 'actor_id' => 'user',
            'impersonated_by' => 'acting administrator',
            default => $key,
        };
        $words = array_map(fn (string $word): string => self::ACRONYMS[$word] ?? $word, explode('_', Str::snake($key)));

        return Str::ucfirst(implode(' ', $words));
    }

    /** @return array{0: mixed, 1: string} The value to show and how the detail section renders it. */
    private static function value(string $key, mixed $value): array
    {
        if (preg_match(self::HIDDEN, $key) === 1) {
            return ['Hidden', 'text'];
        }
        if (is_bool($value)) {
            return [$value ? 'Yes' : 'No', 'text'];
        }
        if ($key === 'domain_id' && is_numeric($value)) {
            return [self::domain((int) $value), 'text'];
        }
        if (in_array($key, ['user_id', 'actor_id', 'impersonated_by'], true) && is_numeric($value)) {
            return [self::user((int) $value), 'text'];
        }
        if (is_array($value)) {
            $lines = [];
            foreach (array_slice($value, 0, self::MAX_ITEMS, true) as $itemKey => $item) {
                $line = is_array($item) ? self::pairs($item) : self::scalar($item);
                $lines[] = array_is_list($value) ? $line : self::label((string) $itemKey).': '.$line;
            }
            $more = count($value) - self::MAX_ITEMS;
            if ($more > 0) {
                $lines[] = "and {$more} more";
            }

            return count($lines) === 1 && array_is_list($value) ? [$lines[0], 'text'] : [$lines, 'list'];
        }
        $text = (string) $value;
        if (preg_match('/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/', $text) === 1) {
            try {
                return [CarbonImmutable::parse($text)->utc()->toIso8601String(), 'time'];
            } catch (Throwable) {
                // Not a timestamp after all: show it as stored.
            }
        }
        if (in_array($key, self::WORDED, true) && preg_match('/^[a-z][a-z0-9]*(?:[_.-][a-z0-9]+)*$/', $text) === 1) {
            return [Str::ucfirst(str_replace(['_', '.', '-'], ' ', $text)), 'text'];
        }
        // Checksums and UUIDs are copied, not read.
        if (preg_match('/^(?:[0-9a-f]{32,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i', $text) === 1) {
            return [$text, 'code'];
        }

        return [self::clip($text), 'text'];
    }

    /** One stored object on one line: "Group continent:EU, Edge ID none". */
    private static function pairs(array $item): string
    {
        $parts = [];
        foreach (array_slice($item, 0, self::MAX_ITEMS, true) as $key => $value) {
            if ($value === null || $value === '' || $value === []) {
                continue;
            }
            $shown = is_array($value) ? (string) json_encode($value, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE) : self::scalar($value);
            $parts[] = (is_int($key) ? '' : self::label((string) $key).' ').$shown;
        }

        return self::clip(implode(', ', $parts));
    }

    private static function scalar(mixed $value): string
    {
        return is_bool($value) ? ($value ? 'Yes' : 'No') : self::clip((string) $value);
    }

    /** The subject's kind as words: DnsRecord becomes "DNS record". */
    public static function kind(?string $type): string
    {
        if ($type === null || $type === '') {
            return 'Platform';
        }

        return self::label(Str::snake(class_basename($type)));
    }

    /** The subject's own name, or its ID when the record is gone or has no name. */
    public static function subjectName(?string $type, int|string|null $id): ?string
    {
        if ($type === null || $type === '' || $id === null || $id === '') {
            return null;
        }
        $cacheKey = $type.'#'.$id;
        if (array_key_exists($cacheKey, self::$names)) {
            return self::$names[$cacheKey];
        }
        $name = null;
        if (class_exists($type) && is_subclass_of($type, Model::class)) {
            $query = $type::query();
            if (method_exists($type, 'bootSoftDeletes')) {
                $query->withoutGlobalScope(SoftDeletingScope::class);
            }
            $subject = $query->whereKey($id)->first();
            if ($subject !== null) {
                foreach (['name', 'hostname', 'email', 'label'] as $attribute) {
                    $candidate = $subject->getAttribute($attribute);
                    if (is_string($candidate) && $candidate !== '') {
                        $name = $candidate;
                        break;
                    }
                }
                $name ??= '#'.$id;
            }
        }

        return self::$names[$cacheKey] = $name;
    }

    private static function domain(int $id): string
    {
        return Domain::nameFor($id) ?? "#{$id}, removed";
    }

    private static function user(int $id): string
    {
        $cacheKey = User::class.'#'.$id;
        if (! array_key_exists($cacheKey, self::$names)) {
            self::$names[$cacheKey] = User::query()->whereKey($id)->value('email');
        }

        return self::$names[$cacheKey] ?? "#{$id}, removed";
    }

    private static function clip(string $text): string
    {
        return mb_strlen($text) > self::MAX_VALUE ? mb_substr($text, 0, self::MAX_VALUE).'…' : $text;
    }
}
