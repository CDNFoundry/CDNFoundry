<?php

namespace App\Filament\Admin\Resources\NetworkTargets;

use App\Filament\Admin\Concerns\BelongsToInternetIntelligence;
use App\Filament\Admin\Resources\NetworkTargets\Pages\ListNetworkTargets;
use App\Filament\Admin\Resources\NetworkTargets\Pages\ViewNetworkTarget;
use App\Filament\Admin\Resources\NetworkTargets\RelationManagers\EventsRelationManager;
use App\Filament\Admin\Resources\NetworkTargets\RelationManagers\IncidentsRelationManager;
use App\Filament\Admin\Resources\NetworkTargets\RelationManagers\MeasurementsRelationManager;
use App\Filament\Admin\Resources\NetworkTargets\RelationManagers\RoutesRelationManager;
use App\Http\Controllers\Admin\InternetController;
use App\Models\NetworkTarget;
use App\Support\FilamentHelp;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\PublicSourceException;
use App\Support\Internet\RoutingSources;
use App\Support\Internet\TargetData;
use Carbon\CarbonImmutable;
use Filament\Actions\Action;
use Filament\Actions\ActionGroup;
use Filament\Actions\DeleteAction;
use Filament\Actions\EditAction;
use Filament\Actions\ViewAction;
use Filament\Forms\Components\CheckboxList;
use Filament\Forms\Components\Select;
use Filament\Forms\Components\TagsInput;
use Filament\Forms\Components\TextInput;
use Filament\Forms\Components\Toggle;
use Filament\Infolists\Components\TextEntry;
use Filament\Notifications\Notification;
use Filament\Resources\Resource;
use Filament\Schemas\Components\Section;
use Filament\Schemas\Schema;
use Filament\Support\Enums\Width;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Filters\SelectFilter;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Validation\ValidationException;

/** The addresses, names, networks and AS numbers that Internet Intelligence watches. */
class NetworkTargetResource extends Resource
{
    use BelongsToInternetIntelligence;

    protected static ?string $model = NetworkTarget::class;

    protected static ?string $slug = 'internet-targets';

    protected static ?string $recordTitleAttribute = 'value';

    protected static bool $isGloballySearchable = false;

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-crosshair';

    protected static ?string $navigationLabel = 'Watched targets';

    protected static ?string $modelLabel = 'target';

    protected static ?string $pluralModelLabel = 'Watched targets';

    protected static bool $hasTitleCaseModelLabel = false;

    public static function form(Schema $schema): Schema
    {
        $measured = fn (?NetworkTarget $record): bool => $record === null || $record->isMeasured();

        return $schema->columns(1)->components([
            TextInput::make('value')->label(FilamentHelp::label('What to watch', 'A host name or an address is measured from the edges. A network or an AS number is watched in the public routing tables only.'))
                ->required()->maxLength(253)->placeholder('www.example.com, 198.51.100.7, 2001:db8::/32 or AS64500')->hiddenOn('edit'),
            TextInput::make('label')->label('Name')->maxLength(80)->placeholder('Shop origin')->helperText('Shown instead of the address. Optional.'),
            Section::make('Measurements')->compact()->visible($measured)->description(fn (string $operation): ?string => $operation === 'create' ? 'Used for host names and addresses.' : null)->schema([
                CheckboxList::make('checks')->label(FilamentHelp::label('Checks', 'Ping and TCP measure delay and loss. Path lists the routers on the way. Path MTU finds the largest packet that passes. DNS reads the name, and HTTP and TLS opens the site.'))->options(TargetData::CHECKS)->default(array_keys(TargetData::CHECKS))->columns(['default' => 2, 'md' => 3])->required(),
                Select::make('scheme')->label(FilamentHelp::label('Protocol', 'Used by the HTTP and TLS check. With HTTP, no certificate is checked.'))->options(['https' => 'HTTPS', 'http' => 'HTTP'])->default('https')->selectablePlaceholder(false)->required()->native(false),
                TextInput::make('port')->label(FilamentHelp::label('Port', 'Used by the TCP check and by HTTP and TLS.'))->integer()->minValue(1)->maxValue(65535)->placeholder('443')->default(443)->required(),
                Select::make('interval_minutes')->label(FilamentHelp::label('Measure every', 'How often the edges measure this target. A shorter time finds a problem sooner and sends more test traffic.'))->options(TargetData::INTERVALS)->default(60)->selectablePlaceholder(false)->required()->native(false),
            ]),
            Section::make('Routing and alerts')->compact()->schema([
                TagsInput::make('expected_origins')->label(FilamentHelp::label('Expected origin AS numbers', 'An incident opens when another AS number announces the network. Leave it empty to accept any.'))->placeholder('64500')->helperText('Type a number and press Enter.'),
                Toggle::make('notify')->label(FilamentHelp::label('Notify about incidents', 'Sends the event Internet incident to the platform notification channels.'))->default(true),
                Toggle::make('enabled')->label(FilamentHelp::label('Watch this target', 'When off, nothing is measured or read. The history stays.'))->default(true),
            ]),
        ]);
    }

