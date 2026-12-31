<?php

namespace App\Support\Crawlers;

use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\ValidationException;

/** A domain's choice: which verified crawlers skip the challenge, and what happens to a visitor that only claims to be one. */
final class CrawlerData
{
    public const FALSE_ACTIONS = ['log', 'challenge', 'block'];

    /** @return array{search: bool, ai: bool, false_action: string} */
    public static function validate(array $input): array
    {
        $data = Validator::make($input, [
            'search' => ['required', 'boolean'],
            'ai' => ['required', 'boolean'],
            'false_action' => ['sometimes', 'string', 'in:'.implode(',', self::FALSE_ACTIONS)],
        ])->validate();
        $settings = ['search' => (bool) $data['search'], 'ai' => (bool) $data['ai'], 'false_action' => $data['false_action'] ?? 'log'];
        $available = CrawlerRanges::falseCrawlerAvailable();
        if (! $available && $settings['false_action'] !== 'log') {
            throw ValidationException::withMessages(['false_action' => 'No operator confirms that its address list is complete, so no false-crawler action is available.']);
        }
        if (! $available && ! $settings['search'] && ! $settings['ai']) {
            throw ValidationException::withMessages(['search' => 'Choose search engines, AI crawlers, or both. Turn the setting off to use neither.']);
        }

        return $settings;
    }
}
