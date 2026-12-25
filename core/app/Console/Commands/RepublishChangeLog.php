<?php

namespace App\Console\Commands;

use App\Jobs\PublishChangeLogSegments;
use App\Jobs\WriteChangeLogSnapshot;
use App\Models\ChangeLogSegment;
use App\Models\ChangeLogSnapshot;
use Illuminate\Console\Command;

class RepublishChangeLog extends Command
{
    protected $signature = 'cdnf:change-log:republish';

    protected $description = 'Write every change log segment and object to the object store again, for a new or emptied store';

    public function handle(): int
    {
        // The object store holds derived data. PostgreSQL has every segment and object, so a store that was lost,
        // replaced, or never filled (the standby control node after a promotion) is rebuilt by writing them again in order.
        $count = ChangeLogSegment::query()->update(['published_at' => null, 'failed_attempts' => 0, 'last_error' => null]);
        PublishChangeLogSegments::dispatch();
        if (ChangeLogSnapshot::query()->update(['published_at' => null, 'write_objects' => true]) > 0) {
            WriteChangeLogSnapshot::dispatch();
        }
        $this->info("Queued {$count} segments to be written again.");

        return self::SUCCESS;
    }
}
