<?php

namespace Tests\Feature;

use App\Jobs\UpdateThreatList;
use App\Models\User;
use App\Support\Investigate\Subject;
use App\Support\Lists\PublicFileDownload;
use App\Support\Lists\PublicFileException;
use App\Support\PlatformSettings;
use App\Support\ThreatLists\ThreatLists;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

class ThreatListTest extends TestCase
{
    use RefreshDatabase;

    private const URL = '*spamhaus.org*';

    protected function setUp(): void
    {
        parent::setUp();
        // Small bounds, so a test file does not need thousands of entries.
        config(['threat_lists.sources.spamhaus_drop.minimum' => 2, 'threat_lists.sources.spamhaus_drop.maximum' => 20,
            'threat_lists.sources.phishing_database.minimum' => 1, 'threat_lists.sources.tor_exits.minimum' => 1]);
    }

    public function test_nothing_is_downloaded_while_every_source_is_off(): void
    {
        $this->turnOff('threat_lists.tor_exits');
        Queue::fake();
        Http::preventStrayRequests();

        $this->artisan('cdnf:threat-lists:update')->assertSuccessful();

        Queue::assertNothingPushed();
        $this->assertSame([], ThreatLists::matches(Subject::parse('203.0.113.9')));
        foreach (array_keys(ThreatLists::sources()) as $source) {
            (new UpdateThreatList($source))->handle();
        }
        $this->assertDatabaseCount('threat_list_sources', 0);
    }

    public function test_a_valid_download_becomes_the_active_version_and_answers_lookups(): void
    {
        $this->enable('spamhaus_drop');
        $this->drop(['45.0.0.0/16', '45.1.0.0/24', '10.0.0.0/8'], ['2001:678:254::/48']);

        $this->assertTrue(ThreatLists::update('spamhaus_drop'));

        // The private network is left out.
        $this->assertSame(3, (int) DB::table('threat_list_sources')->value('entry_count'));
        foreach (['45.0.200.1' => true, '45.1.0.0/16' => true, '45.2.0.1' => false, '2001:678:254:1::9' => true, '2001:678:255::1' => false] as $value => $listed) {
            $result = ThreatLists::matches(Subject::parse($value))[0];
            $this->assertSame([$listed, true, false], [$result['listed'], $result['available'], $result['stale']], $value);
        }
        $this->assertSame([], ThreatLists::matches(Subject::parse('example.com')));

        $this->travel(4)->days();
        $result = ThreatLists::matches(Subject::parse('45.0.0.1'))[0];
        $this->assertSame([true, true], [$result['listed'], $result['stale']]);
    }

    /** @return array<string, array{0: string, 1: int, 2: string}> */
    public static function badFiles(): array
    {
        $rows = fn (array $networks): string => implode("\n", array_map(fn (string $cidr): string => json_encode(['cidr' => $cidr]), $networks));

        return [
            'server error' => ['', 500, 'download_failed'],
            'redirect' => ['', 302, 'download_failed'],
            'empty' => ['', 200, 'download_truncated'],
            'not a list' => ["<html>\n<body>blocked</body>\n</html>", 200, 'list_invalid'],
            'everything' => [$rows(['45.0.0.0/16', '0.0.0.0/0']), 200, 'list_invalid'],
            'half garbage' => [$rows(['45.0.0.0/16', 'nonsense', '45.3.0.0/16']), 200, 'list_invalid'],
            'too small' => [$rows(['45.0.0.0/16']), 200, 'list_too_small'],
            'too large' => [$rows(array_map(fn (int $i): string => "45.{$i}.0.0/16", range(1, 25))), 200, 'list_too_large'],
            'suddenly smaller' => [$rows(['45.200.0.0/16', '45.201.0.0/16']), 200, 'list_size_changed'],
            'over the byte limit' => [str_repeat("# filler\n", 1000000), 200, 'download_too_large'],
        ];
    }

