<?php

namespace App\Support;

use App\Exceptions\SafeguardException;
use App\Jobs\ReconcilePlatformRulesets;
use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\EarlierValue;
use App\Models\Operation;
use App\Models\PlatformRuleset;
use App\Models\PlatformRulesetRule;
use App\Models\User;
use Carbon\CarbonImmutable;
use Illuminate\Support\Arr;
use Illuminate\Support\Facades\DB;
use Illuminate\Validation\ValidationException;

/**
 * Administrator-defined rulesets of custom and rate-limit rules. The cell runs them for a domain before the domain's own
 * rules. A domain's owner sees which rulesets apply and how often they matched, never what is inside them.
 */
final class PlatformRulesets
{
    /** The rules of every ruleset that applies to the domain, in the order a cell runs them. Rule ids carry a prefix so they never meet a domain rule's id. */
    public static function forDomain(Domain $domain): array
    {
        $rules = [];
        $rulesets = PlatformRuleset::query()->appliedTo($domain)->orderBy('id')->with(['rules' => fn ($rules) => $rules->where('enabled', true)->orderBy('priority')->orderBy('id')])->get();
        foreach ($rulesets as $ruleset) {
            $recordsOnly = self::recordsOnly($ruleset, $domain);
            foreach ($ruleset->rules as $rule) {
                /** @var PlatformRulesetRule $rule */
                $rules[] = [
                    'id' => 'p'.$rule->id, 'ruleset' => $ruleset->name, 'name' => $rule->name, 'conditions' => $rule->conditions,
                    'rate_limit' => $rule->rate_limit, 'action' => $rule->action, 'priority' => $rule->priority,
                    'mode' => $recordsOnly && in_array($rule->action, SecurityRuleData::SHADOW_ACTIONS, true) ? 'shadow' : $rule->mode, 'expires_at' => $rule->expires_at?->getTimestamp(),
                ];
            }
        }

        return $rules;
    }

    /**
     * Whether the ruleset's blocking and challenging rules only record on this domain at the ruleset's rollout stage: always in
     * `shadow`, and in `subset` on every domain not chosen for enforcement. Allow, skip and log rules act as written.
     */
    private static function recordsOnly(PlatformRuleset $ruleset, Domain $domain): bool
    {
        return match ($ruleset->rollout_stage) {
            'shadow' => true,
            'subset' => ! $ruleset->enforcedDomains()->whereKey($domain->id)->exists(),
            default => false,
        };
    }

    /** What a domain owner may see: the names of the rulesets that apply, and nothing about their rules. */
    public static function namesFor(Domain $domain): array
    {
        return PlatformRuleset::query()->appliedTo($domain)->orderBy('name')->get(['id', 'name', 'description'])->map(fn (PlatformRuleset $ruleset): array => $ruleset->only(['id', 'name', 'description']))->all();
    }

    /** Requests that platform rules matched on the domain in the last 24 hours, from the hourly security events. */
    public static function matchesLast24Hours(Domain $domain): int
    {
        $reasons = ['platform_rule_block', 'platform_rule_challenge', 'platform_rule_log', 'platform_rule_rate_limited'];

        return $domain->securityEvents()->whereIn('reason_code', $reasons)->where('occurred_at', '>=', now()->subDay())->get(['details'])->sum(fn ($event): int => (int) ($event->details['count'] ?? 0));
    }

    /** The domains a ruleset reaches now: null means every domain. */
    public static function reach(PlatformRuleset $ruleset): ?array
    {
        return $ruleset->applies_to_all ? null : $ruleset->domains()->pluck('domains.id')->map(fn ($id): int => (int) $id)->all();
    }

    /**
     * Queues the edge work for a ruleset change: every domain the ruleset reached before or reaches after. The work runs
     * in chunks on the bulk lane and each domain gets its own unique reconcile, so a change never starves interactive work.
     */
    public static function rollOut(?array $before, ?array $after, ?User $actor, string $reason): Operation
    {
        $all = $before === null || $after === null;
        $operation = Operation::query()->create([
            'type' => 'edge.platform_ruleset_reconcile', 'status' => 'pending', 'actor_id' => $actor?->id,
            'input' => ['reason' => $reason, 'all' => $all, 'domain_ids' => $all ? [] : array_values(array_unique([...$before, ...$after]))],
        ]);
        ReconcilePlatformRulesets::dispatch($operation->id)->afterCommit();

        return $operation;
    }

