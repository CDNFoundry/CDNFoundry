<?php

namespace Tests\Feature;

use App\Support\TrimmedFailedJobProvider;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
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
}
