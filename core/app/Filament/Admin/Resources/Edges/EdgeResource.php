<?php

namespace App\Filament\Admin\Resources\Edges;

use App\Filament\Admin\Resources\Edges\Pages\CreateEdge;
use App\Filament\Admin\Resources\Edges\Pages\EditEdge;
use App\Filament\Admin\Resources\Edges\Pages\ListEdges;
use App\Filament\Admin\Resources\Edges\Pages\ViewEdge;
use App\Filament\Admin\Resources\Edges\RelationManagers\CellsRelationManager;
use App\Filament\Admin\Resources\Edges\RelationManagers\HubReadersRelationManager;
use App\Filament\Admin\Resources\Edges\RelationManagers\PoolEndpointsRelationManager;
use App\Filament\Shared\Safeguard;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Models\AuditLog;
use App\Models\Edge;
use App\Models\Scopes\ServingEdgesScope;
use App\Support\ChangeImpact;
use App\Support\EdgeLogPosition;
use App\Support\FilamentHelp;
use App\Support\GeoVocabulary;
use App\Support\IdentityAuthorityReplacement;
use App\Support\RegionalHubStatus;
use App\Support\RuntimeVersions;
use App\Support\ServingGuard;
use Carbon\CarbonImmutable;
use Filament\Actions\Action;
use Filament\Actions\ActionGroup;
use Filament\Actions\EditAction;
use Filament\Actions\ViewAction;
use Filament\Forms\Components\Select;
use Filament\Forms\Components\TextInput;
use Filament\Infolists\Components\TextEntry;
use Filament\Resources\Resource;
use Filament\Schemas\Components\Section;
use Filament\Schemas\Schema;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Filters\SelectFilter;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Support\Facades\DB;

class EdgeResource extends Resource
{
    protected static ?string $model = Edge::class;

    protected static ?string $recordTitleAttribute = 'name';

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-globe-hemisphere-west';

    /** Hubs are listed with the PoPs, so the serving scope that hides them everywhere else does not apply here. */
    public static function getEloquentQuery(): Builder
    {
        return parent::getEloquentQuery()->withoutGlobalScope(ServingEdgesScope::class);
    }

    public static function form(Schema $schema): Schema
    {
        return $schema->components([
            TextInput::make('name')->required()->maxLength(100)->unique(ignoreRecord: true),
            TextInput::make('cell_slot_count')->label(FilamentHelp::label('Cell slots', 'OpenResty slots created during edge installation. Production Compose runs exactly eight cells per PoP, so the count is fixed.'))->numeric()->integer()->required()->minValue(Edge::CELL_SLOT_COUNT)->maxValue(Edge::CELL_SLOT_COUNT)->default(Edge::CELL_SLOT_COUNT)->disabled()->dehydrated(),
            Select::make('country_code')->label('Country')->options(array_combine(GeoVocabulary::countries(), GeoVocabulary::countries()))->searchable()->required(),
            Select::make('continent_code')->label('Continent')->options(array_combine(GeoVocabulary::CONTINENTS, GeoVocabulary::CONTINENTS))->required(),
            TextInput::make('region')->label(FilamentHelp::label('Region', 'The Fleet region of this host. Fleet sets it at enrollment and offers each PoP the hubs of its region. Leave empty to group by continent.'))->maxLength(64)->regex(Edge::REGION_PATTERN)->placeholder('asia')->nullable(),
            TextInput::make('probe_group')->label(FilamentHelp::label('Probe group', 'Optional. Edges that leave through a different network from the rest of their continent share a label here, so origin checks sample each network. Leave empty to group by continent.'))->maxLength(40)->regex('/^[a-z0-9][a-z0-9._-]*$/')->placeholder('eu-west-transit')]);
    }

