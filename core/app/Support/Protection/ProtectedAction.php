<?php

namespace App\Support\Protection;

/** The actions that can destroy the platform or its way back. This list is the one place that says which they are. */
enum ProtectedAction: string
{
    case Override = 'typed_override';
    case DeleteUser = 'user_delete';
    case DeleteEdge = 'edge_delete';
    case DeleteBackup = 'backup_delete';
    case CreateFullAccessToken = 'full_access_token';
    case ChangeSignInSettings = 'sign_in_settings';
    case LiftFreeze = 'freeze_lift';

    public function label(): string
    {
        return match ($this) {
            self::Override => 'overriding a safeguard',
            self::DeleteUser => 'deleting a user',
            self::DeleteEdge => 'deleting an edge',
            self::DeleteBackup => 'deleting a backup',
            self::CreateFullAccessToken => 'creating a full-access token',
            self::ChangeSignInSettings => 'changing sign-in settings',
            self::LiftFreeze => 'lifting the freeze',
        };
    }

    /** Lifting a freeze always asks again, whether or not the setting is on: it is what an intruder would do next. */
    public function alwaysAsks(): bool
    {
        return $this === self::LiftFreeze;
    }
}
