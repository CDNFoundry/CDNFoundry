<?php

namespace App\Filament\Admin\Resources\AuditLogs\Pages;

use App\Filament\Admin\Resources\AuditLogs\AuditLogResource;
use App\Support\Audit\AuditChain;
use Filament\Resources\Pages\ListRecords;

class ListAuditLogs extends ListRecords
{
    protected static string $resource = AuditLogResource::class;

    public function getSubheading(): ?string
    {
        $chain = AuditChain::status();

        return $chain['broken_sequence'] === null
            ? 'Entries are chained; '.number_format($chain['head_sequence']).' so far'.($chain['unsealed'] > 0 ? ', '.number_format($chain['unsealed']).' waiting to be chained' : '').'.'
            : 'The chain is broken at entry '.number_format($chain['broken_sequence']).'. '.$chain['broken_reason'].' See the runbook before changing anything.';
    }
}
