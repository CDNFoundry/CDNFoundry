<?php

namespace App\Filament\Admin\Pages;

use App\Actions\SavePlatformDnsIdentity;
use App\Exceptions\SafeguardException;
use App\Filament\Shared\EarlierValuesAction;
use App\Filament\Shared\Safeguard;
use App\Http\Requests\Admin\PlatformDnsSettingsRequest;
use App\Models\DnsCluster;
use App\Models\PlatformDnsSetting;
use App\Support\FilamentHelp;
use App\Support\NameserverCheck;
use App\Support\PlatformDnsConfirmation;
use Filament\Actions\Action;
use Filament\Forms\Components\Repeater;
use Filament\Forms\Components\Select;
use Filament\Forms\Components\TextInput;
use Filament\Infolists\Components\RepeatableEntry;
use Filament\Infolists\Components\RepeatableEntry\TableColumn;
use Filament\Infolists\Components\TextEntry;
use Filament\Notifications\Notification;
use Filament\Pages\Page;
use Filament\Schemas\Components\Grid;
use Filament\Schemas\Components\Section;
use Filament\Schemas\Components\Utilities\Get;
use Filament\Schemas\Components\Utilities\Set;
use Filament\Schemas\Schema;

class SystemDnsIdentity extends Page
{
    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-globe';

    protected static ?string $navigationLabel = 'System DNS identity';

    protected string $view = 'filament.admin.pages.system-dns-identity';

    public ?array $data = [];

    public ?array $preview = null;

    public ?string $confirmationToken = null;

    /** @var list<array{field: string, address: string, status: string}> */
    public array $unanswered = [];

    /** @return list<Action> */
    protected function getHeaderActions(): array
    {
        return [EarlierValuesAction::make('dns_identity', fn (): string => '1')];
    }

    public function mount(): void
    {
        $stored = collect(PlatformDnsSetting::query()->find(1)?->toArray())->all() ?: null;
        $stored = $stored === null ? null : $this->withPairRows($stored);
        $this->form->fill($stored ?? [
            'nameservers' => [[], []],
            'soa_refresh' => 3600,
            'soa_retry' => 600,
            'soa_expire' => 1209600,
            'soa_minimum_ttl' => 300,
            'default_ttl' => 300,
        ]);
    }

