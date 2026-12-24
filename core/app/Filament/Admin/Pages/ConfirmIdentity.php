<?php

namespace App\Filament\Admin\Pages;

use App\Support\Impersonation;
use App\Support\Protection\Protection;
use Filament\Notifications\Notification;
use Filament\Pages\Page;
use Livewire\Attributes\Url;

/** Enter the password or a two-factor code again before a dangerous action, then go back and run it. */
class ConfirmIdentity extends Page
{
    protected static ?string $title = 'Confirm it is you';

    protected static ?string $slug = 'confirm';

    protected static bool $shouldRegisterNavigation = false;

    protected string $view = 'filament.admin.pages.confirm-identity';

    public string $secret = '';

    #[Url]
    public string $back = '';

    public function getSubheading(): ?string
    {
        return 'Dangerous actions ask again when your last confirmation is older than '.Protection::confirmationMinutes().' minutes.';
    }

    public function confirm(): void
    {
        Impersonation::refuse('confirm an administrator action');
        $this->validate(['secret' => ['required', 'string', 'max:200']]);
        $passes = Protection::confirm(auth()->user(), $this->secret, request()->ip());
        $this->secret = '';
        if (! $passes) {
            $this->addError('secret', 'That is not your password or a current code.');

            return;
        }
        Notification::make()->success()->title('Confirmed')->body('Run the action again within '.Protection::confirmationMinutes().' minutes.')->send();
        $this->redirect($this->destination(), navigate: true);
    }

    /** A path inside this panel only, so the link cannot send anyone elsewhere. */
    private function destination(): string
    {
        return preg_match('#^/admin(/[A-Za-z0-9\-_/]*)?(\?[A-Za-z0-9\-_=&%.\[\]]*)?$#', $this->back) === 1 ? $this->back : '/admin';
    }
}
