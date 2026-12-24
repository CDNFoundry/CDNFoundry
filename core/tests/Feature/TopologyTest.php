<?php

namespace Tests\Feature;

use App\Models\DnsCluster;
use App\Models\Edge;
use App\Models\User;
use App\Support\TelemetryMetrics;
use App\Support\TopologyGraph;
use App\Support\TopologyLayout;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Str;
use Tests\TestCase;

class TopologyTest extends TestCase
{
    use RefreshDatabase;

    public function test_only_administrators_read_the_topology_and_the_payload_is_explicit(): void
    {
        $this->getJson('/api/admin/system/topology')->assertUnauthorized();
        $this->actingAs(User::factory()->create())->getJson('/api/admin/system/topology')->assertForbidden();

        $this->actingAs(User::factory()->admin()->create())->getJson('/api/admin/system/topology')->assertOk()
            ->assertJsonStructure(['data' => ['nodes' => [['id', 'kind', 'label', 'status', 'detail']], 'links', 'truncated']])
            ->assertJsonPath('data.nodes.0.id', 'control:self');
    }

    public function test_a_stale_pop_is_failed_and_its_link_takes_the_worse_status(): void
    {
        $fresh = Edge::query()->create(['name' => 'pop-fresh', 'country_code' => 'SG', 'continent_code' => 'AS', 'last_heartbeat_at' => now()]);
        $stale = Edge::query()->create(['name' => 'pop-stopped', 'country_code' => 'SG', 'continent_code' => 'AS', 'last_heartbeat_at' => now()->subDay()]);
        $stale->cells()->create(['slot' => 1, 'status' => 'ready']);
        DnsCluster::query()->create(['name' => 'dns-a', 'location' => 'x', 'enabled' => true, 'api_url' => 'http://dns.test', 'api_key' => 'k', 'nameservers' => ['ns1.t', 'ns2.t'], 'last_health_status' => 'healthy']);

        $graph = app(TopologyGraph::class)->build(['clickhouse' => ['status' => 'unavailable'], 'vector' => ['status' => 'healthy']]);
        $nodes = collect($graph['nodes'])->keyBy('id');

        $this->assertSame('healthy', $nodes["edge:{$fresh->id}"]['status']);
        $this->assertSame('failed', $nodes["edge:{$stale->id}"]['status']);
        $this->assertSame('failed', $nodes['telemetry:clickhouse']['status']);
        $this->assertSame('healthy', $nodes['dns:1']['status']);
        $link = collect($graph['links'])->first(fn (array $link): bool => $link['to'] === "edge:{$stale->id}");
        $this->assertSame('failed', $link['status']);
    }

    public function test_each_link_names_its_relation_and_says_whether_the_record_is_current(): void
    {
        $hub = Edge::query()->forceCreate(['name' => 'hub-eu', 'kind' => Edge::KIND_HUB, 'country_code' => 'DE', 'continent_code' => 'EU', 'region' => 'eu', 'agent_version' => 'v2.11.0', 'last_heartbeat_at' => now()]);
        $reader = Edge::query()->create(['name' => 'pop-reader', 'country_code' => 'DE', 'continent_code' => 'EU', 'region' => 'eu', 'agent_version' => 'v2.11.0', 'last_heartbeat_at' => now(),
            'change_log_source' => (string) $hub->id, 'change_log_source_reported_at' => now()]);
        $lagging = Edge::query()->create(['name' => 'pop-lagging', 'country_code' => 'DE', 'continent_code' => 'EU', 'last_heartbeat_at' => now(), 'change_log_source' => (string) $hub->id, 'change_log_source_reported_at' => now()->subHour()]);
        $control = Edge::query()->create(['name' => 'pop-control-read', 'country_code' => 'DE', 'continent_code' => 'EU', 'last_heartbeat_at' => now(), 'change_log_source' => Edge::CHANGE_LOG_SOURCE_CONTROL]);
        $stale = Edge::query()->create(['name' => 'pop-silent', 'country_code' => 'DE', 'continent_code' => 'EU', 'last_heartbeat_at' => now()->subDay()]);

        $graph = app(TopologyGraph::class)->build(['clickhouse' => ['status' => 'healthy'], 'vector' => ['status' => 'healthy']]);
        $links = collect($graph['links'])->keyBy(fn (array $link): string => $link['kind'].':'.$link['from'].'>'.$link['to']);
        $nodes = collect($graph['nodes'])->keyBy('id');

        $this->assertSame('live', $links["heartbeat:control:self>edge:{$reader->id}"]['activity']);
        $this->assertSame('live', $links["heartbeat:control:self>edge:{$hub->id}"]['activity']);
        $this->assertSame('live', $links["changelog:edge:{$reader->id}>edge:{$hub->id}"]['activity']);
        $this->assertSame('stale', $links["changelog:edge:{$lagging->id}>edge:{$hub->id}"]['activity']);
        // A PoP that reads from control has only its heartbeat line: no relation is invented for it.
        $this->assertArrayNotHasKey("changelog:edge:{$control->id}>edge:{$hub->id}", $links->all());
        $this->assertSame('failed', $links["heartbeat:control:self>edge:{$stale->id}"]['activity']);
        // Without a measurement the pipeline is drawn, and nothing is claimed about it.
        $this->assertSame('unknown', $links['telemetry:telemetry:vector>telemetry:clickhouse']['activity']);
        $this->assertSame('hub', $nodes["edge:{$hub->id}"]['kind']);
        $this->assertSame('v2.11.0', $nodes["edge:{$reader->id}"]['version']);
        $this->assertSame('eu', $nodes["edge:{$reader->id}"]['region']);
        $this->assertNotNull($nodes["edge:{$reader->id}"]['url']);
        // No line is drawn from a PoP to telemetry: nothing records that relation.
        $this->assertSame([], $links->filter(fn (array $link): bool => $link['kind'] === 'telemetry' && str_starts_with($link['from'], 'edge:'))->all());
    }

