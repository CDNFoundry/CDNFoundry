<?php

namespace App\Filament\Admin\Resources\PlatformRulesets\RelationManagers;

use App\Exceptions\SafeguardException;
use App\Filament\Shared\SecurityRuleForm;
use App\Models\PlatformRuleset;
use App\Models\PlatformRulesetRule;
use App\Support\FilamentHelp;
use App\Support\PlatformRulesets;
use App\Support\SecurityRuleData;
use Filament\Actions\Action;
use Filament\Actions\CreateAction;
use Filament\Actions\DeleteAction;
use Filament\Actions\EditAction;
use Filament\Notifications\Notification;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Schemas\Schema;
use Filament\Support\Enums\Width;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Model;

class RulesRelationManager extends RelationManager
{
    protected static string $relationship = 'rules';

    protected static ?string $title = 'Rules';

    public static function getBadge(Model $ownerRecord, string $pageClass): ?string
    {
        return number_format($ownerRecord->rules()->count());
    }

    public function form(Schema $schema): Schema
    {
        return $schema->columns(1)->components(SecurityRuleForm::fields(null, $this->ruleset()));
    }

    public function table(Table $table): Table
    {
        return $table->columns([
            TextColumn::make('priority')->label(FilamentHelp::label('Order', 'Rules run from the lowest number up, after every other platform ruleset that comes first and before the domain\'s own rules.'))->sortable(),
            TextColumn::make('name')->label('Rule')
                ->state(fn (PlatformRulesetRule $record): string => $record->name ?? SecurityRuleData::describe($record->conditions))
                ->description(fn (PlatformRulesetRule $record): ?string => collect([$record->name === null ? null : SecurityRuleData::describe($record->conditions), $record->rate_limit === null ? null : 'Limit: '.SecurityRuleData::describeRateLimit($record->rate_limit, $record->action).'.'])->filter()->implode(' ') ?: null)->wrap(),
            TextColumn::make('action')->badge()
                ->formatStateUsing(fn (string $state): string => SecurityRuleData::ACTION_LABELS[$state] ?? $state)
                ->color(fn (string $state): string => match ($state) {
                    'block' => 'danger', 'challenge' => 'warning', 'allow' => 'success', default => 'gray',
                }),
            TextColumn::make('enabled')->label('State')->badge()
                ->state(fn (PlatformRulesetRule $record): string => ! $record->enabled ? 'Disabled' : ($record->expires_at !== null && $record->expires_at->isPast() ? 'Ended' : ($record->mode === 'shadow' ? 'Shadow' : 'Enabled')))
                ->color(fn (string $state): string => match ($state) {
                    'Enabled' => 'success', 'Shadow' => 'warning', default => 'gray',
                })
                ->description(fn (PlatformRulesetRule $record): ?string => $record->expires_at === null || $record->expires_at->isPast() ? null : 'Ends '.$record->expires_at->diffForHumans()),
        ])->headerActions([
            CreateAction::make()->label('Add rule')->modalHeading('Add rule')->modalSubmitActionLabel('Add rule')->slideOver()->modalWidth(Width::TwoExtraLarge)->createAnother(false)
                ->using(fn (array $data, Action $action): PlatformRulesetRule => $this->save($action, null, $data)),
        ])->recordActions([
            Action::make('enforce')->label('Enforce')->icon('phosphor-shield-check')->color('warning')->requiresConfirmation()
                ->visible(fn (PlatformRulesetRule $record): bool => $record->getAttribute('enabled') && $record->getAttribute('mode') === 'shadow' && ! $record->getAttribute('expires_at')?->isPast())
                ->modalHeading('Enforce this rule?')
                ->modalDescription(fn (PlatformRulesetRule $record): string => 'It will '.($record->getAttribute('action') === 'block' ? 'block' : 'challenge').' matching requests'
                    .($record->getAttribute('rate_limit') === null ? '' : ' above its rate limit').' on '.number_format(PlatformRulesets::reachedDomains($this->ruleset())).' domains. Matched: '
                    .SecurityRuleForm::estimateSentence(null, $this->ruleset(), $record->getAttribute('conditions')))
                ->modalSubmitActionLabel('Enforce')
                ->action(fn (PlatformRulesetRule $record, Action $action) => $this->save($action, $record, [
                    ...$record->only(['name', 'conditions', 'rate_limit', 'action', 'priority', 'enabled', 'note']),
                    'expires_at' => $record->getAttribute('expires_at')?->toIso8601String(), 'mode' => 'enforce',
                ])),
            EditAction::make()->modalHeading('Edit rule')->modalSubmitActionLabel('Save rule')->slideOver()->modalWidth(Width::TwoExtraLarge)->using(fn (PlatformRulesetRule $record, array $data, Action $action): PlatformRulesetRule => $this->save($action, $record, $data)),
            DeleteAction::make()->using(fn (PlatformRulesetRule $record): bool => (bool) PlatformRulesets::deleteRule($this->getOwnerRecord(), $record, auth()->user(), request()->ip())),
        ])->defaultSort('priority')
            ->emptyStateHeading('No rules yet')
            ->emptyStateDescription('Add a rule to block, challenge, log, or rate limit requests on every domain this ruleset reaches.');
    }

    /** @param array<string, mixed> $data */
    private function save(Action $action, ?PlatformRulesetRule $rule, array $data): PlatformRulesetRule
    {
        try {
            return PlatformRulesets::saveRule($this->ruleset(), $rule, $data, auth()->user(), request()->ip(), $data['confirm_name'] ?? null)[0];
        } catch (SafeguardException $refusal) {
            Notification::make()->danger()->title('Change refused')->body($refusal->getMessage())->persistent()->send();
            $action->halt();

            throw $refusal;
        }
    }

    private function ruleset(): PlatformRuleset
    {
        /** @var PlatformRuleset $ruleset */
        $ruleset = $this->getOwnerRecord();

        return $ruleset;
    }
}
