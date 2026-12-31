<?php

namespace App\Console\Commands;

use App\Console\Commands\Concerns\DeletesInBatches;
use App\Models\AcmeChallenge;
use App\Models\AssistantConversation;
use App\Models\CachePurge;
use App\Models\DomainNameTombstone;
use App\Models\EdgeTask;
use App\Models\TlsOrder;
use App\Support\Internet\InternetIntelligence;
use App\Support\PlatformSettings;
use App\Support\PurgeLog;
use Illuminate\Console\Command;
use Illuminate\Support\Carbon;
use Illuminate\Support\Facades\DB;

/**
 * Deletes one bounded batch of finished delivery history that nothing reads again: edge tasks, cache purges with their
 * URL lists, certificate orders, expired domain-name holds, and inactive assistant conversations.
 */
class PruneFinishedHistory extends Command
{
    use DeletesInBatches;

    protected $signature = 'cdnf:history:prune {--batch=5000 : Rows one batch deletes} {--batches=1 : Most batches one run deletes}';

    protected $description = 'Delete delivery and assistant history beyond their retention windows';

    public function handle(PlatformSettings $settings): int
    {
        $batch = max(1, min(10000, (int) $this->option('batch')));
        $days = fn (string $key): Carbon => now()->subDays($settings->integer('operations', $key));

        $deleted = ['purges' => 0, 'tasks' => 0, 'orders' => 0, 'holds' => 0, 'conversations' => 0];
        $this->repeatBatches($batch, function () use ($batch, $days, &$deleted): int {
            $purges = CachePurge::query()->whereIn('status', ['succeeded', 'failed'])->where('updated_at', '<', $days('cache_purge_retention_days'))->orderBy('updated_at')->limit($batch)->pluck('id');
            // Recorded before the delete: a purge log reader behind a deleted row must be told that it missed something.
            if ($purges->isNotEmpty()) {
                PurgeLog::notePruned((int) CachePurge::query()->whereIn('id', $purges)->where('delivered_by_log', true)->max('sequence'));
            }
            $purgesNow = $purges->isEmpty() ? 0 : CachePurge::query()->whereIn('id', $purges)->delete();

            $tasks = EdgeTask::query()->whereIn('status', ['succeeded', 'failed'])->where('updated_at', '<', $days('edge_task_retention_days'))->orderBy('updated_at')->limit($batch)->pluck('id');
            $tasksNow = $tasks->isEmpty() ? 0 : EdgeTask::query()->whereIn('id', $tasks)->delete();

            // The newest order of every domain stays, because the domain page reports its last certificate problem from it.
            $orders = TlsOrder::query()->whereIn('status', ['succeeded', 'failed', 'obsolete'])->where('updated_at', '<', $days('tls_order_retention_days'))
                ->whereExists(fn ($newer) => $newer->from('tls_orders as newer')->whereColumn('newer.domain_id', 'tls_orders.domain_id')->whereColumn('newer.created_at', '>', 'tls_orders.created_at')->selectRaw('1'))
                ->orderBy('updated_at')->limit($batch)->pluck('id');
            if ($orders->isNotEmpty()) {
                AcmeChallenge::query()->whereIn('tls_order_id', $orders)->delete();
            }
            $ordersNow = $orders->isEmpty() ? 0 : TlsOrder::query()->whereIn('id', $orders)->delete();

            $holds = DomainNameTombstone::query()->where('reclaim_after', '<', now()->subDays(30))->orderBy('reclaim_after')->limit($batch)->pluck('id');
            $holdsNow = $holds->isEmpty() ? 0 : DomainNameTombstone::query()->whereIn('id', $holds)->delete();

            $internetNow = InternetIntelligence::prune($batch);
            $conversationsNow = $this->pruneConversations(min(100, $batch));
            foreach (['purges' => $purgesNow, 'tasks' => $tasksNow, 'orders' => $ordersNow, 'holds' => $holdsNow, 'conversations' => $conversationsNow] as $kind => $count) {
                $deleted[$kind] += $count;
            }

            // Conversations go in batches of 100, so a full one of those also asks for another round.
            return $conversationsNow >= min(100, $batch) ? $batch : max($purgesNow, $tasksNow, $ordersNow, $holdsNow, $internetNow);
        });
        $this->info("Deleted {$deleted['purges']} cache purges, {$deleted['tasks']} edge tasks, {$deleted['orders']} certificate orders, {$deleted['holds']} name holds, and {$deleted['conversations']} assistant conversations.");

        return self::SUCCESS;
    }

    private function pruneConversations(int $batch): int
    {
        $cutoff = now()->subDays(30);

        return DB::transaction(function () use ($batch, $cutoff): int {
            $expired = AssistantConversation::query()->where('updated_at', '<', $cutoff)
                ->orderBy('updated_at')->orderBy('id')->limit($batch)->lockForUpdate()->get(['id']);
            foreach ($expired as $conversation) {
                foreach ($conversation->turns()->whereIn('status', ['pending', 'running'])->lockForUpdate()->get() as $turn) {
                    $turn->finish('cancelled', error: 'assistant_history_expired');
                }
            }

            return $expired->isEmpty() ? 0 : AssistantConversation::query()->whereKey($expired->modelKeys())->delete();
        });
    }
}