    public function form(Schema $schema): Schema
    {
        return $schema->statePath('data')->components([
            Section::make('Public DNS identity')
                ->description('Canonical platform names used by authoritative DNS and the shared proxy endpoint.')
                ->columns(['default' => 1, 'lg' => 2])
                ->schema([
                    TextInput::make('platform_domain')
                        ->label(FilamentHelp::label('Platform domain', 'Enter the public platform domain; standard DNS identity fields will be filled automatically.'))
                        ->placeholder('cdn.example.net')->required()->maxLength(253)->live(onBlur: true)
                        ->afterStateUpdated(function (?string $state, Get $get, Set $set): void {
                            $domain = mb_strtolower(rtrim(trim((string) $state), '.'));
                            if ($domain === '') {
                                return;
                            }
                            if (blank($get('proxy_hostname'))) {
                                $set('proxy_hostname', "proxy.{$domain}");
                            }
                            $nameservers = $get('nameservers');
                            if (! is_array($nameservers) || collect($nameservers)->every(fn (array $item): bool => blank($item['hostname'] ?? null))) {
                                $set('nameservers', [
                                    ['hostname' => "ns1.{$domain}", 'ipv4' => null, 'ipv6' => null, 'ipv4_routing' => 'unicast', 'ipv6_routing' => 'unicast'],
                                    ['hostname' => "ns2.{$domain}", 'ipv4' => null, 'ipv6' => null, 'ipv4_routing' => 'unicast', 'ipv6_routing' => 'unicast'],
                                ]);
                            }
                            if (blank($get('soa_primary'))) {
                                $set('soa_primary', "ns1.{$domain}");
                            }
                            if (blank($get('soa_mailbox'))) {
                                $set('soa_mailbox', "hostmaster.{$domain}");
                            }
                        }),
                    TextInput::make('proxy_hostname')->label(FilamentHelp::label('Proxy hostname', 'The name proxied customer records point to with a CNAME. It resolves to the serving pools.'))->placeholder('proxy.cdn.example.net')->required()->maxLength(220),
                ]),
            Section::make('Authoritative nameservers')
                ->description('At least two public authoritative endpoints. IPv6 is optional but validated when supplied.')
                ->schema([
                    Repeater::make('nameservers')->label(FilamentHelp::label('Nameservers', 'The NS set of the platform domain itself, with the glue addresses DNS nodes answer on. Two at least, for redundancy.'))->addActionLabel('Add nameserver')->minItems(2)->maxItems(8)->schema([
                        TextInput::make('hostname')->label('Hostname')->placeholder('ns1.cdn.example.net')->required()->maxLength(253),
                        TextInput::make('ipv4')->label(FilamentHelp::label('IPv4', 'The public address this nameserver answers on, published as glue.'))->placeholder('192.0.2.53')->required()->ipv4(),
                        TextInput::make('ipv6')->label(FilamentHelp::label('IPv6', 'Optional. Leave empty for IPv4-only authoritative DNS.'))->placeholder('2001:db8::53')->ipv6()->live(onBlur: true),
                        self::routing('ipv4_routing', 'IPv4 routing'),
                        self::routing('ipv6_routing', 'IPv6 routing')->visible(fn (Get $get): bool => filled($get('ipv6'))),
                    ])->columns(['default' => 1, 'md' => 2, 'xl' => 5]),
                    Repeater::make('customer_pairs')->label(FilamentHelp::label('Customer nameserver pairs', 'The pairs customers set at their registrar. A domain is assigned one pair.'))
                        ->helperText('Readable pairs offered to customers for delegation, separate from the apex NS set above. Each pair needs two hostnames inside the platform domain with public addresses. A competing claim on a name always gets a different pair, so offer at least two.')
                        ->addActionLabel('Add pair')->minItems(1)->maxItems(8)->schema([
                            // One line for each nameserver, so the two are never mixed.
                            Grid::make(['default' => 1, 'md' => 2, 'xl' => 5])->schema([
                                TextInput::make('first_hostname')->label('First hostname')->placeholder('ada.ns.cdn.example.net')->required()->maxLength(253),
                                TextInput::make('first_ipv4')->label('First IPv4')->placeholder('192.0.2.53')->required()->ipv4(),
                                TextInput::make('first_ipv6')->label('First IPv6')->placeholder('2001:db8::53')->ipv6()->live(onBlur: true),
                                self::routing('first_ipv4_routing', 'First IPv4 routing'),
                                self::routing('first_ipv6_routing', 'First IPv6 routing')->visible(fn (Get $get): bool => filled($get('first_ipv6'))),
                            ]),
                            Grid::make(['default' => 1, 'md' => 2, 'xl' => 5])->schema([
                                TextInput::make('second_hostname')->label('Second hostname')->placeholder('bob.ns.cdn.example.net')->required()->maxLength(253),
                                TextInput::make('second_ipv4')->label('Second IPv4')->placeholder('198.51.100.53')->required()->ipv4(),
                                TextInput::make('second_ipv6')->label('Second IPv6')->placeholder('2001:db8:1::53')->ipv6()->live(onBlur: true),
                                self::routing('second_ipv4_routing', 'Second IPv4 routing'),
                                self::routing('second_ipv6_routing', 'Second IPv6 routing')->visible(fn (Get $get): bool => filled($get('second_ipv6'))),
                            ]),
                        ]),
                    TextEntry::make('hidden_primary')
                        ->label('Hidden primary')
                        ->state(fn (): array => $this->hiddenPrimaries())
                        ->badge()->color('gray')
                        ->placeholder('No enabled DNS primary. Register one under DNS primary first.')
                        ->helperText('The platform SOA, NS, glue, and proxy records are written here. DNS nodes pull the zone from it.'),
                ]),
            Section::make('SOA and TTL policy')
                ->description('Zone authority identity and bounded default timers, in seconds.')
                ->columns(['default' => 1, 'md' => 2, 'xl' => 3])
                ->schema([
                    TextInput::make('soa_primary')->label(FilamentHelp::label('SOA primary', 'The primary nameserver named in the zone\'s SOA record.'))->placeholder('ns1.cdn.example.net')->required()->maxLength(253),
                    TextInput::make('soa_mailbox')->label(FilamentHelp::label('SOA mailbox', 'The zone contact address, written with a dot instead of @.'))->placeholder('hostmaster.cdn.example.net')->required()->maxLength(253),
                    TextInput::make('soa_refresh')->label(FilamentHelp::label('SOA refresh', 'How often secondary servers check the zone for changes.'))->placeholder('3600')->required()->integer()->minValue(300)->maxValue(86400),
                    TextInput::make('soa_retry')->label(FilamentHelp::label('SOA retry', 'How long a secondary waits before retrying a failed check.'))->placeholder('600')->required()->integer()->minValue(60)->maxValue(86400),
                    TextInput::make('soa_expire')->label(FilamentHelp::label('SOA expire', 'How long a secondary keeps answering without reaching the primary.'))->placeholder('1209600')->required()->integer()->minValue(86400)->maxValue(2419200),
                    TextInput::make('soa_minimum_ttl')->label(FilamentHelp::label('SOA minimum TTL', 'How long resolvers cache a negative answer (a name that does not exist).'))->placeholder('300')->required()->integer()->minValue(30)->maxValue(86400),
                    TextInput::make('default_ttl')->label(FilamentHelp::label('Default TTL', 'The TTL of platform records that do not set their own.'))->placeholder('300')->required()->integer()->minValue(30)->maxValue(86400),
                ]),
        ]);
    }

