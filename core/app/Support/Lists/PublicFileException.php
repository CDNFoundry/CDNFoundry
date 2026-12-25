<?php

namespace App\Support\Lists;

use RuntimeException;
use Throwable;

/** A public file that could not be downloaded or used, with a stable reason code. */
class PublicFileException extends RuntimeException
{
    public function __construct(public readonly string $reason, string $message, ?Throwable $previous = null)
    {
        parent::__construct($message, previous: $previous);
    }
}
