<?php

namespace Tests\Concerns;

use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use Illuminate\Support\Facades\Storage;

/** Compiles proxied domains for the change log tests, with a local disk standing in for the object store. */
trait CompilesChangeLogDomains
{
    protected function domain(string $name = 'log.example.test', bool $proxied = true): Domain
    {
        $domain = Domain::query()->create(['name' => $name, 'display_name' => $name, 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->dnsRecords()->create(['name' => "www.{$name}", 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'mode' => $proxied ? 'proxied' : 'dns_only', 'ttl' => 60,
            'origin' => ['host' => '8.8.8.8', 'port' => 80, 'scheme' => 'http', 'host_header' => "www.{$name}", 'sni' => null, 'verify_tls' => false, 'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => null]]);

        return $domain;
    }

    protected function compile(Domain $domain): void
    {
        (new ReconcileEdgeDomain($domain->id))->handle();
    }

    protected function publishableDisk(): void
    {
        config(['change_log.store_enabled' => true, 'change_log.disk' => 'change_log']);
        Storage::fake('change_log');
    }
}
