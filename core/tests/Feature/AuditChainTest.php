<?php

namespace Tests\Feature;

use App\Models\AuditLog;
use App\Models\User;
use App\Support\Audit\AuditChain;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Log;
use Tests\Support\ProtectsAccounts;
use Tests\TestCase;

/** A removed or changed audit entry is found, whatever retention has pruned meanwhile. */
class AuditChainTest extends TestCase
{
    use ProtectsAccounts, RefreshDatabase;

    public function test_new_and_existing_entries_are_chained_and_verify(): void
    {
        $actor = User::factory()->admin()->create();
        // As entries written before the upgrade look: no link yet.
        DB::table('audit_logs')->insert(['action' => 'legacy.entry', 'actor_id' => $actor->id, 'metadata' => '{"b":1,"a":{}}', 'created_at' => now()->subYear()]);
        AuditLog::record($actor, 'domain.created', null, ['name' => 'example.com', 'list' => [2, 1], 'empty' => []], '2001:db8::1');
        AuditChain::seal();

        $this->assertSame(0, DB::table('audit_logs')->whereNull('chain_sequence')->count());
        $this->assertNull(AuditChain::verify(fromStart: true));
        $this->assertSame(2, AuditChain::status()['head_sequence']);
        $this->artisan('cdnf:audit:verify')->expectsOutputToContain('Head hash:')->assertSuccessful();
    }

    public function test_a_changed_entry_a_removed_entry_and_a_removed_tail_are_found(): void
    {
        foreach (['changed' => fn (int $id) => DB::table('audit_logs')->where('id', $id)->update(['metadata' => '{"n":99}']),
            'readdressed' => fn (int $id) => DB::table('audit_logs')->where('id', $id)->update(['ip_address' => '192.0.2.9']),
            'reattributed' => fn (int $id) => DB::table('audit_logs')->where('id', $id)->update(['actor_id' => null]),
            'removed' => fn (int $id) => DB::table('audit_logs')->where('id', $id)->delete(),
            'unsealed' => fn (int $id) => DB::table('audit_logs')->where('id', $id)->update(['metadata' => '{}', 'chain_sequence' => null]),
            'tail' => fn (int $id) => DB::table('audit_logs')->where('id', '>=', $id)->delete(),
        ] as $case => $tamper) {
            DB::table('audit_logs')->delete();
            DB::table('audit_chain_state')->delete();
            $actor = User::factory()->admin()->create();
            foreach (range(1, 4) as $n) {
                AuditLog::record($actor, 'test.entry', null, ['n' => $n]);
            }
            AuditChain::seal();
            $this->assertNull(AuditChain::verify(fromStart: true), $case);
            $tamper((int) DB::table('audit_logs')->orderBy('id')->skip(2)->value('id'));
            AuditChain::seal();

            $this->assertSame(3, AuditChain::verify(2) ?? AuditChain::verify(2), $case);
            $this->assertTrue(AuditChain::isBroken(), $case);
            $this->artisan('cdnf:audit:verify')->assertFailed();
        }
    }

    public function test_deleting_a_user_keeps_the_chain_and_a_rewritten_head_is_found(): void
    {
        $actor = User::factory()->admin()->create();
        AuditLog::record($actor, 'test.entry');
        AuditChain::seal();
        $actor->delete();
        $this->assertNull(AuditChain::verify(fromStart: true));

        DB::table('audit_chain_state')->update(['head_sequence' => 0, 'head_hash' => str_repeat('0', 64)]);
        $this->assertNotNull(AuditChain::verify(fromStart: true));
    }

    public function test_a_rotated_application_key_still_verifies_and_another_key_does_not(): void
    {
        AuditLog::record(null, 'test.entry');
        AuditChain::seal();
        $old = config('app.key');

        config(['app.key' => 'base64:'.base64_encode(random_bytes(32)), 'app.previous_keys' => [$old]]);
        $this->assertNull(AuditChain::verify(fromStart: true));
        config(['app.previous_keys' => []]);
        $this->assertNotNull(AuditChain::verify(fromStart: true));
    }

    public function test_pruning_keeps_the_chain_and_never_prunes_over_a_change(): void
    {
        foreach (range(1, 6) as $n) {
            DB::table('audit_logs')->insert(['action' => 'old.entry', 'metadata' => '{}', 'created_at' => $n <= 4 ? now()->subDays(400) : now()]);
        }

        $this->artisan('cdnf:audit:prune', ['--batch' => 3])->assertSuccessful();
        $this->assertSame(3, DB::table('audit_logs')->count());
        $this->assertSame(3, AuditChain::status()['anchor_sequence']);
        $this->assertNull(AuditChain::verify(fromStart: true));

        DB::table('audit_logs')->where('chain_sequence', 4)->update(['action' => 'rewritten']);
        $this->artisan('cdnf:audit:prune')->assertFailed();
        $this->assertSame(3, DB::table('audit_logs')->count());

        $this->artisan('cdnf:audit:verify', ['--accept-break' => 'restored from the outside copy'])->assertSuccessful();
        $this->assertDatabaseHas('audit_logs', ['action' => 'audit.chain_reset']);
        $this->artisan('cdnf:audit:prune')->assertSuccessful();
    }

