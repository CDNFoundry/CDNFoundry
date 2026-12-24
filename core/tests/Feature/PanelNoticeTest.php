<?php

namespace Tests\Feature;

use App\Jobs\CheckDomainNameservers;
use App\Models\Domain;
use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\File;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

class PanelNoticeTest extends TestCase
{
    use RefreshDatabase;

    public function test_a_notice_is_stored_at_once_and_needs_no_worker(): void
    {
        Queue::fake();
        $user = User::factory()->create();
        $disabled = User::factory()->create(['disabled_at' => now()]);
        $domain = Domain::query()->create(['name' => 'notice.test', 'display_name' => 'Notice', 'lifecycle_state' => 'active', 'revision' => 1]);
        $domain->users()->attach([$user->id, $disabled->id]);

        CheckDomainNameservers::notifyUsers($domain, 'Nameservers changed', 'notice.test no longer uses the platform nameservers.');

        Queue::assertNothingPushed();
        $this->assertSame('Nameservers changed', $user->notifications()->sole()->data['title']);
        $this->assertSame(0, $disabled->notifications()->count());
    }

    /** No worker reads the queue that Filament's sendToDatabase() uses, so a notice sent that way is never shown. */
    public function test_no_code_queues_a_panel_notice(): void
    {
        foreach (File::allFiles(app_path()) as $file) {
            $this->assertStringNotContainsString('->sendToDatabase(', $file->getContents(), $file->getRelativePathname().' must use User::showNotice().');
        }
    }
}
