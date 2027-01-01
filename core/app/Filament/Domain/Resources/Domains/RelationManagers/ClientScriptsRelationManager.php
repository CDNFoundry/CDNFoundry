<?php

namespace App\Filament\Domain\Resources\Domains\RelationManagers;

use App\Http\Controllers\ClientSecurityController;
use App\Models\ClientScriptSighting;
use App\Models\Domain;
use Filament\Actions\Action;
use Filament\Notifications\Notification;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Filters\SelectFilter;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Model;

/**
 * The scripts and connections browsers reported on the domain's pages, with the day each was first seen. Only domains that opted in to
 * client-side security have rows. A script that first appears after the baseline window is new until someone acknowledges it:
 * a note that a person looked at it, which allows nothing and enforces nothing.
 */
class ClientScriptsRelationManager extends RelationManager
{
    protected static string $relationship = 'clientScriptSightings';

    protected static ?string $title = 'Scripts';

    public static function getBadge(Model $ownerRecord, string $pageClass): ?string
    {
        $new = $ownerRecord->clientScriptSightings()->whereNull('approved_at')->count();

        return $new > 0 ? (string) $new : null;
    }

    public static function canViewForRecord(Model $ownerRecord, string $pageClass): bool
    {
        return $ownerRecord->client_security !== null || $ownerRecord->clientScriptSightings()->exists();
    }

    public function table(Table $table): Table
    {
        return $table->heading('Scripts and connections')->recordAction(null)->recordUrl(null)
            ->columns([
                TextColumn::make('page_path')->label('Page')->limit(48)->tooltip(fn (ClientScriptSighting $record): ?string => strlen($record->page_path) > 48 ? $record->page_path : null),
                TextColumn::make('kind')->label('Type')->formatStateUsing(fn (string $state): string => $state === 'script' ? 'Script' : 'Connection'),
                TextColumn::make('resource')->label('Loaded from')->limit(48)->tooltip(fn (ClientScriptSighting $record): ?string => strlen($record->resource) > 48 ? $record->resource : null),
                TextColumn::make('first_seen_at')->label('First seen')->since()->dateTimeTooltip('Y-m-d H:i:s')->sortable(),
                TextColumn::make('status')->label('Status')->badge()
                    ->state(fn (ClientScriptSighting $record): string => $record->approved_at === null ? 'New' : 'Acknowledged')
                    ->tooltip(fn (string $state): ?string => $state === 'Acknowledged' ? 'Someone reviewed it. It is not marked as safe, and nothing is allowed or blocked.' : null)
                    ->color(fn (string $state): string => $state === 'New' ? 'warning' : 'gray'),
            ])
            ->filters([
                SelectFilter::make('status')->label('Status')->options(['new' => 'New', 'acknowledged' => 'Acknowledged'])
                    ->query(fn (Builder $query, array $data): Builder => match ($data['value'] ?? null) {
                        'new' => $query->whereNull('approved_at'),
                        'acknowledged' => $query->whereNotNull('approved_at'),
                        default => $query,
                    }),
                SelectFilter::make('kind')->label('Type')->options(['script' => 'Script', 'connection' => 'Connection']),
            ])->deferFilters(false)
            ->recordActions([
                Action::make('acknowledge')->label('Acknowledge')->icon('phosphor-check-circle')->extraAttributes(['data-testid' => 'client-script-acknowledge'])
                    ->visible(fn (ClientScriptSighting $record): bool => $record->approved_at === null)
                    ->action(function (ClientScriptSighting $record): void {
                        app(ClientSecurityController::class)->acknowledge(request(), $this->domain(), $record->id);
                        Notification::make()->success()->title('Acknowledged')->send();
                    }),
            ])
            ->headerActions([
                Action::make('acknowledgeAll')->label('Acknowledge all new')->icon('phosphor-checks')->requiresConfirmation()->extraAttributes(['data-testid' => 'client-script-acknowledge-all'])
                    ->modalHeading('Acknowledge every new script and connection?')
                    ->modalDescription('This records that you reviewed them. It does not allow, block, or trust any of them, and nothing changes for your visitors.')
                    ->visible(fn (): bool => $this->getOwnerRecord()->clientScriptSightings()->whereNull('approved_at')->exists())
                    ->action(function (): void {
                        app(ClientSecurityController::class)->acknowledge(request(), $this->domain());
                        Notification::make()->success()->title('All new scripts acknowledged')->send();
                    }),
            ])
            ->emptyStateHeading('No scripts reported yet')
            ->emptyStateDescription('Browsers report scripts and connections while visitors load your HTML pages. Reports arrive within a few minutes.')
            ->defaultSort('first_seen_at', 'desc')->defaultPaginationPageOption(25)->paginated([25, 50]);
    }

    private function domain(): Domain
    {
        /** @var Domain $domain */
        $domain = $this->getOwnerRecord();

        return $domain;
    }
}