    public static function infolist(Schema $schema): Schema
    {
        return $schema->columns(1)->components([
            Section::make('Target')->columns(['default' => 1, 'sm' => 2, 'xl' => 4])->schema([
                TextEntry::make('value')->label('Watched')->copyable()->extraAttributes(['class' => 'cdn-code']),
                TextEntry::make('kind')->label('Kind')->formatStateUsing(fn (string $state): string => TargetData::KINDS[$state] ?? $state),
                TextEntry::make('enabled')->label('State')->badge()->formatStateUsing(fn (bool $state): string => $state ? 'Watched' : 'Paused')->color(fn (bool $state): string => $state ? 'success' : 'gray'),
                TextEntry::make('notify')->label('Notifications')->formatStateUsing(fn (bool $state): string => $state ? 'On' : 'Off'),
                TextEntry::make('checks')->label('Checks')->visible(fn (NetworkTarget $record): bool => $record->isMeasured())->state(fn (NetworkTarget $record): string => implode(', ', array_map(fn (string $check): string => TargetData::CHECKS[$check] ?? $check, $record->checks))),
                TextEntry::make('service')->label('Port')->visible(fn (NetworkTarget $record): bool => $record->isMeasured())->state(fn (NetworkTarget $record): string => "{$record->port}, ".strtoupper($record->scheme)),
                TextEntry::make('interval_minutes')->label('Measured every')->visible(fn (NetworkTarget $record): bool => $record->isMeasured())->formatStateUsing(fn (int $state): string => TargetData::INTERVALS[$state] ?? "{$state} minutes"),
                TextEntry::make('origins')->label('Expected origin AS')->state(fn (NetworkTarget $record): ?string => implode(', ', array_map(fn (int $asn): string => "AS{$asn}", $record->expected_origins)) ?: null)->placeholder('Any'),
            ]),
            Section::make('Where the data comes from')->columns(['default' => 1, 'md' => 3])->schema(array_map(
                fn (string $source, string $name): TextEntry => TextEntry::make("source_{$source}")->label($name)
                    ->state(fn (NetworkTarget $record): string => self::sourceState($record, $source))
                    ->helperText(fn (NetworkTarget $record): ?string => self::sourceTime($record, $source)),
                ['probes', ...array_keys(RoutingSources::NAMES)], ['Edges', ...array_values(RoutingSources::NAMES)])),
        ]);
    }

    /** What one source last said about the target, in words. A missing answer is never shown as a missing route. */
    public static function sourceState(NetworkTarget $target, string $source): string
    {
        if ($source === 'probes' && ! $target->isMeasured()) {
            return 'Not measured from edges';
        }
        if ($source !== 'probes' && ! InternetIntelligence::publicSources()) {
            return 'Turned off in Platform settings';
        }
        $state = $target->sources[$source] ?? null;
        if ($state === null) {
            return 'Not asked yet';
        }

        return ($state['error'] ?? null) === null ? 'Working' : (PublicSourceException::LABELS[$state['error']] ?? $state['error']);
    }

    private static function sourceTime(NetworkTarget $target, string $source): ?string
    {
        $state = $target->sources[$source] ?? [];
        $at = $state['checked_at'] ?? null;
        if ($at === null || ($source === 'probes' && ! $target->isMeasured())) {
            return null;
        }
        $good = ($state['error'] ?? null) !== null && isset($state['ok_at']) ? ', last answer '.CarbonImmutable::parse($state['ok_at'])->diffForHumans() : '';

        return 'Asked '.CarbonImmutable::parse($at)->diffForHumans().$good;
    }