    public function test_the_telemetry_row_shows_what_prometheus_measured(): void
    {
        $healthy = array_fill_keys(['clickhouse', 'vector', 'prometheus', 'loki'], ['status' => 'healthy']);
        $measured = ['sent' => 1240.0, 'lost' => 0.0, 'pops' => 3, 'up' => ['vector' => true, 'clickhouse' => true, 'loki' => false]];
        $read = function (array $components, ?array $telemetry): array {
            $graph = app(TopologyGraph::class)->build($components, $telemetry);

            return [collect($graph['links'])->keyBy(fn (array $link): string => $link['from'].'>'.$link['to']), collect($graph['nodes'])->keyBy('id')];
        };
        $pipeline = 'telemetry:vector>telemetry:clickhouse';

        [$links, $nodes] = $read($healthy, $measured);
        $this->assertSame(['live', '1.2K events/min'], [$links[$pipeline]['activity'], $links[$pipeline]['label']]);
        $this->assertSame('live', $links['telemetry:sources>telemetry:vector']['activity']);
        $this->assertSame('3 sending events', $nodes['telemetry:sources']['detail']);
        $this->assertSame('live', $links['telemetry:vector>telemetry:prometheus']['activity']);
        $this->assertSame('failed', $links['telemetry:loki>telemetry:prometheus']['activity']);

        [$links] = $read($healthy, ['lost' => 12.0] + $measured);
        $this->assertSame(['failed', 'Losing 12 events/min'], [$links[$pipeline]['activity'], $links[$pipeline]['label']]);

        [$links, $nodes] = $read($healthy, ['sent' => 0.0, 'pops' => 0] + $measured);
        $this->assertSame(['recorded', 'No events'], [$links[$pipeline]['activity'], $links[$pipeline]['label']]);
        $this->assertSame('unknown', $nodes['telemetry:sources']['status']);

        [$links, $nodes] = $read(['clickhouse' => ['status' => 'unavailable']] + $healthy, $measured);
        $this->assertSame(['failed', null], [$links[$pipeline]['activity'], $links[$pipeline]['label']]);
        $this->assertSame('Did not answer', $nodes['telemetry:clickhouse']['detail']);
    }

    public function test_telemetry_metrics_come_from_one_prometheus_query_and_are_null_without_it(): void
    {
        $row = fn (string $measure, string $value): array => ['metric' => ['measure' => $measure], 'value' => [1, $value]];
        Http::fake(['*/api/v1/query*' => Http::sequence()
            ->push(['data' => ['result' => [$row('sent', '61.5'), $row('pops', '2'), $row('lost', 'NaN'), $row('up_vector', '1'), $row('up_loki', '0')]]])
            ->push(['data' => ['result' => []]])
            ->push([], 503)]);

        $metrics = app(TelemetryMetrics::class);
        $this->assertSame(['sent' => 61.5, 'lost' => 0.0, 'pops' => 2, 'up' => ['vector' => true, 'loki' => false]], $metrics->read());
        $this->assertSame(['sent' => 0.0, 'lost' => 0.0, 'pops' => 0, 'up' => []], $metrics->read());
        $this->assertNull($metrics->read());
        Http::assertSentCount(3);
    }

