<?php

namespace App\Filament\Admin\Resources\NetworkMeasurements;

use App\Filament\Admin\Concerns\BelongsToInternetIntelligence;
use App\Filament\Admin\Resources\NetworkMeasurements\Pages\ListNetworkMeasurements;
use App\Models\NetworkMeasurement;
use App\Support\FilamentHelp;
use App\Support\Internet\InternetDetail;
use Filament\Actions\Action;
use Filament\Resources\Resource;
use Filament\Support\Enums\Width;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Enums\PaginationMode;
use Filament\Tables\Filters\SelectFilter;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;

class NetworkMeasurementResource extends Resource
{
    use BelongsToInternetIntelligence;

    protected static ?string $model = NetworkMeasurement::class;

    protected static ?string $slug = 'internet-measurements';

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-gauge';

    protected static ?string $navigationLabel = 'Measurements';

    protected static ?string $modelLabel = 'measurement';

    protected static ?string $pluralModelLabel = 'Measurements';

    protected static bool $hasTitleCaseModelLabel = false;

    public static function canCreate(): bool
    {
        return false;
    }

    public static function table(Table $table): Table
    {
        return $table
            ->modifyQueryUsing(fn (Builder $query): Builder => $query->with('target'))
            ->paginationMode(PaginationMode::Cursor)
            ->columns([
                TextColumn::make('subject')->label('Target')->state(fn (NetworkMeasurement $record): string => $record->target?->name() ?? $record->host ?? $record->address)->wrap(),
                ...self::columns(),
            ])
            ->recordAction('details')->recordActions([self::detailsAction()])->filters(self::filters())
            ->defaultSort('id', 'desc')->poll('30s')
            ->emptyStateIcon('phosphor-gauge')->emptyStateHeading('No measurements')
            ->emptyStateDescription('Watch a target, or measure an address under Look up and measure.');
    }

    /** @return list<TextColumn> */
    public static function columns(): array
    {
        return [
            TextColumn::make('edge_name')->label('Edge'),
            TextColumn::make('address')->extraAttributes(['class' => 'cdn-code'])->visibleFrom('md'),
            TextColumn::make('outcome')->label('Result')->badge()->state(fn (NetworkMeasurement $record): string => InternetDetail::outcome($record))
                ->color(fn (NetworkMeasurement $record): string => str_replace('neutral', 'gray', InternetDetail::tone($record))),
            TextColumn::make('latency_ms')->label('Latency')->formatStateUsing(fn (float $state): ?string => InternetDetail::ms($state))->placeholder('None')->alignEnd()->visibleFrom('md'),
            TextColumn::make('loss_percent')->label(FilamentHelp::label('Loss', 'Lost ping packets. Some networks never answer ping, which is not loss.'))->formatStateUsing(fn (float $state): string => round($state, 1).'%')->placeholder('None')->alignEnd()->visibleFrom('md'),
            TextColumn::make('created_at')->label('Measured')->since()->dateTimeTooltip(),
        ];
    }

    /** @return list<SelectFilter> */
    public static function filters(): array
    {
        return [
            SelectFilter::make('family')->label('Address family')->options([4 => 'IPv4', 6 => 'IPv6']),
            SelectFilter::make('reachable')->label('Result')->options([1 => 'Answers', 0 => 'No answer']),
        ];
    }

    public static function detailsAction(): Action
    {
        return Action::make('details')->label('Details')->icon('phosphor-info')->color('gray')->iconButton()->extraAttributes(['data-testid' => 'internet-measurement-details'])
            ->slideOver()->modalWidth(Width::TwoExtraLarge)->modalSubmitAction(false)->modalCancelActionLabel('Close')
            ->modalHeading(fn (NetworkMeasurement $record): string => $record->host ?? $record->address)
            ->modalDescription(fn (NetworkMeasurement $record): string => "Measured by {$record->edge_name} over IPv{$record->family}")
            ->modalContent(fn (NetworkMeasurement $record) => view('filament.admin.tables.record-detail', ['sections' => InternetDetail::measurement($record), 'testid' => 'internet-measurement-detail']));
    }

    public static function getPages(): array
    {
        return ['index' => ListNetworkMeasurements::route('/')];
    }
}
