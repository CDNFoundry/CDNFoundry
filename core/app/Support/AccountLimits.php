<?php

namespace App\Support;

use App\Enums\DomainLifecycleState;
use App\Exceptions\AccountLimitReachedException;
use App\Models\Domain;
use App\Models\SystemSetting;
use App\Models\User;
use Illuminate\Support\Collection;

/**
 * The platform's account limits (Platform settings → Account limits). Each check refuses only growth: a domain already
 * above a lowered limit keeps its items and can still change or remove them.
 */
final class AccountLimits
{
    public static function get(string $limit): int
    {
        // Until the additive migration has run, the limits are the caps that were fixed before the settings existed.
        if (SystemSetting::query()->find('account_limits') === null) {
            return (int) config("platform.groups.account_limits.fields.$limit.default");
        }

        return app(PlatformSettings::class)->integer('account_limits', $limit);
    }

    public static function securityRulesPerDomain(): int
    {
        return min(self::get('security_rules_per_domain'), (int) config('security.maximum_rules_per_domain'));
    }

    public static function assertCanAddDomain(User $actor): void
    {
        if ($actor->isAdmin()) {
            return;
        }
        $maximum = self::get('domains_per_user');
        if ($actor->domains()->where('domains.lifecycle_state', '!=', DomainLifecycleState::Deprovisioning->value)->count() >= $maximum) {
            throw new AccountLimitReachedException('domains_per_user', $maximum, 'name', "You can hold at most {$maximum} domains. Remove a domain or ask an administrator to raise the limit.");
        }
        $pending = self::get('pending_domains_per_user');
        if ($actor->domains()->whereNull('domains.nameservers_verified_at')->count() >= $pending) {
            throw new AccountLimitReachedException('pending_domains_per_user', $pending, 'name', "At most {$pending} unverified domain claims may be pending for one user.");
        }
    }

    /**
     * Checks the zone a change would leave behind. Call it inside the transaction that holds the domain lock.
     *
     * @param  Collection<int, array<string, mixed>>  $final
     */
    public static function assertDnsRecords(Domain $domain, Collection $final, string $field = 'records'): void
    {
        $total = $final->count();
        $maximum = self::get('dns_records_per_domain');
        if ($total > $maximum && $total > $domain->dnsRecords()->count()) {
            throw new AccountLimitReachedException('dns_records_per_domain', $maximum, $field, 'The domain can hold at most '.number_format($maximum).' DNS records.');
        }
        $proxied = $final->filter(fn (array $row): bool => ($row['mode'] ?? 'dns_only') === 'proxied')->count();
        $maximum = self::get('proxied_records_per_domain');
        if ($proxied > $maximum && $proxied > $domain->dnsRecords()->where('mode', 'proxied')->count()) {
            throw new AccountLimitReachedException('proxied_records_per_domain', $maximum, $field, 'The domain can hold at most '.number_format($maximum).' proxied DNS records.');
        }
    }

    public static function assertRequestRules(Domain $domain, string $type, int $adding, string $field = 'type'): void
    {
        $maximum = min(self::get('request_rules_per_type'), RequestRuleData::maximumRulesPerType());
        if ($adding > 0 && $domain->requestRules()->where('type', $type)->count() + $adding > $maximum) {
            throw new AccountLimitReachedException('request_rules_per_type', $maximum, $field, "The domain can hold at most {$maximum} rules of this type.");
        }
    }

    public static function assertSecurityRules(Domain $domain, int $adding, string $field = 'conditions', ?int $current = null): void
    {
        $maximum = self::securityRulesPerDomain();
        if ($adding > 0 && ($current ?? $domain->securityRules()->count()) + $adding > $maximum) {
            throw new AccountLimitReachedException('security_rules_per_domain', $maximum, $field, 'The domain can hold at most '.number_format($maximum).' firewall rules.');
        }
    }
}
