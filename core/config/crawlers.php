<?php

/**
 * The crawlers the platform can verify by address. An entry is offered only after its source was checked; the record is
 * maintainers/security/verified-crawler-sources.md. `complete` is true only when the operator says the list holds every
 * address it crawls from. Only then may a visitor that uses the name from another address be called false, and only in an
 * address family the file has networks of: an IPv4 list never counts against an IPv6 visitor.
 */
return [
    'crawlers' => [
        'bingbot' => ['label' => 'Bingbot', 'operator' => 'Microsoft Bing', 'group' => 'search', 'agent' => 'bingbot', 'url' => 'https://www.bing.com/toolbox/bingbot.json', 'complete' => false],
        'applebot' => ['label' => 'Applebot', 'operator' => 'Apple', 'group' => 'search', 'agent' => 'applebot', 'url' => 'https://search.developer.apple.com/applebot.json', 'complete' => false],
        'duckduckbot' => ['label' => 'DuckDuckBot', 'operator' => 'DuckDuckGo', 'group' => 'search', 'agent' => 'duckduckbot', 'url' => 'https://duckduckgo.com/duckduckbot.json', 'complete' => true],
        'duckassistbot' => ['label' => 'DuckAssistBot', 'operator' => 'DuckDuckGo', 'group' => 'ai', 'agent' => 'duckassistbot', 'url' => 'https://duckduckgo.com/duckassistbot.json', 'complete' => true],
        'oai-searchbot' => ['label' => 'OAI-SearchBot', 'operator' => 'OpenAI', 'group' => 'ai', 'agent' => 'oai-searchbot', 'url' => 'https://openai.com/searchbot.json', 'complete' => false],
        'gptbot' => ['label' => 'GPTBot', 'operator' => 'OpenAI', 'group' => 'ai', 'agent' => 'gptbot', 'url' => 'https://openai.com/gptbot.json', 'complete' => false],
        'chatgpt-user' => ['label' => 'ChatGPT-User', 'operator' => 'OpenAI', 'group' => 'ai', 'agent' => 'chatgpt-user', 'url' => 'https://openai.com/chatgpt-user.json', 'complete' => false],
        'perplexitybot' => ['label' => 'PerplexityBot', 'operator' => 'Perplexity', 'group' => 'ai', 'agent' => 'perplexitybot', 'url' => 'https://www.perplexity.ai/perplexitybot.json', 'complete' => false],
        'perplexity-user' => ['label' => 'Perplexity-User', 'operator' => 'Perplexity', 'group' => 'ai', 'agent' => 'perplexity-user', 'url' => 'https://www.perplexity.ai/perplexity-user.json', 'complete' => false],
    ],

    // One downloaded file: its size, the networks it may hold, and how wide one network may be.
    'maximum_bytes' => 1048576,
    'maximum_prefixes' => 5000,
    'minimum_prefix_ipv4' => 12,
    'minimum_prefix_ipv6' => 24,
    'timeout_seconds' => 10,
];
