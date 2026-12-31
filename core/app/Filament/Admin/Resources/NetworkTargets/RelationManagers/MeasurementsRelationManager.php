<?php

namespace App\Filament\Admin\Resources\NetworkTargets\RelationManagers;

use App\Filament\Admin\Resources\NetworkMeasurements\NetworkMeasurementResource;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Tables\Table;

class MeasurementsRelationManager extends RelationManager
{
    protected static string $relationship = 'measurements';

    protected static ?string $title = 'Measurements';

    public function table(Table $table): Table
    {
        return $table->columns(NetworkMeasurementResource::columns())->filters(NetworkMeasurementResource::filters())->recordAction('details')->recordActions([NetworkMeasurementResource::detailsAction()])
            ->defaultSort('id', 'desc')->poll('30s')
            ->emptyStateIcon('phosphor-gauge')->emptyStateHeading('No measurements')->emptyStateDescription('Results appear after the edges answer. A network or an AS number is not measured.');
    }
}