    #[DataProvider('badFiles')]
    public function test_a_bad_download_keeps_the_last_valid_version(string $body, int $status, string $reason): void
    {
        $this->enable('spamhaus_drop');
        $response = [fn () => Http::response($this->rows(array_map(fn (int $i): string => "45.{$i}.0.0/16", range(1, 8)))), fn () => Http::response($body, $status)];
        $step = 0;
        Http::fake([self::URL => function () use (&$step, $response) {
            return $response[$step]();
        }]);
        $this->assertTrue(ThreatLists::update('spamhaus_drop'));
        $step = 1;

        $this->assertFalse(ThreatLists::update('spamhaus_drop'));

        $state = DB::table('threat_list_sources')->sole();
        $this->assertSame([1, 8, $reason], [(int) $state->version, (int) $state->entry_count, $state->error_code]);
        $this->assertSame([1], DB::table('threat_list_entries')->distinct()->pluck('version')->map(fn ($v) => (int) $v)->all());
        $this->assertTrue(ThreatLists::matches(Subject::parse('45.3.0.1'))[0]['listed']);
    }

    public function test_an_unreachable_source_is_recorded_and_tried_again_after_an_hour(): void
    {
        $this->enable('spamhaus_drop');
        Http::fake(fn () => throw new ConnectionException('refused'));

        $this->assertTrue(ThreatLists::due('spamhaus_drop'));
        $this->assertFalse(ThreatLists::update('spamhaus_drop'));
        $this->assertFalse(ThreatLists::due('spamhaus_drop'));
        $this->travel(61)->minutes();
        $this->assertTrue(ThreatLists::due('spamhaus_drop'));
        $this->assertFalse(ThreatLists::matches(Subject::parse('45.0.0.1'))[0]['available']);
    }

    public function test_a_download_that_the_disk_cuts_short_is_refused_and_a_partial_write_continues(): void
    {
        stream_wrapper_register('slowdisk', SlowDisk::class);
        try {
            SlowDisk::$written = '';
            SlowDisk::$capacity = 100;
            $handle = fopen('slowdisk://list', 'wb');
            PublicFileDownload::write($handle, str_repeat('a', 25));
            $this->assertSame(str_repeat('a', 25), SlowDisk::$written);

            SlowDisk::$capacity = 30;
            try {
                PublicFileDownload::write($handle, str_repeat('b', 25));
                $this->fail('A full disk must refuse the download.');
            } catch (PublicFileException $exception) {
                $this->assertSame('download_not_stored', $exception->reason);
            }
        } finally {
            stream_wrapper_unregister('slowdisk');
        }
    }

    public function test_force_accepts_a_large_change_and_an_unchanged_file_keeps_its_version(): void
    {
        $this->enable('spamhaus_drop');
        $networks = array_map(fn (int $i): string => "45.{$i}.0.0/16", range(1, 8));
        Http::fake([self::URL => function () use (&$networks) {
            return Http::response($this->rows($networks));
        }]);
        $this->assertTrue(ThreatLists::update('spamhaus_drop'));
        $this->assertTrue(ThreatLists::update('spamhaus_drop'));
        $this->assertSame(1, (int) DB::table('threat_list_sources')->value('version'));

        $networks = ['45.200.0.0/16', '45.201.0.0/16'];
        $this->assertTrue(ThreatLists::update('spamhaus_drop', force: true));
        $this->assertSame([2, 2], [(int) DB::table('threat_list_sources')->value('version'), DB::table('threat_list_entries')->count()]);
    }

