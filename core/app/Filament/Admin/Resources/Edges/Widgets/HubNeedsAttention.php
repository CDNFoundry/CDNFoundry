<?php

namespace App\Filament\Admin\Resources\Edges\Widgets;

use App\Models\Edge;
use App\Support\RegionalHubStatus;
use Filament\Widgets\Widget;
use Illuminate\Database\Eloquent\Model;

/** Lists only what is wrong with one regional hub; renders nothing when everything is fine. */
class HubNeedsAttention extends Widget
{
    public ?Model $record = null;

    protected string $view = 'filament.admin.resources.edges.widgets.hub-needs-attention';

    protected int|string|array $columnSpan = 'full';

    protected function getViewData(): array
    {
        return ['problems' => $this->record instanceof Edge ? RegionalHubStatus::problems($this->record) : []];
    }
}