    /**
     * Creates or updates a ruleset and queues the rollout. $data may hold name, description, enabled, applies_to_all, and domain_ids.
     *
     * @return array{0: PlatformRuleset, 1: Operation}
     */
    public static function saveRuleset(?PlatformRuleset $ruleset, array $data, ?User $actor, ?string $ipAddress): array
    {
        if (($data['applies_to_all'] ?? false) === true && ($data['domain_ids'] ?? []) !== []) {
            throw ValidationException::withMessages(['domain_ids' => 'A ruleset that applies to all domains does not list domains.']);
        }
        if (count($data['domain_ids'] ?? []) > config('security.maximum_platform_ruleset_domains')) {
            throw ValidationException::withMessages(['domain_ids' => 'A ruleset may list at most '.config('security.maximum_platform_ruleset_domains').' domains.']);
        }
        self::assertEnforcedDomains($ruleset, $data);
        abort_if($ruleset === null && PlatformRuleset::query()->count() >= config('security.maximum_platform_rulesets'), 409, 'The platform ruleset limit has been reached.');
        $before = $ruleset === null ? [] : self::reach($ruleset);
        $saved = DB::transaction(function () use ($ruleset, $data, $actor, $ipAddress): PlatformRuleset {
            $earlier = $ruleset === null ? null : self::snapshot($ruleset);
            $values = Arr::only($data, ['name', 'description', 'enabled', 'applies_to_all', 'rollout_stage']);
            $ruleset = $ruleset === null ? PlatformRuleset::query()->create([...$values, 'created_by' => $actor?->id]) : tap($ruleset)->update($values);
            if (array_key_exists('domain_ids', $data)) {
                $ruleset->domains()->sync($data['domain_ids']);
            } elseif ($ruleset->applies_to_all) {
                $ruleset->domains()->detach();
            }
            if (array_key_exists('enforced_domain_ids', $data)) {
                $ruleset->enforcedDomains()->sync($data['enforced_domain_ids']);
            }
            self::audit($actor, $ruleset->wasRecentlyCreated ? 'platform_ruleset.created' : 'platform_ruleset.updated', $ruleset, ['enabled' => $ruleset->enabled, 'applies_to_all' => $ruleset->applies_to_all, 'rollout_stage' => $ruleset->rollout_stage], $ipAddress);
            self::remember($ruleset, $earlier);

            return $ruleset;
        });
        $reach = self::reach($saved->refresh());

        return [$saved, self::rollOut($before, $reach, $actor, $saved->wasRecentlyCreated ? 'ruleset_created' : 'ruleset_updated')];
    }

    /**
     * Whether saving would start blocking or challenging with conditions that never recorded: a new rule, a rule that did
     * not block before, or changed conditions, action or rate limit. Turning a recording rule on unchanged is the second step.
     * A ruleset in the shadow stage records all of its rules, and its stage is then the second step.
     *
     * @param  array<string, mixed>  $data  a validated rule
     */
    public static function enforcesUnrecorded(PlatformRuleset $ruleset, ?PlatformRulesetRule $rule, array $data): bool
    {
        return $ruleset->rollout_stage !== 'shadow' && $data['mode'] === 'enforce' && self::blocks($data['action'])
            && ($rule === null || ! self::blocks($rule->action) || $rule->fingerprint !== $data['fingerprint']);
    }

    /** Domains the ruleset reaches now, counted. */
    public static function reachedDomains(PlatformRuleset $ruleset): int
    {
        return $ruleset->applies_to_all ? Domain::query()->verified()->count() : $ruleset->domains()->count();
    }

    private static function blocks(string $action): bool
    {
        return in_array($action, SecurityRuleData::SHADOW_ACTIONS, true);
    }

    /** A request that names no mode gets shadow for a new blocking rule, and keeps the stored mode of a blocking rule. */
    private static function withDefaultMode(PlatformRuleset $ruleset, ?PlatformRulesetRule $rule, array $input): array
    {
        if (isset($input['mode']) || ! is_string($input['action'] ?? null) || ! self::blocks($input['action'])) {
            return $input;
        }

        return [...$input, 'mode' => $rule !== null && self::blocks($rule->action) ? $rule->mode : ($ruleset->rollout_stage === 'shadow' ? 'enforce' : 'shadow')];
    }

    /** The domains chosen for enforcement must be domains the ruleset reaches, and there is a bounded number of them. */
    private static function assertEnforcedDomains(?PlatformRuleset $ruleset, array $data): void
    {
        $enforced = $data['enforced_domain_ids'] ?? null;
        if ($enforced === null) {
            return;
        }
        if (count($enforced) > config('security.maximum_platform_ruleset_domains')) {
            throw ValidationException::withMessages(['enforced_domain_ids' => 'A ruleset may enforce on at most '.config('security.maximum_platform_ruleset_domains').' domains.']);
        }
        $all = $data['applies_to_all'] ?? ($ruleset !== null && $ruleset->applies_to_all);
        $reach = $all ? null : ($data['domain_ids'] ?? ($ruleset === null ? [] : $ruleset->domains()->pluck('domains.id')->all()));
        if ($reach !== null && array_diff($enforced, array_map('intval', $reach)) !== []) {
            throw ValidationException::withMessages(['enforced_domain_ids' => 'Every domain chosen for enforcement must be a domain the ruleset applies to.']);
        }
    }

