<?php

// Internet Intelligence with rich, awkward data, for the specs that need it. The normal seed has the feature on
// and nothing watched. Runs through tinker inside the disposable browser stack.
// Addresses, names and AS numbers are the ones reserved for documentation. Times are whole days, so no snapshot changes by the minute.

use App\Models\Edge;
use App\Models\NetworkMeasurement;
use App\Models\NetworkTarget;
use App\Models\SystemSetting;

if (! in_array(config('database.default'), ['sqlite'], true)) {
    throw new RuntimeException('The fixture runs only in the disposable browser stack.');
}
$setting = SystemSetting::query()->findOrFail('internet');
$setting->update(['values' => [...$setting->values, 'enabled' => true, 'public_sources' => true]]);
// The reset puts back what the fixture changes on the edges.
$kept = '/tmp/internet-fixture-edges.json';
if (! is_file($kept)) {
    file_put_contents($kept, json_encode(Edge::query()->get()->map(fn (Edge $edge): array => collect($edge->getAttributes())
        ->only(['id', 'last_heartbeat_at', 'origin_probe_worker_ready', 'origin_probe_ipv4', 'origin_probe_ipv6', 'origin_probe_reported_at', 'capacity'])->all())));
}
Edge::query()->whereIn('name', ['edge-singapore-a', 'edge-singapore-b', 'edge-with-a-very-long-point-of-presence-name'])->get()->each(fn (Edge $edge) => $edge->update([
    'last_heartbeat_at' => now(), 'origin_probe_worker_ready' => true, 'origin_probe_ipv4' => true, 'origin_probe_ipv6' => $edge->name !== 'edge-singapore-b', 'origin_probe_reported_at' => now(),
    'capacity' => [...$edge->capacity, 'network_measurements' => true]]));
if (NetworkTarget::query()->exists()) {
    return;
}

$target = fn (string $kind, string $value, ?string $label, array $more = []): NetworkTarget => NetworkTarget::query()->create(['kind' => $kind, 'value' => $value, 'label' => $label, 'interval_minutes' => 1440,
    'checks' => ['ping', 'tcp', 'trace', 'mtu', 'dns', 'http'], 'expected_origins' => [], 'sources' => ['ris' => ['error' => null, 'checked_at' => now()->subDay()->subHour()->toIso8601String()], 'routeviews' => ['error' => 'unreachable',
        'checked_at' => now()->subDay()->subHour()->toIso8601String(), 'ok_at' => now()->subDays(3)->toIso8601String()], 'probes' => ['error' => null, 'checked_at' => now()->subDay()->subHour()->toIso8601String()]], ...$more])->refresh();
$shop = $target('host', 'checkout.a-very-long-customer-name-that-wraps.example.com', null);
$gateway = $target('address', '2001:db8:85a3::8a2e:370:7334', 'Payment gateway');
$network = $target('prefix', '198.51.100.0/24', 'Office network', ['expected_origins' => [64500]]);
$provider = $target('asn', 'AS64500', null);
$target('address', '203.0.113.80', 'Old mail server', ['enabled' => false, 'sources' => null]);