    public function previewChanges(): void
    {
        $data = PlatformDnsSettingsRequest::validateInput($this->formState());
        $this->form->fill($this->withPairRows($data));
        $this->preview = $data;
        $this->confirmationToken = PlatformDnsConfirmation::issue($data);
        $this->unanswered = NameserverCheck::unanswered($data);
        $this->mountAction('confirmDnsIdentity');
    }

    public function confirmDnsIdentityAction(): Action
    {
        return Action::make('confirmDnsIdentity')->icon('phosphor-check-circle')
            ->modalHeading('Review and save DNS identity')
            ->modalDescription('Validation succeeded. Review the normalized desired state before saving and queueing deployment.')
            ->schema(fn (): array => [
                ...$this->unansweredSection(),
                Section::make('Validated. Nothing has been saved yet')
                    ->description('The red button writes revisioned desired state and queues an asynchronous DNS deployment.')
                    ->icon('phosphor-check-circle')
                    ->iconColor('success')
                    ->compact(),
                Section::make('Public identity')
                    ->description("These names become the platform's authoritative DNS and shared proxy identity.")
                    ->icon('phosphor-globe')
                    ->schema([
                        TextEntry::make('platform_domain')
                            ->label('Platform domain')
                            ->state(fn (): ?string => $this->preview['platform_domain'] ?? null)
                            ->copyable(),
                        TextEntry::make('proxy_hostname')
                            ->label('Proxy hostname')
                            ->state(fn (): ?string => $this->preview['proxy_hostname'] ?? null)
                            ->copyable(),
                        TextEntry::make('soa_primary')
                            ->label('SOA primary')
                            ->state(fn (): ?string => $this->preview['soa_primary'] ?? null),
                        TextEntry::make('soa_mailbox')
                            ->label('SOA mailbox')
                            ->state(fn (): ?string => $this->preview['soa_mailbox'] ?? null),
                    ])
                    ->columns(['default' => 1, 'md' => 2]),
                Section::make('Authoritative nameservers')
                    ->description('Confirm every public hostname and glue address before deployment.')
                    ->icon('phosphor-hard-drives')
                    ->schema([
                        RepeatableEntry::make('nameservers')
                            ->hiddenLabel()
                            ->state(fn (): array => collect($this->preview['nameservers'] ?? [])->map(fn (array $nameserver): array => [...$nameserver, 'routing' => self::routingLabel($nameserver)])->all())
                            ->table([
                                TableColumn::make('Hostname'),
                                TableColumn::make('IPv4 glue'),
                                TableColumn::make('IPv6 glue'),
                                TableColumn::make('Routing'),
                            ])
                            ->schema([
                                TextEntry::make('hostname')->placeholder('Not configured'),
                                TextEntry::make('ipv4')->placeholder('Not configured'),
                                TextEntry::make('ipv6')->placeholder('Not configured'),
                                TextEntry::make('routing'),
                            ]),
                    ]),
                Section::make('Customer nameserver pairs')
                    ->description('Customers delegate their domains to one of these pairs. A second claim on the same name always gets a different pair.')
                    ->icon('phosphor-users-three')
                    ->schema([
                        RepeatableEntry::make('customer_nameserver_pairs')
                            ->hiddenLabel()
                            ->state(fn (): array => $this->customerPairRows())
                            ->table([
                                TableColumn::make('Pair'),
                                TableColumn::make('Hostname'),
                                TableColumn::make('IPv4 glue'),
                                TableColumn::make('IPv6 glue'),
                                TableColumn::make('Routing'),
                            ])
                            ->schema([
                                TextEntry::make('pair'),
                                TextEntry::make('hostname')->placeholder('Not configured'),
                                TextEntry::make('ipv4')->placeholder('Not configured'),
                                TextEntry::make('ipv6')->placeholder('Not configured'),
                                TextEntry::make('routing'),
                            ]),
                    ]),
                Section::make('Hidden primary')
                    ->description('The desired state is written here; DNS nodes pull it.')
                    ->icon('phosphor-cloud-arrow-up')
                    ->schema([
                        TextEntry::make('hidden_primary')
                            ->hiddenLabel()
                            ->state(fn (): array => $this->hiddenPrimaries())
                            ->badge()
                            ->color('gray')
                            ->placeholder('No enabled DNS primary'),
                    ]),
                Section::make('SOA and TTL timers')
                    ->description('All values are normalized seconds.')
                    ->icon('phosphor-clock')
                    ->schema([
                        TextEntry::make('soa_refresh')
                            ->label('Refresh')
                            ->state(fn (): mixed => $this->preview['soa_refresh'] ?? null)
                            ->suffix(' seconds'),
                        TextEntry::make('soa_retry')
                            ->label('Retry')
                            ->state(fn (): mixed => $this->preview['soa_retry'] ?? null)
                            ->suffix(' seconds'),
                        TextEntry::make('soa_expire')
                            ->label('Expire')
                            ->state(fn (): mixed => $this->preview['soa_expire'] ?? null)
                            ->suffix(' seconds'),
                        TextEntry::make('soa_minimum_ttl')
                            ->label('Minimum TTL')
                            ->state(fn (): mixed => $this->preview['soa_minimum_ttl'] ?? null)
                            ->suffix(' seconds'),
                        TextEntry::make('default_ttl')
                            ->label('Default TTL')
                            ->state(fn (): mixed => $this->preview['default_ttl'] ?? null)
                            ->suffix(' seconds'),
                    ])
                    ->columns(['default' => 2, 'lg' => 5]),
                Section::make('Before you save')
                    ->description('Changing this identity can affect delegation, authoritative answers, and proxy routing. Return to editing if any value is unexpected.')
                    ->icon('phosphor-warning')
                    ->iconColor('danger')
                    ->compact(),
                ...($this->unanswered === [] ? [] : [Safeguard::nameField((string) ($this->preview['platform_domain'] ?? ''))]),
            ])
            ->modalWidth('5xl')
            ->stickyModalHeader()
            ->stickyModalFooter()
            ->closeModalByClickingAway(false)
            ->modalCancelActionLabel('Return to editing')
            ->modalSubmitAction(fn (Action $action): Action => $action
                ->label('Save DNS identity and queue update')
                ->color('danger'))
            ->action(fn (array $data, Action $action) => $this->saveDnsIdentity($data['confirm_name'] ?? null, $action));
    }