    public static function infolist(Schema $schema): Schema
    {
        return $schema->components([
            Section::make('Hub report')
                ->columnSpanFull()
                ->poll('5s')
                ->visible(fn (Edge $record): bool => $record->isHub())
                ->columns(['default' => 1, 'md' => 2, 'xl' => 4])
                ->extraAttributes(['data-testid' => 'hub-report'])
                ->schema([
                    TextEntry::make('last_heartbeat_at')->label(FilamentHelp::label('Control last heard', 'A hub reports every 30 seconds.'))->since()->placeholder('No heartbeat received')
                        ->color(fn (Edge $record): string => $record->controlLinkFresh() ? 'gray' : 'warning'),
                    TextEntry::make('agent_version')->label('Agent version')->placeholder('Available after enrollment'),
                    TextEntry::make('change_log_verified_sequence')->label(FilamentHelp::label('Verified sequence', 'The last change log sequence this hub has checked against the platform signature.'))
                        ->state(fn (Edge $record): string => $record->change_log_verified_sequence === null ? 'Not reported' : number_format((int) $record->change_log_verified_sequence)),
                    TextEntry::make('newest_segment')->label(FilamentHelp::label('Newest published segment', 'The last sequence of the newest segment the control plane has published. A healthy hub reaches it within minutes.'))
                        ->state(fn (): string => RegionalHubStatus::newestPublishedSequence() === null ? 'None published' : number_format(RegionalHubStatus::newestPublishedSequence())),
                    TextEntry::make('capacity.hub.cache_bytes')->label(FilamentHelp::label('Cache use', 'Bytes of signed change log content the hub holds, against the bound set when the hub was installed.'))
                        ->formatStateUsing(fn (mixed $state): string => is_numeric($state) ? self::formatBytes((int) $state) : 'Not reported')->placeholder('Not reported'),
                    TextEntry::make('capacity.hub.cache_segments')->label('Cached segments')->numeric()->placeholder('Not reported'),
                    TextEntry::make('capacity.hub.cache_objects')->label('Cached objects')->numeric()->placeholder('Not reported'),
                    TextEntry::make('capacity.hub.upstream_errors')->label(FilamentHelp::label('Upstream errors', 'Failed reads from the control plane since the hub started. A count that keeps rising means the hub cannot reach the control plane.'))->numeric()->placeholder('Not reported')]),
            Section::make('DNS node report')
                ->columnSpanFull()
                ->poll('5s')
                ->visible(fn (Edge $record): bool => $record->isDnsNode())
                ->columns(['default' => 1, 'md' => 2, 'xl' => 4])
                ->extraAttributes(['data-testid' => 'dns-node-report'])
                ->schema([
                    TextEntry::make('last_heartbeat_at')->label(FilamentHelp::label('Control last heard', 'A DNS node reports every few seconds.'))->since()->placeholder('No heartbeat received')
                        ->color(fn (Edge $record): string => $record->controlLinkFresh() ? 'gray' : 'warning'),
                    TextEntry::make('agent_version')->label('Agent version')->placeholder('Available after enrollment'),
                    TextEntry::make('capacity.dns.cursor')->label(FilamentHelp::label('Zone changes applied', 'The last zone change this node has applied.'))->numeric()->placeholder('Not reported'),
                    TextEntry::make('capacity.dns.latest')->label(FilamentHelp::label('Newest zone change', 'The newest change the control plane holds. The node has caught up when both numbers match.'))->numeric()->placeholder('Not reported'),
                    TextEntry::make('capacity.dns.pending')->label('Zones waiting')->numeric()->placeholder('Not reported'),
                    TextEntry::make('capacity.dns.error')->label('Last error')->placeholder('None')->columnSpanFull()]),
            Section::make('Live edge status')
                ->visible(fn (Edge $record): bool => $record->isServing())
                ->columnSpanFull()
                ->poll('5s')
                ->columns(['default' => 1, 'md' => 2, 'xl' => 4])
                ->schema([
                    TextEntry::make('registered_at')->label(FilamentHelp::label('Enrolled at', 'When this edge agent completed its first authenticated enrollment.'))->dateTime()->placeholder('Awaiting agent enrollment'),
                    TextEntry::make('last_heartbeat_at')->label(FilamentHelp::label('Control last heard', 'Expected every 5 seconds. The value refreshes automatically and becomes stale after the configured threshold.'))->since()->placeholder('No heartbeat received'),
                    TextEntry::make('serving')->label(FilamentHelp::label('Serving', 'Whether other PoPs can reach this edge, from their recent probes. It does not depend on the heartbeat, so an edge that serves traffic while the control plane has not heard from it shows Serving here and a stale heartbeat above.'))->badge()
                        ->state(fn (Edge $record): string => $record->servingLabel())
                        ->color(fn (string $state): string => match ($state) {
                            'Serving' => 'success',
                            'Not serving' => 'danger',
                            default => 'gray',
                        }),
                    TextEntry::make('agent_version')->label(FilamentHelp::label('Agent version', 'Software version reported by the running edge agent.'))->placeholder('Available after enrollment'),
                    TextEntry::make('runtime_versions')->label(FilamentHelp::label('Current runtime versions', 'Immutable gateway, agent, normal-cell, and WAF-cell image digests reported by the edge.'))
                        ->state(fn (Edge $record): string => self::formatRuntimeVersions($record->runtime_versions, 'Not reported'))
                        ->columnSpanFull(),
                    TextEntry::make('desired_runtime_versions')->label(FilamentHelp::label('Desired runtime versions', 'A value here means this edge is in a bounded fleet rollout or has version drift.'))
                        ->state(fn (Edge $record): string => self::formatRuntimeVersions($record->desired_runtime_versions, 'No rollout pending'))
                        ->columnSpanFull(),
                    TextEntry::make('listener_state')->label(FilamentHelp::label('Traffic listener', 'Ready when the gateway runs the latest configuration and at least one assigned cell is ready. Updating while the gateway loads a change; it keeps serving the previous one.'))->badge()
                        ->state(fn (Edge $record): string => $record->listenerState())
                        ->formatStateUsing(fn (string $state): string => match ($state) {
                            'ready' => 'Ready',
                            'updating' => 'Updating',
                            'not_ready' => 'Not ready',
                            default => 'Awaiting heartbeat',
                        })
                        ->color(fn (string $state): string => match ($state) {
                            'ready' => 'success',
                            'updating' => 'info',
                            'not_ready' => 'danger',
                            default => 'gray',
                        }),
                    TextEntry::make('capacity.gateway.ready')->label(FilamentHelp::label('Gateway process', 'The gateway has validated and activated a complete routing map.'))->badge()
                        ->formatStateUsing(fn (mixed $state): string => match ($state) {
                            true => 'Ready',
                            false => 'Not ready',
                            default => 'Awaiting heartbeat',
                        })
                        ->color(fn (mixed $state): string => match ($state) {
                            true => 'success',
                            false => 'danger',
                            default => 'gray',
                        }),
                    TextEntry::make('active_sequence')->label(FilamentHelp::label('Active configuration sequence', 'This edge’s monotonic deployment identity. Different edges do not need the same number. It is safe to grow and must not be reset.')),
                    TextEntry::make('capacity.gateway.active_revision')->label(FilamentHelp::label('Gateway map revision', 'Must match this edge’s active configuration sequence after convergence. It does not need to match another edge.'))->placeholder('Gateway not reporting'),
                    TextEntry::make('capacity.gateway.listeners')->label(FilamentHelp::label('Gateway listeners', 'Current bound HTTP and HTTPS service sockets.'))->placeholder('Gateway not reporting'),
                    TextEntry::make('capacity.gateway.routes')->label(FilamentHelp::label('Gateway routes', 'Current HTTP and HTTPS destination-address plus Host/SNI mappings, not a lifetime counter. Inspect assigned cells here and customer hostnames under Domains → DNS records.'))->placeholder('Gateway not reporting'),
                    TextEntry::make('cell_connections')->label(FilamentHelp::label('Active connections', 'Client connections open right now across this edge’s cells, as of the last heartbeat.'))
                        ->state(fn (Edge $record): ?int => is_array($record->capacity['cells'] ?? null) ? (int) collect($record->capacity['cells'])->sum('capacity.active_connections') : null)
                        ->placeholder('Cells not reporting'),
                    TextEntry::make('capacity.gateway.connections_accepted')->label(FilamentHelp::label('Gateway connections served', 'Connections the gateway has accepted and passed to a cell since it started. Zero means no client connection has reached this gateway yet.'))->numeric()->placeholder('Gateway not reporting'),
                    TextEntry::make('capacity.gateway.connections_active')->label(FilamentHelp::label('Gateway active connections', 'Client connections open through this edge gateway at the last heartbeat. It is a count at one moment, not a total; see Gateway connections served for the lifetime count.'))->placeholder('Gateway not reporting'),
                    TextEntry::make('capacity.gateway.errors')->label(FilamentHelp::label('Gateway errors', 'Bounded gateway error counter reported by the running process.'))->placeholder('Gateway not reporting'),
                    TextEntry::make('capacity.gateway.candidate_rejections')->label(FilamentHelp::label('Gateway rejected candidates', 'Configuration candidates rejected before activation because validation failed.'))->placeholder('Gateway not reporting'),
                    TextEntry::make('identity_certificate_expires_at')->label(FilamentHelp::label('Identity expires', 'Expiry time of the certificate used to authenticate this edge to the control plane.'))->dateTime()->placeholder('Not enrolled'),
                    TextEntry::make('upload_scanner')->label(FilamentHelp::label('Upload scanner', 'Shown for an edge whose service pool offers upload scanning. Unavailable means its cells get no answer from the scanner, so protected uploads are refused.'))->badge()
                        ->state(fn (Edge $record): string => $record->uploadScannerLabel())
                        ->color(fn (string $state): string => match ($state) {
                            'Ready' => 'success',
                            'Unavailable' => 'danger',
                            default => 'gray',
                        })
                        ->visible(fn (Edge $record): bool => $record->expectsUploadScanner()),
                    TextEntry::make('upload_signatures')->label(FilamentHelp::label('Virus signatures', 'When the signature database in use was published. The scanner checks for a new one once a day.'))
                        ->state(fn (Edge $record): ?CarbonImmutable => $record->uploadScannerSignaturesAt())->since()->dateTimeTooltip()->placeholder('Not reported')
                        ->visible(fn (Edge $record): bool => $record->expectsUploadScanner()),
                    TextEntry::make('capacity.upload_scanner.engine')->label(FilamentHelp::label('Scanner version', 'ClamAV version reported by the scanner.'))->placeholder('Not reported')
                        ->visible(fn (Edge $record): bool => $record->expectsUploadScanner()),
                    TextEntry::make('change_log_source')->label(FilamentHelp::label('Reads from', 'Where this edge last read the change log: a regional hub, or Control when no hub answered. Reported by the agent with each heartbeat.'))
                        ->state(fn (Edge $record): string => RegionalHubStatus::sourceLabel($record)),
                    TextEntry::make('served_log_sequence')->label(FilamentHelp::label('Served log sequence', 'The last change log sequence the agent had applied when it built what its cells serve. Reported by an edge that fills its store from the log.'))
                        ->state(fn (Edge $record): string => EdgeLogPosition::servedLabel($record)),
                    TextEntry::make('behind_the_log')->label(FilamentHelp::label('Behind the log', 'Published change log entries after the served sequence. A few for some seconds is normal; a number that stays or grows means the edge is not applying the log.'))
                        ->state(fn (Edge $record): string => EdgeLogPosition::behindLabel($record)),
                    TextEntry::make('capacity.last_rejection.reason')->label(FilamentHelp::label('Latest deployment rejection', 'Most recent reason a runtime configuration could not be activated.'))->placeholder('None reported')])]);
    }