    public static function table(Table $table): Table
    {
        return $table
            ->modifyQueryUsing(fn (Builder $query): Builder => $query->withCount(['incidents as open_incidents' => fn (Builder $incidents): Builder => $incidents->where('status', 'open')]))
            ->columns([
                TextColumn::make('value')->label('Target')->state(fn (NetworkTarget $record): string => $record->name())->searchable(['value', 'label'])->sortable()->weight('medium')->wrap(),
                TextColumn::make('kind')->formatStateUsing(fn (string $state): string => TargetData::KINDS[$state] ?? $state)->visibleFrom('md'),
                TextColumn::make('state')->badge()->state(fn (NetworkTarget $record): string => match (true) {
                    ! $record->enabled => 'Paused',
                    $record->getAttribute('open_incidents') > 0 => 'Incident open',
                    default => 'Watched',
                })->color(fn (string $state): string => ['Paused' => 'gray', 'Incident open' => 'danger'][$state] ?? 'success'),
                TextColumn::make('interval_minutes')->label('Measured every')->state(fn (NetworkTarget $record): ?string => $record->isMeasured() ? (TargetData::INTERVALS[$record->interval_minutes] ?? null) : null)->placeholder('Routing only')->visibleFrom('md'),
            ])
            ->recordUrl(fn (NetworkTarget $record): string => self::getUrl('view', ['record' => $record]))
            ->filters([SelectFilter::make('kind')->options(TargetData::KINDS)])
            ->recordActions([ActionGroup::make([
                ViewAction::make(),
                self::readNowAction(),
                self::editAction(),
                self::deleteAction(),
            ])->extraAttributes(['data-testid' => 'internet-target-menu'])])
            ->defaultSort('value')
            ->emptyStateIcon('phosphor-crosshair')
            ->emptyStateHeading('Nothing is watched')
            ->emptyStateDescription('Add an address, a host name, a network or an AS number to follow how it is reached and routed.');
    }

    public static function readNowAction(): Action
    {
        return Action::make('readNow')->label(fn (NetworkTarget $record): string => $record->isMeasured() ? 'Measure now' : 'Read routing now')->icon('phosphor-play')->color('gray')->extraAttributes(['data-testid' => 'internet-target-measure'])
            ->visible(fn (NetworkTarget $record): bool => $record->isMeasured() || InternetIntelligence::publicSources())
            ->action(function (NetworkTarget $record): void {
                $refusal = self::refusal(fn () => InternetController::readNow(request(), $record));
                $refusal === null
                    ? Notification::make()->success()->title('Asked')->body('Results appear here as the edges and the public sources answer.')->send()
                    : Notification::make()->warning()->title('Not measured')->body($refusal)->send();
            });
    }

    public static function editAction(): EditAction
    {
        return EditAction::make()->slideOver()->modalWidth(Width::TwoExtraLarge)->modalHeading(fn (NetworkTarget $record): string => "Edit {$record->name()}")->modalSubmitActionLabel('Save target')
            ->mutateRecordDataUsing(fn (array $data): array => array_intersect_key($data, array_flip(['label', 'checks', 'scheme', 'port', 'interval_minutes', 'expected_origins', 'notify', 'enabled'])))
            ->using(fn (NetworkTarget $record, array $data): NetworkTarget => self::save($data, $record));
    }

    public static function deleteAction(): DeleteAction
    {
        return DeleteAction::make()->modalHeading(fn (NetworkTarget $record): string => "Stop watching {$record->name()}?")
            ->modalDescription('Its measurements, routes and incidents are deleted too. To keep them, turn the target off instead.')->modalSubmitActionLabel('Delete target')
            ->using(fn (NetworkTarget $record): bool => InternetController::remove($record, request()));
    }

    /** @param array<string, mixed> $data */
    public static function save(array $data, ?NetworkTarget $target): NetworkTarget
    {
        abort_unless(self::canAccess(), 403);
        try {
            return InternetController::save($data, $target, request());
        } catch (ValidationException $exception) {
            throw ValidationException::withMessages(collect($exception->errors())->mapWithKeys(fn (array $messages, string $key): array => ['mountedActions.0.data.'.explode('.', $key)[0] => $messages])->all());
        }
    }

    public static function getRelations(): array
    {
        return [MeasurementsRelationManager::class, RoutesRelationManager::class, EventsRelationManager::class, IncidentsRelationManager::class];
    }

    public static function getPages(): array
    {
        return ['index' => ListNetworkTargets::route('/'), 'view' => ViewNetworkTarget::route('/{record}')];
    }
}
