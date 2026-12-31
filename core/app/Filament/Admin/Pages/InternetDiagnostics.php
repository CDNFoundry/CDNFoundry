<?php

namespace App\Filament\Admin\Pages;

use App\Filament\Admin\Concerns\BelongsToInternetIntelligence;
use App\Http\Controllers\Admin\InternetController;
use App\Models\NetworkMeasurement;
use App\Models\Operation;
use App\Support\Internet\InternetDetail;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\InternetLookup;
use App\Support\Internet\Measurements;
use App\Support\Internet\TargetData;
use Filament\Actions\Action;
use Filament\Pages\Page;
use Filament\Support\Enums\Width;
use Illuminate\Support\Collection;
use Livewire\Attributes\Locked;
use Livewire\Attributes\Url;

/** One value, asked once: measured from the edges, or looked up in the registries and the public routing tables. */
class InternetDiagnostics extends Page
{
    use BelongsToInternetIntelligence;

    protected static ?string $slug = 'internet-lookup';

    protected static ?string $title = 'Look up and measure';

    protected static ?string $navigationLabel = 'Look up and measure';

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-compass';

    protected string $view = 'filament.admin.pages.internet-diagnostics';

    #[Url(history: true)]
    public string $q = '';

    /** @var list<string> */
    public array $checks = [];

    public int|string $port = 443;

    public string $scheme = 'https';

    #[Locked]
    public ?string $measurement = null;

    #[Locked]
    public ?string $lookup = null;

    public ?string $problem = null;

    public function mount(): void
    {
        $this->checks = array_keys(TargetData::CHECKS);
    }

    public function getSubheading(): string
    {
        return 'Measure an address from the edges now, or see who holds it and how it is routed.';
    }

    public function measure(): void
    {
        $this->validate(['checks' => ['required', 'array', 'min:1'], 'checks.*' => ['in:'.implode(',', array_keys(TargetData::CHECKS))], 'port' => ['required', 'integer', 'between:1,65535'], 'scheme' => ['required', 'in:http,https']],
            ['checks.required' => 'Choose at least one check.', 'port.*' => 'The port is a number from 1 to 65535.']);
        $this->measurement = null;
        $this->problem = self::refusal(function (): void {
            $this->measurement = InternetController::startDiagnosis(request(), ['q' => $this->q, 'checks' => $this->checks, 'port' => (int) $this->port, 'scheme' => $this->scheme])->id;
        });
    }

    public function lookUp(): void
    {
        abort_unless(InternetIntelligence::publicSources(), 403);
        $this->lookup = null;
        $this->problem = self::refusal(function (): void {
            $this->lookup = InternetController::startLookup(request(), $this->q)->id;
        });
    }

    public function publicSources(): bool
    {
        return InternetIntelligence::publicSources();
    }

    public function measurementOperation(): ?Operation
    {
        return self::operation($this->measurement, Measurements::OPERATION);
    }

    public function lookupOperation(): ?Operation
    {
        return self::operation($this->lookup, InternetLookup::OPERATION);
    }

    /** @return Collection<int, NetworkMeasurement> */
    public function results(): Collection
    {
        return NetworkMeasurement::query()->where('operation_id', $this->measurement)->orderBy('edge_name')->orderBy('family')->get();
    }

    public function detailsAction(): Action
    {
        $row = fn (array $arguments): NetworkMeasurement => NetworkMeasurement::query()->where('operation_id', $this->measurement)->findOrFail((int) ($arguments['id'] ?? 0));

        return Action::make('details')->slideOver()->modalWidth(Width::TwoExtraLarge)->modalSubmitAction(false)->modalCancelActionLabel('Close')
            ->modalHeading(fn (array $arguments): string => $row($arguments)->host ?? $row($arguments)->address)
            ->modalDescription(fn (array $arguments): string => "Measured by {$row($arguments)->edge_name} over IPv{$row($arguments)->family}")
            ->modalContent(fn (array $arguments) => view('filament.admin.tables.record-detail', ['sections' => InternetDetail::measurement($row($arguments)), 'testid' => 'internet-measurement-detail']));
    }

    private static function operation(?string $id, string $type): ?Operation
    {
        return $id === null ? null : Operation::query()->where('type', $type)->where('actor_id', auth()->id())->find($id);
    }
}
