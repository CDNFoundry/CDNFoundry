<?php

namespace App\Support;

use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\SecurityRule;
use App\Models\User;
use Illuminate\Database\Eloquent\Collection;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\Rule;
use Illuminate\Validation\ValidationException;

/**
 * Presets over the typed rules, such as hotlink protection or a limit on sign-in attempts. A preset is nothing but
 * ordinary firewall rules marked with their preset, so the rule engine, order, limits, and revisions stay the ones every rule uses.
 */
final class SecurityPresets
{
    public const USER_AGENT = 'user_agent';

    public const HOTLINK = 'hotlink';

    public const PROBE_PATHS = 'probe_paths';

    public const PRIVATE_PATHS = 'private_paths';

    public const COUNTRIES = 'countries';

    public const SIGN_IN_LIMIT = 'sign_in_limit';

    public const REQUEST_LIMIT = 'request_limit';

    /** The presets that share one shape: their name in the panel and in the API path, and the removal action. */
    public const COMMON = [
        self::PROBE_PATHS => ['slug' => 'probe-paths', 'label' => 'Block probes for secret files', 'remove' => 'Remove the probe rules'],
        self::PRIVATE_PATHS => ['slug' => 'private-paths', 'label' => 'Open private pages only to your addresses', 'remove' => 'Remove the private page rules'],
        self::COUNTRIES => ['slug' => 'countries', 'label' => 'Allow or block countries', 'remove' => 'Remove the country rule'],
        self::SIGN_IN_LIMIT => ['slug' => 'sign-in-limit', 'label' => 'Limit sign-in attempts', 'remove' => 'Remove the sign-in limit'],
        self::REQUEST_LIMIT => ['slug' => 'request-limit', 'label' => 'Limit requests per visitor', 'remove' => 'Remove the request limit'],
    ];

    public const ALL = [self::USER_AGENT, self::HOTLINK, self::PROBE_PATHS, self::PRIVATE_PATHS, self::COUNTRIES, self::SIGN_IN_LIMIT, self::REQUEST_LIMIT];

    /** Parts of a path that only a scanner asks for. /.well-known/ is left out: certificates and other services use it. */
    public const DEFAULT_PROBES = ['/.env', '/.git/', '/.aws/', '/.ssh/', '/.svn/', '/wp-config.php'];

    public const MAXIMUM_PATHS = 20;

    public const MAXIMUM_USER_AGENTS = 50;

    public const MAXIMUM_EXTENSIONS = 50;

    public const MAXIMUM_HOSTS = 48;

    /** Preset rules sit after the ones a person numbers by hand. */
    private const USER_AGENT_PRIORITY = 500;

    private const HOTLINK_PRIORITY = 400;

    private const PRIORITIES = [self::PROBE_PATHS => 320, self::PRIVATE_PATHS => 340, self::COUNTRIES => 380, self::SIGN_IN_LIMIT => 600, self::REQUEST_LIMIT => 610];

    /** @return list<array> one validated rule per user agent value */
    public static function userAgentRules(array $input): array
    {
        $data = Validator::make($input, [
            'values' => ['required', 'array', 'min:1', 'max:'.self::MAXIMUM_USER_AGENTS],
            'values.*' => ['required', 'string', 'min:1', 'max:100'],
            'action' => ['required', Rule::in(['block', 'challenge'])],
        ])->validate();
        $seen = [];
        $rules = [];
        foreach ($data['values'] as $value) {
            $value = trim($value);
            if ($value === '' || isset($seen[strtolower($value)])) {
                continue;
            }
            $seen[strtolower($value)] = true;
            $rules[] = SecurityRuleData::validate([
                'name' => mb_substr("User agent: $value", 0, 100), 'action' => $data['action'], 'priority' => self::USER_AGENT_PRIORITY + count($rules),
                'conditions' => [['field' => 'user_agent', 'operator' => 'contains', 'value' => $value]],
            ]) + ['preset' => self::USER_AGENT];
        }
        if ($rules === []) {
            throw ValidationException::withMessages(['values' => 'Add at least one user agent.']);
        }

        return $rules;
    }

