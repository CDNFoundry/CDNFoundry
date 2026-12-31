<?php

namespace App\Support\Internet;

use RuntimeException;

/** A public source that gave no usable answer, with a stable reason: `unreachable`, `refused`, `too_large`, `not_readable`, `stale` or `limit_reached`. */
class PublicSourceException extends RuntimeException
{
    public const LABELS = ['unreachable' => 'Did not answer', 'refused' => 'Refused the question', 'too_large' => 'Answer too large', 'not_readable' => 'Answer not readable', 'stale' => 'Data too old', 'limit_reached' => 'Daily question limit reached', 'no_address' => 'The name did not resolve'];

    public function __construct(public readonly string $reason)
    {
        parent::__construct(self::LABELS[$reason] ?? $reason);
    }
}
