<?php

namespace App\Filament\Shared\Pages;

use App\Models\AuditLog;
use App\Support\Impersonation;
use App\Support\Protection\Freeze;
use Filament\Auth\Pages\EditProfile as BaseEditProfile;
use Illuminate\Database\Eloquent\Model;

class EditProfile extends BaseEditProfile
{
    private bool $passwordChanging = false;

    /** Changing your own password puts an intruder out, so a freeze does not stop it. A new name or address it does. */
    protected function handleRecordUpdate(Model $record, array $data): Model
    {
        $update = fn (): Model => parent::handleRecordUpdate($record, $data);

        $onlyPassword = filled($data['password'] ?? null) && array_keys((clone $record)->fill($data)->getDirty()) === ['password'];

        return $onlyPassword ? Freeze::allow($update) : $update();
    }

    protected function beforeSave(): void
    {
        Impersonation::refuse('change the profile or password');
        $this->passwordChanging = filled($this->data['password'] ?? null);
    }

    protected function afterSave(): void
    {
        $user = $this->getUser();
        if ($this->passwordChanging) {
            $user->tokens()->delete();
        }
        AuditLog::record(
            $user,
            $this->passwordChanging ? 'profile.password_changed' : 'profile.updated',
            $user,
            [],
            request()->ip(),
        );
    }
}