$answer = fn (float $ms): array => [
    'ping' => ['state' => 'answered', 'sent' => 10, 'received' => 10, 'min_ms' => $ms - 1, 'avg_ms' => $ms, 'max_ms' => $ms + 6, 'jitter_ms' => 1.2],
    'tcp' => ['state' => 'answered', 'port' => 443, 'sent' => 5, 'received' => 5, 'min_ms' => $ms, 'avg_ms' => $ms + 1, 'max_ms' => $ms + 3],
    'trace' => ['state' => 'reached', 'hops' => [['ttl' => 1, 'address' => '10.20.0.1', 'ms' => 0.3], ['ttl' => 2, 'address' => '192.0.2.1', 'ms' => 1.1], ['ttl' => 3], ['ttl' => 4, 'address' => '198.51.100.9', 'ms' => $ms - 2], ['ttl' => 5, 'address' => '203.0.113.10', 'ms' => $ms]]],
    'mtu' => ['state' => 'answered', 'bytes' => 1500],
    'dns' => ['state' => 'answered', 'code' => 'NOERROR', 'ms' => 14.2, 'addresses' => ['203.0.113.10', '2001:db8:10::10'], 'dnssec' => 'validated'],
    'http' => ['state' => 'answered', 'status_code' => 200, 'connect_ms' => $ms, 'first_byte_ms' => $ms * 3, 'tls' => ['state' => 'verified', 'version' => 'TLS 1.3', 'handshake_ms' => $ms * 2, 'expires_at' => '2027-03-01T12:00:00Z', 'issuer' => 'Example Issuing Authority R3']],
];
$silence = ['ping' => ['state' => 'no_answer', 'sent' => 10, 'received' => 0], 'tcp' => ['state' => 'no_answer', 'port' => 443, 'sent' => 5, 'received' => 0],
    'trace' => ['state' => 'partial', 'hops' => [['ttl' => 1, 'address' => '10.30.0.1', 'ms' => 0.4], ['ttl' => 2, 'address' => '192.0.2.129', 'ms' => 3.2], ['ttl' => 3], ['ttl' => 4]]], 'http' => ['state' => 'connect_failed']];
$edges = Edge::query()->whereIn('name', ['edge-singapore-a', 'edge-singapore-b', 'edge-with-a-very-long-point-of-presence-name'])->orderBy('name')->get();
$lost = NetworkMeasurement::query()->create(['network_target_id' => $gateway->id, 'edge_id' => $edges[0]->id, 'edge_name' => $edges[0]->name, 'region' => 'SG', 'address' => $gateway->value, 'family' => 6, 'status' => 'pending']);
$lost->finish(false, [], 'worker_unavailable');
$lost->forceFill(['created_at' => now()->subDays(10)->subHour()])->save();
$failed = [];
foreach (range(9, 1) as $days) {
    foreach ([[$shop, 4, '203.0.113.10'], [$shop, 6, '2001:db8:10::10'], [$gateway, 6, $gateway->value]] as [$to, $family, $address]) {
        foreach ($edges as $index => $edge) {
            if ($family === 6 && $edge->name === 'edge-singapore-b') {
                continue;
            }
            $down = $to->is($shop) && $family === 4 && $index === 2 && $days <= 2;
            $row = NetworkMeasurement::query()->create(['network_target_id' => $to->id, 'edge_id' => $edge->id, 'edge_name' => $edge->name, 'region' => $edge->country_code, 'host' => $to->kind === 'host' ? $to->value : null, 'address' => $address, 'family' => $family, 'status' => 'pending']);
            $row->finish(true, $down ? $silence : $answer(12.0 + 80 * $index + $days), null);
            $row->forceFill(['created_at' => now()->subDays($days)->subHour(), 'finished_at' => now()->subDays($days)->subHour()->addSeconds(40)])->save();
            $failed = $down ? [...$failed, $row->id] : $failed;
        }
    }
}
$route = fn (NetworkTarget $of, string $source, array $more, int $first, int $last) => $of->routes()->create(['source' => $source, 'resource' => '203.0.113.0/24', 'state' => 'announced', 'covering_prefix' => null, 'origins' => [64500],
    'upstreams' => [['asn' => 64510, 'share' => 71.4], ['asn' => 64496, 'share' => 28.6]], 'networks' => [], 'paths' => ['64497 64510 64500', '64498 64496 64500'], 'seen' => 312, 'observers' => 318, 'rpki_state' => 'valid',
    'roas' => [['origin' => 64500, 'prefix' => '203.0.113.0/24', 'max_length' => 24]], 'observed_at' => now()->subDays($first)->subHour(), 'last_seen_at' => now()->subDays($last)->subHour(), ...$more]);
