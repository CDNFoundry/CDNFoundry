<?php

namespace App\Livewire;

use App\Filament\Domain\Resources\Domains\DomainResource;
use Filament\Actions\Action;
use Filament\Notifications\Livewire\DatabaseNotifications;
use Filament\Notifications\Notification;
use Illuminate\Contracts\Pagination\Paginator;
use Illuminate\Notifications\DatabaseNotification;
use Illuminate\Notifications\DatabaseNotificationCollection;
use Illuminate\Support\Collection;

/**
 * The notices under the bell of both panels. A notice about a domain gets a link to it while the signed-in user may open that
 * domain. The link is decided when the sheet opens and is never stored, so a deleted or unassigned domain leaves a plain notice.
 */
class PanelNotices extends DatabaseNotifications
{
    /** @var array<int, true> */
    private array $reachable = [];

    public function getNotifications(): DatabaseNotificationCollection|Paginator
    {
        $notifications = parent::getNotifications();
        $ids = Collection::make($notifications instanceof Paginator ? $notifications->items() : $notifications->all())
            ->map(fn (DatabaseNotification $notification): ?int => self::domainId($notification))->filter()->unique()->values();
        $this->reachable = $ids->isEmpty() ? [] : DomainResource::getEloquentQuery()->whereKey($ids)->pluck('id')->mapWithKeys(fn (int $id): array => [$id => true])->all();

        return $notifications;
    }

    public function getNotification(DatabaseNotification $notification): Notification
    {
        $notice = parent::getNotification($notification);
        $domainId = self::domainId($notification);
        if ($domainId === null || ! isset($this->reachable[$domainId])) {
            return $notice;
        }

        return $notice->actions([
            Action::make('open')->label('Open domain')->link()->url(DomainResource::getUrl('view', ['record' => $domainId]))->markAsRead(),
        ]);
    }

    private static function domainId(DatabaseNotification $notification): ?int
    {
        $id = $notification->data['viewData']['domain_id'] ?? null;

        return is_int($id) ? $id : null;
    }
}