    public static function deleteRuleset(PlatformRuleset $ruleset, ?User $actor, ?string $ipAddress): Operation
    {
        $before = self::reach($ruleset);
        DB::transaction(function () use ($ruleset, $actor, $ipAddress): void {
            self::audit($actor, 'platform_ruleset.deleted', $ruleset, [], $ipAddress);
            $ruleset->delete();
        });

        return self::rollOut($before, $before === null ? null : [], $actor, 'ruleset_deleted');
    }

    /**
     * Validates and saves one rule of a ruleset (a new rule when $rule is null) and queues the rollout.
     *
     * @return array{0: PlatformRulesetRule, 1: Operation}
     */
    public static function saveRule(PlatformRuleset $ruleset, ?PlatformRulesetRule $rule, array $input, ?User $actor, ?string $ipAddress, ?string $confirmation = null): array
    {
        $data = SecurityRuleData::validate(self::withDefaultMode($ruleset, $rule, $input));
        if (collect($data['conditions'])->contains(fn (array $condition): bool => $condition['field'] === 'client_ip_list')) {
            throw ValidationException::withMessages(['conditions' => 'A platform rule cannot use a domain\'s IP list.']);
        }
        abort_if($rule === null && $ruleset->rules()->count() >= config('security.maximum_platform_rules_per_ruleset'), 409, 'The ruleset already holds the maximum number of rules.');
        if ($ruleset->rules()->where('fingerprint', $data['fingerprint'])->when($rule, fn ($query) => $query->whereKeyNot($rule->id))->exists()) {
            throw ValidationException::withMessages(['conditions' => 'The ruleset already has a rule with the same conditions and action.']);
        }
        $unrecorded = self::enforcesUnrecorded($ruleset, $rule, $data);
        $domains = $unrecorded ? self::reachedDomains($ruleset) : 0;
        if ($unrecorded && $confirmation !== $ruleset->name) {
            throw new SafeguardException('rule_starts_in_recording', 'A new blocking or challenging rule for '.number_format($domains).' '.($domains === 1 ? 'domain' : 'domains')
                ." starts in shadow mode, which only records. Save it with mode shadow and enforce it afterwards, or type the name {$ruleset->name} to enforce it now.",
                ['domains' => $domains, 'confirm_name' => $ruleset->name]);
        }
        $saved = DB::transaction(function () use ($ruleset, $rule, $data, $actor, $ipAddress, $unrecorded, $domains): PlatformRulesetRule {
            $earlier = self::snapshot($ruleset);
            $rule = $rule === null ? $ruleset->rules()->create($data) : tap($rule)->update($data);
            self::remember($ruleset, $earlier);
            self::audit($actor, $rule->wasRecentlyCreated ? 'platform_ruleset.rule_created' : 'platform_ruleset.rule_updated', $ruleset, ['rule_id' => $rule->getKey()], $ipAddress);
            if ($unrecorded) {
                AuditLog::record($actor, 'platform.safeguard_overridden', $ruleset, ['name' => $ruleset->name, 'rule_id' => $rule->getKey(), 'domains' => $domains], $ipAddress);
            }

            return $rule;
        });
        $reach = self::reach($ruleset);

        return [$saved, self::rollOut($reach, $reach, $actor, 'rule_saved')];
    }

    public static function deleteRule(PlatformRuleset $ruleset, PlatformRulesetRule $rule, ?User $actor, ?string $ipAddress): Operation
    {
        DB::transaction(function () use ($ruleset, $rule, $actor, $ipAddress): void {
            $earlier = self::snapshot($ruleset);
            self::audit($actor, 'platform_ruleset.rule_deleted', $ruleset, ['rule_id' => $rule->id], $ipAddress);
            $rule->delete();
            self::remember($ruleset, $earlier);
        });
        $reach = self::reach($ruleset);

        return self::rollOut($reach, $reach, $actor, 'rule_deleted');
    }

    /**
     * The ruleset with its reach and rules, as it can be saved again.
     *
     * @return array<string, mixed>
     */
    public static function snapshot(PlatformRuleset $ruleset): array
    {
        $stored = PlatformRuleset::query()->findOrFail($ruleset->getKey());

        return [
            ...$stored->only(['name', 'description', 'enabled', 'applies_to_all', 'rollout_stage']),
            'domain_ids' => $stored->domains()->orderBy('domains.id')->pluck('domains.id')->map(fn ($id): int => (int) $id)->all(),
            'enforced_domain_ids' => $stored->enforcedDomains()->orderBy('domains.id')->pluck('domains.id')->map(fn ($id): int => (int) $id)->all(),
            'rules' => PlatformRulesetRule::query()->where('platform_ruleset_id', $stored->getKey())->orderBy('priority')->orderBy('id')->get()
                ->map(fn (PlatformRulesetRule $rule): array => [
                    ...$rule->only(['name', 'conditions', 'rate_limit', 'action', 'priority', 'enabled', 'mode', 'note']),
                    'expires_at' => $rule->expires_at?->toIso8601String(),
                ])->all(),
        ];
    }

