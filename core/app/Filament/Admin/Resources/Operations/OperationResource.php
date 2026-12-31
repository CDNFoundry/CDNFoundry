<?php

namespace App\Filament\Admin\Resources\Operations;

use App\Filament\Admin\Resources\Operations\Pages\ListOperations;
use App\Jobs\ApplyPlatformDnsSettings;
use App\Jobs\DispatchOriginTest;
use App\Jobs\ImportDnsZone;
use App\Jobs\ReconcileAllDnsZones;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Jobs\ReconcileDnsZone;
use App\Jobs\ReconcileEdgeDomain;
use App\Jobs\TestDnsCluster;
use App\Jobs\VerifyDomainNameservers;
use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\Operation;
use App\Models\User;
use App\Support\RecordDetail;
use Carbon\CarbonImmutable;
use Filament\Actions\Action;
use Filament\Actions\BulkAction;
use Filament\Actions\BulkActionGroup;
use Filament\Notifications\Notification;
use Filament\Resources\Resource;
use Filament\Support\Enums\Width;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Filters\Filter;
use Filament\Tables\Filters\SelectFilter;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Collection;

class OperationResource extends Resource
{
    private const TYPES = [
        'platform_dns_identity.update' => 'Platform DNS identity update',
        'domain.nameservers_verify' => 'Domain nameserver verification',
        'dns.zone_reconcile' => 'DNS zone reconciliation',
        'dns.zone_import' => 'DNS zone import',
        'dns.cluster_test' => 'DNS cluster test',
        'dns.global_reconcile' => 'Global DNS reconciliation',
        'edge.domain_reconcile' => 'Edge domain deployment',
        'edge.origin_test' => 'Edge origin test',
        'internet.lookup' => 'Internet lookup',
        'internet.measure' => 'Internet measurement',
        'edge.global_reconcile' => 'Global edge reconciliation',
        'tls.managed_certificate' => 'Managed certificate',
    ];

    private const RETRYABLE = [
        'platform_dns_identity.update', 'domain.nameservers_verify', 'dns.zone_reconcile', 'dns.zone_import', 'dns.cluster_test',
        'dns.global_reconcile', 'edge.domain_reconcile', 'edge.origin_test', 'edge.global_reconcile',
    ];

    protected static ?string $model = Operation::class;

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-clock';

    /** Mark failed operations as reviewed so they stop raising health alarms; the history stays. */
    public static function acknowledge(iterable $operations): int
    {
        $count = 0;
        foreach ($operations as $operation) {
            if ($operation->status !== 'failed' || $operation->acknowledged_at !== null) {
                continue;
            }
            $operation->update(['acknowledged_at' => now(), 'acknowledged_by' => auth()->id()]);
            AuditLog::record(auth()->user(), 'operation.failure_acknowledged', $operation, [], request()->ip());
            $count++;
        }

        return $count;
    }

    public static function failedUrl(): string
    {
        return static::getUrl(parameters: [
            'filters' => ['unresolved' => ['isActive' => true]],
        ], panel: 'admin');
    }

