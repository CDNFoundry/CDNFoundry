<?php

namespace App\Support\Protection;

use App\Exceptions\ProtectionException;
use App\Models\AuditLog;
use App\Models\PlatformFreeze;
use App\Models\User;
use Closure;
use Illuminate\Database\Connection;
use Illuminate\Database\UniqueConstraintViolationException;
use Illuminate\Support\Facades\Auth;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * The freeze: while it is on, no person, token or operator command changes desired state. Queued work already accepted,
 * the scheduler, the edge agents and sign-in go on. It is enforced at the database connection, so a new endpoint, panel
 * action or command cannot forget it: every table is refused unless it is listed here as not being desired state.
 *
 * One instance for each request, job or command (a scoped binding), so nothing is remembered between them.
 */
final class Freeze
{
    /** Sign-in, the queue, the cache, the audit trail and the freeze itself. None of them is what the platform serves. */
    public const UNGUARDED_TABLES = [
        'audit_chain_state', 'audit_logs', 'cache', 'cache_locks', 'failed_jobs', 'idempotency_keys', 'job_batches', 'jobs',
        'migrations', 'notifications', 'password_reset_tokens', 'personal_access_token_domains', 'personal_access_tokens',
        'platform_freezes', 'sessions',
    ];

    /** What a sign-in writes on the account. Every other column of a user is desired state. */
    private const SIGN_IN_COLUMNS = ['app_authentication_recovery_codes', 'remember_token', 'updated_at'];

    /**
     * The `cdnf:` commands that run while frozen: the scheduler's runtime work, recovery, control plane high availability,
     * and reading. A command that is not listed cannot write desired state, so a new one is refused until it is added.
     */
    public const COMMANDS_THAT_RUN = [
        'cdnf:admin:recover', 'cdnf:analytics:publish-zones', 'cdnf:api:openapi', 'cdnf:assistant:publish-usage',
        'cdnf:audit:seal', 'cdnf:audit:verify', 'cdnf:backups:create', 'cdnf:backups:maintain', 'cdnf:backups:restore',
        'cdnf:backups:restore-usage', 'cdnf:challenge-keys:maintain', 'cdnf:change-log:recompile', 'cdnf:change-log:republish',
        'cdnf:change-log:snapshot',
        'cdnf:client-reputation:aggregate', 'cdnf:client-security:sync-scripts', 'cdnf:control:enforce', 'cdnf:control:fingerprints', 'cdnf:crawlers:refresh',
        'cdnf:control:guard', 'cdnf:control:manage', 'cdnf:control:observe', 'cdnf:control:republish', 'cdnf:control:status', 'cdnf:dns:nameserver-addresses',
        'cdnf:dns:repair-drift', 'cdnf:domains:dispatch-nameserver-checks', 'cdnf:domains:dispatch-registration-checks',
        'cdnf:edge:complete-placement-drains', 'cdnf:edge:dispatch-origin-checks', 'cdnf:edge:expire-origin-probes',
        'cdnf:edge-identity:status', 'cdnf:edge:promote-placements', 'cdnf:edge:reconcile-stale-placements', 'cdnf:health:publish', 'cdnf:horizon:check',
        'cdnf:internet:run',
        'cdnf:log-exports:prune', 'cdnf:log-push:dispatch', 'cdnf:metrics:snapshot', 'cdnf:notifications:origin-errors',
        'cdnf:notifications:security-mitigations', 'cdnf:notifications:traffic-jumps', 'cdnf:platform:freeze',
        'cdnf:platform:settings:show', 'cdnf:platform:unfreeze', 'cdnf:rate-limits:aggregate', 'cdnf:reports:build',
        'cdnf:scheduler:check', 'cdnf:security:expire-incidents', 'cdnf:security:reconcile-readiness', 'cdnf:system:components',
        'cdnf:telemetry:enforce-disk-budget', 'cdnf:threat-lists:update', 'cdnf:tls:dispatch-maintenance', 'cdnf:updates', 'cdnf:usage:compact',
        'cdnf:usage:copy', 'cdnf:usage:finalize', 'cdnf:usage:migrate', 'cdnf:usage:reconcile', 'cdnf:waf:expire-exclusions',
    ];

    /**
     * Scheduled work that deletes what an examination may need, or removes domains. The scheduler skips it while frozen,
     * and running it by hand is refused. `cdnf:backups:maintain prune` is skipped too; its integrity check still runs.
     */
    public const SCHEDULE_PAUSED = [
        'cdnf:audit:prune', 'cdnf:backups:maintain prune', 'cdnf:change-log:prune', 'cdnf:dns:deprovision-due', 'cdnf:domains:expire-claims',
        'cdnf:domains:finalize-deprovisioning', 'cdnf:edge:prune-revisions', 'cdnf:history:prune', 'cdnf:operations:prune',
        'cdnf:security-events:prune',
    ];

    /** Routes of the authenticated API that stay open: signing out, containing an intruder, evidence and read-only checks. */
    public const ROUTES_THAT_RUN = [
        'POST api/auth/logout', 'PUT api/me/password', 'POST api/me/confirm', 'DELETE api/me/tokens/{token}',
        'POST api/admin/users/{user}/disable', 'POST api/admin/protection/freeze', 'DELETE api/admin/protection/freeze',
        'POST api/admin/backups', 'POST api/admin/logs/requests/exports', 'POST api/domains/{domain}/logs/requests/exports',
        'POST api/admin/system/settings/dns/validate', 'POST api/admin/platform-rulesets/{ruleset}/rules/estimate',
        'POST api/domains/{domain}/security/rules/preview', 'POST api/domains/{domain}/security/rules/estimate',
        'POST api/domains/{domain}/dns/records/{record}/geo/preview',
    ];

