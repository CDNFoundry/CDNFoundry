<?php

namespace Tests\Feature;

use App\Models\Domain;
use App\Models\Operation;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Str;
use Tests\TestCase;

/** Two requests that coalesce on one domain share one operation, and the losing request keeps working. */
class OperationCoalescingTest extends TestCase
{
    use RefreshDatabase;

    public function test_a_concurrent_create_returns_the_winner_and_leaves_the_enclosing_transaction_usable(): void
    {
        $domain = Domain::query()->create(['name' => 'coalesce.example.com', 'display_name' => 'coalesce.example.com', 'nameservers_verified_at' => now()]);
        $winner = (string) Str::uuid();
        $inserted = false;
        // The concurrent request commits its row between this request's lookup and its insert.
        DB::listen(function ($query) use ($domain, $winner, &$inserted): void {
            if ($inserted || ! str_starts_with($query->sql, 'select * from "operations"')) {
                return;
            }
            $inserted = true;
            DB::table('operations')->insert(['id' => $winner, 'type' => 'edge.domain_reconcile', 'domain_id' => $domain->id, 'status' => 'pending', 'input' => json_encode(['domain_id' => $domain->id]), 'created_at' => now(), 'updated_at' => now()]);
        });

        $level = DB::transactionLevel() + 1;
        DB::transaction(function () use ($domain, $winner, $level): void {
            $operation = Operation::coalesceDomain('edge.domain_reconcile', $domain->id);

            $this->assertSame($winner, $operation->id);
            $this->assertSame($level, DB::transactionLevel());
            $this->assertSame(1, Operation::query()->where('domain_id', $domain->id)->count());
        });
    }
}
