<?php

namespace App\Models;

use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Concerns\HasUuids;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;
use Illuminate\Database\UniqueConstraintViolationException;
use Illuminate\Support\Facades\DB;

class Operation extends Model
{
    use HasUuids;

    protected $guarded = [];

    public const STATUSES = ['pending', 'running', 'succeeded', 'failed'];

    /**
     * What an account asked for and can retry itself, so a failure is not an operator's to resolve. Nameserver verification
     * belongs here: it fails whenever the registrar does not name this platform, which anyone can cause by claiming a name that is
     * not theirs.
     */
    private const ACCOUNT_OWNED = ['logs.export', 'investigate.lookup', 'internet.lookup', 'internet.measure', 'domain.nameservers_verify'];

    protected static function booted(): void
    {
        // The typed column is what authorization and uniqueness use; callers keep passing it in the input.
        static::creating(function (self $operation): void {
            $domainId = $operation->input['domain_id'] ?? null;
            if ($operation->domain_id === null && (is_int($domainId) || (is_string($domainId) && ctype_digit($domainId)))
                && Domain::query()->whereKey((int) $domainId)->exists()) {
                $operation->domain_id = (int) $domainId;
            }
        });
    }

    protected function casts(): array
    {
        return ['input' => 'array', 'result' => 'array', 'started_at' => 'immutable_datetime', 'finished_at' => 'immutable_datetime', 'acknowledged_at' => 'immutable_datetime'];
    }

    /**
     * Keep failure history, but exclude failures an operator acknowledged, failures a later
     * successful operation of the same type for the same domain (or the same global type) superseded,
     * and failures of a deleted domain, which no later success can ever supersede.
     */
    public function scopeUnresolvedFailures(Builder $query): Builder
    {
        return $query->where('operations.status', 'failed')->whereNotIn('operations.type', self::ACCOUNT_OWNED)->whereNull('operations.acknowledged_at')
            ->where(fn ($target) => $target->whereNull('operations.input->domain_id')->orWhereExists(fn ($domain) => $domain->selectRaw('1')
                ->from('domains')->whereColumn('domains.id', 'operations.domain_id')->whereNull('domains.deleted_at')))
            ->whereNotExists(function ($recovered): void {
                $recovered->selectRaw('1')->from('operations as recovered')
                    ->whereColumn('recovered.type', 'operations.type')
                    ->where('recovered.status', 'succeeded')
                    ->where(fn ($same) => $same->whereColumn('recovered.input->domain_id', 'operations.input->domain_id')
                        ->orWhere(fn ($global) => $global->whereNull('recovered.input->domain_id')->whereNull('operations.input->domain_id')))
                    ->whereColumn('recovered.finished_at', '>', 'operations.finished_at');
            });
    }

    public function targetsRemovedDomain(): bool
    {
        $domainId = $this->input['domain_id'] ?? null;

        return $domainId !== null && ! Domain::query()->whereKey($domainId)->exists();
    }

    public function acknowledgedBy(): BelongsTo
    {
        return $this->belongsTo(User::class, 'acknowledged_by');
    }

    public function actor(): BelongsTo
    {
        return $this->belongsTo(User::class, 'actor_id');
    }

    /** An accepted request's pollable receipt for work tracked by another record. */
    public static function receipt(string $type, array $input, ?int $actorId, string $status = 'running'): self
    {
        return self::query()->create([
            'actor_id' => $actorId, 'type' => $type, 'status' => $status, 'input' => $input,
            'started_at' => now(), 'finished_at' => $status === 'running' ? null : now(),
        ]);
    }

    public static function coalesceDomain(string $type, int $domainId, ?int $actorId = null): self
    {
        $unfinished = fn (): ?self => self::query()->where('type', $type)->where('domain_id', $domainId)->whereIn('status', ['pending', 'running'])->first();
        $existing = $unfinished();
        if ($existing !== null) {
            return $existing;
        }
        try {
            // The savepoint keeps an enclosing transaction usable after a unique violation; PostgreSQL
            // otherwise aborts it and the lookup below fails.
            return DB::transaction(fn (): self => self::query()->create([
                'actor_id' => $actorId, 'domain_id' => $domainId, 'type' => $type, 'status' => 'pending', 'input' => ['domain_id' => $domainId],
            ]));
        } catch (UniqueConstraintViolationException $exception) {
            // A concurrent request created the unfinished operation first.
            return $unfinished() ?? throw $exception;
        }
    }
}
