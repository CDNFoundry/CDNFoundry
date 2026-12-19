<?php

namespace Tests\Unit;

use App\Support\ResticBackupRepository;
use Tests\TestCase;

class ResticCacheDirectoryTest extends TestCase
{
    public function test_restic_runs_with_a_cache_directory_in_storage_rather_than_the_read_only_home(): void
    {
        $environment = app(ResticBackupRepository::class)->environment();

        $this->assertSame(storage_path('restic-cache'), $environment['RESTIC_CACHE_DIR']);
        $this->assertStringStartsNotWith('/home/', $environment['RESTIC_CACHE_DIR']);
    }

    public function test_an_operator_can_point_the_cache_elsewhere(): void
    {
        config(['services.backups.cache_dir' => '/var/cache/restic']);

        $this->assertSame('/var/cache/restic', app(ResticBackupRepository::class)->environment()['RESTIC_CACHE_DIR']);
    }
}