    /** @return list<array> the single rule that blocks files on other sites' pages */
    public static function hotlinkRules(Domain $domain, array $input): array
    {
        $data = Validator::make($input, [
            'extensions' => ['required', 'array', 'min:1', 'max:'.self::MAXIMUM_EXTENSIONS],
            'extensions.*' => ['required', 'string', 'max:10'],
            'allowed_hosts' => ['nullable', 'array', 'max:'.self::MAXIMUM_HOSTS],
            'allowed_hosts.*' => ['required', 'string', 'max:253'],
        ])->validate();
        // The domain's own name and its www form are always allowed, and a request with no Referer is never blocked.
        $hosts = array_values(array_unique([...array_map(fn (string $host): string => strtolower(trim($host)), $data['allowed_hosts'] ?? []), strtolower($domain->name), 'www.'.strtolower($domain->name)]));
        $extensions = array_values(array_unique(array_map(fn (string $extension): string => strtolower(ltrim(trim($extension), '.')), $data['extensions'])));

        return [SecurityRuleData::validate([
            'name' => 'Hotlink protection', 'action' => 'block', 'priority' => self::HOTLINK_PRIORITY,
            'conditions' => [
                ['field' => 'file_extension', 'operator' => 'in_list', 'value' => $extensions],
                ['field' => 'referer_present', 'operator' => 'equals', 'value' => true],
                ['field' => 'referer_host', 'operator' => 'not_in_list', 'value' => $hosts],
            ],
        ]) + ['preset' => self::HOTLINK]];
    }