    public function test_a_disabled_pop_has_an_unknown_activity_and_never_a_live_one(): void
    {
        Edge::query()->create(['name' => 'pop-off', 'enabled' => false, 'country_code' => 'SG', 'continent_code' => 'AS', 'last_heartbeat_at' => now()]);

        $links = collect(app(TopologyGraph::class)->build([])['links'])->where('kind', 'heartbeat');

        $this->assertSame(['unknown'], $links->pluck('activity')->unique()->values()->all());
    }

    public function test_two_hundred_pops_are_drawn_within_the_map_bound_and_inside_a_second(): void
    {
        $now = now();
        foreach (array_chunk(range(1, 230), 50) as $chunk) {
            Edge::query()->insert(array_map(fn (int $i): array => ['id' => (string) Str::uuid(), 'name' => sprintf('pop-%03d', $i), 'country_code' => 'DE', 'continent_code' => 'EU', 'region' => 'r'.($i % 4), 'enabled' => true,
                'last_heartbeat_at' => $i % 17 === 0 ? $now->copy()->subDay() : $now, 'created_at' => $now, 'updated_at' => $now], $chunk));
        }

        $started = microtime(true);
        $graph = app(TopologyGraph::class)->build(['clickhouse' => ['status' => 'healthy'], 'vector' => ['status' => 'healthy']]);
        $layout = app(TopologyLayout::class)->build($graph);
        $seconds = microtime(true) - $started;

        $this->assertTrue($graph['truncated']);
        $this->assertCount(TopologyGraph::MAX_EDGES, array_filter($graph['nodes'], fn (array $node): bool => $node['kind'] === 'edge'));
        $this->assertLessThanOrEqual(TopologyLayout::MAX_NODES + $layout['counted'], count($layout['nodes']));
        $this->assertGreaterThan(0, $layout['counted']);
        $this->assertLessThan(1.0, $seconds, 'Building the map for 200 PoPs took '.round($seconds, 2).' s.');
        // Every PoP is drawn or counted: a counted box takes the worst status of the PoPs it holds.
        $groups = collect($layout['nodes'])->where('kind', 'group');
        $this->assertTrue($groups->contains(fn (array $group): bool => $group['status'] === 'failed'));
    }

    public function test_the_layout_places_each_kind_in_its_column_and_groups_a_full_cell(): void
    {
        $graph = ['truncated' => false, 'nodes' => [], 'links' => []];
        foreach (range(1, TopologyLayout::MAX_PER_CELL + 3) as $i) {
            $graph['nodes'][] = ['id' => "edge:{$i}", 'kind' => 'edge', 'label' => sprintf('pop-%02d', $i), 'status' => $i === 9 ? 'failed' : 'healthy', 'detail' => null, 'version' => null, 'region' => 'eu', 'cells' => 1, 'reported_at' => null, 'url' => null];
            $graph['links'][] = ['from' => 'control:self', 'to' => "edge:{$i}", 'kind' => 'heartbeat', 'status' => $i === 9 ? 'failed' : 'healthy', 'activity' => $i === 9 ? 'failed' : 'live'];
        }
        $graph['nodes'][] = ['id' => 'control:self', 'kind' => 'control', 'label' => 'Control plane', 'status' => 'healthy', 'detail' => null, 'version' => null, 'region' => null, 'cells' => null, 'reported_at' => null, 'url' => null];
        $graph['nodes'][] = ['id' => 'cell:1', 'kind' => 'cell', 'label' => 'cell-1', 'status' => 'healthy', 'detail' => null, 'version' => null, 'region' => null, 'cells' => null, 'reported_at' => null, 'url' => null];

        $layout = app(TopologyLayout::class)->build($graph);
        $byId = collect($layout['nodes'])->keyBy('id');

        $this->assertTrue($byId['control:self']['x'] < $byId['edge:1']['x']);
        $this->assertFalse($byId->has('cell:1'), 'cells are counted in their PoP, never drawn');
        $group = $layout['nodes'][array_key_last($layout['nodes'])];
        $this->assertSame('group', $group['kind']);
        $this->assertSame('+3 more pops', $group['label']);
        $this->assertSame('failed', $group['status']);
        // The three hidden PoPs share one counted line, as bad as its worst member.
        $line = collect($layout['links'])->first(fn (array $link): bool => $link['to'] === $group['id']);
        $this->assertSame('failed', $line['activity']);
    }
}
