<?php

namespace Tests\Feature;

use App\Models\Domain;
use App\Models\TlsCertificate;
use App\Support\AcmeAuthorities;
use App\Support\AcmeClient;
use App\Support\EdgeCertificateAuthority;
use App\Support\PlatformSettings;
use App\Support\RenewalSchedule;
use Carbon\CarbonImmutable;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Carbon;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use Tests\TestCase;

class CertificateRenewalWaveTest extends TestCase
{
    use RefreshDatabase;

    /**
     * Models the worst case: 100,000 certificates issued in the same instant, so all of them reach their renewal threshold
     * together. It runs the real renewal times and the real per-account budgets and failover of the order path against a
     * simulated clock; no authority is contacted, so it proves the schedule and the budgets, not any authority's speed.
     */
    public function test_a_wave_of_one_hundred_thousand_certificates_renews_before_the_twenty_day_mark_even_through_an_authority_outage(): void
    {
        $start = CarbonImmutable::parse('2027-01-01 00:00:00', 'UTC');
        CarbonImmutable::setTestNow($start);
        Carbon::setTestNow($start);
        config()->set('services.acme.authorities.zerossl', ['label' => 'ZeroSSL', 'directory_url' => 'https://zerossl.test/directory', 'eab_kid' => 'kid', 'eab_hmac_key' => 'a2V5']);
        app(PlatformSettings::class)->update('certificates', [
            'acme_authorities' => ['primary', 'zerossl'], 'acme_accounts_per_authority' => 3,
            'acme_order_budget_per_hour' => 100, 'acme_renew_before_days' => 30, 'acme_renewal_window_days' => 10,
        ]);
        $expiry = $start->addDays(30);
        $count = 100000;
        $renewAt = [];
        for ($index = 0; $index < $count; $index++) {
            $renewAt[$index] = RenewalSchedule::spread('certificate-'.$index, $expiry, 30, 10)->getTimestamp();
        }
        sort($renewAt);
        $this->assertGreaterThanOrEqual($start->getTimestamp(), $renewAt[0]);
        $this->assertLessThanOrEqual($start->addDays(10)->getTimestamp(), $renewAt[$count - 1]);

        $renewedAt = [];
        $next = 0;
        $queue = new \SplQueue;
        $outageFrom = 48;
        $outageTo = 96;
        $failovers = 0;
        $peakBacklog = 0;
        for ($hour = 0; $hour <= 14 * 24 && count($renewedAt) < $count; $hour++) {
            $now = $start->addHours($hour);
            CarbonImmutable::setTestNow($now);
            Carbon::setTestNow($now);
            while ($next < $count && $renewAt[$next] <= $now->getTimestamp()) {
                $queue->enqueue($renewAt[$next++]);
            }
            $peakBacklog = max($peakBacklog, count($queue));
            while (! $queue->isEmpty()) {
                $attempted = [];
                $reservation = AcmeAuthorities::reserve('order-'.count($renewedAt), $attempted);
                if ($reservation !== null && $reservation['authority']['name'] === 'primary' && $hour >= $outageFrom && $hour < $outageTo) {
                    // The primary authority answers 503: the order path cools it and takes the next authority.
                    AcmeAuthorities::cool('primary');
                    $failovers++;
                    $reservation = AcmeAuthorities::reserve('order-'.count($renewedAt), ['primary']);
                }
                if ($reservation === null) {
                    break;
                }
                $queue->dequeue();
                $renewedAt[] = $now->getTimestamp();
            }
        }

        $this->assertCount($count, $renewedAt, 'every certificate renewed');
        $closest = ($expiry->getTimestamp() - max($renewedAt)) / 86400;
        $this->assertGreaterThanOrEqual(20.0, $closest, 'no certificate is renewed closer than 20 days to its expiry');
        fwrite(STDERR, sprintf("\nrenewal wave: %d certificates, closest renewal %.2f days before expiry, peak backlog %d, outage failovers %d, last renewal after %.1f hours\n",
            $count, $closest, $peakBacklog, $failovers, (max($renewedAt) - $start->getTimestamp()) / 3600));
    }

    public function test_without_a_spread_window_every_certificate_renews_on_the_threshold_day(): void
    {
        $expiry = CarbonImmutable::parse('2027-03-01 00:00:00', 'UTC');
        $this->assertSame($expiry->subDays(30)->getTimestamp(), RenewalSchedule::spread('any', $expiry, 30, 0)->getTimestamp());
        // The spread never leaves less than seven days to expiry, whatever window is asked for.
        $this->assertLessThanOrEqual($expiry->subDays(7)->getTimestamp(), RenewalSchedule::spread('x', $expiry, 30, 60)->getTimestamp());
        $this->assertSame(
            RenewalSchedule::spread('same', $expiry, 30, 10)->getTimestamp(),
            RenewalSchedule::spread('same', $expiry, 30, 10)->getTimestamp(),
            'the renewal time of one certificate never moves',
        );
    }

