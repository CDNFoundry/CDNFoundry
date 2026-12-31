<?php

namespace App\Filament\Admin\Resources\NetworkTargets\RelationManagers;

use App\Filament\Admin\Resources\NetworkEvents\NetworkEventResource;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Tables\Table;

class EventsRelationManager extends RelationManager
{
    protected static string $relationship = 'events';

    protected static ?string $title = 'Routing changes';

    public function table(Table $table): Table
    {
        return $table->columns(NetworkEventResource::columns())->filters(NetworkEventResource::filters())->recordAction('details')->recordActions([NetworkEventResource::detailsAction()])
            ->defaultSort('id', 'desc')->poll('30s')
            ->emptyStateIcon('phosphor-git-branch')->emptyStateHeading('No routing changes')->emptyStateDescription('A change appears here when a route collection shows this target routed differently than before.');
    }
}
