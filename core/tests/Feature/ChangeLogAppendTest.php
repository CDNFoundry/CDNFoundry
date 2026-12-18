<?php

namespace Tests\Feature;

use App\Actions\AppendChangeLogEntries;
use App\Actions\AppendDomainChangeLogEntries;
use App\Actions\CompileDomainSnapshot;
use App\Models\ChangeLogEntry;
use App\Models\ChangeLogObject;
use App\Models\Domain;
use App\Models\EdgePool;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use RuntimeException;
use Tests\Concerns\CompilesChangeLogDomains;
use Tests\TestCase;

/** Compiling a domain appends to the ordered change log, and only what changed. */
class ChangeLogAppendTest extends TestCase
{
    use CompilesChangeLogDomains;
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
    }

    public function test_compiling_a_domain_appends_its_record_and_the_shared_objects_in_order(): void
    {
        $domain = $this->domain();
        $this->compile($domain);

        $entries = ChangeLogEntry::query()->orderBy('sequence')->get();
        $kinds = $entries->pluck('kind')->all();
        $this->assertSame(['platform_defaults', 'pool', 'cache_profile', 'compression_profile', 'waf_profile', 'waf_ruleset', 'domain'], $kinds);
        $this->assertSame($entries->pluck('sequence')->sort()->values()->all(), $entries->pluck('sequence')->all());
        $this->assertSame('domain', $entries->last()->kind, 'the domain record follows the objects it references');
        $record = json_decode(ChangeLogObject::query()->findOrFail($entries->last()->digest)->body, true);
        $this->assertSame($domain->name, $record['domain']);
        $this->assertArrayNotHasKey('revision', $record);
        foreach (['platform_defaults', 'pool', 'cache_profile', 'compression_profile', 'waf_profile', 'waf_ruleset'] as $reference) {
            $this->assertSame($entries->firstWhere('kind', $reference)->key, $record['references'][$reference], 'a record names the shared object by kind and key');
        }
        $this->assertFalse($entries->contains('tombstone', true));
    }

    public function test_a_domain_record_names_its_certificates_by_the_identifier_of_the_certificate_object(): void
    {
        $domain = $this->domain();
        $certificate = $domain->tlsCertificates()->create([
            'kind' => 'custom', 'status' => 'active', 'certificate_pem' => 'cert', 'chain_pem' => '', 'private_key_ciphertext' => 'key',
            'names' => [$domain->name, "www.{$domain->name}"], 'fingerprint_sha256' => str_repeat('a', 64), 'not_before' => now()->subDay(), 'expires_at' => now()->addMonth(),
        ]);
        $domain->update(['tls_mode' => 'custom', 'active_tls_certificate_id' => $certificate->id]);

        $this->compile($domain->refresh());

        $entries = ChangeLogEntry::query()->orderBy('sequence')->get();
        $record = json_decode(ChangeLogObject::query()->findOrFail($entries->last()->digest)->body, true);
        $this->assertSame($certificate->id, $record['tls']['certificate']);
        $this->assertSame([$certificate->id], $record['tls']['certificates'], 'a reader resolves each identifier to a certificate entry, so it must be the identifier and not a number');
        $object = $entries->firstWhere('kind', 'certificate');
        $this->assertSame($certificate->id, $object->key);
        $this->assertStringNotContainsString('private_key', ChangeLogObject::query()->findOrFail($object->digest)->body, 'a private key is never in the log');
    }

    public function test_recompiling_unchanged_objects_appends_nothing(): void
    {
        $domain = $this->domain();
        $this->compile($domain);
        $count = ChangeLogEntry::query()->count();

        $this->compile($domain);

        $this->assertSame($count, ChangeLogEntry::query()->count());
    }

    public function test_a_second_domain_appends_only_its_own_record(): void
    {
        $this->compile($this->domain('first.example.test'));
        $before = ChangeLogEntry::query()->count();

        $this->compile($this->domain('second.example.test'));

        $new = ChangeLogEntry::query()->where('sequence', '>', $before)->get();
        $this->assertSame(['domain'], $new->pluck('kind')->all());
        $this->assertSame('second.example.test', $new->first()->key);
    }

    public function test_a_platform_setting_change_is_one_shared_entry_for_every_domain(): void
    {
        $first = $this->domain('first.example.test');
        $second = $this->domain('second.example.test');
        $this->compile($first);
        $this->compile($second);
        $before = (int) ChangeLogEntry::query()->max('sequence');

        $row = app(PlatformSettings::class)->row('public_headers');
        $row->update(['values' => [...$row->values, 'prefix' => 'x-changed-test']]);
        // The snapshot checksum changed without a customer edit: each domain compiles once more at a new revision.
        foreach ([$first, $second] as $domain) {
            $this->compile($domain);
            $this->compile($domain->refresh());
        }

        $new = ChangeLogEntry::query()->where('sequence', '>', $before)->get();
        $this->assertSame(['platform_defaults'], $new->pluck('kind')->all());
        $this->assertSame(1, $new->count());
        $this->assertNotNull($new->first()->previous_digest);
    }

    public function test_a_domain_without_proxied_records_appends_one_tombstone(): void
    {
        $domain = $this->domain();
        $this->compile($domain);
        $domain->dnsRecords()->update(['mode' => 'dns_only']);
        $domain->update(['revision' => 2]);

        $this->compile($domain->refresh());
        $this->compile($domain->refresh());

        $tombstones = ChangeLogEntry::query()->where('tombstone', true)->get();
        $this->assertCount(1, $tombstones);
        $this->assertSame($domain->name, $tombstones->first()->key);
        $this->assertNull($tombstones->first()->digest);
        $this->assertNotNull($tombstones->first()->previous_digest);
    }

    public function test_a_domain_that_was_never_proxied_appends_no_tombstone(): void
    {
        $this->compile($this->domain('plain.example.test', proxied: false));

        $this->assertSame(0, ChangeLogEntry::query()->where('tombstone', true)->count());
    }

    public function test_an_object_over_the_per_domain_artifact_limit_is_refused_and_nothing_is_appended(): void
    {
        $limits = app(PlatformSettings::class)->row('edge_runtime');
        $limits->update(['values' => [...$limits->values, 'max_domain_artifact_bytes' => 65536]]);
        app()->forgetInstance(PlatformSettings::class);

        try {
            AppendChangeLogEntries::execute([['kind' => 'rule_set', 'key' => 'large', 'body' => ['rules' => str_repeat('a', 70000)]]]);
            $this->fail('The oversized object was accepted.');
        } catch (RuntimeException $exception) {
            // The log takes every object the edges would take, under the same setting.
            $this->assertStringContainsString('change log object limit', $exception->getMessage());
        }

        $this->assertSame(0, ChangeLogEntry::query()->count());
        $this->assertSame(1, AppendChangeLogEntries::execute([['kind' => 'rule_set', 'key' => 'large', 'body' => ['rules' => str_repeat('a', 60000)]]]));
    }

    public function test_a_domain_changed_during_the_compile_is_left_to_its_own_reconcile(): void
    {
        $domain = $this->domain();
        $this->compile($domain);
        DB::table('change_log_heads')->delete();
        DB::table('change_log')->delete();
        DB::table('change_log_objects')->delete();
        $revision = $domain->fresh()->revision;
        $objects = AppendDomainChangeLogEntries::objects($domain->fresh(), $this->snapshotFor($domain), EdgePool::query()->firstOrFail());
        // The domain's revision moves after the chunk read it and before it appended.
        Domain::query()->whereKey($domain->id)->update(['revision' => $revision + 1]);

        $result = AppendChangeLogEntries::executeGuarded([['domain_id' => $domain->id, 'revision' => $revision, 'objects' => $objects]]);

        $this->assertSame([$domain->id], $result['superseded']);
        $this->assertSame(0, $result['appended']);
        $this->assertSame(0, ChangeLogEntry::query()->count(), 'the older compile writes nothing');
    }

    public function test_a_large_batch_is_written_in_bounded_statements(): void
    {
        $objects = [];
        for ($index = 0; $index < 2500; $index++) {
            $objects[] = ['kind' => 'domain', 'key' => "bulk-{$index}.example.test", 'body' => ['n' => $index]];
        }
        $statements = 0;
        DB::listen(function ($query) use (&$statements): void {
            if (str_starts_with(strtolower($query->sql), 'insert into "change_log"')) {
                $statements++;
            }
        });

        $this->assertSame(2500, AppendChangeLogEntries::execute($objects));

        $this->assertSame(3, $statements, '2,500 entries are 3 statements of at most 1,000 rows');
        $this->assertSame(2500, ChangeLogEntry::query()->count());
        $this->assertSame(0, AppendChangeLogEntries::execute($objects), 'the same batch again appends nothing');
    }

    /** @return array<string, mixed> a compiled snapshot of the domain, as the reconcile builds it */
    private function snapshotFor(Domain $domain): array
    {
        $domain = Domain::query()->with(['dnsRecords', 'activeTlsCertificate', 'tlsCertificates'])->findOrFail($domain->id);
        $records = $domain->dnsRecords->where('mode', 'proxied')->sortBy('name')->values();

        return CompileDomainSnapshot::execute($domain, $domain->revision, EdgePool::query()->firstOrFail(), ['shared'], $records);
    }
}
