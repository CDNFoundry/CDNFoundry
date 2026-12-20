<?php

namespace App\Filament\Admin\Resources\Edges\RelationManagers;

use App\Filament\Admin\Resources\Edges\EdgeResource;
use App\Models\Edge;
use App\Support\FilamentHelp;
use App\Support\RegionalHubStatus;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Enums\PaginationMode;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Model;

/** The edges whose latest heartbeat names this hub as the place they read the change log from. */
class HubReadersRelationManager extends RelationManager
{
    protected static string $relationship = 'readers';

    protected static ?string $title = 'Edges reading from this hub';

    public static function canViewForRecord(Model $ownerRecord, string $pageClass): bool
    {
        return $ownerRecord instanceof Edge && $ownerRecord->isHub();
    }

    public static function getBadge(Model $ownerRecord, string $pageClass): ?string
    {
        return number_format($ownerRecord instanceof Edge ? RegionalHubStatus::readers($ownerRecord)->count() : 0);
    }

    public function table(Table $table): Table
    {
        return $table->poll('5s')
            ->paginationMode(PaginationMode::Cursor)
            ->modifyQueryUsing(fn (Builder $query): Builder => RegionalHubStatus::readers($this->hub())->orderBy('name')->orderBy('id'))
            ->columns([
                TextColumn::make('name')->weight('medium')->url(fn (Edge $record): string => EdgeResource::getUrl('view', ['record' => $record])),
                TextColumn::make('country_code')->label('Location')->formatStateUsing(fn (string $state, Edge $record): string => $state.' / '.$record->continent_code),
                TextColumn::make('change_log_verified_sequence')->label(FilamentHelp::label('Verified sequence', 'The last change log sequence this edge has verified.'))
                    ->formatStateUsing(fn (mixed $state): string => is_numeric($state) ? number_format((int) $state) : 'Not reported')->alignEnd(),
                TextColumn::make('change_log_source_reported_at')->label('Source reported')->since(),
                TextColumn::make('last_heartbeat_at')->label('Control last heard')->since()->placeholder('Never'),
            ])
            ->emptyStateHeading('No edge reads from this hub')
            ->emptyStateDescription('An edge appears here after its agent reports this hub as its change log source.')
            ->emptyStateIcon('phosphor-git-branch');
    }

    private function hub(): Edge
    {
        $owner = $this->getOwnerRecord();
        assert($owner instanceof Edge);

        return $owner;
    }
}
