<?php

namespace App\Http\Controllers;

use App\Exceptions\SafeguardException;
use App\Models\Domain;
use App\Support\Crawlers\CrawlerData;
use App\Support\Crawlers\CrawlerRanges;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Gate;

/** Which verified crawlers skip the challenge on a domain. Each save is one signed revision and a queued edge update. */
class CrawlerSettingsController extends DetectionSettingsController
{
    public function update(Request $request, Domain $domain): JsonResponse
    {
        Gate::authorize('update', $domain);
        if (! app(CrawlerRanges::class)->enabled()) {
            throw new SafeguardException('crawlers_unavailable', 'The administrator has not turned on verified crawlers.', []);
        }

        return parent::update($request, $domain);
    }

    protected function column(): string
    {
        return 'crawlers';
    }

    protected function auditName(): string
    {
        return 'security.crawlers';
    }

    protected function validated(array $input): array
    {
        return CrawlerData::validate($input);
    }

    protected function payload(Domain $domain): array
    {
        return [
            'crawlers' => $domain->crawlers,
            'available' => app(CrawlerRanges::class)->enabled(),
            'false_crawler_actions' => CrawlerRanges::falseCrawlerAvailable() ? CrawlerData::FALSE_ACTIONS : [],
            'verified' => collect(config('crawlers.crawlers'))->map(fn (array $crawler, string $name): array => ['crawler' => $name, 'label' => $crawler['label'], 'group' => $crawler['group']])->values()->all(),
        ];
    }
}
