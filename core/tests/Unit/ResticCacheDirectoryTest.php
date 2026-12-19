<?php

namespace Tests\Unit;

use App\Support\ResticBackupRepository;
use Symfony\Component\Process\Exception\ProcessFailedException;
use Tests\TestCase;

class ResticCacheDirectoryTest extends TestCase
{
    public function test_restic_uses_a_cache_directory_in_storage_rather_than_the_read_only_home(): void
    {
        $password = tempnam(sys_get_temp_dir(), 'restic-password');
        file_put_contents($password, 'test');
        // An empty local repository: the check fails, but only after restic has chosen its cache directory.
        config(['services.backups.repository' => sys_get_temp_dir().'/restic-missing-'.bin2hex(random_bytes(4)), 'services.backups.password_file' => $password]);

        try {
            app(ResticBackupRepository::class)->check();
            $this->fail('A check of a missing repository must fail.');
        } catch (ProcessFailedException $exception) {
            $this->assertStringContainsString('cache in '.storage_path('restic-cache').'/', $exception->getProcess()->getOutput());
        } finally {
            unlink($password);
        }
    }
}