    public function test_tor_relays_and_phishing_names_and_links_are_read_and_matched(): void
    {
        $this->enable('tor_exits', 'phishing_database');
        Http::fake([
            '*onionoo*' => Http::response(json_encode(['relays' => [['or_addresses' => ['45.9.9.1:443', '[2a00:1:2::5]:9001'], 'exit_addresses' => ['45.9.9.2']]]])),
            '*phishing-domains*' => Http::response("evil.example.com\nxn--mnchen-3ya.example\nnot a domain!\n".str_repeat("filler.example.org\n", 100)),
            '*phishing-links*' => Http::response("http://bad.example.net/login.php?id=7\nhttps://Host.Example.net/Path/\n"),
        ]);
        $this->assertTrue(ThreatLists::update('tor_exits'));
        $this->assertTrue(ThreatLists::update('phishing_database'));

        $listed = fn (string $value): array => collect(ThreatLists::matches(Subject::parse($value)))->where('listed', true)->pluck('source')->values()->all();
        foreach (['45.9.9.1', '45.9.9.2', '2a00:1:2::5'] as $value) {
            $this->assertSame(['tor_exits'], $listed($value), $value);
        }
        foreach (['evil.example.com', 'login.evil.example.com', 'münchen.example', 'https://evil.example.com/anything',
            'http://bad.example.net/login.php?id=7', 'http://host.example.net/Path'] as $value) {
            $this->assertSame(['phishing_database'], $listed($value), $value);
        }
        foreach (['example.com', 'http://bad.example.net/login.php?id=8', 'http://bad.example.net/', '45.9.9.3'] as $value) {
            $this->assertSame([], $listed($value), $value);
        }
    }

    public function test_a_search_sends_nothing_to_a_list_provider(): void
    {
        $this->enable('spamhaus_drop', 'phishing_database');
        app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => true, 'searches_per_minute' => 100]]);
        Http::fake([self::URL => fn () => Http::response($this->rows(['45.0.0.0/16', '45.1.0.0/16'])), '*' => Http::response('')]);
        $this->assertTrue(ThreatLists::update('spamhaus_drop'), (string) DB::table('threat_list_sources')->value('error_code'));
        $downloads = Http::recorded()->count();

        $this->actingAs(User::factory()->admin()->create())->getJson('/api/investigate?q=45.0.0.9')->assertOk()
            ->assertJsonPath('data.threat_lists.0.listed', true)->assertJsonPath('data.threat_lists.0.entries', ['45.0.0.0/16']);

        foreach (Http::recorded()->slice($downloads) as [$request]) {
            /** @var Request $request */
            $this->assertStringStartsWith(rtrim((string) config('services.clickhouse.url'), '/'), $request->url());
        }
    }

    public function test_the_command_queues_only_due_sources(): void
    {
        Queue::fake();
        $this->enable('tor_exits');

        $this->artisan('cdnf:threat-lists:update')->assertSuccessful();

        Queue::assertPushed(UpdateThreatList::class, fn (UpdateThreatList $job): bool => $job->source === 'tor_exits' && $job->queue === 'bulk_maintenance');
        Queue::assertPushed(UpdateThreatList::class, 1);
    }

    private function enable(string ...$sources): void
    {
        app(PlatformSettings::class)->row('threat_lists')->update(['values' => [
            'tor_exits' => false, 'spamhaus_drop' => false, 'phishing_database' => false, 'stale_after_hours' => 72, ...array_fill_keys($sources, true)]]);
    }

    private function rows(array $networks): string
    {
        return implode("\n", array_map(fn (string $cidr): string => (string) json_encode(['cidr' => $cidr]), $networks))."\n".json_encode(['type' => 'metadata', 'records' => count($networks)]);
    }

    private function drop(array $four, array $six): void
    {
        Http::fake(['*drop_v4.json' => Http::response($this->rows($four)), '*drop_v6.json' => Http::response($this->rows($six))]);
    }
}

/** A disk that takes seven bytes at a time and is full at $capacity. */
final class SlowDisk
{
    public static string $written = '';

    public static int $capacity = 0;

    /** @var resource|null */
    public $context;

    public function stream_open(): bool
    {
        return true;
    }

    public function stream_write(string $data): int
    {
        $part = substr($data, 0, max(0, min(7, self::$capacity - strlen(self::$written))));
        self::$written .= $part;

        return strlen($part);
    }

    public function stream_close(): void {}
}
