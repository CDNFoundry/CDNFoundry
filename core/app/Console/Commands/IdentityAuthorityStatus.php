<?php

namespace App\Console\Commands;

use App\Support\IdentityAuthorityReplacement;
use Illuminate\Console\Command;

class IdentityAuthorityStatus extends Command
{
    protected $signature = 'cdnf:edge-identity:status';

    protected $description = 'Print the edge identity authorities and which host holds an identity from which, as JSON';

    public function handle(): int
    {
        $this->line((string) json_encode(IdentityAuthorityReplacement::status(), JSON_UNESCAPED_SLASHES));

        return self::SUCCESS;
    }
}
