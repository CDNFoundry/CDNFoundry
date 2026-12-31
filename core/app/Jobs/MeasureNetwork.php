<?php

namespace App\Jobs;

use App\Models\NetworkTarget;
use App\Models\Operation;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\Measurements;
use App\Support\Internet\TargetData;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Validation\ValidationException;
use Throwable;

/** Hands one measurement to the edges: a due round of a watched target, or one an administrator asked for. */
class MeasureNetwork implements ShouldQueue
{
    use Queueable;

    public int $tries = 1;

    public int $timeout = 30;

    public function __construct(public ?int $targetId, public ?string $operationId = null)
    {
        $this->onQueue('verification');
    }

    public function handle(): void
    {
        $operation = $this->operationId === null ? null : Operation::query()->where('type', Measurements::OPERATION)->where('status', 'pending')->find($this->operationId);
        $target = $this->targetId === null ? null : NetworkTarget::query()->find($this->targetId);
        if (! InternetIntelligence::enabled() || ($this->operationId !== null && $operation === null) || ($this->targetId !== null && $target === null) || ($operation === null && $target?->enabled !== true)) {
            $this->failed(null);

            return;
        }
        $asked = $operation->input ?? ['kind' => $target->kind, 'value' => $target->value, 'checks' => $target->checks, 'port' => $target->port, 'scheme' => $target->scheme];
        if (! in_array($asked['kind'], TargetData::MEASURED, true)) {
            $this->end('Only an address or a host name can be measured.');

            return;
        }
        $operation?->update(['status' => 'running', 'started_at' => now()]);
        try {
            $tasks = Measurements::dispatch($asked['kind'], $asked['value'], $asked['checks'], $asked['port'], $asked['scheme'], $target, $operation);
            $family = $asked['kind'] === 'address' ? (str_contains($asked['value'], ':') ? 6 : 4) : null;
            $problem = $tasks > 0 ? null : (Measurements::obstacle($family) ?? 'No edge that measures has a connection of the address family this name uses.');
        } catch (ValidationException) {
            $problem = 'The name did not resolve, or it resolves to an address that is not allowed.';
        }
        $target?->noteSource('probes', ['error' => $problem]);
        if ($problem !== null) {
            $this->end($problem);
        }
    }

    public function failed(?Throwable $exception): void
    {
        $this->end('The measurement could not be started.');
    }

    private function end(string $error): void
    {
        Operation::query()->whereKey($this->operationId)->whereIn('status', ['pending', 'running'])->update(['status' => 'failed', 'error' => $error, 'finished_at' => now()]);
    }
}
