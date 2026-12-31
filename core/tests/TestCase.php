<?php

namespace Tests;

use App\Models\SystemSetting;
use App\Support\PlatformSettings;
use Filament\Navigation\NavigationManager;
use Illuminate\Foundation\Testing\TestCase as BaseTestCase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Testing\TestResponse;

abstract class TestCase extends BaseTestCase
{
    protected function setUp(): void
    {
        parent::setUp();
        config(['edge.proxy_secret' => 'test-edge-proxy-secret-0123456789abcdef']);
    }

    /** A real request builds its own sidebar; the shared test container would carry the first panel's into the next request. */
    public function call($method, $uri, $parameters = [], $cookies = [], $files = [], $server = [], $content = null): TestResponse
    {
        app()->forgetInstance(NavigationManager::class);

        return parent::call($method, $uri, $parameters, $cookies, $files, $server, $content);
    }

    /** The endpoint serves the stored gauges, so a test that changes state builds a fresh snapshot the way the scheduler does. */
    protected function scrapeMetrics(string $token): TestResponse
    {
        Artisan::call('cdnf:metrics:snapshot');

        return $this->withToken($token)->get('/metrics');
    }

    /** Turns active origin monitoring on or off the way an administrator would. */
    protected function enableOriginMonitoring(bool $enabled = true): void
    {
        $row = SystemSetting::query()->findOrFail('origin_monitoring');
        $row->update(['values' => [...$row->values, 'enabled' => $enabled]]);
        app()->forgetInstance(PlatformSettings::class);
    }

    /** Many optional features start on in a new installation. A test about the refusal while one is off turns it off first. */
    protected function turnOff(string $setting): void
    {
        [$group, $field] = explode('.', $setting);
        $row = SystemSetting::query()->findOrFail($group);
        $row->update(['values' => [...$row->values, $field => false]]);
        app()->forgetInstance(PlatformSettings::class);
    }

    protected function setUpTraits()
    {
        $connection = config('database.default');
        $database = config("database.connections.{$connection}.database");

        if (! app()->environment('testing') || $connection !== 'sqlite' || $database !== ':memory:') {
            throw new \RuntimeException(sprintf(
                'Refusing to run tests outside isolated in-memory SQLite (environment=%s, connection=%s, database=%s).',
                app()->environment(),
                $connection,
                (string) $database,
            ));
        }

        return parent::setUpTraits();
    }
}