    /** @return list<Section> */
    private function unansweredSection(): array
    {
        if ($this->unanswered === []) {
            return [];
        }

        return [
            Section::make('Some nameserver addresses have not answered')
                ->description('An edge asked each new address for the platform zone. Return to editing and preview again in a moment, or type the platform domain below to save anyway.')
                ->icon('phosphor-warning')
                ->iconColor('danger')
                ->schema([
                    RepeatableEntry::make('unanswered')
                        ->hiddenLabel()
                        ->state(fn (): array => collect($this->unanswered)->map(fn (array $row): array => ['address' => $row['address'], 'status' => NameserverCheck::STATUSES[$row['status']]])->all())
                        ->table([TableColumn::make('Address'), TableColumn::make('Result')])
                        ->schema([TextEntry::make('address'), TextEntry::make('status')]),
                ]),
        ];
    }

    private function saveDnsIdentity(?string $confirmation, Action $action): void
    {
        $data = PlatformDnsSettingsRequest::validateInput($this->formState());
        abort_unless(PlatformDnsConfirmation::valid($this->confirmationToken, $data), 409, 'Preview and confirm this exact DNS identity payload before applying it.');
        try {
            $operation = SavePlatformDnsIdentity::run($data, auth()->user(), request()->ip(), $confirmation);
        } catch (SafeguardException $refusal) {
            $this->unanswered = NameserverCheck::unanswered($data);
            Notification::make()->danger()->title('Change refused')->body($refusal->getMessage())->persistent()->send();
            $action->halt();

            return;
        }
        $this->preview = null;
        $this->confirmationToken = null;
        $this->unanswered = [];
        Notification::make()->success()->title('DNS identity update queued')->body("Operation {$operation->getKey()}")->send();
    }