    /**
     * Returns a ruleset, its reach and its rules to earlier values as one change. Every value is checked again and the whole
     * return is refused when one is no longer valid. A rule that already ended is left out. Enforcing a block or challenge
     * that is not enforced now needs the ruleset's name, as any other change does.
     *
     * @param  array<string, mixed>  $values  a snapshot
     * @return array{0: PlatformRuleset, 1: Operation}
     */
    public static function restore(PlatformRuleset $ruleset, array $values, ?User $actor, ?string $ipAddress, ?string $confirmation): array
    {
        $settings = Arr::only($values, ['name', 'description', 'enabled', 'applies_to_all', 'rollout_stage']);
        $domains = $values['domain_ids'];
        $enforced = $values['enforced_domain_ids'];
        if (PlatformRuleset::query()->whereKeyNot($ruleset->getKey())->where('name', $settings['name'])->exists()) {
            throw ValidationException::withMessages(['name' => "Another ruleset is now called {$settings['name']}."]);
        }
        if (Domain::query()->whereKey($domains)->count() !== count($domains)) {
            throw ValidationException::withMessages(['domain_ids' => 'A domain this ruleset listed no longer exists.']);
        }
        self::assertEnforcedDomains($ruleset, ['applies_to_all' => $settings['applies_to_all'], 'domain_ids' => $domains, 'enforced_domain_ids' => $enforced]);
        $rules = collect($values['rules'])
            ->reject(fn (array $rule): bool => $rule['expires_at'] !== null && CarbonImmutable::parse($rule['expires_at'])->isPast())
            ->map(fn (array $rule): array => SecurityRuleData::validate($rule))->values();

        $before = self::reach($ruleset);
        DB::transaction(function () use ($ruleset, $settings, $domains, $enforced, $rules, $actor, $ipAddress, $confirmation): void {
            PlatformRuleset::query()->lockForUpdate()->findOrFail($ruleset->getKey());
            $earlier = self::snapshot($ruleset);
            $enforcing = PlatformRulesetRule::query()->where('platform_ruleset_id', $ruleset->getKey())->where('enabled', true)->where('mode', 'enforce')->pluck('fingerprint');
            $unrecorded = $settings['rollout_stage'] !== 'shadow' && $rules->contains(fn (array $rule): bool => ($rule['enabled'] ?? true)
                && $rule['mode'] === 'enforce' && self::blocks($rule['action']) && ! $enforcing->contains($rule['fingerprint']));
            $ruleset->update($settings);
            $ruleset->domains()->sync($domains);
            $ruleset->enforcedDomains()->sync($enforced);
            $reached = self::reachedDomains($ruleset);
            if ($unrecorded && $confirmation !== $ruleset->name) {
                throw new SafeguardException('rule_starts_in_recording', 'Returning would block or challenge requests on '.number_format($reached).' '.($reached === 1 ? 'domain' : 'domains')
                    ." with a rule that is not enforced now. Type the name {$ruleset->name} to do it.", ['domains' => $reached, 'confirm_name' => $ruleset->name]);
            }
            PlatformRulesetRule::query()->where('platform_ruleset_id', $ruleset->getKey())->delete();
            $rules->each(fn (array $rule) => $ruleset->rules()->create($rule));
            self::audit($actor, 'platform_ruleset.restored', $ruleset, ['rules' => $rules->count()], $ipAddress);
            if ($unrecorded) {
                AuditLog::record($actor, 'platform.safeguard_overridden', $ruleset, ['name' => $ruleset->name, 'domains' => $reached], $ipAddress);
            }
            self::remember($ruleset, $earlier);
        });

        return [$ruleset->refresh(), self::rollOut($before, self::reach($ruleset), $actor, 'ruleset_restored')];
    }

    /** @param  ?array<string, mixed>  $earlier  the snapshot before a change, null for a new ruleset */
    private static function remember(PlatformRuleset $ruleset, ?array $earlier): void
    {
        if ($earlier !== null && $earlier != self::snapshot($ruleset)) {
            EarlierValue::keep('platform_ruleset', $ruleset->getKey(), $earlier);
        }
    }

    public static function audit(?User $actor, string $action, PlatformRuleset $ruleset, array $context, ?string $ipAddress): void
    {
        AuditLog::record($actor, $action, $ruleset, ['name' => $ruleset->name, ...$context], $ipAddress);
    }
}
