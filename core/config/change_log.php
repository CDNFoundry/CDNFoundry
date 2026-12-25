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
    // Signed full snapshots, written when the platform setting is on.
    'snapshot' => [
        'interval_hours' => 6,
        // This many entries after the last snapshot write one before the interval passes.
        'large_change_entries' => 10000,
        // Objects in one part of a snapshot. A part is one object of the log, so it is bounded like one.
        'part_entries' => 5000,
        // Snapshots kept. The older one bounds what retention may remove.
        'keep' => 2,
    ],
    // Removal of old entries, when the platform setting is on.
    'retention' => [
        'revisions' => 3,
        // Rows removed by one statement, and statements in one run of the job.
        'chunk' => 1000,
        'chunks_per_run' => 200,
        // A host heard from within this many days is connected: nothing it has not read yet is removed.
        'connected_days' => 7,
        // An object body younger than this is kept, since its entry may not be written yet.
        'object_grace_minutes' => 60,
    ],
    // The batched recompile that writes every domain record again when the record format is raised.
    'recompile' => [
        // Tries for one chunk. A chunk that fails them all is marked failed; resume runs it again.
        'chunk_tries' => 3,
        // A pending or running chunk with no change for this long is dispatched again, for a job that was lost with the queue.
        'stale_minutes' => 15,
    ],
    // The optional object store: off unless it is turned on and has an endpoint. While it is off, segments stay in
    // PostgreSQL and delivery reads them there.
    'store_enabled' => filter_var(env('OBJECT_STORE_ENABLED', false), FILTER_VALIDATE_BOOLEAN) && (string) env('OBJECT_STORE_ENDPOINT', '') !== '',
    // The purge log: purges written as one ordered list that each edge reads.
    'purge_log' => [
        // The longest a request may wait for a new purge, and how often the wait looks for one.
        'wait_maximum_seconds' => 20,
        'poll_interval_milliseconds' => 100,
        // The largest response body, whatever the entry limit says.
        'response_bytes' => 2097152,
        // Requests per minute and identity on the purge log routes.
        'requests_per_minute' => 12000,
        // An edge that asked for the log this recently is served by it and gets no purge task.
        'enrolment_seconds' => 900,
    ],
];