    public function test_ordinary_use_never_reports_a_break(): void
    {
        Log::spy();
        $admin = User::factory()->admin()->create();
        // Written before the upgrade, some of them already past retention.
        foreach (range(1, 9) as $n) {
            DB::table('audit_logs')->insert(['action' => 'old.entry', 'metadata' => '{}', 'created_at' => $n <= 5 ? now()->subDays(400) : now()->subDay()]);
        }
        // A rolled back change leaves no entry and no gap, also when the entry was chained inside it.
        foreach ([false, true] as $sealedInside) {
            try {
                DB::transaction(function () use ($admin, $sealedInside): never {
                    AuditLog::record($admin, 'test.rolled_back');
                    if ($sealedInside) {
                        AuditChain::seal();
                    }
                    throw new \RuntimeException('rolled back');
                });
            } catch (\RuntimeException) {
            }
            DB::transaction(fn () => AuditLog::record($admin, 'test.kept'));
        }
        // Retention in small batches beside new entries and a check that walks a few at a time.
        foreach (range(1, 8) as $n) {
            $this->artisan('cdnf:audit:prune', ['--batch' => 2])->assertSuccessful();
            AuditLog::record($admin, 'test.entry', null, ['n' => $n]);
            $this->assertNull(AuditChain::verify(3));
        }
        $this->assertSame(0, DB::table('audit_logs')->where('action', 'test.rolled_back')->count());
        $this->assertNull(AuditChain::verify(fromStart: true));
        $this->assertSame(5, AuditChain::status()['anchor_sequence']);
        Log::shouldNotHaveReceived('error');
    }

    public function test_one_break_is_logged_once_however_often_it_is_checked(): void
    {
        foreach (range(1, 4) as $n) {
            AuditLog::record(null, 'test.entry', null, ['n' => $n]);
        }
        AuditChain::seal();
        DB::table('audit_logs')->where('chain_sequence', 2)->update(['action' => 'rewritten']);
        Log::spy();
        foreach (range(1, 6) as $n) {
            $this->assertSame(2, AuditChain::verify($n % 2 === 0 ? 1 : 100));
            $this->artisan('cdnf:audit:prune')->assertFailed();
        }
        Log::shouldHaveReceived('error')->once();
    }

    public function test_entries_are_copied_to_the_log_path_only_when_asked_and_without_details(): void
    {
        $this->turnOff('protection.export_audit_entries');
        AuditLog::record(null, 'test.entry', null, ['email' => 'person@example.com'], '192.0.2.1');
        AuditChain::seal();
        Log::spy();
        $this->assertSame(0, AuditChain::export());

        $this->protect(['export_audit_entries' => true]);
        $sent = [];
        Log::shouldReceive('info')->andReturnUsing(function (string $message, array $context) use (&$sent): void {
            $sent[] = [$message, $context['event']];
        });
        $this->assertGreaterThanOrEqual(1, AuditChain::export());
        $this->assertSame(0, AuditChain::export());
        $this->assertSame('audit.entry', $sent[0][1]);
        $this->assertStringContainsString('"hash":"', $sent[0][0]);
        $this->assertStringNotContainsString('person@example.com', implode('', array_column($sent, 0)));
        $this->assertStringNotContainsString('192.0.2.1', implode('', array_column($sent, 0)));
    }

    public function test_the_chain_state_is_in_the_api_health_and_metrics(): void
    {
        $admin = User::factory()->admin()->create();
        AuditLog::record($admin, 'test.entry');
        AuditChain::seal();
        config(['services.metrics.token' => 'metrics-token']);

        $this->actingAs($admin)->getJson('/api/admin/audit-logs/chain')->assertOk()->assertJsonPath('data.broken_sequence', null)->assertJsonPath('data.head_sequence', 1);
        DB::table('audit_logs')->update(['action' => 'rewritten']);
        AuditChain::verify(fromStart: true);
        $this->actingAs($admin)->getJson('/api/admin/system/components')->assertOk()->assertJsonPath('data.components.audit_chain.status', 'degraded');
        AuditLog::record($admin, 'edge.pool_deleted');
        AuditLog::record($admin, 'protection.weakened');
        $this->app['auth']->forgetGuards();
        $this->scrapeMetrics('metrics-token')->assertOk()
            ->assertSee('cdnfoundry_audit_chain_broken 1', false)->assertSee('cdnfoundry_destructive_actions_recent{kind="deletion"} 1', false)
            ->assertSee('cdnfoundry_protection_weakened_recent 1', false)->assertSee('cdnfoundry_platform_frozen 0', false);
    }
}
