<?php

namespace App\Jobs;

use App\Models\NetworkTarget;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\PublicSourceException;
use App\Support\Internet\RouteObserver;
use App\Support\Internet\RoutingSources;
use App\Support\Internet\TargetData;
use App\Support\OriginData;
use DateTimeInterface;
use Illuminate\Contracts\Queue\ShouldBeUnique;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Queue\Middleware\WithoutOverlapping;
use Illuminate\Validation\ValidationException;

/** Reads how one watched target is routed now, from each public collection on its own, and keeps what changed. */
class ReadTargetRouting implements ShouldBeUnique, ShouldQueue
{
    use Queueable;

    public int $maxExceptions = 1;

    public int $timeout = 100;

    public int $uniqueFor = 900;

    public function __construct(public int $targetId)
    {
        $this->onQueue('verification');
    }

    public function uniqueId(): string
    {
        return (string) $this->targetId;
    }

    /** @return list<object> */
    public function middleware(): array
    {
        return [(new WithoutOverlapping(LookupInternetResource::LOCK))->shared()->releaseAfter(5)->expireAfter(120)];
    }

    public function retryUntil(): DateTimeInterface
    {
        return now()->addMinutes(15);
    }

    public function handle(RoutingSources $routing): void
    {
        $target = NetworkTarget::query()->where('enabled', true)->find($this->targetId);
        if ($target === null || ! InternetIntelligence::publicSources()) {
            return;
        }
        $resource = $target->value;
        if ($target->kind === 'host') {
            try {
                $addresses = OriginData::resolveForMeasurement($target->value);
            } catch (ValidationException) {
                foreach (array_keys(RoutingSources::NAMES) as $source) {
                    $target->noteSource($source, ['error' => 'no_address']);
                }

                return;
            }
            sort($addresses);
            // IPv4 first; a second network is watched as a target of its own.
            $resource = collect($addresses)->first(fn (string $address): bool => ! str_contains($address, ':')) ?? $addresses[0];
        }
        if (! TargetData::isPublic($target->kind === 'host' ? 'address' : $target->kind, $resource)) {
            return;
        }
        foreach (array_keys(RoutingSources::NAMES) as $source) {
            try {
                RouteObserver::record($target, $source, $routing->read($source, $resource));
                $target->noteSource($source, ['error' => null, 'ok_at' => now()->toIso8601String()]);
            } catch (PublicSourceException $exception) {
                $target->noteSource($source, ['error' => $exception->reason]);
            }
        }
    }
}
