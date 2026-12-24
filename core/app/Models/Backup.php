<?php

namespace App\Models;

use App\Exceptions\ProtectionException;
use App\Support\Protection\ProtectedAction;
use App\Support\Protection\Protection;
use Illuminate\Database\Eloquent\Concerns\HasUuids;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Support\Facades\Auth;

class Backup extends Model
{
    use HasUuids;

    protected $guarded = [];

    protected static function booted(): void
    {
        // Deleting starts by marking the backup, so both the mark and a direct delete are the dangerous action.
        static::updating(function (self $backup): void {
            if ($backup->isDirty('status') && $backup->status === 'deleting') {
                self::authorizeDeletion($backup);
            }
        });
        static::deleting(function (self $backup): void {
            if ($backup->status !== 'deleting') {
                self::authorizeDeletion($backup);
            }
        });
    }

    /** Whether a signed-in person or token is still kept from deleting this backup. The control host is not. */
    public function isProtected(): bool
    {
        $days = (int) Protection::setting('backup_protection_days');

        return $days > 0 && $this->snapshot_id !== null && $this->created_at?->isAfter(now()->subDays($days)) === true;
    }

    private static function authorizeDeletion(self $backup): void
    {
        if (Auth::user() === null) {
            return;
        }
        if ($backup->isProtected()) {
            $days = (int) Protection::setting('backup_protection_days');
            throw new ProtectionException('backup_protected', "Backups are kept for at least {$days} days, so this one cannot be deleted before ".$backup->created_at->addDays($days)->toDateString().'.', 409);
        }
        Protection::authorize(ProtectedAction::DeleteBackup);
    }

    protected function casts(): array
    {
        return ['verified_at' => 'immutable_datetime'];
    }
}
