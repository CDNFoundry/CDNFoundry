<?php

namespace Tests\Feature;

use App\Support\ResticBackupRepository;
use App\Support\TrimmedFailedJobProvider;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Pdo\Pgsql;
use RuntimeException;
use Tests\TestCase;

class ControlDatabaseTest extends TestCase
{
    use RefreshDatabase;

    public function test_a_failed_job_keeps_a_bounded_part_of_its_exception(): void
    {
        $failer = app('queue.failer');
        $this->assertInstanceOf(TrimmedFailedJobProvider::class, $failer);

        $failer->log('redis', 'runtime', json_encode(['uuid' => 'a1']), new RuntimeException('zone refused '.str_repeat('é', 20000)));
        $failer->log('redis', 'runtime', json_encode(['uuid' => 'a2']), new RuntimeException('short'));

        $long = DB::table('failed_jobs')->where('uuid', 'a1')->value('exception');
        $this->assertLessThanOrEqual(TrimmedFailedJobProvider::MAXIMUM_BYTES + 10, strlen($long));
        $this->assertTrue(mb_check_encoding($long, 'UTF-8'));
        $this->assertStringStartsWith('RuntimeException: zone refused', $long);
        $this->assertStringEndsWith('[trimmed]', $long);
        $this->assertStringNotContainsString('[trimmed]', DB::table('failed_jobs')->where('uuid', 'a2')->value('exception'));
    }

    public function test_prepared_statements_are_named_unless_the_connection_is_pooled(): void
    {
        $this->assertFalse(config('database.connections.pgsql.options')[Pgsql::ATTR_DISABLE_PREPARES] ?? false);

        foreach (['true' => true, 'false' => false] as $value => $expected) {
            putenv("DB_POOLED={$value}");
            $_ENV['DB_POOLED'] = $_SERVER['DB_POOLED'] = $value;
            $config = require config_path('database.php');
            $this->assertSame($expected, $config['connections']['pgsql']['options'][Pgsql::ATTR_DISABLE_PREPARES]);
        }

        putenv('DB_POOLED');
        unset($_ENV['DB_POOLED'], $_SERVER['DB_POOLED']);
    }

    public function test_backups_use_the_server_itself_when_connections_are_pooled(): void
    {
        config(['database.connections.pgsql.host' => 'db-pooler', 'database.connections.pgsql.direct_host' => null]);
        $this->assertSame('db-pooler', app(ResticBackupRepository::class)->environment()['PGHOST']);

        config(['database.connections.pgsql.direct_host' => 'control-db']);
        $this->assertSame('control-db', app(ResticBackupRepository::class)->environment()['PGHOST']);
    }
}
