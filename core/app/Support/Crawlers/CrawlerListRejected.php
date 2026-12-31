<?php

namespace App\Support\Crawlers;

use RuntimeException;

final class CrawlerListRejected extends RuntimeException
{
    public function __construct(public readonly string $reason)
    {
        parent::__construct($reason);
    }
}
