<?php

namespace App\Filament\Domain\Resources\Domains\RelationManagers;

use App\Filament\Domain\Resources\Domains\RelationManagers\Concerns\ChecksOriginCertificates;
use App\Filament\Domain\Resources\Domains\RelationManagers\Concerns\SyncsDomainPage;
use App\Models\Domain;
use App\Models\OriginPool;
use App\Support\FilamentHelp;
use App\Support\LoadBalancing;
use App\Support\OriginCertificateCheck;
use App\Support\OriginData;
use App\Support\OriginPoolData;
use Filament\Actions\CreateAction;
use Filament\Actions\DeleteAction;
use Filament\Actions\EditAction;
use Filament\Forms\Components\Repeater;
use Filament\Forms\Components\Select;
use Filament\Forms\Components\TextInput;
use Filament\Forms\Components\Toggle;
use Filament\Notifications\Notification;
use Filament\Resources\RelationManagers\RelationManager;
use Filament\Schemas\Components\Section;
use Filament\Schemas\Components\Utilities\Get;
use Filament\Schemas\Schema;
use Filament\Support\Enums\Width;
use Filament\Support\Exceptions\Halt;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Validation\ValidationException;
use Symfony\Component\HttpKernel\Exception\HttpException;

/** The origin pools of a domain. Which records use a pool is chosen on the record, on the DNS tab. */
class OriginPoolsRelationManager extends RelationManager
{
    use ChecksOriginCertificates;
    use SyncsDomainPage;

    protected static string $relationship = 'originPools';

    protected static ?string $title = 'Origin pools (LB)';

    public static function canViewForRecord(Model $ownerRecord, string $pageClass): bool
    {
        // With the platform switch off the tab stays only where pools exist, so they can still be removed.
        return $ownerRecord instanceof Domain && parent::canViewForRecord($ownerRecord, $pageClass)
            && (LoadBalancing::enabled() || $ownerRecord->originPools()->exists());
    }

    public static function getBadge(Model $ownerRecord, string $pageClass): ?string
    {
        return number_format($ownerRecord instanceof Domain ? $ownerRecord->originPools()->count() : 0);
    }

    public function isReadOnly(): bool
    {
        return false;
    }

