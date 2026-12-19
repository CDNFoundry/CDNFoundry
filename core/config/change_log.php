<?php

return [
    // Filesystem disk of the private object store (see config/filesystems.php).
    'disk' => 'change_log',
    // A segment holds at most this many entries; the publisher cuts whatever is pending as soon as it runs.
    'segment_entries' => 1000,
    // Segments cut in one publisher run; a longer backlog continues in the next run.
    'segments_per_run' => 20,
    // Delivery to regional hubs and to agents that fall back to the control region.
    'delivery' => [
        // The longest a segment list request may wait for a new segment. The edge-control nginx allows 60 s.
        'wait_maximum_seconds' => 20,
        'poll_interval_milliseconds' => 500,
        'segments_per_response' => 50,
        // Requests per minute and identity on the change log routes. Objects are fetched one by one.
        'requests_per_minute' => 12000,
    ],
    // The batched recompile that writes every domain record again when the record format is raised.
    'recompile' => [
        // Its own bounded lane (a Horizon supervisor), so it never queues ahead of a customer's compile on the edge lane.
        'queue' => 'change_log_recompile',
        // Tries for one chunk. A chunk that fails them all is marked failed; resume runs it again.
        'chunk_tries' => 3,
        // A pending or running chunk with no change for this long is dispatched again, for a job that was lost with the queue.
        'stale_minutes' => 15,
    ],
    // The optional object store: off unless it is turned on and has an endpoint. While it is off, segments stay in
    // PostgreSQL and delivery reads them there.
    'store_enabled' => filter_var(env('OBJECT_STORE_ENABLED', false), FILTER_VALIDATE_BOOLEAN) && (string) env('OBJECT_STORE_ENDPOINT', '') !== '',
];
