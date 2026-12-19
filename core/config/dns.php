<?php

return [
    // How zones reach the DNS nodes. `axfr` is the catalog zone and signed transfers. `lightning_stream` writes
    // the same zones to a PowerDNS LMDB primary, and PowerDNS Lightning Stream copies it to every node through the
    // object store. Fleet renders the value; it is refused there unless an object store is configured.
    'distribution' => in_array(env('DNS_DISTRIBUTION', 'axfr'), ['axfr', 'lightning_stream'], true) ? env('DNS_DISTRIBUTION', 'axfr') : 'axfr',

    // Zones one bulk reconcile job writes before it takes the next batch.
    'bulk_batch_size' => 50,
];
