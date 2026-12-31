<?php

namespace App\Filament\Admin\Resources\NetworkIncidents;

use App\Filament\Admin\Concerns\BelongsToInternetIntelligence;
use App\Filament\Admin\Resources\NetworkIncidents\Pages\ListNetworkIncidents;
use App\Models\NetworkIncident;
use App\Support\FilamentHelp;
use App\Support\Internet\InternetDetail;
use Filament\Actions\Action;
use Filament\Resources\Resource;
use Filament\Support\Enums\Width;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Filters\SelectFilter;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;

class NetworkIncidentResource extends Resource
{
    use BelongsToInternetIntelligence;

    protected static ?string $model = NetworkIncident::class;

    protected static ?string $slug = 'internet-incidents';

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-warning-circle';

    protected static ?string $navigationLabel = 'Network incidents';

    protected static ?string $modelLabel = 'network incident';

    protected static ?string $pluralModelLabel = 'Network incidents';

    protected static bool $hasTitleCaseModelLabel = false;

    public static function canCreate(): bool
    {
        return false;
    }

    public static function table(Table $table): Table
    {
        return $table
            ->modifyQueryUsing(fn (Builder $query): Builder => $query->with('target'))
            ->columns(self::columns())
            ->recordAction('details')
            ->recordActions([self::detailsAction()])
            ->filters(self::filters())
            ->defaultSort('started_at', 'desc')->poll('30s')
            ->emptyStateIcon('phosphor-check-circle')
            ->emptyStateHeading('No incidents')
            ->emptyStateDescription('An incident opens after an edge sees the same problem several times in a row.');
    }

    /** @return list<TextColumn> */
    public static function columns(): array
    {
        return [
            TextColumn::make('title')->label('Incident')->wrap(),
            TextColumn::make('status')->badge()->formatStateUsing(fn (string $state): string => $state === 'open' ? 'Open' : 'Recovered')->color(fn (string $state): string => $state === 'open' ? 'danger' : 'success'),
            TextColumn::make('confidence')->label(FilamentHelp::label('Confidence', 'How many independent places saw it. Low means that one edge or one route collection alone saw it.'))->formatStateUsing(fn (string $state): string => ucfirst($state))->visibleFrom('md'),
            TextColumn::make('started_at')->label('Started')->since()->dateTimeTooltip(),
            TextColumn::make('recovered_at')->label('Recovered')->since()->dateTimeTooltip()->placeholder('Not yet')->visibleFrom('md'),
        ];
    }

    /** @return list<SelectFilter> */
    public static function filters(): array
    {
        return [
            SelectFilter::make('status')->options(['open' => 'Open', 'recovered' => 'Recovered']),
            SelectFilter::make('kind')->label('Problem')->multiple()->options(NetworkIncident::LABELS),
        ];
    }

    public static function detailsAction(): Action
    {
        return Action::make('details')->label('Details')->icon('phosphor-info')->color('gray')->iconButton()->extraAttributes(['data-testid' => 'internet-incident-details'])
            ->slideOver()->modalWidth(Width::TwoExtraLarge)->modalSubmitAction(false)->modalCancelActionLabel('Close')
            ->modalHeading(fn (NetworkIncident $record): string => $record->title)
            ->modalDescription(fn (NetworkIncident $record): string => $record->target->name())
            ->modalContent(fn (NetworkIncident $record) => view('filament.admin.tables.record-detail', ['sections' => InternetDetail::incident($record), 'testid' => 'internet-incident-detail']));
    }

    public static function getPages(): array
    {
        return ['index' => ListNetworkIncidents::route('/')];
    }
}
