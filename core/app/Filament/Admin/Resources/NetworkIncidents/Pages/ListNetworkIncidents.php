<?php

namespace App\Filament\Admin\Resources\NetworkIncidents\Pages;

use App\Filament\Admin\Resources\NetworkIncidents\NetworkIncidentResource;
use Filament\Resources\Pages\ListRecords;

class ListNetworkIncidents extends ListRecords
{
    protected static string $resource = NetworkIncidentResource::class;

    public function getSubheading(): string
    {
        return 'Problems that several measurements or both route collections agree on.';
    }
}
