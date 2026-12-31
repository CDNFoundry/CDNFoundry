<?php

namespace App\Filament\Admin\Resources\NetworkTargets\RelationManagers;

use App\Filament\Admin\Resources\NetworkIncidents\NetworkIncidentResource;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Tables\Table;

class IncidentsRelationManager extends RelationManager
{
    protected static string $relationship = 'incidents';

    protected static ?string $title = 'Incidents';

    public function table(Table $table): Table
    {
        return $table->columns(NetworkIncidentResource::columns())->filters(NetworkIncidentResource::filters())->recordAction('details')->recordActions([NetworkIncidentResource::detailsAction()])
            ->defaultSort('id', 'desc')->poll('30s')
            ->emptyStateIcon('phosphor-check-circle')->emptyStateHeading('No incidents')->emptyStateDescription('An incident opens after an edge sees the same problem several times in a row.');
    }
}
