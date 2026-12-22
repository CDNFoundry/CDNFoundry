<?php

namespace App\Support;

use Illuminate\Queue\Failed\DatabaseUuidFailedJobProvider;

/**
 * Keeps the start of a failed job's exception: its class, message, place, and first frames. A full trace with every
 * chained exception runs to tens of kilobytes, and the table keeps failures for 90 days.
 */
class TrimmedFailedJobProvider extends DatabaseUuidFailedJobProvider
{
    public const MAXIMUM_BYTES = 8192;

    public function log($connection, $queue, $payload, $exception)
    {
        $text = (string) $exception;
        if (strlen($text) > self::MAXIMUM_BYTES) {
            $text = mb_strcut($text, 0, self::MAXIMUM_BYTES, 'UTF-8')."\n[trimmed]";
        }

        return parent::log($connection, $queue, $payload, $text);
    }
}
