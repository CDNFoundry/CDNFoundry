<?php

namespace App\Filament\Admin\Resources\DnsClusters\Pages;

use App\Enums\DomainLifecycleState;
use App\Exceptions\SafeguardException;
use App\Filament\Admin\Resources\DnsClusters\DnsClusterResource;
use App\Jobs\ReconcileDnsZoneBatch;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Jobs\TestDnsCluster;
use App\Models\AuditLog;
use App\Models\DnsCluster;
use App\Models\Domain;
use App\Models\Operation;
use App\Support\ChangeImpact;
use App\Support\ServingGuard;
use Filament\Actions\Action;
use Filament\Notifications\Notification;
use Filament\Resources\Pages\EditRecord;
use Illuminate\Database\Eloquent\Model;

class EditDnsCluster extends EditRecord
{
    protected static string $resource = DnsClusterResource::class;

    protected function getHeaderActions(): array
    {
        return [
            Action::make('testConnection')->icon('phosphor-plugs-connected')->label('Test connection')->action(function (): void {
                $operation = Operation::query()->where('type', 'dns.cluster_test')->whereIn('status', ['pending', 'running'])->where('input->cluster_id', $this->record->id)->first();
                if ($operation === null) {
                    $operation = Operation::query()->create(['actor_id' => auth()->id(), 'type' => 'dns.cluster_test', 'status' => 'pending', 'input' => ['cluster_id' => $this->record->id]]);
                    AuditLog::record(auth()->user(), 'dns.cluster_test_requested', $this->record, [], request()->ip());
                    TestDnsCluster::dispatch($operation->id)->afterCommit();
                }
            }),
        ];
    }

    protected function handleRecordUpdate(Model $record, array $data): Model
    {
        /** @var DnsCluster $record */
        $confirmation = $data['confirm_name'] ?? null;
        unset($data['confirm_name']);
        $impact = fn () => ($data['enabled'] ?? $record->enabled) ? new ChangeImpact(0, 0, [], []) : ServingGuard::primaryImpact($record);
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
        AuditLog::record(auth()->user(), 'dns.cluster_updated', $this->record, [], request()->ip());
        if ($this->record->wasChanged('enabled') && $this->record->enabled) {
            ReconcilePlatformDnsIdentity::dispatch();
            Domain::query()->where('lifecycle_state', DomainLifecycleState::Active->value)->orderBy('id')
                ->chunkById((int) config('dns.bulk_batch_size'), fn ($domains) => ReconcileDnsZoneBatch::dispatch($domains->pluck('id')->all()));
        }
    }
}
