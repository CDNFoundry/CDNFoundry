<?php

namespace App\Filament\Admin\Resources\EdgePools\Pages;

use App\Exceptions\SafeguardException;
use App\Filament\Admin\Resources\EdgePools\EdgePoolResource;
use App\Filament\Shared\EarlierValuesAction;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Models\AuditLog;
use App\Models\EdgePool;
use App\Models\Operation;
use App\Support\EdgePoolRoutingData;
use App\Support\ServingGuard;
use Filament\Notifications\Notification;
use Filament\Resources\Pages\EditRecord;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Support\Arr;
use Illuminate\Support\Facades\DB;
use Illuminate\Validation\ValidationException;

class EditEdgePool extends EditRecord
{
    protected static string $resource = EdgePoolResource::class;

    protected function getHeaderActions(): array
    {
        return [EarlierValuesAction::make('pool', fn (): string => (string) $this->record->getKey())];
    }

    protected function mutateFormDataBeforeSave(array $data): array
    {
        $data['waf_runtime_version'] = ($data['waf_capable'] ?? false) ? config('security.waf.ruleset') : null;
        $routing = EdgePoolRoutingData::validate($data, $this->record, true);
        if (($routing['routing_mode'] ?? $this->record->routing_mode) !== $this->record->routing_mode && ($this->record->enabled || $this->record->endpoints()->exists())) {
            throw ValidationException::withMessages(['routing_mode' => 'Disable the pool and remove its endpoints before changing routing mode.']);
        }
        $data = [...$data, ...$routing];
        if (($data['replicas_per_edge'] ?? $this->record->replicas_per_edge) > 1 && ! in_array($this->record->kind, ['reserved', 'dedicated'], true)) {
            throw ValidationException::withMessages(['replicas_per_edge' => 'Replicated placement is limited to reserved and dedicated pools.']);
        }
        if (($data['name'] ?? $this->record->name) !== $this->record->name && $this->record->cells()->exists()) {
            throw ValidationException::withMessages(['name' => 'Pool runtime names are immutable after cells have been provisioned.']);
        }
        $pool = $this->record;
        if ($pool instanceof EdgePool && ($refusal = $pool->capabilityRefusal($data)) !== null) {
            throw ValidationException::withMessages(['data.'.$refusal['field'] => $refusal['message']]);
        }
        $data['revision'] = $this->record->revision + 1;

        return $data;
    }

    protected function handleRecordUpdate(Model $record, array $data): Model
    {
        /** @var EdgePool $record */
        $confirmation = $data['confirm_name'] ?? null;
        unset($data['confirm_name']);
        $impact = fn () => ServingGuard::impact(['pools' => [$record->id => Arr::only($data, ['anycast_ipv4', 'anycast_ipv6'])]]);
        try {
            ServingGuard::apply($impact, $record, $record->name, $confirmation, auth()->user(), request()->ip(), fn () => $record->update($data));
        } catch (SafeguardException $refusal) {
            Notification::make()->danger()->title('Change refused')->body($refusal->getMessage())->persistent()->send();
            $this->halt();
        }

        return $record;
    }

    protected function afterSave(): void
    {
        if ($this->record->wasChanged(['routing_mode', 'anycast_ipv4', 'anycast_ipv6'])) {
            $this->record->endpoints()->update(['revision' => DB::raw('revision + 1'), 'gateway_state' => 'pending', 'readiness_reason' => 'gateway_not_acknowledged']);
        }
        AuditLog::record(auth()->user(), 'edge.pool_updated', $this->record, [], request()->ip());
        ReconcilePlatformDnsIdentity::dispatchForRoutingChange();
        if ($this->record->wasChanged(['minimum_ready_cells', 'replicas_per_edge', 'maximum_domains_per_cell', 'cache_profile', 'compression_profile', 'waf_capable', 'waf_runtime_version', 'upload_scan_capable'])) {
            $operation = Operation::query()->create([
                'actor_id' => auth()->id(), 'type' => 'edge.global_reconcile', 'status' => 'pending',
                'input' => ['pool_id' => $this->record->id, 'reason' => 'pool_policy_changed'],
            ]);
            ReconcileAllEdgeDomains::dispatch($operation->id)->afterCommit();
        }
    }
}