    public static function table(Table $table): Table
    {
        return $table
            ->modifyQueryUsing(fn (Builder $query): Builder => $query->with(['actor', 'acknowledgedBy']))
            ->columns([
                TextColumn::make('type')->formatStateUsing(fn (string $state): string => self::typeLabel($state))->searchable(['type', 'id'])->sortable(),
                TextColumn::make('domain')->label('Domain')->placeholder('Platform')->limit(28)
                    ->state(fn (Operation $record): ?string => self::domainName($record)),
                TextColumn::make('status')->badge()->sortable()
                    ->formatStateUsing(fn ($state, Operation $record): string => self::statusLabel($record))
                    ->color(fn (Operation $record): string => match (true) {
                        $record->status === 'failed' && $record->acknowledged_at !== null => 'gray',
                        $record->status === 'succeeded' => 'success',
                        $record->status === 'failed' => 'danger',
                        $record->status === 'running' => 'info',
                        default => 'gray',
                    }),
                TextColumn::make('error')->searchable()->limit(28)->visibleFrom('md')
                    ->tooltip(fn (Operation $record): ?string => strlen((string) $record->error) > 28 ? $record->error : null),
                TextColumn::make('actor.email')->label('Requested by')->placeholder('System')->toggleable(isToggledHiddenByDefault: true),
                TextColumn::make('created_at')->label('Requested')->since()->sortable()
                    ->tooltip(fn (Operation $record): string => $record->created_at->format('Y-m-d H:i:s').' UTC'),
                TextColumn::make('duration')->state(fn (Operation $record): string => $record->started_at === null ? 'Not started'
                    : $record->started_at->diffForHumans($record->finished_at ?? now(), true))->toggleable(isToggledHiddenByDefault: true),
            ])
            ->recordAction('details')
            ->filters([
                Filter::make('unresolved')->label('Unresolved failures')->toggle()
                    ->query(fn (Builder $query): Builder => $query->scopes(['unresolvedFailures'])),
                SelectFilter::make('status')->multiple()->options([
                    'pending' => 'Pending',
                    'running' => 'Running',
                    'succeeded' => 'Succeeded',
                    'failed' => 'Failed',
                ]),
                SelectFilter::make('type')->multiple()->options(self::TYPES),
                SelectFilter::make('actor')->relationship('actor', 'email')->searchable()->preload(),
            ])
            ->recordActions([
                Action::make('details')->label('Details')->icon('phosphor-info')->color('gray')->iconButton()
                    ->extraAttributes(['data-testid' => 'operation-row-details'])
                    ->slideOver()->modalWidth(Width::TwoExtraLarge)->modalSubmitAction(false)->modalCancelActionLabel('Close')
                    ->modalHeading(fn (Operation $record): string => self::typeLabel($record->type))
                    ->modalDescription(fn (Operation $record): string => self::statusLabel($record).', requested '.$record->created_at->diffForHumans())
                    ->modalContent(fn (Operation $record) => view('filament.admin.tables.record-detail', ['sections' => self::detail($record), 'testid' => 'operation-row-detail'])),
                Action::make('acknowledge')->icon('phosphor-check')->iconButton()
                    ->tooltip('Acknowledge: mark this failure as reviewed. It stops counting as degraded health; the record stays.')
                    ->visible(fn (Operation $record): bool => $record->status === 'failed' && $record->acknowledged_at === null)
                    ->requiresConfirmation()
                    ->action(function (Operation $record): void {
                        self::acknowledge([$record]);
                        Notification::make()->success()->title('Failure acknowledged')->send();
                    }),
                Action::make('retry')->icon('phosphor-arrow-clockwise')->iconButton()->tooltip('Retry')
                    ->visible(fn (Operation $record): bool => $record->status === 'failed'
                        && in_array($record->type, self::RETRYABLE, true) && ! $record->targetsRemovedDomain())
                    ->requiresConfirmation()
                    ->action(function (Operation $record): void {
                        abort_unless(in_array($record->type, self::RETRYABLE, true), 422, 'Unsupported operation type.');
                        $record->update(['status' => 'pending', 'error' => null, 'finished_at' => null, 'acknowledged_at' => null, 'acknowledged_by' => null]);
                        AuditLog::record(auth()->user(), 'operation.retry_requested', $record, [], request()->ip());
                        match ($record->type) {
                            'platform_dns_identity.update' => ApplyPlatformDnsSettings::dispatch($record->getKey()),
                            'domain.nameservers_verify' => VerifyDomainNameservers::dispatch((int) $record->input['domain_id']),
                            'dns.zone_reconcile' => ReconcileDnsZone::dispatch((int) $record->input['domain_id']),
                            'dns.zone_import' => ImportDnsZone::dispatch($record->getKey()),
                            'dns.cluster_test' => TestDnsCluster::dispatch($record->getKey()),
                            'dns.global_reconcile' => ReconcileAllDnsZones::dispatch($record->getKey()),
                            'edge.domain_reconcile' => ReconcileEdgeDomain::dispatch((int) $record->input['domain_id']),
                            'edge.origin_test' => DispatchOriginTest::dispatch($record->getKey()),
                            'edge.global_reconcile' => ReconcileAllEdgeDomains::dispatch($record->getKey()),
                        };
                        Notification::make()->success()->title('Operation queued for retry')->send();
                    }),
            ])
            ->toolbarActions([
                BulkActionGroup::make([
                    BulkAction::make('acknowledge')->label('Acknowledge failures')->icon('phosphor-check')->requiresConfirmation()
                        ->action(function (Collection $records): void {
                            Notification::make()->success()->title(self::acknowledge($records).' failure(s) acknowledged')->send();
                        })->deselectRecordsAfterCompletion(),
                ]),
            ])
            ->defaultSort('created_at', 'desc')
            ->poll('10s')
            ->paginated([25, 50, 100])
            ->defaultPaginationPageOption(25);
    }

