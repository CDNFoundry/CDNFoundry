<?php

namespace Tests\Unit;

use App\Support\ResticBackupRepository;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Symfony\Component\Process\Exception\ProcessFailedException;
use Symfony\Component\Process\Process;
use Tests\TestCase;

class ResticStaleLockTest extends TestCase
{
    // Pruning reads the protected period of backups from the platform settings.
    use RefreshDatabase;

    private string $directory;

    protected function setUp(): void
    {
        parent::setUp();
        $this->directory = sys_get_temp_dir().'/restic-stale-lock-'.bin2hex(random_bytes(6));
        mkdir($this->directory);
        file_put_contents($this->directory.'/password', 'test');
        config(['services.backups.repository' => $this->directory.'/repository', 'services.backups.password_file' => $this->directory.'/password']);
    }

    /** The repository with restic replaced by the fake script in the test directory. */
    private function repository(): ResticBackupRepository
    {
        $directory = $this->directory;

        return new class($directory) extends ResticBackupRepository
        {
            public function __construct(private string $directory) {}

            protected function process(array $command, int $timeout): Process
            {
                if ($command[0] === 'restic') {
                    // Run through sh: the test container mounts its temporary directory without exec.
                    $command = ['sh', $this->directory.'/restic', ...array_slice($command, 1)];
                }

                return parent::process($command, $timeout);
            }
        };
    }

    protected function tearDown(): void
    {
        array_map('unlink', glob($this->directory.'/*') ?: []);
        rmdir($this->directory);
        parent::tearDown();
    }

    public function test_a_lock_left_by_a_killed_run_is_removed_and_the_command_runs_again(): void
    {
        $this->fakeRestic(lockRemovable: true);

        $this->repository()->prune();

        $calls = file($this->directory.'/calls', FILE_IGNORE_NEW_LINES);
        $this->assertSame('unlock', $calls[1]);
        $this->assertCount(4, $calls, 'The locked forget, unlock, the retried forget, and the rollup forget.');
    }

    public function test_a_lock_held_by_a_live_run_still_fails_the_command(): void
    {
        $this->fakeRestic(lockRemovable: false);

        try {
            $this->repository()->prune();
            $this->fail('A live lock must fail the command.');
        } catch (ProcessFailedException $exception) {
            $this->assertStringContainsString('repository is already locked', $exception->getMessage());
        }
        $calls = file($this->directory.'/calls', FILE_IGNORE_NEW_LINES);
        $this->assertSame(['forget', 'unlock', 'forget'], array_map(fn (string $call) => explode(' ', $call)[0], $calls));
    }

    public function test_other_failures_do_not_unlock(): void
    {
        file_put_contents($this->directory.'/restic', "#!/bin/sh\necho \"\$*\" >> {$this->directory}/calls\necho 'Fatal: wrong password' >&2\nexit 1\n");
        chmod($this->directory.'/restic', 0755);

        $this->expectException(ProcessFailedException::class);
        try {
            $this->repository()->prune();
        } finally {
            $this->assertCount(1, file($this->directory.'/calls'));
        }
    }

    private function fakeRestic(bool $lockRemovable): void
    {
        $unlock = $lockRemovable ? "touch {$this->directory}/unlocked" : 'true';
        file_put_contents($this->directory.'/restic', <<<SH
            #!/bin/sh
            echo "\$*" >> {$this->directory}/calls
            if [ "\$1" = unlock ]; then $unlock; exit 0; fi
            if [ ! -e {$this->directory}/unlocked ]; then
              echo 'unable to create lock in backend: repository is already locked exclusively by PID 411' >&2
              exit 11
            fi
            exit 0
            SH);
        chmod($this->directory.'/restic', 0755);
    }
}
