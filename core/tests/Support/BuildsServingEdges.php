<?php

namespace Tests\Support;

use App\Models\Domain;
use App\Models\DomainEdgePlacement;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;

/** PoPs that DNS publishes for the pool in $this->pool, and proxied domains placed on it. */
trait BuildsServingEdges
{
    private EdgePool $pool;

    private function sharedPool(): EdgePool
    {
        $pool = EdgePool::query()->where('kind', 'shared')->orderBy('id')->firstOrFail();
        $pool->update(['routing_mode' => 'geo_unicast', 'enabled' => true]);

        return $pool;
    }

    private function pop(string $name, int $number, bool $ipv6 = true, ?EdgePool $pool = null): EdgePoolEndpoint
    {
        $pool ??= $this->pool;
        $edge = Edge::query()->create([
            'name' => $name, 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true, 'drained' => false,
            'registered_at' => now(), 'last_heartbeat_at' => now(), 'capacity' => ['listener_ready' => true],
        ]);
        $edge->cells()->create(['slot' => 1, 'name' => 'cell-01', 'edge_pool_id' => $pool->id, 'status' => 'ready']);
        $anycast = $pool->isSimpleAnycast();
        $endpoint = $pool->endpoints()->create([
            'edge_id' => $edge->id, 'ipv4' => $anycast ? null : "8.8.4.{$number}", 'ipv6' => $anycast || ! $ipv6 ? null : "2001:4860:4860::{$number}",
            'gateway_state' => 'ready', 'revision' => 1, 'gateway_revision' => 1,
        ]);
        $endpoint->forceFill(['dns_published' => true])->save();

        return $endpoint->load('edge');
    }

    private function domain(string $name): Domain
    {
        $domain = Domain::query()->create(['name' => $name, 'display_name' => $name, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->dnsRecords()->create(['name' => '@', 'type' => 'A', 'content' => '203.0.113.10', 'ttl' => 300, 'mode' => 'proxied', 'content_hash' => hash('sha256', $name)]);
        DomainEdgePlacement::query()->create(['domain_id' => $domain->id, 'active_pool_id' => $this->pool->id, 'desired_revision' => 1, 'state' => 'active']);

        return $domain;
    }
}
