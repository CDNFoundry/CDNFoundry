<?php

namespace App\Filament\Admin\Resources\NetworkTargets\RelationManagers;

use App\Models\NetworkRoute;
use App\Support\FilamentHelp;
use App\Support\Internet\InternetDetail;
use App\Support\Internet\RoutingSources;
use App\Support\RecordDetail;
use Filament\Actions\Action;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Support\Enums\Width;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Filters\SelectFilter;
use Filament\Tables\Table;

/** Each state of the route and how long it lasted. The newest row of each collection is the present state. */
class RoutesRelationManager extends RelationManager
{
    protected static string $relationship = 'routes';

    protected static ?string $title = 'Routing';

    public function table(Table $table): Table
    {
        return $table->columns([
            TextColumn::make('source')->label('Seen by')->formatStateUsing(fn (string $state): string => RoutingSources::NAMES[$state] ?? $state),
            TextColumn::make('resource')->label('Network')->extraAttributes(['class' => 'cdn-code'])->visibleFrom('md'),
            TextColumn::make('state')->badge()->formatStateUsing(fn (string $state): string => $state === 'announced' ? 'Announced' : 'Not announced')->color(fn (string $state): string => $state === 'announced' ? 'success' : 'danger'),
            TextColumn::make('origin')->label('Origin AS')->state(fn (NetworkRoute $record): ?string => implode(', ', array_map(fn (int $asn): string => "AS{$asn}", $record->origins)) ?: null)->placeholder('None')->visibleFrom('md'),
            TextColumn::make('rpki_state')->label(FilamentHelp::label('RPKI', 'Whether a signed ROA allows this AS number to announce the network.'))->badge()->placeholder('Not checked')
                ->formatStateUsing(fn (string $state): string => InternetDetail::RPKI[$state] ?? $state)->color(fn (string $state): string => InternetDetail::RPKI_TONES[$state] ?? 'gray')->visibleFrom('md'),
            TextColumn::make('last_seen_at')->label('Last seen')->since()->dateTimeTooltip(),
        ])
            ->filters([SelectFilter::make('source')->label('Seen by')->options(RoutingSources::NAMES)])
            ->recordAction('details')
            ->recordActions([
                Action::make('details')->label('Details')->icon('phosphor-info')->color('gray')->iconButton()->extraAttributes(['data-testid' => 'internet-route-details'])
                    ->slideOver()->modalWidth(Width::TwoExtraLarge)->modalSubmitAction(false)->modalCancelActionLabel('Close')
                    ->modalHeading(fn (NetworkRoute $record): string => $record->resource)->modalDescription(fn (NetworkRoute $record): string => 'As seen by '.RoutingSources::NAMES[$record->source])
                    ->modalContent(fn (NetworkRoute $record) => view('filament.admin.tables.record-detail', ['testid' => 'internet-route-detail', 'sections' => [
                        ['title' => 'Route', 'rows' => InternetDetail::route($record->attributesToArray())],
                        ['title' => 'Time', 'rows' => [RecordDetail::row('First seen', $record->observed_at->toIso8601String(), 'time'), RecordDetail::row('Last seen', $record->last_seen_at->toIso8601String(), 'time')]],
                    ]])),
            ])
            ->defaultSort('id', 'desc')->poll('30s')
            ->emptyStateIcon('phosphor-share-network')->emptyStateHeading('No routing data')
            ->emptyStateDescription('Routing is read when Read public routing and registry data is on under Platform settings. A private address is never asked about.');
    }
}
