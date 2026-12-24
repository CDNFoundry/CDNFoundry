<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Carbon\CarbonInterface;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/**
 * What one platform object held before a change. Kept in PostgreSQL only, limited per object and by age.
 *
 * @property string $subject
 * @property string $subject_id
 * @property array<string, mixed> $values
 * @property ?CarbonInterface $created_at
 */
class EarlierValue extends Model
{
    use BindsIntegerRouteKeys;

    public const SUBJECTS = ['platform_settings', 'dns_identity', 'pool', 'platform_ruleset'];

    public const UPDATED_AT = null;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['values' => 'array'];
    }

    public function actor(): BelongsTo
    {
        return $this->belongsTo(User::class, 'actor_id');
    }

    /**
     * Stores the values an object held before the change now being saved, and drops the ones past either limit.
     *
     * @param  array<string, mixed>  $values
     */
    public static function keep(string $subject, int|string $id, array $values): void
    {
        self::query()->create(['subject' => $subject, 'subject_id' => (string) $id, 'values' => $values, 'actor_id' => auth()->id()]);
        $oldest = self::query()->where('subject', $subject)->where('subject_id', (string) $id)->latest('id')
            ->skip(config('platform.earlier_values.per_object') - 1)->value('id');
        if ($oldest !== null) {
            self::query()->where('subject', $subject)->where('subject_id', (string) $id)->where('id', '<', $oldest)->delete();
        }
        self::query()->where('created_at', '<', now()->subDays(config('platform.earlier_values.days')))->delete();
    }
}
