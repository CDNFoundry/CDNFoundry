<?php

namespace App\Http\Controllers;

use App\Exceptions\SafeguardException;
use App\Models\Domain;
use App\Support\ThreatLists\ListedNetworks;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Gate;

/** What a domain does with visitors from a listed network. Each save is one signed revision and a queued edge update. */
class ListedNetworkSettingsController extends DetectionSettingsController
{
    public function update(Request $request, Domain $domain): JsonResponse
    {
        Gate::authorize('update', $domain);
        if (! ListedNetworks::enabled()) {
            throw new SafeguardException('listed_networks_unavailable', 'The administrator has not turned on actions for listed networks.', []);
        }

        return parent::update($request, $domain);
    }

    protected function column(): string
    {
        return 'listed_networks';
    }

    protected function auditName(): string
    {
        return 'security.listed_networks';
    }

    protected function validated(array $input): array
    {
        return ListedNetworks::validate($input);
    }

    protected function payload(Domain $domain): array
    {
        return [
            'listed_networks' => $domain->listed_networks,
            'available' => ListedNetworks::enabled(),
            'actions' => ListedNetworks::ACTIONS,
            'recent_matches' => $domain->listed_networks === null ? null : ListedNetworks::recentMatches($domain),
            'lists' => collect(ListedNetworks::sources())->map(fn (array $source, string $name): array => ['list' => $name, 'label' => $source['label'], 'meaning' => $source['meaning'], 'credit' => $source['credit']])->values()->all(),
        ];
    }
}
