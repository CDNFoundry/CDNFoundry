<?php

namespace App\Filament\Shared\Pages;

use App\Models\Domain;
use App\Models\IpList;
use App\Models\Operation;
use App\Support\DomainIpLists;
use App\Support\DomainSecurityRules;
use App\Support\FilamentHelp;
use App\Support\GeoVocabulary;
use App\Support\Investigate\Investigation;
use App\Support\Investigate\OutsideLookup;
use App\Support\Investigate\Subject;
use App\Support\Investigate\Viewer;
use App\Support\IpListData;
use App\Support\PlatformSettings;
use Carbon\CarbonImmutable;
use Filament\Actions\Action;
use Filament\Forms\Components\Select;
use Filament\Forms\Components\TextInput;
use Filament\Notifications\Notification;
use Filament\Pages\Page;
use Filament\Support\Enums\Width;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Http\Exceptions\ThrottleRequestsException;
use Illuminate\Support\Facades\Gate;
use Illuminate\Validation\ValidationException;
use Livewire\Attributes\Locked;
use Livewire\Attributes\Url;

/**
 * One search box and one report. The report comes from App\Support\Investigate, the same as the API's. It is built only when
 * a search runs and kept for the page, so opening a dialog does not read the events again. The actions create ordinary
 * firewall rules and IP list entries of one domain.
 */
abstract class InvestigatePage extends Page
{
    protected static ?string $slug = 'investigate';

    protected static ?string $title = 'Investigate';

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-magnifying-glass';

    protected static ?string $navigationLabel = 'Investigate';

    protected string $view = 'filament.shared.pages.investigate';

    #[Url(history: true)]
    public string $q = '';

    #[Url(history: true)]
    public ?string $window = null;

    /** @var array<string, mixed>|null */
    #[Locked]
    public ?array $report = null;

    /** The value as typed, which the actions use; the report may show a wider network. */
    #[Locked]
    public ?string $asked = null;

    /** The operation of the outside lookup asked for on this report. */
    #[Locked]
    public ?string $lookup = null;

    public ?string $problem = null;

    public static function canAccess(): bool
    {
        return parent::canAccess() && Investigation::enabled();
    }

    public function mount(): void
    {
        if ($this->q !== '') {
            $this->search();
        }
    }

    public function search(): void
    {
        $this->problem = null;
        $this->report = null;
        $this->asked = null;
        $this->lookup = null;
        try {
            $subject = Subject::parse($this->q);
            $this->report = app(Investigation::class)->report(auth()->user(), $subject, $this->window, request()->ip());
            $this->asked = $subject->value;
        } catch (ValidationException $exception) {
            $this->problem = collect($exception->errors())->flatten()->first();
        } catch (ThrottleRequestsException $exception) {
            $this->problem = $exception->getMessage();
        }
    }

    /** True when the report is about a name that can be looked up outside the platform. */
    public function canLookUp(): bool
    {
        return OutsideLookup::enabled() && in_array($this->report['subject']['type'] ?? null, ['domain', 'url'], true);
    }

    public function lookUp(): void
    {
        abort_unless($this->canLookUp() && $this->asked !== null, 404);
        try {
            $this->lookup = app(OutsideLookup::class)->request(auth()->user(), Subject::parse($this->asked), request()->ip())->id;
        } catch (ValidationException $exception) {
            Notification::make()->warning()->title('This name is not looked up')->body(collect($exception->errors())->flatten()->first())->send();
        } catch (ThrottleRequestsException $exception) {
            Notification::make()->warning()->title('Too many lookups')->body($exception->getMessage())->send();
        }
    }

    public function lookupOperation(): ?Operation
    {
        return $this->lookup === null ? null : Operation::query()->where('type', OutsideLookup::TYPE)->where('input->user_id', auth()->id())->find($this->lookup);
    }

    public function updatedWindow(): void
    {
        if ($this->report !== null) {
            $this->search();
        }
    }

    /** The address of this page searching for one value. */
    public function link(string $value): string
    {
        return static::getUrl(['q' => $value]);
    }

    public function formatTime(?string $time): string
    {
        return $time === null ? 'None' : app(PlatformSettings::class)->formatTimestamp(CarbonImmutable::parse($time, 'UTC'), 'M j H:i:s');
    }

    public function countryName(?string $code): string
    {
        return in_array($code, [null, '', 'ZZ'], true) ? 'Unknown' : GeoVocabulary::countryName($code);
    }

    protected function getHeaderActions(): array
    {
        return [
            $this->ruleAction('block', 'Block', 'phosphor-prohibit', 'danger'),
            $this->ruleAction('challenge', 'Challenge', 'phosphor-shield-check', 'gray'),
            $this->listAction(),
        ];
    }

    /** The firewall conditions that match the searched value, or null when a rule cannot express it. */
    private function conditions(): ?array
    {
        if ($this->report === null || $this->asked === null) {
            return null;
        }
        $subject = Subject::parse($this->asked);

        return match ($subject->type) {
            'address', 'network' => [['field' => 'client_ip', 'operator' => 'equals', 'value' => $subject->value]],
            'asn' => [['field' => 'asn', 'operator' => 'equals', 'value' => $subject->asn]],
            'url' => $this->report['domain'] === null ? null : [
                ['field' => 'hostname', 'operator' => 'equals', 'value' => $subject->host],
                ['field' => 'path', 'operator' => 'equals', 'value' => $subject->path],
            ],
            default => null,
        };
    }