    /** The form state with the editable pair rows turned back into the typed pair structure. */
    private function formState(): array
    {
        $state = $this->form->getState();
        if (isset($state['customer_pairs'])) {
            $state['customer_nameserver_pairs'] = collect($state['customer_pairs'])->map(fn (array $row): array => [
                ['hostname' => $row['first_hostname'] ?? null, 'ipv4' => $row['first_ipv4'] ?? null, 'ipv6' => $row['first_ipv6'] ?? null, 'ipv4_routing' => $row['first_ipv4_routing'] ?? 'unicast', 'ipv6_routing' => $row['first_ipv6_routing'] ?? 'unicast'],
                ['hostname' => $row['second_hostname'] ?? null, 'ipv4' => $row['second_ipv4'] ?? null, 'ipv6' => $row['second_ipv6'] ?? null, 'ipv4_routing' => $row['second_ipv4_routing'] ?? 'unicast', 'ipv6_routing' => $row['second_ipv6_routing'] ?? 'unicast'],
            ])->values()->all();
        }
        unset($state['customer_pairs']);

        return $state;
    }

    /** @param array<string, mixed> $settings */
    private function withPairRows(array $settings): array
    {
        // Settings saved before the routing choice carry only the shared flag, which means anycast for both addresses.
        $settings['nameservers'] = array_map(PlatformDnsSettingsRequest::withRouting(...), $settings['nameservers'] ?? []);
        $settings['customer_nameserver_pairs'] = array_map(fn (array $pair): array => array_map(PlatformDnsSettingsRequest::withRouting(...), $pair), $settings['customer_nameserver_pairs'] ?? []);
        $settings['customer_pairs'] = collect($settings['customer_nameserver_pairs'])->map(fn (array $pair): array => [
            'first_hostname' => $pair[0]['hostname'] ?? null, 'first_ipv4' => $pair[0]['ipv4'] ?? null, 'first_ipv6' => $pair[0]['ipv6'] ?? null, 'first_ipv4_routing' => $pair[0]['ipv4_routing'], 'first_ipv6_routing' => $pair[0]['ipv6_routing'],
            'second_hostname' => $pair[1]['hostname'] ?? null, 'second_ipv4' => $pair[1]['ipv4'] ?? null, 'second_ipv6' => $pair[1]['ipv6'] ?? null, 'second_ipv4_routing' => $pair[1]['ipv4_routing'], 'second_ipv6_routing' => $pair[1]['ipv6_routing'],
        ])->all();

        return $settings;
    }

    /** @return list<array{pair:string,hostname:?string,ipv4:?string,ipv6:?string,routing:string}> one row per customer nameserver, numbered by pair */
    private function customerPairRows(): array
    {
        return collect($this->preview['customer_nameserver_pairs'] ?? [])->flatMap(
            fn (array $pair, int $index): array => collect($pair)->map(fn (array $nameserver): array => [
                'pair' => 'Pair '.($index + 1),
                'hostname' => $nameserver['hostname'] ?? null, 'ipv4' => $nameserver['ipv4'] ?? null, 'ipv6' => $nameserver['ipv6'] ?? null, 'routing' => self::routingLabel($nameserver),
            ])->all(),
        )->values()->all();
    }

    private static function routing(string $name, string $label): Select
    {
        return Select::make($name)->label(FilamentHelp::label($label, 'Unicast: one DNS node answers on this address. Anycast: the same address is served from several places, by routing that you or your provider run. Choosing Anycast announces nothing and sets up no BGP; it lets Fleet take one of those nodes out while two others still answer.'))
            ->options(['unicast' => 'Unicast', 'anycast' => 'Anycast'])->default('unicast')->selectablePlaceholder(false);
    }

    /** @param array<string, mixed> $nameserver */
    private static function routingLabel(array $nameserver): string
    {
        $nameserver = PlatformDnsSettingsRequest::withRouting($nameserver);
        $label = ['unicast' => 'Unicast', 'anycast' => 'Anycast'];
        if ($nameserver['ipv6_routing'] === null || $nameserver['ipv6_routing'] === $nameserver['ipv4_routing']) {
            return $label[$nameserver['ipv4_routing']];
        }

        return "IPv4 {$label[$nameserver['ipv4_routing']]}, IPv6 {$label[$nameserver['ipv6_routing']]}";
    }

    /** @return list<string> the enabled DNS primary (normally one hidden PowerDNS), as "name (target)" */
    private function hiddenPrimaries(): array
    {
        return DnsCluster::query()->where('enabled', true)->orderBy('name')->get()
            ->map(fn (DnsCluster $cluster): string => "{$cluster->name} ({$cluster->apiTarget()})")->all();
    }
}
