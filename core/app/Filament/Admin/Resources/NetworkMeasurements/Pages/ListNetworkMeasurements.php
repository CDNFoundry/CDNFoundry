<?php

namespace App\Filament\Admin\Resources\NetworkMeasurements\Pages;

use App\Filament\Admin\Resources\NetworkMeasurements\NetworkMeasurementResource;
use Filament\Resources\Pages\ListRecords;

class ListNetworkMeasurements extends ListRecords
{
    protected static string $resource = NetworkMeasurementResource::class;

    public function getSubheading(): string
    {
        return 'What each edge measured, newest first.';
    }
}
