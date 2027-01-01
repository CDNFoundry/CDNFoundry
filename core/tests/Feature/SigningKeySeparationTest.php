<?php

namespace Tests\Feature;

use App\Models\Edge;
use App\Support\ArtifactSigner;
use App\Support\SigningKeySeparation;
use App\Support\SystemHealth;
use Illuminate\Console\Events\CommandStarting;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Event;
use PHPUnit\Framework\Attributes\DataProvider;
use RuntimeException;
use Symfony\Component\Console\Input\ArrayInput;
use Symfony\Component\Console\Output\NullOutput;
use Tests\TestCase;

class SigningKeySeparationTest extends TestCase
{
    use RefreshDatabase;

    /** @return array<string, array{0: bool, 1: string|null, 2: string}> */
    public static function sharedKeys(): array
    {
        return [
            'not set' => [false, null, 'is not set'],
            'the same value' => [true, null, 'the same value as APP_KEY'],
            'the template value' => [true, SigningKeySeparation::TEMPLATE_VALUE, 'the value of the template'],
        ];
    }

    #[DataProvider('sharedKeys')]
    public function test_a_new_production_installation_does_not_start_without_a_key_of_its_own(bool $set, ?string $key, string $reason): void
    {
        $this->useKey($set, $key ?? (string) config('app.key'));
        $this->migrate();
        $this->app['env'] = 'production';
        $this->expectException(RuntimeException::class);
        $this->expectExceptionMessage($reason);
        $this->migrate();
    }

    public function test_an_installation_with_edges_goes_on_and_is_told(): void
    {
        $this->useKey(false, (string) config('app.key'));
        Edge::query()->create(['name' => 'pop-1', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now()]);
        $this->app['env'] = 'production';
        $this->migrate();
        $component = app(SystemHealth::class)->components()['artifact_signing_key'];
        $this->assertSame('degraded', $component['status']);
        $this->assertStringContainsString('APP_KEY', $component['details']['problem']);
        $this->assertStringNotContainsString((string) config('app.key'), json_encode($component));
    }

    public function test_the_ordinary_rotation_leads_away_from_the_shared_key(): void
    {
        $this->useKey(true, (string) config('app.key'));
        $trusted = ArtifactSigner::publicKey();
        config(['edge.artifact_signing_next_key' => $next = str_repeat('5a', 32)]);
        $notice = ArtifactSigner::rotation();
        $this->assertTrue(sodium_crypto_sign_verify_detached(hex2bin($notice['endorsement']), ArtifactSigner::ROTATION_PREFIX.$notice['public_key'], hex2bin($trusted)), 'an edge that trusts the shared key accepts the next one');

        $this->useKey(true, $next);
        config(['edge.artifact_signing_next_key' => '']);
        $this->assertSame($notice['public_key'], ArtifactSigner::publicKey());
        $this->app['env'] = 'production';
        $this->migrate();
        $this->assertSame('healthy', app(SystemHealth::class)->components()['artifact_signing_key']['status']);
    }

    private function useKey(bool $set, string $key): void
    {
        config(['edge.artifact_signing_key_set' => $set, 'edge.artifact_signing_key' => $key]);
    }

    private function migrate(): void
    {
        Event::dispatch(new CommandStarting('migrate', new ArrayInput([]), new NullOutput));
    }
}