    private int $allowed = 0;

    /** @var list<bool> the running commands, true for one that may not change desired state while frozen */
    private array $commands = [];

    private bool $queuedJob = false;

    private ?bool $ready = null;

    public static function current(): ?PlatformFreeze
    {
        return PlatformFreeze::query()->whereNull('lifted_at')->first();
    }

    public static function active(): bool
    {
        return app(self::class)->installed() && PlatformFreeze::query()->whereNull('lifted_at')->exists();
    }

    /**
     * Set the freeze. Setting it again keeps the first one; setting it again on the control host makes it one that only
     * the host can lift.
     */
    public static function set(string $reason, string $source, ?User $actor = null, ?string $ipAddress = null): PlatformFreeze
    {
        try {
            return DB::transaction(function () use ($reason, $source, $actor, $ipAddress): PlatformFreeze {
                $current = PlatformFreeze::query()->whereNull('lifted_at')->lockForUpdate()->first();
                if ($current !== null) {
                    if ($source === 'host' && $current->source !== 'host') {
                        $current->update(['source' => 'host']);
                        AuditLog::record($actor, 'platform.frozen', $current, ['reason' => $reason, 'source' => $source], $ipAddress);
                    }

                    return $current;
                }
                $freeze = PlatformFreeze::query()->create(['reason' => $reason, 'source' => $source, 'frozen_by' => $actor?->getKey(), 'frozen_at' => now()]);
                AuditLog::record($actor, 'platform.frozen', $freeze, ['reason' => $reason, 'source' => $source], $ipAddress);

                return $freeze;
            });
        } catch (UniqueConstraintViolationException) {
            // Someone else froze at the same moment: the one active freeze is theirs.
            return self::set($reason, $source, $actor, $ipAddress);
        }
    }

    /**
     * Lift the freeze. From the panel or the API it needs a fresh confirmation, and a freeze set on the control host can
     * only be lifted there, because it was set when the panel was not trusted.
     */
    public static function lift(string $source, ?User $actor = null, ?string $ipAddress = null): bool
    {
        if ($source !== 'host') {
            Protection::authorize(ProtectedAction::LiftFreeze);
        }

        return DB::transaction(function () use ($source, $actor, $ipAddress): bool {
            $freeze = PlatformFreeze::query()->whereNull('lifted_at')->lockForUpdate()->first();
            if ($freeze === null) {
                return false;
            }
            if ($source !== 'host' && $freeze->source === 'host') {
                throw new ProtectionException('freeze_set_on_host', 'This freeze was set on the control host, so it is lifted there.', 409);
            }
            $freeze->update(['lifted_at' => now(), 'lifted_by' => $actor?->getKey()]);
            AuditLog::record($actor, 'platform.unfrozen', $freeze, ['source' => $source], $ipAddress);

            return true;
        });
    }

    /**
     * Run one of the few writes a freeze permits: containing an intruder or keeping evidence.
     *
     * @template T
     *
     * @param  Closure(): T  $change
     * @return T
     */
    public static function allow(Closure $change): mixed
    {
        $freeze = app(self::class);
        $freeze->allowed++;
        try {
            return $change();
        } finally {
            $freeze->allowed--;
        }
    }

    public static function refusal(): ProtectionException
    {
        return new ProtectionException('platform_frozen', 'Changes are frozen while an incident is examined. Traffic, DNS and certificate renewal continue.', 423);
    }

    public function commandStarting(string $command): void
    {
        // A stack: a command that calls another is still the operator's command when the inner one has finished.
        $this->commands[] = str_starts_with($command, 'cdnf:') && ! in_array($command, self::COMMANDS_THAT_RUN, true);
    }

    public function commandFinished(): void
    {
        array_pop($this->commands);
    }

    public function jobStarting(): void
    {
        $this->queuedJob = true;
    }

    /** Refuse a statement that changes desired state for a person, a token or an operator command while frozen. */
    public function inspect(string $query, Connection $connection): void
    {
        if ($this->allowed > 0 || $this->queuedJob || ($write = self::writeTarget($query)) === null) {
            return;
        }
        [$verb, $table] = $write;
        if (in_array($table, self::UNGUARDED_TABLES, true) || ($table === 'users' && $verb === 'update' && self::signInOnly($query))) {
            return;
        }
        if (! in_array(true, $this->commands, true) && ! Auth::hasUser()) {
            return;
        }
        if (self::active()) {
            throw self::refusal();
        }
    }

    /** @return array{0: string, 1: string}|null the verb and table of a statement that writes */
    private static function writeTarget(string $query): ?array
    {
        if (preg_match('/^\s*(insert\s+(?:or\s+\w+\s+)?into|update|delete\s+from|truncate(?:\s+table)?|merge\s+into)\s+(?:only\s+)?(?:"?public"?\.)?"?([a-z_0-9]+)"?/i', $query, $found) === 1
            || (preg_match('/^\s*with\b/i', $query) === 1 && preg_match('/\b(insert\s+into|update|delete\s+from)\s+"?([a-z_0-9]+)"?/i', $query, $found) === 1)) {
            return [strtolower(strtok($found[1], " \n\t")), strtolower($found[2])];
        }

        return null;
    }

    private static function signInOnly(string $query): bool
    {
        $set = preg_split('/\bwhere\b/i', $query)[0];

        return preg_match_all('/(?:\bset\b|,)\s*"?([a-z_]+)"?\s*=/i', $set, $columns) > 0
            && array_diff(array_map('strtolower', $columns[1]), self::SIGN_IN_COLUMNS) === [];
    }

    /** Before the migration that adds the table has run, nothing is frozen. */
    private function installed(): bool
    {
        return $this->ready ??= Schema::hasTable('platform_freezes');
    }
}