    public function test_the_renewal_window_an_authority_suggests_is_read_and_clamped(): void
    {
        config()->set('services.acme.enabled', true);
        config()->set('services.acme.directory_url', 'https://acme.test/directory');
        $leaf = $this->leafWithAuthorityKey();
        $identifier = AcmeClient::certificateIdentifier($leaf);
        $this->assertMatchesRegularExpression('/^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/', $identifier);
        $requested = null;
        Http::fake(function (Request $request) use (&$requested) {
            if ($request->url() === 'https://acme.test/directory') {
                return Http::response(['newNonce' => 'https://acme.test/nonce', 'newAccount' => 'https://acme.test/account', 'newOrder' => 'https://acme.test/new-order', 'renewalInfo' => 'https://acme.test/renewal-info']);
            }
            $requested = $request->url();

            return Http::response(['suggestedWindow' => ['start' => '2027-02-01T00:00:00Z', 'end' => '2027-02-03T00:00:00Z']]);
        });

        $window = app(AcmeClient::class)->renewalWindow('https://acme.test/directory', $leaf);

        $this->assertSame('https://acme.test/renewal-info/'.$identifier, $requested);
        $this->assertSame('2027-02-01T00:00:00+00:00', $window['start']->toIso8601String());
        $chosen = RenewalSchedule::withinSuggestedWindow('c1', $window['start'], $window['end'], CarbonImmutable::parse('2027-04-01', 'UTC'));
        $this->assertTrue($chosen->betweenIncluded($window['start'], $window['end']));
        $late = RenewalSchedule::withinSuggestedWindow('c1', $window['start'], $window['end'], CarbonImmutable::parse('2027-02-04', 'UTC'));
        $this->assertSame('2027-01-28T00:00:00+00:00', $late->toIso8601String(), 'never later than seven days before expiry');
    }

    public function test_the_default_settings_use_one_authority_and_one_account(): void
    {
        $this->assertSame(['primary'], array_column(AcmeAuthorities::enabled(), 'name'));
        $this->assertSame(1, AcmeAuthorities::accountsPerAuthority());
        $this->assertFalse(app(PlatformSettings::class)->valueOrDefault('certificates', 'acme_ari_enabled'));
        $this->assertSame(0, app(PlatformSettings::class)->valueOrDefault('certificates', 'acme_renewal_window_days'));
        Cache::flush();
        $budget = (int) app(PlatformSettings::class)->valueOrDefault('certificates', 'acme_order_budget_per_hour');
        for ($order = 0; $order < $budget; $order++) {
            $this->assertNotNull(AcmeAuthorities::reserve('o'.$order));
        }
        $this->assertNull(AcmeAuthorities::reserve('one-more'), 'the single account budget still bounds new orders');
    }

    public function test_a_certificate_inside_its_spread_window_is_left_alone_until_its_renewal_time(): void
    {
        app(PlatformSettings::class)->update('certificates', ['acme_renewal_window_days' => 10]);
        $domain = Domain::query()->create(['name' => 'spread.test', 'display_name' => 'Spread', 'lifecycle_state' => 'active', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $certificate = $domain->tlsCertificates()->create([
            'kind' => 'managed', 'status' => 'active', 'certificate_pem' => 'cert', 'chain_pem' => '', 'private_key_ciphertext' => 'key',
            'names' => ['spread.test'], 'fingerprint_sha256' => str_repeat('b', 64), 'not_before' => now()->subDays(60), 'expires_at' => now()->addDays(25),
        ]);
        $renewAt = RenewalSchedule::renewAt($certificate);
        $this->assertTrue($renewAt->greaterThanOrEqualTo(now()->addDays(25)->subDays(30)));
        $this->assertTrue($renewAt->lessThanOrEqualTo(now()->addDays(25)->subDays(20)));
        $this->assertInstanceOf(TlsCertificate::class, $certificate);
    }

    private function leafWithAuthorityKey(): string
    {
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        openssl_csr_export(openssl_csr_new(['commonName' => 'leaf'], $key, ['digest_alg' => 'sha256']), $csr);

        return EdgeCertificateAuthority::sign($csr, 'leaf')['certificate'];
    }
}