    /**
     * The validated rules of one of the common presets.
     *
     * @return list<array>
     */
    #[RequestFields([
        'paths' => ['list', 'min:1', 'max:'.self::MAXIMUM_PATHS, 'description:Required for probe-paths, private-paths and sign-in-limit.'],
        'paths.*' => ['string', 'max:128'],
        'addresses' => ['list', 'min:1', 'description:Required for private-paths: the addresses or networks that may open the paths.'],
        'countries' => ['list', 'min:1', 'description:Required for countries: two-letter codes.'],
        'mode' => [['block', 'allow'], 'description:Required for countries: block the listed countries, or allow only them.'],
        'path' => ['string', 'max:128', 'description:Required for request-limit: the path prefix that is counted.'],
        'requests' => ['integer', 'between:1,100000', 'description:Required for sign-in-limit and request-limit: requests per minute from one address, counted by each cell.'],
        'block_minutes' => ['integer', 'between:1,1440', 'description:Required for sign-in-limit and request-limit.'],
        'action' => [['block', 'challenge', 'log'], 'description:Required for every preset. private-paths accepts block and log.'],
    ])]
    public static function commonRules(string $preset, array $input): array
    {
        $actions = $preset === self::PRIVATE_PATHS ? ['block', 'log'] : ['block', 'challenge', 'log'];
        $action = Validator::make($input, ['action' => ['required', Rule::in($actions)]])->validate()['action'];

        return match ($preset) {
            self::PROBE_PATHS => self::perPath($preset, $input, fn (string $path): array => [
                'name' => "Probe: $path", 'action' => $action, 'conditions' => [['field' => 'path', 'operator' => 'contains', 'value' => $path]]]),
            self::PRIVATE_PATHS => self::privatePaths($input, $action),
            self::COUNTRIES => [self::countries($input, $action)],
            self::SIGN_IN_LIMIT => [self::build($preset, 'paths', ['name' => 'Limit sign-in attempts', 'action' => $action,
                'conditions' => [['field' => 'path', 'operator' => 'in_list', 'value' => self::paths($input)], ['field' => 'method', 'operator' => 'equals', 'value' => 'POST']], 'rate_limit' => self::perMinute($input)])],
            self::REQUEST_LIMIT => [self::build($preset, 'path', ['name' => 'Limit requests per visitor', 'action' => $action,
                'conditions' => [['field' => 'path', 'operator' => 'starts_with', 'value' => self::paths(['paths' => [$input['path'] ?? null]], 'path')[0]]], 'rate_limit' => self::perMinute($input)])],
            default => throw ValidationException::withMessages(['preset' => 'The preset is not known.']),
        };
    }

    /** @return list<string> */
    private static function paths(array $input, string $field = 'paths'): array
    {
        try {
            $data = Validator::make($input, ['paths' => ['required', 'array', 'min:1', 'max:'.self::MAXIMUM_PATHS], 'paths.*' => ['required', 'string', 'max:128']])->validate();
        } catch (ValidationException $exception) {
            throw ValidationException::withMessages([$field => collect($exception->errors())->flatten()->first()]);
        }
        $paths = array_values(array_unique(array_map('trim', $data['paths'])));
        foreach ($paths as $path) {
            if (! str_starts_with($path, '/')) {
                throw ValidationException::withMessages([$field => "$path does not start with /. A path looks like /admin."]);
            }
        }

        return $paths;
    }

    /** @return list<array> */
    private static function perPath(string $preset, array $input, callable $rule): array
    {
        $rules = [];
        foreach (self::paths($input) as $index => $path) {
            $rules[] = self::build($preset, 'paths', $rule($path), $index);
        }

        return $rules;
    }

    /** @return list<array> */
    private static function privatePaths(array $input, string $action): array
    {
        $addresses = Validator::make($input, ['addresses' => ['required', 'array', 'min:1', 'max:'.SecurityRuleData::listValuesLimit()], 'addresses.*' => ['required', 'string', 'max:64']])->validate()['addresses'];
        $condition = ['field' => 'client_ip', 'operator' => 'not_in_list', 'value' => array_values(array_unique(array_map('trim', $addresses)))];
        self::rethrow('addresses', fn (): array => SecurityRuleData::condition($condition, 'addresses'));

        return self::perPath(self::PRIVATE_PATHS, $input, fn (string $path): array => [
            'name' => "Private: $path", 'action' => $action, 'conditions' => [['field' => 'path', 'operator' => 'starts_with', 'value' => $path], $condition]]);
    }

    private static function countries(array $input, string $action): array
    {
        $data = Validator::make($input, ['mode' => ['required', Rule::in(['block', 'allow'])], 'countries' => ['required', 'array', 'min:1', 'max:'.SecurityRuleData::listValuesLimit()], 'countries.*' => ['required', 'string', 'size:2']])->validate();
        $only = $data['mode'] === 'allow';

        return self::build(self::COUNTRIES, 'countries', ['name' => $only ? 'Allow only chosen countries' : 'Blocked countries', 'action' => $action,
            'conditions' => [['field' => 'country', 'operator' => $only ? 'not_in_list' : 'in_list', 'value' => array_values(array_unique(array_map('strtoupper', $data['countries'])))]]]);
    }

    private static function perMinute(array $input): array
    {
        $data = Validator::make($input, ['requests' => ['required', 'integer', 'between:1,100000'], 'block_minutes' => ['required', 'integer', 'between:1,1440']])->validate();

        return ['key' => 'client_ip', 'threshold' => (int) $data['requests'], 'period_seconds' => 60, 'duration_seconds' => 60 * (int) $data['block_minutes'], 'window' => 'sliding'];
    }

    private static function build(string $preset, string $field, array $rule, int $offset = 0): array
    {
        return self::rethrow($field, fn (): array => SecurityRuleData::validate([...$rule, 'name' => mb_substr($rule['name'], 0, 100), 'priority' => self::PRIORITIES[$preset] + $offset])) + ['preset' => $preset];
    }

    /** Reports a rule's validation error on the preset field the user typed. */
    private static function rethrow(string $field, callable $build): array
    {
        try {
            return $build();
        } catch (ValidationException $exception) {
            throw ValidationException::withMessages([$field => collect($exception->errors())->flatten()->first()]);
        }
    }

    /** What the form of a common preset starts with. */
    public static function defaults(string $preset, ?string $address = null): array
    {
        return match ($preset) {
            self::PROBE_PATHS => ['paths' => self::DEFAULT_PROBES, 'action' => 'block'],
            self::PRIVATE_PATHS => ['paths' => ['/admin', '/wp-admin'], 'addresses' => array_filter([$address]), 'action' => 'block'],
            self::COUNTRIES => ['mode' => 'block', 'countries' => [], 'action' => 'block'],
            self::SIGN_IN_LIMIT => ['paths' => ['/login', '/wp-login.php'], 'requests' => 10, 'block_minutes' => 10, 'action' => 'block'],
            default => ['path' => '/api/', 'requests' => 300, 'block_minutes' => 5, 'action' => 'log'],
        };
    }

    /** The preset as the user last saved it, or null when it is not set. */
    public static function current(Domain $domain, string $preset): ?array
    {
        /** @var Collection<int, SecurityRule> $rules */
        $rules = $domain->securityRules()->where('preset', $preset)->orderBy('priority')->orderBy('id')->get();
        if ($rules->isEmpty()) {
            return null;
        }
        if ($preset === self::USER_AGENT) {
            return ['values' => $rules->map(fn ($rule): string => (string) $rule->conditions[0]['value'])->all(), 'action' => $rules->first()->action, 'enabled' => $rules->every->enabled];
        }
        $first = $rules->first();
        $conditions = $first->conditions;
        $common = ['action' => $first->action, 'enabled' => $rules->every->enabled];
        $rate = fn (): array => ['requests' => $first->rate_limit['threshold'], 'block_minutes' => intdiv($first->rate_limit['duration_seconds'], 60)];
        $values = match ($preset) {
            self::PROBE_PATHS => ['paths' => $rules->map(fn ($rule): string => (string) $rule->conditions[0]['value'])->all()],
            self::PRIVATE_PATHS => ['paths' => $rules->map(fn ($rule): string => (string) $rule->conditions[0]['value'])->all(), 'addresses' => $conditions[1]['value']],
            self::COUNTRIES => ['mode' => $conditions[0]['operator'] === 'in_list' ? 'block' : 'allow', 'countries' => $conditions[0]['value']],
            self::SIGN_IN_LIMIT => ['paths' => $conditions[0]['value'], ...$rate()],
            self::REQUEST_LIMIT => ['path' => $conditions[0]['value'], ...$rate()],
            default => null,
        };
        if ($values !== null) {
            return [...$values, ...$common];
        }
        $own = [strtolower($domain->name), 'www.'.strtolower($domain->name)];

        return ['extensions' => $conditions[0]['value'], 'allowed_hosts' => array_values(array_diff($conditions[2]['value'], $own)), 'enabled' => (bool) $rules->first()->enabled];
    }

    /**
     * Replaces a preset's rules in one desired revision. Null removes the preset. The caller queues the edge work.
     */
    public static function replace(Domain $domain, string $preset, ?array $rules, ?User $actor, ?string $ipAddress): void
    {
        DB::transaction(function () use ($domain, $preset, $rules, $actor, $ipAddress): void {
            $locked = Domain::query()->lockForUpdate()->findOrFail($domain->id);
            $locked->securityRules()->where('preset', $preset)->delete();
            if ($rules !== null) {
                AccountLimits::assertSecurityRules($locked, count($rules), 'preset');
                SecurityRuleData::assertRateLimitCapacity($locked, count(array_filter($rules, fn (array $rule): bool => $rule['rate_limit'] !== null)));
                $taken = $locked->securityRules()->pluck('fingerprint')->flip();
                $now = now();
                $rows = [];
                foreach ($rules as $rule) {
                    if (! isset($taken[$rule['fingerprint']])) {
                        $rows[] = [...SecurityRuleData::row($rule), 'domain_id' => $locked->id, 'created_at' => $now, 'updated_at' => $now];
                    }
                }
                $locked->securityRules()->insert($rows);
            }
            $locked->update(['revision' => $locked->revision + 1]);
            AuditLog::record($actor, $rules === null ? 'security.preset_removed' : 'security.preset_updated', $locked, ['preset' => $preset, 'rules' => count($rules ?? []), 'revision' => $locked->revision], $ipAddress);
        });
    }
}
