<?php

namespace App\Filament\Admin\Resources\Edges\RelationManagers;

use App\Filament\Shared\Safeguard;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Models\AuditLog;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;
use App\Support\ChangeImpact;
use App\Support\EdgePoolEndpointData;
use App\Support\FilamentHelp;
use App\Support\ServingGuard;
use Filament\Actions\CreateAction;
use Filament\Actions\DeleteAction;
use Filament\Actions\EditAction;
use Filament\Forms\Components\Select;
use Filament\Forms\Components\TextInput;
use Filament\Forms\Components\Toggle;
use Filament\Infolists\Components\TextEntry;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Schemas\Components\Utilities\Get;
use Filament\Schemas\Schema;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Model;

class PoolEndpointsRelationManager extends RelationManager
{
    protected static string $relationship = 'poolEndpoints';

    protected static ?string $title = 'Pool endpoints';

    public static function canViewForRecord(Model $ownerRecord, string $pageClass): bool
    {
        return $ownerRecord instanceof Edge && $ownerRecord->isServing();
    }

    public static function getBadge(Model $ownerRecord, string $pageClass): ?string
    {
        return number_format($ownerRecord->poolEndpoints()->count());
    }

    public function form(Schema $schema): Schema
    {
        return $schema->components([
            Select::make('edge_pool_id')->label(FilamentHelp::label('Geo-Unicast service pool', 'Simple Anycast participation is automatic when you assign its first cell on this edge.'))->required()->searchable()->preload()
                ->options(fn (): array => EdgePool::query()->where('routing_mode', 'geo_unicast')->orderBy('name')->pluck('name', 'id')->all()),
            TextInput::make('ipv4')->label('Service IPv4')->ipv4()->nullable()->live(onBlur: true),
            TextInput::make('ipv6')->label(FilamentHelp::label('Service IPv6', 'Configure IPv4, IPv6, or both. Management addresses are not valid service endpoints.'))->ipv6()->nullable()->live(onBlur: true),
            Toggle::make('withdrawn')->label(FilamentHelp::label('Temporarily remove from traffic', 'Keeps this endpoint saved but removes it from this edge gateway and DNS after reconciliation. Turn it off to restore traffic.'))->live(),
            TextEntry::make('impact')->label('Impact')->visible(fn (Get $get, ?EdgePoolEndpoint $record): bool => self::impactOfForm($get, $record)?->refused() === true)
                ->state(fn (Get $get, ?EdgePoolEndpoint $record): ?string => self::impactOfForm($get, $record)?->describe()),
            Safeguard::nameField((string) $this->getOwnerRecord()->getAttribute('name'))
                ->visible(fn (Get $get, ?EdgePoolEndpoint $record): bool => self::impactOfForm($get, $record)?->refused() === true),
        ]);
    }

    public function table(Table $table): Table
    {
        return $table->poll('5s')
            ->columns([
                TextColumn::make('pool.name')->label('Pool'),
                TextColumn::make('ipv4')->label('IPv4')->state(fn (EdgePoolEndpoint $record): ?string => $record->effectiveAddress('ipv4'))->placeholder('Not configured'),
                TextColumn::make('ipv6')->label('IPv6')->state(fn (EdgePoolEndpoint $record): ?string => $record->effectiveAddress('ipv6'))->placeholder('Not configured'),
                TextColumn::make('gateway_state')->badge()->label('Gateway')->formatStateUsing(fn ($state): string => ucfirst(str_replace('_', ' ', $state instanceof \BackedEnum ? $state->value : (string) $state))),
                TextColumn::make('readiness')->state(fn (EdgePoolEndpoint $record): string => str($record->readinessReason())->replace('_', ' ')->headline())
                    ->tooltip(fn (EdgePoolEndpoint $record): ?string => match ($record->readinessReason()) {
                        'ready' => null,
                        'heartbeat_stale' => 'Agent heartbeat exceeded the configured freshness threshold.',
                        'gateway_not_ready' => 'Gateway did not report a valid active map matching the agent revision.',
                        'gateway_not_acknowledged' => 'Waiting for the gateway to activate the desired endpoint revision.',
                        'insufficient_ready_cells' => 'Fewer ready assigned cells than the pool minimum.',
                        'edge_unavailable' => 'Edge is disabled or drained.',
                        'pool_disabled' => 'Service pool is disabled.',
                        'withdrawn' => 'Endpoint or pool is intentionally withdrawn.',
                        default => 'Inspect the edge heartbeat, gateway, and assigned cells.',
                    })->badge(),
                TextColumn::make('revision')->label('Desired revision'),
                TextColumn::make('gateway_revision')->label('Active revision'),
                TextColumn::make('withdrawn')->label('DNS')->badge()
                    ->formatStateUsing(fn (bool $state): string => $state ? 'Withdrawn' : 'Published')
                    ->color(fn (bool $state): string => $state ? 'warning' : 'success'),
            ])->headerActions([
                CreateAction::make()->mutateDataUsing(fn (array $data): array => [...EdgePoolEndpointData::validate($data, null, EdgePool::query()->findOrFail($data['edge_pool_id'])), 'edge_pool_id' => $data['edge_pool_id'], 'revision' => 1, 'gateway_state' => 'pending', 'readiness_reason' => 'gateway_not_acknowledged'])
                    ->after(fn (EdgePoolEndpoint $record) => self::changed($record, 'edge.pool_endpoint_created')),
            ])->recordActions([
                EditAction::make()->visible(fn (EdgePoolEndpoint $record): bool => ! $record->pool->isSimpleAnycast())
                    ->using(function (EdgePoolEndpoint $record, array $data, EditAction $action): EdgePoolEndpoint {
                        $changes = EdgePoolEndpointData::validate($data, $record);
                        $edge = $this->getOwnerRecord();
                        Safeguard::apply($action, fn () => ServingGuard::impact(['endpoints' => [$record->id => $changes]]), $record, (string) $edge->getAttribute('name'), $data,
                            fn () => $record->update([...$changes, 'revision' => $record->revision + 1, 'gateway_state' => 'pending', 'readiness_reason' => 'gateway_not_acknowledged']));

                        return $record;
                    })
                    ->after(fn (EdgePoolEndpoint $record) => self::changed($record, 'edge.pool_endpoint_updated')),
                DeleteAction::make()->visible(fn (EdgePoolEndpoint $record): bool => ! $record->pool->isSimpleAnycast() && $record->withdrawn)
                    ->requiresConfirmation()
                    ->before(fn (EdgePoolEndpoint $record) => AuditLog::record(auth()->user(), 'edge.pool_endpoint_deleted', $record, [], request()->ip()))
                    ->after(fn () => ReconcilePlatformDnsIdentity::dispatchForRoutingChange()),
            ]);
    }

    /** What saving the sheet would stop serving, or null while there is nothing to compare. */
    private static function impactOfForm(Get $get, ?EdgePoolEndpoint $record): ?ChangeImpact
    {
        if ($record === null) {
            return null;
        }

        return ServingGuard::impact(['endpoints' => [$record->id => [
            'withdrawn' => (bool) $get('withdrawn'), 'ipv4' => $get('ipv4') ?: null, 'ipv6' => $get('ipv6') ?: null,
        ]]]);
    }

    private static function changed(EdgePoolEndpoint $endpoint, string $action): void
    {
        AuditLog::record(auth()->user(), $action, $endpoint, ['revision' => $endpoint->revision], request()->ip());
        ReconcilePlatformDnsIdentity::dispatchForRoutingChange();
    }
}
