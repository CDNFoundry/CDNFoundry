<?php

namespace App\Filament\Admin\Resources\NetworkTargets\Pages;

use App\Filament\Admin\Resources\NetworkTargets\NetworkTargetResource;
use App\Models\NetworkTarget;
use App\Support\Internet\InternetIntelligence;
use Filament\Actions\CreateAction;
use Filament\Resources\Pages\ListRecords;
use Filament\Support\Enums\Width;

class ListNetworkTargets extends ListRecords
{
    protected static string $resource = NetworkTargetResource::class;

    public function getSubheading(): string
    {
        return NetworkTarget::query()->count().' of '.InternetIntelligence::MAX_TARGETS.' targets in use.';
    }

    protected function getHeaderActions(): array
    {
        return [
            CreateAction::make()->label('Watch a target')->icon('phosphor-plus')->extraAttributes(['data-testid' => 'internet-target-create'])
                ->slideOver()->modalWidth(Width::TwoExtraLarge)->modalHeading('Watch a target')->modalSubmitActionLabel('Watch target')->createAnother(false)
                ->using(fn (array $data): NetworkTarget => NetworkTargetResource::save($data, null)),
        ];
    }
}