    public static function table(Table $table): Table
    {
        return $table->columns([
            TextColumn::make('name')->searchable()->sortable()->extraCellAttributes(['class' => 'cdn-link-cell']),
            TextColumn::make('kind')->label('Kind')->badge()
                ->formatStateUsing(fn (string $state): string => match ($state) {
                    Edge::KIND_HUB => 'Hub', Edge::KIND_DNS => 'DNS node', default => 'PoP',
                })
                ->color(fn (string $state): string => $state === Edge::KIND_POP ? 'gray' : 'info')
                ->extraCellAttributes(fn (Edge $record): array => ['data-testid' => 'edge-kind-'.$record->kind]),
            TextColumn::make('status')->label('Status')
                ->state(fn (Edge $record): string => match (true) {
                    ! $record->enabled => 'Disabled',
                    $record->drained => 'Drained',
                    default => 'Enabled',
                })
                ->badge()
                ->color(fn (string $state): string => match ($state) {
                    'Enabled' => 'success',
                    'Drained' => 'warning',
                    default => 'gray',
                }),
            TextColumn::make('serving')->label('Serving')
                ->state(fn (Edge $record): string => $record->isServing() ? $record->servingLabel() : 'Not applicable')
                ->badge()
                ->color(fn (string $state): string => match ($state) {
                    'Serving' => 'success',
                    'Not serving' => 'danger',
                    default => 'gray',
                }),
            TextColumn::make('change_log_source')->label(FilamentHelp::label('Reads from', 'Where the edge last read the change log: a regional hub, or Control when no hub answered. A hub does not read from another hub.'))
                ->state(fn (Edge $record): string => $record->isServing() ? RegionalHubStatus::sourceLabel($record) : 'Not applicable')
                ->color(fn (Edge $record): string => ! $record->isServing() || $record->change_log_source !== null ? 'gray' : 'warning')
                ->extraCellAttributes(['data-testid' => 'edge-reads-from']),
            TextColumn::make('identity_authority')->label(FilamentHelp::label('Identity authority', 'Shown while the edge identity authority is being replaced. Old means this host still uses an identity from the authority that is going away. Finish the replacement only when no host says Old.'))
                ->visible(fn (): bool => IdentityAuthorityReplacement::running())
                ->state(fn (Edge $record): ?string => IdentityAuthorityReplacement::of($record))
                ->formatStateUsing(fn (string $state): string => $state === IdentityAuthorityReplacement::NEW ? 'New' : 'Old')
                ->badge()->placeholder('Not enrolled')
                ->color(fn (string $state): string => $state === IdentityAuthorityReplacement::NEW ? 'success' : 'warning')
                ->extraCellAttributes(fn (Edge $record): array => ['data-testid' => 'edge-identity-authority-'.$record->name]),
            TextColumn::make('country_code')->label('Location')->formatStateUsing(fn (string $state, Edge $record): string => $state === Edge::UNPLACED_CODE ? 'Not set' : $state.' / '.$record->continent_code),
            TextColumn::make('last_heartbeat_at')->label('Control last heard')->since()->placeholder('Never')->sortable()
                ->color(fn (Edge $record): string => $record->controlLinkFresh() ? 'gray' : 'warning'),
            TextColumn::make('agent_version')->label('Agent')->toggleable(isToggledHiddenByDefault: true),
            TextColumn::make('cells_count')->counts('cells')->label('Cells')->alignEnd()->toggleable(isToggledHiddenByDefault: true),
            TextColumn::make('desired_runtime_versions')->label('Version drift')->badge()
                ->state(fn (Edge $record): string => $record->desired_runtime_versions !== null && $record->desired_runtime_versions !== $record->runtime_versions ? 'Drifted' : 'Aligned')
                ->color(fn (string $state): string => $state === 'Drifted' ? 'warning' : 'success'),
            TextColumn::make('capacity.last_rejection.reason')->label('Deployment failure')->limit(40),
            TextColumn::make('runtime_versions_reported_at')->label('Version report')->since()->toggleable(isToggledHiddenByDefault: true),
            TextColumn::make('active_sequence')->label('Active revision')->sortable()->alignEnd()->toggleable(isToggledHiddenByDefault: true)])->recordActions([
                ViewAction::make()->iconButton(),
                EditAction::make()->iconButton()->visible(fn (Edge $record): bool => ! $record->isDnsNode()),
                ActionGroup::make([
                    self::removeAction(),
                    Action::make('enable')->icon('phosphor-check-circle')->visible(fn (Edge $record): bool => ! $record->enabled)->action(fn (Edge $record) => self::changeState($record, ['enabled' => true], 'edge.enable')),
                    Safeguard::confirm(Action::make('disable')->icon('phosphor-prohibit')->color('danger'), fn (Edge $record): ChangeImpact => self::impactOf($record, ['enabled' => false]))
                        ->visible(fn (Edge $record): bool => $record->enabled)
                        ->action(fn (Edge $record, array $data, Action $action) => Safeguard::apply($action, fn () => self::impactOf($record, ['enabled' => false]), $record, $record->name, $data, fn () => self::changeState($record, ['enabled' => false], 'edge.disable'))),
                    Safeguard::confirm(Action::make('drain')->icon('phosphor-pause-circle')->color('warning'), fn (Edge $record): ChangeImpact => self::impactOf($record, ['drained' => true]))
                        ->visible(fn (Edge $record): bool => $record->isServing() && ! $record->drained)
                        ->action(fn (Edge $record, array $data, Action $action) => Safeguard::apply($action, fn () => self::impactOf($record, ['drained' => true]), $record, $record->name, $data, fn () => self::changeState($record, ['drained' => true], 'edge.drain'))),
                    Action::make('undrain')->icon('phosphor-play-circle')->visible(fn (Edge $record): bool => $record->isServing() && $record->drained)->action(fn (Edge $record) => self::changeState($record, ['drained' => false], 'edge.undrain')),
                    Action::make('rotateIdentity')
                        ->label('Rotate identity')
                        ->icon('phosphor-arrows-clockwise')
                        ->color('danger')
                        ->visible(fn (Edge $record): bool => ! $record->isDnsNode())
                        ->url(fn (Edge $record): string => self::getUrl('view', [
                            'record' => $record,
                            'action' => 'rotateIdentity']))])->label('More')->icon('phosphor-dots-three')])->filters([
                                SelectFilter::make('kind')->label('Kind')->options([Edge::KIND_POP => 'PoP', Edge::KIND_HUB => 'Hub', Edge::KIND_DNS => 'DNS node']),
                            ])->defaultSort('name');
    }