    public static function typeLabel(string $type): string
    {
        return self::TYPES[$type] ?? RecordDetail::label(str_replace('.', '_', $type));
    }

    private static function statusLabel(Operation $record): string
    {
        $status = ucfirst(str_replace('_', ' ', (string) $record->status));

        return $record->status === 'failed' && $record->acknowledged_at !== null ? $status.', acknowledged' : $status;
    }

    private static function domainName(Operation $record): ?string
    {
        $domainId = $record->domain_id ?? ($record->input['domain_id'] ?? null);

        return filled($domainId) ? (Domain::nameFor($domainId) ?? 'Removed domain') : null;
    }

    /** @return list<array{title: string, rows: list<array<string, mixed>>, text?: string}> */
    public static function detail(Operation $record): array
    {
        /** @var User|null $actor */
        $actor = $record->actor;
        /** @var User|null $acknowledgedBy */
        $acknowledgedBy = $record->acknowledgedBy;
        $acknowledged = $record->acknowledged_at === null ? null
            : RecordDetail::row('Acknowledged', CarbonImmutable::parse($record->acknowledged_at)->toIso8601String(), 'time');
        $summary = array_values(array_filter([
            RecordDetail::row('Domain', self::domainName($record) ?? 'Platform'),
            RecordDetail::row('Requested by', $actor === null ? 'System' : $actor->email),
            $acknowledgedBy === null ? null : RecordDetail::row('Acknowledged by', $acknowledgedBy->email),
            $record->attempts === null ? null : RecordDetail::row('Attempts', (string) $record->attempts),
            RecordDetail::row('Operation ID', (string) $record->getKey(), 'code', true),
        ]));
        $timing = array_values(array_filter([
            RecordDetail::row('Requested', $record->created_at->toIso8601String(), 'time'),
            $record->started_at === null ? RecordDetail::row('Started', 'Not started') : RecordDetail::row('Started', $record->started_at->toIso8601String(), 'time'),
            $record->finished_at === null ? null : RecordDetail::row('Finished', $record->finished_at->toIso8601String(), 'time'),
            $record->started_at === null ? null : RecordDetail::row('Duration', $record->started_at->diffForHumans($record->finished_at ?? now(), true)),
            $acknowledged,
        ]));

        return array_values(array_filter([
            ['title' => 'Error', 'rows' => [], 'text' => filled($record->error) ? (string) $record->error : null],
            ['title' => 'Summary', 'rows' => $summary],
            ['title' => 'Timing', 'rows' => $timing],
            ['title' => 'Input', 'rows' => RecordDetail::rows((array) $record->input)],
            ['title' => 'Result', 'rows' => RecordDetail::rows((array) $record->result)],
        ], fn (array $section): bool => $section['rows'] !== [] || ($section['text'] ?? null) !== null));
    }

    public static function canCreate(): bool
    {
        return false;
    }

    public static function getPages(): array
    {
        return ['index' => ListOperations::route('/')];
    }
}
