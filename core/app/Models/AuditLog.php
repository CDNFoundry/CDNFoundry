<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use App\Support\Audit\AuditChain;
use App\Support\Impersonation;
use App\Support\RecordDetail;
use Illuminate\Database\Eloquent\Attributes\Fillable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;
use Illuminate\Support\Facades\DB;
use Throwable;

#[Fillable(['actor_id', 'action', 'subject_type', 'subject_id', 'metadata', 'ip_address'])]
class AuditLog extends Model
{
    use BindsIntegerRouteKeys;

    public $timestamps = false;

    public function actor(): BelongsTo
    {
        return $this->belongsTo(User::class, 'actor_id');
    }

    protected function casts(): array
    {
        return [
            'metadata' => 'array',
            'created_at' => 'immutable_datetime',
        ];
    }

    /** The action as words: security.rule_created becomes "Security rule created". */
    public static function describe(string $action): string
    {
        return match ($action) {
            'security.automatic_state_changed' => 'Security state changed',
            'security.state_recovered' => 'Security state recovered',
            // The name of this action before it was called acknowledge.
            'security.client_scripts_approved', 'security.client_scripts_acknowledged' => 'Client scripts acknowledged',
            'auth.login' => 'Signed in',
            'auth.logout' => 'Signed out',
            'token.created' => 'API token created',
            'token.revoked' => 'API token revoked',
            'user.impersonation_started' => 'Login as user started',
            'user.impersonation_ended' => 'Login as user ended',
            'platform.frozen' => 'Changes frozen',
            'platform.unfrozen' => 'Freeze lifted',
            'edge.identity_new_address' => 'Edge identity used from a new address',
            'protection.weakened' => 'Account protection weakened',
            'auth.confirmed' => 'Identity confirmed',
            'auth.confirmation_failed' => 'Identity confirmation failed',
            default => RecordDetail::label(str_replace('.', '_', $action)),
        };
    }

    public static function record(
        ?User $actor,
        string $action,
        ?Model $subject = null,
        array $metadata = [],
        ?string $ipAddress = null,
    ): self {
        // A change made while an administrator acts as a user is the user's change, made by that administrator.
        $impersonator = Impersonation::impersonatorId();
        if ($impersonator !== null && ! str_starts_with($action, 'user.impersonation_')) {
            $metadata['impersonated_by'] = $impersonator;
        }

        $entry = self::query()->create([
            'actor_id' => $actor?->getKey(),
            'action' => $action,
            'subject_type' => $subject?->getMorphClass(),
            'subject_id' => $subject?->getKey(),
            'metadata' => $metadata,
            'ip_address' => $ipAddress,
        ]);
        // Chain it as soon as it is committed, without making any writer wait. The minute job takes what this misses.
        DB::afterCommit(function (): void {
            try {
                AuditChain::seal(20);
            } catch (Throwable $exception) {
                report($exception);
            }
        });

        return $entry;
    }
}
