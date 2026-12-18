<?php

return [
    // Filesystem disk of the private object store (see config/filesystems.php).
    'disk' => 'change_log',
    // A segment holds at most this many entries; the publisher cuts whatever is pending as soon as it runs.
    'segment_entries' => 1000,
    // Segments cut in one publisher run; a longer backlog continues in the next run.
    'segments_per_run' => 20,
    // The publisher does nothing until the object store is configured.
    'enabled' => (bool) env('OBJECT_STORE_ENDPOINT'),
];
