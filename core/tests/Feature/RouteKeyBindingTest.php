<?php

namespace Tests\Feature;

use App\Models\Concerns\BindsIntegerRouteKeys;
use App\Models\Domain;
use App\Models\EdgePool;
use App\Models\User;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\File;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

/** A route value that cannot be a record key is a missing record (404), never a database error. */
class RouteKeyBindingTest extends TestCase
{
    use RefreshDatabase;

    private const BROKEN_KEYS = ['abc', '1.5', '1e9', '-1', '0', '01', 'null', 'true', '9223372036854775808', '99999999999999999999', "1'--", '%F0%9F%92%A5', '00000000-0000-0000-0000-000000000000'];

    public function test_a_broken_key_answers_not_found_on_top_level_and_nested_routes(): void
    {
        Queue::fake();
        $admin = User::factory()->admin()->create();
        $domain = Domain::query()->create(['name' => 'keys.example.com', 'display_name' => 'keys.example.com', 'nameservers_verified_at' => now()]);
        $pool = EdgePool::query()->firstOrFail();

        foreach (self::BROKEN_KEYS as $key) {
            $this->actingAs($admin)->getJson("/api/domains/{$key}")->assertNotFound()->assertJsonPath('code', 'not_found');
            $this->actingAs($admin)->getJson("/api/admin/users/{$key}")->assertNotFound()->assertJsonPath('code', 'not_found');
            $this->actingAs($admin)->deleteJson("/api/domains/{$domain->id}/security/rules/{$key}")->assertNotFound();
            $this->actingAs($admin)->patchJson("/api/admin/edge-pools/{$pool->id}/endpoints/{$key}", [])->assertNotFound();
            $this->actingAs($admin)->patchJson("/api/domains/{$domain->id}/log-push/{$key}", ['status' => 'paused'])->assertNotFound();
        }
        $this->actingAs($admin)->getJson("/api/domains/{$domain->id}")->assertOk();
        $this->actingAs($admin)->getJson('/api/domains/9223372036854775807')->assertNotFound();
    }

    public function test_token_and_sighting_routes_answer_not_found_for_broken_keys(): void
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'sightings.example.com', 'display_name' => 'sightings.example.com', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user);

        foreach (['abc', '1.5', 'true', '99999999999999999999'] as $key) {
            $this->actingAs($user)->deleteJson("/api/me/tokens/{$key}")->assertNotFound();
        }
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/security/client-side/scripts/99999999999999999999999/approve")->assertNotFound();
    }

    public function test_a_structured_email_in_a_profile_change_is_a_validation_error(): void
    {
        $user = User::factory()->create();

        $this->actingAs($user)->patchJson('/api/me', ['name' => 'Someone', 'email' => ['a' => ['b' => []]]])
            ->assertUnprocessable()->assertJsonValidationErrors(['email']);
    }

    public function test_the_key_check_accepts_exactly_the_positive_bigint_range(): void
    {
        $this->assertTrue(Domain::isIntegerRouteKey('1'));
        $this->assertTrue(Domain::isIntegerRouteKey(42));
        $this->assertTrue(Domain::isIntegerRouteKey((string) PHP_INT_MAX));
        $this->assertFalse(Domain::isIntegerRouteKey('9223372036854775808'));
        $this->assertFalse(Domain::isIntegerRouteKey(0));
        $this->assertFalse(Domain::isIntegerRouteKey(['1']));
        $this->assertFalse(Domain::isIntegerRouteKey("1\n"));
        $this->assertFalse(Domain::isIntegerRouteKey(' 1'));
    }

    public function test_every_integer_keyed_model_checks_its_route_keys(): void
    {
        $missing = [];
        foreach (File::files(app_path('Models')) as $file) {
            $class = 'App\\Models\\'.$file->getFilenameWithoutExtension();
            if (! is_subclass_of($class, Model::class) || (new \ReflectionClass($class))->isAbstract()) {
                continue;
            }
            $model = new $class;
            if ($model->getKeyType() === 'int' && ! in_array(BindsIntegerRouteKeys::class, class_uses_recursive($class), true)) {
                $missing[] = $class;
            }
        }

        $this->assertSame([], $missing, 'Integer-keyed models must use BindsIntegerRouteKeys.');
    }
}
