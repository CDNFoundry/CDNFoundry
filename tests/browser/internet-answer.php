<?php

// Answers what the Look up and measure page asked last, the way the edges and the public sources would. Nothing is sent anywhere.

use App\Models\Edge;
use App\Models\NetworkMeasurement;
use App\Models\Operation;

if (! in_array(config('database.default'), ['sqlite'], true)) {
    throw new RuntimeException('The fixture runs only in the disposable browser stack.');
}
$measured = Operation::query()->where('type', 'internet.measure')->latest()->first();
if ($measured !== null && NetworkMeasurement::query()->where('operation_id', $measured->id)->doesntExist()) {
    foreach (Edge::query()->whereIn('name', ['edge-singapore-a', 'edge-with-a-very-long-point-of-presence-name'])->orderBy('name')->get() as $index => $edge) {
        NetworkMeasurement::query()->create(['operation_id' => $measured->id, 'edge_id' => $edge->id, 'edge_name' => $edge->name, 'region' => $edge->country_code, 'address' => $measured->input['value'], 'family' => 4, 'status' => 'pending']);
    }
    $measured->update(['status' => 'running', 'error' => null, 'finished_at' => null]);
}
foreach (NetworkMeasurement::query()->where('operation_id', $measured?->id)->where('status', 'pending')->orderBy('edge_name')->get() as $index => $row) {
    $row->finish(true, $index === 1 ? ['ping' => ['state' => 'no_answer', 'sent' => 10, 'received' => 0], 'tcp' => ['state' => 'no_answer', 'port' => 443], 'trace' => ['state' => 'partial', 'hops' => [['ttl' => 1, 'address' => '10.20.0.1', 'ms' => 0.3], ['ttl' => 2]]], 'http' => ['state' => 'connect_failed']]
        : ['ping' => ['state' => 'answered', 'sent' => 10, 'received' => 10, 'min_ms' => 11.2, 'avg_ms' => 12.4, 'max_ms' => 19, 'jitter_ms' => 1.1], 'tcp' => ['state' => 'answered', 'port' => 443, 'sent' => 5, 'received' => 5, 'avg_ms' => 13],
            'trace' => ['state' => 'reached', 'hops' => [['ttl' => 1, 'address' => '10.20.0.1', 'ms' => 0.3], ['ttl' => 2, 'address' => '192.0.2.1', 'ms' => 4.1], ['ttl' => 3, 'address' => $row->address, 'ms' => 12.4]]], 'mtu' => ['state' => 'answered', 'bytes' => 1500],
            'http' => ['state' => 'answered', 'status_code' => 200, 'first_byte_ms' => 41, 'connect_ms' => 13, 'tls' => ['state' => 'verified', 'version' => 'TLS 1.3', 'issuer' => 'Example Issuing Authority R3', 'expires_at' => '2027-03-01T12:00:00Z']]], null);
}
$asked = Operation::query()->where('type', 'internet.lookup')->latest()->first();
$asked?->update(['status' => 'succeeded', 'error' => null, 'finished_at' => now(), 'result' => ['kind' => 'address', 'value' => $asked->input['value'], 'read_at' => '2026-12-31T09:00:00Z',
    'registry' => ['state' => 'found', 'registry' => 'APNIC', 'handle' => '198.51.100.0 - 198.51.100.255', 'name' => 'EXAMPLE-NET', 'holder' => 'Example Holdings International Limited', 'type' => 'ASSIGNED PORTABLE', 'country' => 'SG', 'networks' => ['198.51.100.0/24'], 'registered' => '2014-05-06', 'changed' => '2025-11-02'],
    'routing' => ['ris' => ['resource' => '198.51.100.0/24', 'state' => 'announced', 'covering_prefix' => null, 'origins' => [64500], 'upstreams' => [['asn' => 64510, 'share' => 71.4], ['asn' => 64496, 'share' => 28.6]], 'networks' => [], 'paths' => ['64497 64510 64500', '64498 64496 64500'],
        'seen' => 312, 'observers' => 318, 'rpki_state' => 'valid', 'roas' => [['origin' => 64500, 'prefix' => '198.51.100.0/24', 'max_length' => 24]], 'observed_at' => ''],
        'routeviews' => ['state' => 'unavailable', 'reason' => 'unreachable']]]]);
