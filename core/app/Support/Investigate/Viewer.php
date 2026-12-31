<?php

namespace App\Support\Investigate;

use App\Models\Domain;
use App\Models\User;
use App\Support\AnalyticsStore;
use Illuminate\Database\Eloquent\Builder;

/**
 * Whose data an investigation may read. An administrator with full access sees the platform. Everyone else sees only their
 * own domains, and every read starts from that set, so nothing about another domain can change an answer.
 */
final class Viewer
{
    public readonly bool $platform;

    public function __construct(public readonly User $user)
    {
        $this->platform = $user->isAdmin() && $user->tokenDomainIds() === null;
    }

    /** @return Builder<Domain> */
    public function domains(): Builder
    {
        $query = Domain::query();
        if (! $this->user->isAdmin()) {
            $query->whereHas('users', fn (Builder $users): Builder => $users->whereKey($this->user->getKey()));
        }
        $limited = $this->user->tokenDomainIds();

        return $limited === null ? $query : $query->whereKey($limited);
    }

    /**
     * The scope of an analytics read over every domain the viewer may see: null for the platform.
     *
     * @return list<Domain>|null
     */
    public function scope(): ?array
    {
        return $this->platform ? null : array_values($this->domains()->orderBy('domains.name')->limit(AnalyticsStore::MAX_SCOPE_DOMAINS)->get()->all());
    }

    /** The viewer's domain that serves a hostname: the longest of the name and its parents, a verified claim first. */
    public function domainFor(string $host): ?Domain
    {
        $labels = explode('.', $host);
        $names = [];
        while (count($labels) >= 2) {
            $names[] = implode('.', $labels);
            array_shift($labels);
        }

        return $names === [] ? null : $this->domains()->whereIn('domains.name', $names)->get()
            ->sortBy([fn (Domain $a, Domain $b): int => [strlen($b->name), $b->isVerified(), $a->getKey()] <=> [strlen($a->name), $a->isVerified(), $b->getKey()]])->first();
    }
}
