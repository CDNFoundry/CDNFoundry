<?php

/*
| Public lists an installation may download and compare locally. A source is here only when its terms were checked and
| recorded in maintainers/security/threat-list-sources.md. Each one is off until an administrator turns it on. The
| addresses are fixed here on purpose: a panel or API user can never point the control plane at a URL.
|
| `interval_hours` is how often a source is read again, `maximum_bytes` bounds one file, and `minimum` / `maximum` bound
| the entries of one version. `actionable` lists may be sent to the edges, which hold at most 10,000 networks of one list.
*/
return [
    'sources' => [
        'tor_exits' => [
            'label' => 'Tor exit relays', 'meaning' => 'An address Tor relays used to reach the internet. It is a label, not a sign of abuse.',
            'kind' => 'network', 'interval_hours' => 6, 'maximum_bytes' => 8 * 1048576, 'minimum' => 200, 'maximum' => 50000,
            'files' => [['url' => 'https://onionoo.torproject.org/details?flag=Exit&running=true&fields=or_addresses,exit_addresses', 'format' => 'onionoo']],
            'credit' => 'Tor Project (Onionoo), CC0', 'terms' => 'https://metrics.torproject.org/onionoo.html',
        ],
        'spamhaus_drop' => [
            'label' => 'Spamhaus DROP', 'meaning' => 'A network that is hijacked or leased to criminal operations.',
            'kind' => 'network', 'actionable' => true, 'interval_hours' => 24, 'maximum_bytes' => 8 * 1048576, 'minimum' => 200, 'maximum' => 10000,
            'files' => [['url' => 'https://www.spamhaus.org/drop/drop_v4.json', 'format' => 'drop'], ['url' => 'https://www.spamhaus.org/drop/drop_v6.json', 'format' => 'drop']],
            'credit' => 'The Spamhaus Project', 'terms' => 'https://www.spamhaus.org/drop/terms/',
        ],
        'phishing_database' => [
            'label' => 'Phishing.Database', 'meaning' => 'A domain or link reported for phishing.',
            'kind' => 'url', 'interval_hours' => 24, 'maximum_bytes' => 32 * 1048576, 'minimum' => 1000, 'maximum' => 1500000,
            'files' => [['url' => 'https://phish.co.za/latest/phishing-domains-ACTIVE.txt', 'format' => 'domains'], ['url' => 'https://phish.co.za/latest/phishing-links-ACTIVE.txt', 'format' => 'links']],
            'credit' => 'Phishing.Database contributors, MIT', 'terms' => 'https://github.com/Phishing-Database/Phishing.Database/blob/master/LICENSE',
        ],
    ],
    // A new version smaller than this share of the active one, or larger than this multiple, is refused.
    'shrink_limit' => 0.5,
    'growth_limit' => 3.0,
    // Share of unreadable lines a file may hold before the whole download is refused.
    'maximum_invalid_share' => 0.02,
];