    public static function getRelations(): array
    {
        return [PoolEndpointsRelationManager::class, CellsRelationManager::class, HubReadersRelationManager::class];
    }

    public static function removeAction(): Action
    {
        return Action::make('remove')
            ->label('Remove')
            ->icon('phosphor-trash')
            ->color('danger')
            ->extraAttributes(['data-testid' => 'edge-remove'])
            ->visible(fn (Edge $record): bool => ! $record->enabled)
            ->disabled(fn (Edge $record): bool => $record->isServing() && ! $record->drained)
            ->tooltip(fn (Edge $record): ?string => ! $record->isServing() || $record->drained ? null : 'Drain this edge before removing it.')
            ->requiresConfirmation()
            ->modalHeading('Remove edge')
            ->modalDescription('Remove this edge and its cells from the control plane. Retire the host separately through Fleet.')
            ->modalSubmitActionLabel('Remove edge')
            ->modalSubmitAction(fn (Action $action): Action => $action->extraAttributes(['data-testid' => 'edge-remove-confirm']))
            ->modalCancelAction(fn (Action $action): Action => $action->extraAttributes(['data-testid' => 'edge-remove-cancel']))
            ->successNotificationTitle('Edge removed')
            ->successRedirectUrl(fn (): string => self::getUrl('index'))
            ->action(function (Edge $record, Action $action): void {
                abort_unless(auth()->user()?->isAdmin(), 403);
                DB::transaction(function () use ($record): void {
                    $edge = Edge::query()->lockForUpdate()->findOrFail($record->getKey());
                    abort_if($edge->enabled || ($edge->isServing() && ! $edge->drained), 409, 'Drain and disable the edge before deletion.');
                    AuditLog::record(auth()->user(), 'edge.deleted', $edge, [], request()->ip());
                    $edge->delete();
                    ReconcilePlatformDnsIdentity::dispatchForRoutingChange(auth()->id());
                });
                $action->success();
            });
    }

