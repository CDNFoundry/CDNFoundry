<?php

namespace App\Support;

/** What one operator change reaches, what stops being served, and what is left. */
final class ChangeImpact
{
    /**
     * @param  list<array{pool: string, families: list<string>, default: bool}>  $lost  pools nothing would serve any more
     * @param  array<string, int>  $remaining  PoPs still serving each pool the change touches
     */
    public function __construct(
        public readonly int $domains,
        public readonly int $reaches,
        public readonly array $lost,
        public readonly array $remaining,
        public readonly ?string $lostPrimary = null,
    ) {}

    public function refused(): bool
    {
        return $this->lost !== [] || $this->lostPrimary !== null;
    }

    public function errorCode(): string
    {
        return $this->lostPrimary === null ? 'last_serving_path' : 'last_dns_primary';
    }

    /** One or two plain sentences for a confirmation dialog or a refusal. */
    public function describe(): string
    {
        if ($this->lostPrimary !== null) {
            return "{$this->lostPrimary} is the only enabled DNS primary. ".self::domainCount($this->domains).' would get no more DNS changes until a primary is enabled again.';
        }
        if ($this->lost !== []) {
            $pools = collect($this->lost)->map(fn (array $pool): string => "{$pool['pool']} over ".implode(' and ', $pool['families']))->implode(', ');
            $default = collect($this->lost)->contains('default', true) ? ' The proxy hostname stops resolving.' : '';

            return "Nothing would serve pool {$pools}. ".self::domainCount($this->domains).' would stop working.'.$default;
        }
        $left = collect($this->remaining)->map(fn (int $pops, string $pool): string => "{$pool} by {$pops} ".($pops === 1 ? 'PoP' : 'PoPs'))->implode(', ');

        return 'Reaches '.self::domainCount($this->reaches).'.'.($left === '' ? '' : " Afterwards still served: {$left}.");
    }

    private static function domainCount(int $count): string
    {
        return number_format($count).' '.($count === 1 ? 'domain' : 'domains');
    }
}
