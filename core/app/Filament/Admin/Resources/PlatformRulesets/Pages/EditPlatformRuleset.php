<?php

namespace App\Filament\Admin\Resources\PlatformRulesets\Pages;

use App\Filament\Admin\Resources\PlatformRulesets\PlatformRulesetResource;
use App\Filament\Shared\EarlierValuesAction;
use App\Models\PlatformRuleset;
use App\Support\PlatformRulesets;
use Filament\Resources\Pages\EditRecord;
use Illuminate\Database\Eloquent\Model;

class EditPlatformRuleset extends EditRecord
{
    protected static string $resource = PlatformRulesetResource::class;

    protected function getHeaderActions(): array
    {
        return [EarlierValuesAction::make('platform_ruleset', fn (): string => (string) $this->record->getKey())];
    }

    protected function mutateFormDataBeforeFill(array $data): array
    {
        $data['domain_ids'] = $this->record->domains()->pluck('domains.id')->all();
        $data['enforced_domain_ids'] = PlatformRuleset::query()->findOrFail($this->record->getKey())->enforcedDomains()->pluck('domains.id')->all();

        return $data;
    }

    protected function handleRecordUpdate(Model $record, array $data): Model
    {
        return PlatformRulesets::saveRuleset($record, $data, auth()->user(), request()->ip())[0];
    }
}