    private static function formatBytes(int $bytes): string
    {
        $units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
        $value = (float) $bytes;
        $unit = 0;
        while ($value >= 1024 && $unit < count($units) - 1) {
            $value /= 1024;
            $unit++;
        }

        return ($unit === 0 ? number_format($value, 0) : number_format($value, $value < 10 ? 2 : 1)).' '.$units[$unit];
    }

    private static function formatRuntimeVersions(?array $versions, string $empty): string
    {
        if ($versions === null || $versions === []) {
            return $empty;
        }

        return collect(RuntimeVersions::COMPONENTS)
            ->map(fn (string $component): string => str_replace('_', ' ', $component).': '.($versions[$component] ?? 'Not reported'))
            ->implode("\n");
    }

    public static function getPages(): array
    {
        return [
            'index' => ListEdges::route('/'),
            'create' => CreateEdge::route('/create'),
            'view' => ViewEdge::route('/{record}'),
            'edit' => EditEdge::route('/{record}/edit'),
        ];
    }

    /** @param array<string, bool> $changes */
    private static function impactOf(Edge $edge, array $changes): ChangeImpact
    {
        return ServingGuard::impact(['edges' => [$edge->id => $changes]]);
    }

    private static function changeState(Edge $edge, array $changes, string $action): void
    {
        $edge->update($changes);
        AuditLog::record(auth()->user(), $action, $edge, [], request()->ip());
        ReconcilePlatformDnsIdentity::dispatch()->afterCommit();
    }
}
