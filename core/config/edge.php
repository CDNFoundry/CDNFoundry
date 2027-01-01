<?php

return [
    // Regions of the regional cache tier that a domain can choose. Fleet sets them; empty hides the choice.
    'cache_tier_regions' => array_values(array_unique(array_filter(array_map('trim', explode(',', (string) env('EDGE_CACHE_TIER_REGIONS', '')))))),

    // APP_KEY signs only in an installation from before the two keys were separate; see App\Support\SigningKeySeparation.
    'artifact_signing_key' => env('EDGE_ARTIFACT_SIGNING_KEY', env('APP_KEY')),
    'artifact_signing_key_set' => filled(env('EDGE_ARTIFACT_SIGNING_KEY')),
    // Set while rotating: the next signing seed, advertised to agents (endorsed by the current key)
    // before it becomes EDGE_ARTIFACT_SIGNING_KEY. Empty outside a rotation.
    'artifact_signing_next_key' => env('EDGE_ARTIFACT_SIGNING_NEXT_KEY'),
    // Shared by edge-control's nginx and PHP: the edge identity headers are trusted only with it.
    // The file is the nginx include itself (`fastcgi_param HTTP_X_EDGE_PROXY_SECRET "<secret>";`).
    'proxy_secret' => is_file((string) env('EDGE_PROXY_SECRET_FILE'))
        && preg_match('/"([A-Za-z0-9]{32,})"/', (string) file_get_contents((string) env('EDGE_PROXY_SECRET_FILE')), $matches) === 1 ? $matches[1] : '',
    'identity_ca_certificate' => env('EDGE_IDENTITY_CA_CERTIFICATE', '/run/secrets/edge-identity-ca.crt'),
    'identity_ca_private_key' => env('EDGE_IDENTITY_CA_PRIVATE_KEY', '/run/secrets/edge-identity-ca.key'),
    'identity_ca_private_key_passphrase' => env('EDGE_IDENTITY_CA_PRIVATE_KEY_PASSPHRASE', ''),
    // While the authority is being replaced, the certificate file above holds the current certificate and then the next one,
    // and this is the next one's key. "next" makes new identities come from it; see docs/operations/identity-authority.md.
    'identity_next_ca_private_key' => env('EDGE_IDENTITY_NEXT_CA_PRIVATE_KEY', '/run/secrets/edge-identity-next-ca.key'),
    'identity_next_ca_private_key_passphrase' => env('EDGE_IDENTITY_NEXT_CA_PRIVATE_KEY_PASSPHRASE', ''),
    'identity_issuer' => env('EDGE_IDENTITY_ISSUER', 'current'),
    // Read only for the metric that says when they end: the server authority, and the certificate edges see when they connect.
    'server_ca_certificate' => '/run/secrets/usage-db-ca.crt',
    'control_server_certificate' => '/run/secrets/edge-control-server.crt',
    // Edge identity certificates are renewed over mTLS at two thirds of this lifetime.
    'identity_validity_days' => max(2, min(3650, (int) env('EDGE_IDENTITY_VALIDITY_DAYS', 365))),

    // High availability (optional). Empty on a single node. NODE_NAME names this node in
    // `control_plane_state.active_node`; PEER_ADDRESSES are the other node's IP addresses, asked for
    // `/control-state` under the normal control hostname to learn whether a higher epoch exists.
    'control_node_name' => env('CONTROL_NODE_NAME', ''),
    'control_peer_addresses' => array_values(array_filter(array_map('trim', explode(',', (string) env('CONTROL_PEER_ADDRESSES', ''))))),
    'control_replication_lag_alert_seconds' => 10,
];
