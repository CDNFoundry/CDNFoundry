<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\Log;
use Illuminate\Support\Facades\Redis;

/**
 * Panel notices used to be queued on a queue that no worker reads, so they piled up in Valkey and were never shown. They are written
 * at once now. This removes the old ones, which are out of date, and keeps anything else found on that queue.
 */
return new class extends Migration
{
    private const NOTICE = 'Filament\\\\Notifications\\\\DatabaseNotification';

    private const BATCH = 500;

    public function up(): void
    {
        if (config('queue.default') !== 'redis') {
            return;
        }
        try {
            $redis = Redis::connection(config('queue.connections.redis.connection'));
            $queue = 'queues:'.config('queue.connections.redis.queue');
            $removed = 0;
            for ($left = (int) $redis->command('llen', [$queue]); $left > 0; $left -= self::BATCH) {
                foreach ((array) $redis->command('lpop', [$queue, min(self::BATCH, $left)]) as $job) {
                    str_contains($job, '"displayName":"'.self::NOTICE.'"') ? $removed++ : $redis->command('rpush', [$queue, [$job]]);
                }
            }
            if ($removed > 0) {
                // One entry per waiting job tells a blocking worker that there is work.
                $redis->command('ltrim', [$queue.':notify', $removed, -1]);
            }
        } catch (Throwable $exception) {
            // Old notices only take memory; they must not stop an upgrade.
            Log::warning('undelivered panel notices were not removed', ['exception' => $exception->getMessage()]);
        }
    }

    public function down(): void {}
};
