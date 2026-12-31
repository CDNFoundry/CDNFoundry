<?php

namespace App\Support\LogPush;

use RuntimeException;

/**
 * An OTLP receiver that did not accept a request. The OTLP specification decides what happens next: a retryable answer keeps the
 * rows for a later attempt, and any other error answer means the same request must not be sent again.
 */
final class OtlpFailure extends RuntimeException
{
    public function __construct(string $message, public readonly bool $retryable, public readonly ?int $retryAfter = null)
    {
        parent::__construct($message);
    }
}