    /** @return Builder<Domain> the domains an action may change */
    private function changeableDomains(): Builder
    {
        $query = (new Viewer(auth()->user()))->domains()->verified();
        // A URL belongs to the one domain that serves it.
        $only = ($this->report['subject']['type'] ?? null) === 'url' ? ($this->report['domain']['id'] ?? 0) : null;

        return $only === null ? $query : $query->whereKey($only);
    }

    private function domainSelect(): Select
    {
        return Select::make('domain_id')->label(FilamentHelp::label('Domain', 'The change applies to this domain only.'))->required()->searchable()->native(false)->live()
            ->options(fn (): array => $this->changeableDomains()->orderBy('name')->limit(50)->pluck('name', 'domains.id')->all())
            ->getSearchResultsUsing(fn (string $search): array => $this->changeableDomains()->where('name', 'like', '%'.addcslashes($search, '%_\\').'%')->orderBy('name')->limit(50)->pluck('name', 'domains.id')->all())
            ->getOptionLabelUsing(fn (mixed $value): ?string => $this->changeableDomains()->whereKey((int) $value)->first()?->name)
            ->default(fn (): ?int => $this->report['domain']['id'] ?? ($this->report['traffic']['domains'][0]['domain_id'] ?? null));
    }

    private function chosenDomain(mixed $id): Domain
    {
        $domain = $this->changeableDomains()->whereKey((int) $id)->firstOrFail();
        Gate::authorize('update', $domain);

        return $domain;
    }

    private function ruleAction(string $action, string $label, string $icon, string $color): Action
    {
        return Action::make("{$action}Subject")->label($label)->icon($icon)->color($color)
            ->visible(fn (): bool => $this->conditions() !== null)
            ->extraAttributes(['data-testid' => "investigate-{$action}"])
            ->modalHeading(fn (): string => "{$label} {$this->asked}")
            ->modalDescription('Adds a firewall rule to one domain. You can change or delete it under Security.')
            ->modalWidth(Width::Medium)->modalSubmitActionLabel("Add {$action} rule")
            ->schema([$this->domainSelect()])
            ->action(function (array $data) use ($action): void {
                $conditions = $this->conditions();
                abort_if($conditions === null, 404);
                $domain = $this->chosenDomain($data['domain_id']);
                try {
                    DomainSecurityRules::create($domain, [
                        'name' => str('Investigate: '.$this->asked)->limit(97)->toString(), 'conditions' => $conditions, 'action' => $action,
                        'priority' => min(1000000, (int) ($domain->securityRules()->max('priority') ?? 90) + 10),
                    ], auth()->user(), request()->ip());
                } catch (ValidationException $exception) {
                    Notification::make()->danger()->title('The rule was not added')->body(collect($exception->errors())->flatten()->first())->send();

                    return;
                }
                Notification::make()->success()->title('Rule added')->body("The rule is being sent to the edges of {$domain->name}.")->send();
                $this->search();
            });
    }

    private function listAction(): Action
    {
        return Action::make('listSubject')->label('Add to IP list')->icon('phosphor-list-plus')->color('gray')
            ->visible(fn (): bool => in_array($this->report['subject']['type'] ?? null, ['address', 'network'], true))
            ->extraAttributes(['data-testid' => 'investigate-add-to-list'])
            ->modalHeading(fn (): string => "Add {$this->asked} to an IP list")
            ->modalDescription('A list does something only where a firewall rule uses it.')
            ->modalWidth(Width::Medium)->modalSubmitActionLabel('Add to list')
            ->schema([
                $this->domainSelect(),
                TextInput::make('list')->label(FilamentHelp::label('List', 'The name of an existing list of the domain, or a new one.'))->required()->maxLength(40)->regex(IpListData::NAME_PATTERN)->placeholder('office')
                    ->datalist(fn (callable $get): array => $this->changeableDomains()->whereKey((int) $get('domain_id'))->first()?->ipLists()->orderBy('name')->pluck('name')->all() ?? []),
            ])
            ->action(function (array $data): void {
                $domain = $this->chosenDomain($data['domain_id']);
                $entry = (string) IpListData::canonical($this->asked);
                try {
                    DomainIpLists::save($domain, $data['list'], fn (?IpList $list): array => ['entries' => IpListData::normalize($list === null ? [$entry] : [...$list->entries, $entry])], auth()->user(), request()->ip(), 'ip_list.changed');
                } catch (ValidationException $exception) {
                    Notification::make()->danger()->title('The list was not changed')->body(collect($exception->errors())->flatten()->first())->send();

                    return;
                }
                Notification::make()->success()->title('Added to the list')->body("{$entry} is on the list {$data['list']} of {$domain->name}.")->send();
                $this->search();
            });
    }
}
