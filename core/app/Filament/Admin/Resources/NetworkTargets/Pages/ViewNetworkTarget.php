<?php

namespace App\Filament\Admin\Resources\NetworkTargets\Pages;

use App\Filament\Admin\Resources\NetworkTargets\NetworkTargetResource;
use App\Models\NetworkTarget;
use Filament\Resources\Pages\ViewRecord;

class ViewNetworkTarget extends ViewRecord
{
    protected static string $resource = NetworkTargetResource::class;

    public function getTitle(): string
    {
        $target = $this->getRecord();
        assert($target instanceof NetworkTarget);

        return $target->name();
    }

    /** Overview and the related tables share one tab row at the top, as on the domain page. */
    public function hasCombinedRelationManagerTabsWithContent(): bool
    {
        return true;
    }

    public function getContentTabLabel(): ?string
    {
        return 'Overview';
    }

    protected function getHeaderActions(): array
    {
        return [NetworkTargetResource::readNowAction(), NetworkTargetResource::editAction()->color('gray'), NetworkTargetResource::deleteAction()];
    }
}
