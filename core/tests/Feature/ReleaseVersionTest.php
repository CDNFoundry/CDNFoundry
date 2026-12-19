<?php

namespace Tests\Feature;

use App\Filament\Admin\Widgets\PlatformInventoryWidget;
use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Livewire\Livewire;
use Tests\TestCase;

class ReleaseVersionTest extends TestCase
{
    use RefreshDatabase;

    protected function tearDown(): void
    {
        unset($_ENV['CDNF_RELEASE_VERSION'], $_SERVER['CDNF_RELEASE_VERSION']);
        putenv('CDNF_RELEASE_VERSION');
        parent::tearDown();
    }

    /** @return array{source_version: string, version: string} */
    private function releaseConfig(?string $tag): array
    {
        unset($_ENV['CDNF_RELEASE_VERSION'], $_SERVER['CDNF_RELEASE_VERSION']);
        putenv('CDNF_RELEASE_VERSION');
        if ($tag !== null) {
            $_ENV['CDNF_RELEASE_VERSION'] = $_SERVER['CDNF_RELEASE_VERSION'] = $tag;
            putenv('CDNF_RELEASE_VERSION='.$tag);
        }

        return require config_path('release.php');
    }

    public function test_a_security_patch_image_reports_its_own_tag_while_the_source_keeps_the_base_release(): void
    {
        $source = trim((string) file_get_contents(base_path('../VERSION')));
        [$major, $minor, $patch] = explode('.', $source);
        $patchTag = 'v'.$major.'.'.$minor.'.'.((int) $patch + 1);

        $config = $this->releaseConfig($patchTag);

        $this->assertSame($source, $config['source_version']);
        $this->assertSame(ltrim($patchTag, 'v'), $config['version']);
    }

    public function test_a_build_without_a_release_tag_reports_the_source_release(): void
    {
        $source = trim((string) file_get_contents(base_path('../VERSION')));

        foreach ([null, '', 'development', 'v2.8', 'v2.8.6-rc1', '2.8.6; rm', ' main '] as $tag) {
            $this->assertSame($source, $this->releaseConfig($tag)['version'], 'tag '.var_export($tag, true));
        }
        $this->assertSame('3.0.0', $this->releaseConfig(' 3.0.0 ')['version']);
    }

    public function test_the_admin_overview_shows_the_running_release(): void
    {
        config()->set('release.version', '2.8.6');
        config()->set('release.source_version', '2.8.5');

        Livewire::actingAs(User::factory()->admin()->create())->test(PlatformInventoryWidget::class)
            ->assertSee('2.8.6')
            ->assertDontSee('2.8.5');
    }
}
