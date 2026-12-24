<?php

namespace App\Filament\Admin\Resources\AuditLogs;

use App\Filament\Admin\Resources\AuditLogs\Pages\ListAuditLogs;
use App\Models\AuditLog;
use App\Models\User;
use App\Support\RecordDetail;
use Filament\Actions\Action;
use Filament\Resources\Resource;
use Filament\Support\Enums\Width;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Table;
use Illuminate\Database\Eloquent\Builder;

class AuditLogResource extends Resource
{
    protected static ?string $model = AuditLog::class;

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-clipboard-text';

    protected static ?string $navigationLabel = 'Audit logs';

    public static function table(Table $table): Table
    {
        return $table
            ->modifyQueryUsing(fn (Builder $query): Builder => $query->with('actor'))
            ->columns([
                TextColumn::make('created_at')->label('Time')->since()->sortable()
                    ->tooltip(fn (AuditLog $record): string => $record->created_at->format('Y-m-d H:i:s').' UTC'),
                TextColumn::make('action')->label('Event')
                    ->formatStateUsing(fn (string $state): string => AuditLog::describe($state))
                    // The list shows words, so a search for "rule created" must find security.rule_created.
                    ->searchable(query: fn (Builder $query, string $search): Builder => $query
                        ->whereRaw('lower(action) like ?', ['%'.str_replace([' ', '%'], ['_', ''], mb_strtolower(trim($search))).'%'])),
                TextColumn::make('subject')->label('Subject')->limit(48)
                    ->state(fn (AuditLog $record): string => self::subjectName($record)),
                TextColumn::make('actor.email')->label('Actor')->placeholder('Platform')->searchable()->visibleFrom('md'),
                TextColumn::make('ip_address')->label('IP address')->toggleable(isToggledHiddenByDefault: true),
            ])
            ->recordAction('details')
            ->recordActions([
                Action::make('details')->label('Details')->icon('phosphor-info')->color('gray')->iconButton()
                    ->extraAttributes(['data-testid' => 'audit-row-details'])
                    ->slideOver()->modalWidth(Width::TwoExtraLarge)->modalSubmitAction(false)->modalCancelActionLabel('Close')
                    ->modalHeading(fn (AuditLog $record): string => AuditLog::describe($record->action))
                    ->modalDescription(fn (AuditLog $record): string => $record->created_at->format('Y-m-d H:i:s').' UTC, '.$record->created_at->diffForHumans())
                    ->modalContent(fn (AuditLog $record) => view('filament.admin.tables.record-detail', ['sections' => self::detail($record), 'testid' => 'audit-row-detail'])),
            ])
            ->defaultSort('id', 'desc');
    }

    /** The subject's own name, or its ID when the subject is gone. */
    public static function subjectName(AuditLog $record): string
    {
        if ($record->subject_type === null || $record->subject_id === null) {
            return 'Platform';
        }

        return RecordDetail::subjectName($record->subject_type, $record->subject_id) ?? '#'.$record->subject_id.', removed';
    }

    /** @return list<array{title: string, rows: list<array<string, mixed>>}> */
    public static function detail(AuditLog $record): array
    {
        /** @var User|null $user */
        $user = $record->actor;
        $actor = match (true) {
            $user !== null => $user->email,
            $record->actor_id !== null => '#'.$record->actor_id.', removed',
            default => 'Platform',
        };
        $who = [RecordDetail::row('Actor', $actor)];
        if ($user !== null && $user->name !== $user->email) {
            $who[] = RecordDetail::row('Name', $user->name);
        }
        if ($record->ip_address !== null) {
            $who[] = RecordDetail::row('IP address', $record->ip_address, 'mono');
        }
        $subject = [];
        if ($record->subject_type !== null) {
            $subject[] = RecordDetail::row('Type', RecordDetail::kind($record->subject_type));
            $subject[] = RecordDetail::row('Name', self::subjectName($record));
            if ($record->subject_id !== null) {
                $subject[] = RecordDetail::row('ID', (string) $record->subject_id, 'mono');
            }
        }

        return array_values(array_filter([
            ['title' => 'Who', 'rows' => $who],
            ['title' => 'Subject', 'rows' => $subject],
            ['title' => 'Details', 'rows' => RecordDetail::rows((array) $record->metadata)],
            ['title' => 'Record', 'rows' => [
                RecordDetail::row('Audit ID', (string) $record->getKey(), 'mono'),
                RecordDetail::row('Chain position', $record->chain_sequence === null ? 'Waiting to be chained' : (string) $record->chain_sequence, 'mono'),
            ]],
        ], fn (array $section): bool => $section['rows'] !== []));
    }

    public static function canCreate(): bool
    {
        return false;
    }

    public static function getPages(): array
    {
        return ['index' => ListAuditLogs::route('/')];
    }
}