    public function form(Schema $schema): Schema
    {
        return $schema->columns(1)->components([
            TextInput::make('name')->label(FilamentHelp::label('Name', 'Lower case letters, digits, hyphens and underscores.'))
                ->required()->maxLength(40)->regex(OriginPoolData::NAME_PATTERN)->placeholder('singapore'),
            Repeater::make('origins')->label(FilamentHelp::label('Origins', 'Requests are spread over the enabled origins by weight. Every origin must serve the same content, because the cache does not record which one answered.'))
                ->minItems(1)->maxItems(OriginPoolData::MAX_ORIGINS_PER_POOL)->defaultItems(1)->required()->addActionLabel('Add origin')
                ->columns(['default' => 1, 'sm' => 2])->schema([
                    TextInput::make('host')->label('Address or hostname')->required()->maxLength(253)->placeholder('origin.example.com'),
                    TextInput::make('weight')->label(FilamentHelp::label('Weight', 'From 1 to 100. An origin with weight 3 receives three times as many requests as one with weight 1.'))
                        ->integer()->required()->minValue(1)->maxValue(100)->default(1),
                    Select::make('scheme')->label('Scheme')->options(['https' => 'HTTPS', 'http' => 'HTTP'])->required()->default('https')->selectablePlaceholder(false)->live(),
                    Select::make('port')->label('Port')->options(array_combine(OriginData::ALLOWED_PORTS, array_map(strval(...), OriginData::ALLOWED_PORTS)))->required()->default(443)->selectablePlaceholder(false),
                    TextInput::make('host_header')->label('Host header')->required()->maxLength(253)->placeholder('www.example.com'),
                    TextInput::make('sni')->label('TLS server name')->maxLength(253)->placeholder('Same as the Host header')->visible(fn (Get $get): bool => $get('scheme') !== 'http'),
                    Toggle::make('verify_tls')->label(FilamentHelp::label('Verify the certificate', 'The edge checks that the server has a valid certificate for its TLS server name. Turn it off only for a self-signed certificate.'))->default(true)->visible(fn (Get $get): bool => $get('scheme') !== 'http'),
                    Toggle::make('enabled')->label('Enabled')->default(true),
                    FilamentHelp::keyExchange('key_exchange')->visible(fn (Get $get): bool => $get('scheme') !== 'http'),
                    Section::make('Timeouts and retries')->compact()->collapsed()->columnSpanFull()->columns(['default' => 1, 'sm' => 2])->schema([
                        TextInput::make('connect_timeout_ms')->label('Connect timeout (ms)')->integer()->required()->minValue(100)->maxValue(10000)->default(1000),
                        TextInput::make('response_timeout_ms')->label('Response timeout (ms)')->integer()->required()->minValue(500)->maxValue(60000)->default(5000),
                        TextInput::make('retry_count')->label('Retries')->integer()->required()->minValue(0)->maxValue(2)->default(1),
                        Toggle::make('websocket')->label('WebSocket')->default(false),
                    ]),
                ]),
            Select::make('steering')->label(FilamentHelp::label('Steering', 'Weighted spreads requests by weight. Fastest sends them to the healthy origin that answers its health check soonest, and needs the health check.'))
                ->options(['weighted' => 'Weighted', 'latency' => 'Fastest healthy origin'])->required()->default('weighted')->selectablePlaceholder(false)->live(),
            Section::make('Health check')->compact()->description('The edges request a path from every origin and leave out one that fails, before visitors reach it. A 2xx or 3xx answer is healthy.')
                ->columns(['default' => 1, 'sm' => 2])->schema([
                    Toggle::make('health_check_enabled')->label('Check the origins')->live()->columnSpanFull()
                        ->accepted(fn (Get $get): bool => $get('steering') === 'latency')->validationMessages(['accepted' => 'Steering by the fastest origin needs the health check.']),
                    TextInput::make('health_check.path')->label('Path')->required()->maxLength(1024)->regex('/^\/[!-~]*$/D')->default('/')
                        ->visible(fn (Get $get): bool => (bool) $get('health_check_enabled')),
                    ...array_map(fn (array $field): TextInput => TextInput::make('health_check.'.$field[0])->label(FilamentHelp::label($field[1], $field[2]))
                        ->integer()->required()->minValue($field[3])->maxValue($field[4])->default($field[5])
                        ->visible(fn (Get $get): bool => (bool) $get('health_check_enabled')), [
                            ['interval_seconds', 'Interval (seconds)', 'How often each edge cell asks.', 10, 3600, 30],
                            ['failure_threshold', 'Failures to leave out', 'Failed checks or requests in a row.', 1, 20, 3],
                            ['recovery_threshold', 'Successes to return', 'Good checks in a row.', 1, 20, 2],
                            ['hold_down_seconds', 'Hold-down (seconds)', 'An origin stays out at least this long.', 5, 3600, 30],
                        ]),
                ]),
            $this->certificateCheckNotice(),
        ]);
    }

    public function table(Table $table): Table
    {
        return $table->columns([
            TextColumn::make('name')->label('Pool')->searchable(),
            TextColumn::make('origins')->label('Origins')->state(fn (OriginPool $record): array => $record->origins
                ->map(fn ($origin): string => $origin->endpoint['host'].' × '.$origin->weight.($origin->enabled ? '' : ' (disabled)'))->all())
                ->listWithLineBreaks()->wrap(),
            TextColumn::make('used')->label('Used by')->state(function (OriginPool $record): string {
                $names = LoadBalancing::recordsUsing($this->domain(), $record->id)->pluck('name');

                return $names->isEmpty() ? 'No records' : $names->implode(', ');
            })->wrap(),
            TextColumn::make('updated_at')->label('Changed')->since(),
        ])->headerActions([
            CreateAction::make()->label('Add pool')->modalHeading('Add origin pool')->modalSubmitActionLabel('Add pool')->slideOver()->modalWidth(Width::TwoExtraLarge)->createAnother(false)
                ->visible(fn (): bool => LoadBalancing::enabled() && $this->domain()->originPools()->count() < OriginPoolData::MAX_POOLS_PER_DOMAIN)
                ->using(fn (array $data): OriginPool => $this->save(null, $data)),
        ])->recordActions([
            EditAction::make()->modalHeading('Edit origin pool')->modalSubmitActionLabel('Save pool')->slideOver()->modalWidth(Width::TwoExtraLarge)
                ->visible(fn (): bool => LoadBalancing::enabled())
                ->mutateRecordDataUsing(fn (array $data, OriginPool $record): array => [...$data, ...$this->formState($record)])
                ->using(fn (OriginPool $record, array $data): OriginPool => $this->save($record, $data)),
            DeleteAction::make()->modalHeading('Delete this pool?')->using(function (OriginPool $record): bool {
                try {
                    LoadBalancing::deletePool($this->domain(), $record, auth()->user(), request()->ip());
                } catch (HttpException $exception) {
                    Notification::make()->danger()->title('The pool is in use')->body($exception->getMessage())->send();

                    return false;
                }

                return true;
            }),
        ])->modifyQueryUsing(fn ($query) => $query->with('origins'))->defaultSort('name')->emptyStateHeading('No origin pools')
            ->emptyStateDescription('A pool is a load balancer for your origins: it spreads requests over up to '.OriginPoolData::MAX_ORIGINS_PER_POOL.' origins by weight. Add one, then choose it on a proxied record.');
    }

