<?php

return [
    // Empty on a single node, which then behaves as before: one scheduler, commands run by it, every queue lane in one place.
    // Fleet names every node here once an application node exists.
    'node' => (string) env('APPLICATION_NODE_NAME', ''),
    // `control` is the node that holds the databases and the local files (exports, reports, backups). `application` runs the panels, the API and the workers only.
    'kind' => (string) env('APPLICATION_NODE_KIND', 'control'),
    // How long the elected scheduler keeps its place without renewing it. It renews every ten seconds.
    'scheduler_lease_seconds' => 45,
];