$route($shop, 'ris', [], 20, 1);
$route($shop, 'routeviews', ['seen' => 41, 'observers' => null], 20, 3);
$route($network, 'ris', ['resource' => '198.51.100.0/24', 'roas' => [['origin' => 64500, 'prefix' => '198.51.100.0/24', 'max_length' => 24]]], 20, 3);
$hijack = $route($network, 'ris', ['resource' => '198.51.100.0/24', 'origins' => [64511], 'rpki_state' => 'invalid', 'upstreams' => [['asn' => 64497, 'share' => 100]], 'paths' => ['64498 64497 64511'], 'roas' => [['origin' => 64500, 'prefix' => '198.51.100.0/24', 'max_length' => 24]]], 2, 1);
$route($network, 'routeviews', ['resource' => '198.51.100.0/24', 'state' => 'not_announced', 'covering_prefix' => '198.51.0.0/16', 'origins' => [], 'upstreams' => [], 'paths' => [], 'seen' => 0, 'observers' => null, 'rpki_state' => null, 'roas' => []], 20, 1);
$route($provider, 'ris', ['resource' => 'AS64500', 'origins' => [], 'paths' => [], 'rpki_state' => null, 'roas' => [], 'networks' => [...array_map(fn (int $n): string => "203.0.{$n}.0/24", range(1, 30)), '2001:db8::/32']], 20, 1);
$events = [];
foreach ([[$network, 'origin_changed', '198.51.100.0/24', ['before' => [64500], 'after' => [64511]], 2], [$network, 'rpki_changed', '198.51.100.0/24', ['before' => 'valid', 'after' => 'invalid'], 2], [$shop, 'path_changed', '203.0.113.0/24', ['gained' => [64496], 'lost' => [64499]], 6],
    [$provider, 'network_added', 'AS64500', ['networks' => ['2001:db8::/32'], 'count' => 1], 7]] as [$of, $kind, $resource, $detail, $days]) {
    $events[] = $of->events()->create(['source' => 'ris', 'kind' => $kind, 'resource' => $resource, 'detail' => $detail, 'occurred_at' => now()->subDays($days)->subHour()])->id;
}
$incident = fn (NetworkTarget $of, array $values, int $started, ?int $recovered = null) => $of->incidents()->create([...$values, 'status' => $recovered === null ? 'open' : 'recovered', 'open_key' => $recovered === null ? "{$of->id}:{$values['kind']}" : null,
    'started_at' => now()->subDays($started)->subHour(), 'last_seen_at' => now()->subDays($recovered ?? 1)->subHour(), 'recovered_at' => $recovered === null ? null : now()->subDays($recovered)->subHour()]);
$incident($shop, ['kind' => 'partly_unreachable', 'confidence' => 'medium', 'title' => "{$shop->value} does not answer from some edges",
    'facts' => ["{$edges[2]->name}: no answer over IPv4 in 2 rounds, the path ends at 192.0.2.129.", "It answers from {$edges[0]->name}, {$edges[1]->name}."],
    'inference' => 'The address works. The problem is on the way from the edges that have no answer, or it refuses their addresses.', 'evidence' => ['measurements' => $failed, 'routes' => [], 'events' => []]], 2);
$incident($network, ['kind' => 'rpki', 'confidence' => 'high', 'title' => 'Office network is announced by an AS number that its ROA does not allow', 'facts' => ['RIPE RIS: AS64511 announces 198.51.100.0/24, RPKI invalid.', 'The ROA allows AS64500.'],
    'inference' => 'Another network announces this address space by mistake or on purpose, or the ROA is out of date.', 'evidence' => ['measurements' => [], 'routes' => [$hijack->id], 'events' => array_slice($events, 0, 2)]], 2);
$incident($gateway, ['kind' => 'latency', 'confidence' => 'low', 'title' => 'Payment gateway is slower than usual', 'facts' => ["{$edges[0]->name}: 96 ms over IPv6, usually 14 ms."], 'inference' => 'The path or the server is slower. One edge alone cannot say which.',
    'evidence' => ['measurements' => [], 'routes' => [], 'events' => []]], 8, 6);
