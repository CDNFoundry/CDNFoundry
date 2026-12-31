<?php

namespace App\Filament\Admin\Resources\NetworkEvents;

use App\Filament\Admin\Concerns\BelongsToInternetIntelligence;
use App\Filament\Admin\Resources\NetworkEvents\Pages\ListNetworkEvents;
use App\Models\NetworkEvent;
use App\Support\FilamentHelp;
use App\Support\Internet\InternetDetail;
use App\Support\Internet\RoutingSources;
use Filament\Actions\Action;
use Filament\Resources\Resource;
use Filament\Support\Enums\Width;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Filters\SelectFilter;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;

class NetworkEventResource extends Resource
{
    use BelongsToInternetIntelligence;

    protected static ?string $model = NetworkEvent::class;

    protected static ?string $slug = 'internet-routing-changes';

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-git-branch';

    protected static ?string $navigationLabel = 'Routing changes';

    protected static ?string $modelLabel = 'routing change';

    protected static ?string $pluralModelLabel = 'Routing changes';

    protected static bool $hasTitleCaseModelLabel = false;

    public static function canCreate(): bool
    {
        return false;
    }

    public static function table(Table $table): Table
    {
        return $table
            ->modifyQueryUsing(fn (Builder $query): Builder => $query->with('target'))
            ->columns([
                TextColumn::make('target')->state(fn (NetworkEvent $record): string => $record->target->name())->wrap(),
                ...self::columns(),
            ])
            ->recordAction('details')->recordActions([self::detailsAction()])->filters(self::filters())
            ->defaultSort('id', 'desc')->poll('30s')
            ->emptyStateIcon('phosphor-git-branch')->emptyStateHeading('No routing changes')
            ->emptyStateDescription('A change appears here when a route collection shows a target routed differently than before.');
    }

    /** @return list<TextColumn> */
    public static function columns(): array
    {
        return [
            TextColumn::make('kind')->label('Change')->formatStateUsing(fn (string $state): string => NetworkEvent::LABELS[$state] ?? $state),
            TextColumn::make('resource')->label('Network')->extraAttributes(['class' => 'cdn-code'])->visibleFrom('md'),
            TextColumn::make('source')->label(FilamentHelp::label('Seen by', 'The public route collection that saw the change. Each one is compared only with itself.'))->formatStateUsing(fn (string $state): string => RoutingSources::NAMES[$state] ?? $state)->visibleFrom('md'),
            TextColumn::make('occurred_at')->label('Seen')->since()->dateTimeTooltip(),
        ];
    }

    /** @return list<SelectFilter> */
    public static function filters(): array
    {
        return [SelectFilter::make('source')->label('Seen by')->options(RoutingSources::NAMES), SelectFilter::make('kind')->label('Change')->multiple()->options(NetworkEvent::LABELS)];
    }

    public static function detailsAction(): Action
    {
        return Action::make('details')->label('Details')->icon('phosphor-info')->color('gray')->iconButton()->extraAttributes(['data-testid' => 'internet-event-details'])
            ->slideOver()->modalWidth(Width::TwoExtraLarge)->modalSubmitAction(false)->modalCancelActionLabel('Close')
            ->modalHeading(fn (NetworkEvent $record): string => NetworkEvent::LABELS[$record->kind] ?? $record->kind)
            ->modalDescription(fn (NetworkEvent $record): string => $record->target->name())
            ->modalContent(fn (NetworkEvent $record) => view('filament.admin.tables.record-detail', ['testid' => 'internet-event-detail', 'sections' => InternetDetail::event($record)]));
    }

    public static function getPages(): array
    {
        return ['index' => ListNetworkEvents::route('/')];
    }
}
