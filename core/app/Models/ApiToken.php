<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use App\Support\NetworkAddress;
use App\Support\Protection\ProtectedAction;
use App\Support\Protection\Protection;
use Closure;
use Illuminate\Database\Eloquent\Relations\BelongsToMany;
use Illuminate\Database\Eloquent\SoftDeletingScope;
use Illuminate\Support\Carbon;
use Illuminate\Support\Facades\Auth;
use Laravel\Sanctum\PersonalAccessToken;

/**
 * @property list<string>|null $allowed_networks
 * @property Carbon|null $confirmed_at
 */
class ApiToken extends PersonalAccessToken
{
    use BindsIntegerRouteKeys;

    protected $table = 'personal_access_tokens';

    /** The most networks one token can be limited to. */
    public const MAX_NETWORKS = 16;

    protected static function booted(): void
    {
        static::creating(function (self $token): void {
            // Signing in is not asked: nobody is signed in yet, and the password was just checked.
            if ($token->isFullAccess() && Auth::user() !== null && $token->tokenable instanceof User && $token->tokenable->isAdmin()) {
                Protection::authorize(ProtectedAction::CreateFullAccessToken);
            }
        });
    }

    protected function casts(): array
    {
        return [...parent::casts(), 'allowed_networks' => 'array', 'confirmed_at' => 'datetime'];
    }

    /** A single address, or an IPv4 or IPv6 network in CIDR form. */
    public static function networkRule(): Closure
    {
        return function (string $attribute, mixed $value, Closure $fail): void {
            [$address, $bits] = array_pad(explode('/', (string) $value, 2), 2, null);
            $packed = @inet_pton($address);
            if ($packed === false || ($bits !== null && (! ctype_digit($bits) || (int) $bits > strlen($packed) * 8))) {
                $fail('Enter an IPv4 or IPv6 address or CIDR network.');
            }
        };
    }

    /** Whether the token may be used from this address. A token without a network limit works from anywhere. */
    public function allowsAddress(?string $address): bool
    {
        $networks = $this->allowed_networks ?? [];

        return $networks === [] || ($address !== null && collect($networks)->contains(fn (string $network): bool => NetworkAddress::inCidr($address, $network)));
    }

    public const ABILITIES = ['*', 'read', 'dns', 'purge'];

    public const DEFAULT_LIFETIME_DAYS = 90;

    public const MAX_LIFETIME_DAYS = 365;

    public const MAX_DOMAINS = 50;

    public function domains(): BelongsToMany
    {
        return $this->belongsToMany(Domain::class, 'personal_access_token_domains', 'personal_access_token_id', 'domain_id');
    }

    public function isFullAccess(): bool
    {
        return in_array('*', $this->abilities ?? [], true);
    }

    /** @return list<int>|null null when the token is not limited to particular domains */
    public function scopedDomainIds(): ?array
    {
        // A deleted domain still counts, or a token whose domains are all gone would become unlimited.
        $ids = $this->domains()->withoutGlobalScope(SoftDeletingScope::class)->pluck('domains.id')->map(fn ($id): int => (int) $id)->all();

        return $ids === [] ? null : $ids;
    }
}