    /** @return array<string, mixed> */
    private function formState(OriginPool $pool): array
    {
        return ['health_check_enabled' => $pool->health_check !== null, 'health_check' => $pool->health_check ?? [
            'path' => '/', 'interval_seconds' => 30, 'failure_threshold' => 3, 'recovery_threshold' => 2, 'hold_down_seconds' => 30,
        ], 'origins' => $pool->origins->map(fn ($origin): array => [...$origin->endpoint, 'weight' => $origin->weight, 'enabled' => $origin->enabled])->all()];
    }

    private function save(?OriginPool $pool, array $data): OriginPool
    {
        $data['origins'] = array_values(array_map(function (array $origin): array {
            if (($origin['scheme'] ?? 'https') === 'http') {
                $origin['verify_tls'] = false;
                $origin['sni'] = null;
            }
            $origin['verify_tls'] = (bool) ($origin['verify_tls'] ?? false);
            $origin['sni'] = filled($origin['sni'] ?? null) ? $origin['sni'] : ($origin['verify_tls'] ? ($origin['host_header'] ?? null) : null);

            return $origin;
        }, $data['origins'] ?? []));
        $data['health_check'] = ($data['health_check_enabled'] ?? false) ? $data['health_check'] : null;
        unset($data['health_check_enabled']);
        try {
            $this->assertOriginCertificates($pool, $data);
            [$saved] = LoadBalancing::savePool($this->domain(), $pool, $data, auth()->user(), request()->ip());
        } catch (ValidationException $exception) {
            $messages = collect($exception->errors())->map(function (array $messages, string $field): string {
                return preg_match('/^origins\.(\d+)\./', $field, $match) === 1 ? 'Origin '.($match[1] + 1).': '.$messages[0] : $messages[0];
            })->values();
            throw ValidationException::withMessages(['mountedActions.0.data.'.(array_key_first($exception->errors()) === 'name' ? 'name' : 'origins') => $messages->implode(' ')]);
        } catch (HttpException $exception) {
            Notification::make()->danger()->title('The pool was not saved')->body($exception->getMessage())->send();
            throw new Halt;
        }

        return $saved;
    }

    private function domain(): Domain
    {
        $domain = $this->getOwnerRecord();
        assert($domain instanceof Domain);

        return $domain;
    }

    private function assertOriginCertificates(?OriginPool $pool, array $data): void
    {
        $stored = $pool === null ? [] : $pool->origins->pluck('endpoint')->all();
        $origins = [];
        foreach (OriginPoolData::validate($data)['origins'] as $index => $origin) {
            if ($origin['enabled'] && ! collect($stored)->contains(fn (array $known): bool => ! OriginCertificateCheck::needed($origin['endpoint'], $known))) {
                $origins["origins.{$index}.verify_tls"] = ['origin' => $origin['endpoint'], 'stored' => null];
            }
        }
        $problems = $this->certificateProblems($origins, '');
        if ($problems !== []) {
            throw ValidationException::withMessages($problems);
        }
    }
}
