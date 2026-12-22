<?php

namespace Tests\Feature;

use App\Jobs\ExportRequestLogs;
use App\Jobs\RunScheduledCommand;
use App\Support\Cluster;
use App\Support\SystemHealth;
use Illuminate\Console\Scheduling\Event;
use Illuminate\Console\Scheduling\Schedule;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Facade;
use Laravel\Horizon\Contracts\MasterSupervisorRepository;
use Laravel\Horizon\MasterSupervisor;
use Tests\TestCase;

class ApplicationNodesTest extends TestCase
{
    use RefreshDatabase;

    protected function tearDown(): void
    {
        putenv('APPLICATION_NODE_NAME');
        putenv('APPLICATION_NODE_KIND');
        unset($_ENV['APPLICATION_NODE_NAME'], $_ENV['APPLICATION_NODE_KIND']);
        parent::tearDown();
    }

    private function asNode(string $name): void
    {
        config(['cluster.node' => $name]);
    }

    public function test_a_single_node_leads_without_a_lease(): void
    {
        $this->assertFalse(Cluster::enabled());
        $this->assertTrue(Cluster::leads());
        $this->assertNull(Cache::get(Cluster::tickKey()));
    }

    public function test_one_node_holds_the_scheduler_lease_and_another_takes_it_when_it_expires(): void
    {
        $this->asNode('control-1');
        $this->assertTrue(Cluster::leads());
        $this->asNode('app-1');
        $this->assertFalse(Cluster::leads());
        $this->travel(30)->seconds();
        $this->asNode('control-1');
        $this->assertTrue(Cluster::leads(), 'the holder renews its lease');
        $this->travel(30)->seconds();
        $this->asNode('app-1');
        $this->assertFalse(Cluster::leads(), 'a renewed lease is still held');

        // control-1 is lost and renews no more.
        $this->travel((int) config('cluster.scheduler_lease_seconds') + 1)->seconds();
        $this->assertTrue(Cluster::leads());
        $this->asNode('control-1');
        $this->assertFalse(Cluster::leads());
    }

    public function test_each_scheduler_checks_its_own_tick(): void
    {
        $this->asNode('app-1');
        $this->artisan('cdnf:scheduler:check')->assertFailed();
        Cluster::tick();
        $this->artisan('cdnf:scheduler:check')->assertSuccessful();
        $this->asNode('app-2');
        $this->artisan('cdnf:scheduler:check')->assertFailed();
    }

    public function test_horizon_of_another_host_does_not_make_this_one_healthy(): void
    {
        $masters = [(object) ['name' => 'other-host-ab12', 'status' => 'running']];
        $this->mock(MasterSupervisorRepository::class)->shouldReceive('all')->andReturnUsing(function () use (&$masters): array {
            return $masters;
        });
        $this->artisan('cdnf:horizon:check')->assertFailed();
        $masters[] = (object) ['name' => MasterSupervisor::basename().'-cd34', 'status' => 'running'];
        $this->artisan('cdnf:horizon:check')->assertSuccessful();
        $masters[1]->status = 'paused';
        $this->artisan('cdnf:horizon:check')->assertFailed();
    }

    /** @return array<string, Event> */
    private function schedule(): array
    {
        $this->app->forgetInstance(Schedule::class);
        Facade::clearResolvedInstance(Schedule::class);
        require base_path('routes/console.php');
        $events = [];
        foreach ($this->app->make(Schedule::class)->events() as $event) {
            $events[$event->description ?: (string) $event->command] = $event;
        }

        return $events;
    }

    public function test_the_single_node_schedule_starts_commands_and_registers_no_lease(): void
    {
        $names = implode("\n", array_keys($this->schedule()));
        $this->assertStringContainsString("artisan' cdnf:domains:expire-claims", str_replace('"', "'", $names));
        $this->assertStringNotContainsString('cluster.scheduler-lease', $names);
    }

    public function test_with_several_nodes_minute_commands_are_queued_and_only_the_leader_runs_them(): void
    {
        $this->asNode('app-1');
        $events = $this->schedule();
        $this->assertArrayHasKey('cluster.scheduler-lease', $events);
        $claims = $events['cdnf:domains:expire-claims'];
        $this->assertNull($claims->command);
        $this->assertTrue($claims->filtersPass($this->app));
        $this->assertSame(10, $claims->expiresAt);
        $this->asNode('app-2');
        $this->assertFalse($claims->filtersPass($this->app));
        $this->assertTrue($events['cluster.scheduler-lease']->filtersPass($this->app), 'every node renews or claims the lease');
    }

    public function test_work_on_local_files_is_queued_to_the_control_host_lane(): void
    {
        $this->assertSame('log_exports', (new RunScheduledCommand('cdnf:log-exports:prune', 'log_exports'))->queue);
        $this->assertSame('scheduled', (new RunScheduledCommand('cdnf:metrics:snapshot'))->queue);
        $this->assertSame('log_exports', (new ExportRequestLogs('x'))->queue);
    }

    public function test_the_scheduled_lane_is_watched_only_with_several_nodes(): void
    {
        $this->assertNotContains('scheduled', SystemHealth::lanes());
        $this->asNode('app-1');
        $this->assertContains('scheduled', SystemHealth::lanes());
        $this->assertArrayHasKey('scheduled', $this->horizon('app-1', 'application')['defaults']);
    }

    /** @return array<string, mixed> */
    private function horizon(string $node, string $kind): array
    {
        foreach (['APPLICATION_NODE_NAME' => $node, 'APPLICATION_NODE_KIND' => $kind] as $key => $value) {
            putenv("{$key}={$value}");
            $_ENV[$key] = $value;
        }

        return require config_path('horizon.php');
    }

    public function test_horizon_lanes_follow_the_node(): void
    {
        $single = $this->horizon('', 'control');
        $this->assertArrayNotHasKey('scheduled', $single['defaults']);
        $this->assertArrayHasKey('bulk-maintenance', $single['environments']['production']);

        $control = $this->horizon('control-1', 'control');
        $this->assertArrayHasKey('scheduled', $control['environments']['production']);
        $this->assertArrayHasKey('log-exports', $control['defaults']);

        $application = $this->horizon('app-1', 'application');
        $this->assertArrayHasKey('scheduled', $application['defaults']);
        $this->assertArrayHasKey('interactive', $application['environments']['production']);
        foreach (['bulk-maintenance', 'log-exports'] as $lane) {
            $this->assertArrayNotHasKey($lane, $application['defaults']);
            $this->assertArrayNotHasKey($lane, $application['environments']['production']);
        }
    }
}
