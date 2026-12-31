<?php

namespace App\Filament\Admin\Resources\NetworkEvents\Pages;

use App\Filament\Admin\Resources\NetworkEvents\NetworkEventResource;
use Filament\Resources\Pages\ListRecords;

class ListNetworkEvents extends ListRecords
{
    protected static string $resource = NetworkEventResource::class;

    public function getSubheading(): string
    {
        return 'What changed in the public routing of the watched targets.';
    }
}
