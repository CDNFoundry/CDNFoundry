<?php

namespace App\Actions;

use App\Exceptions\SafeguardException;
use App\Jobs\ApplyPlatformDnsSettings;
use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\Operation;
use App\Models\PlatformDnsSetting;
use App\Models\User;
use App\Support\NameserverCheck;
use App\Support\Protection\Protection;
use Illuminate\Support\Facades\DB;

/**
 * Saves a validated DNS identity and queues its deployment. New nameserver addresses that have not answered for the platform
 * zone are saved only with the platform domain typed, and that override is audited.
 */
final class SavePlatformDnsIdentity
{
    /** @param  array<string, mixed>  $data  settings that passed PlatformDnsSettingsRequest */
    public static function run(array $data, ?User $actor, ?string $ipAddress, ?string $confirmation): Operation
    {
        $name = (string) $data['platform_domain'];
        $unanswered = NameserverCheck::unanswered($data);
        if ($unanswered !== [] && $confirmation !== $name) {
            throw new SafeguardException('nameserver_not_answering', NameserverCheck::describe($unanswered)." Type the name {$name} to save anyway.", [
                'addresses' => $unanswered, 'confirm_name' => $name,
            ]);
        }
        $operation = DB::transaction(function () use ($data, $actor, $ipAddress, $unanswered, $name): Operation {
            $current = PlatformDnsSetting::query()->lockForUpdate()->find(1);
            $settings = PlatformDnsSetting::query()->updateOrCreate(['id' => 1], [...$data, 'revision' => ($current->revision ?? 0) + 1]);
            $operation = Operation::query()->create([
                'actor_id' => $actor?->getKey(), 'type' => 'platform_dns_identity.update',
                'status' => 'pending', 'input' => ['settings_id' => 1, 'revision' => $settings->getAttribute('revision')],
            ]);
            AuditLog::record($actor, 'platform_dns_settings.update_requested', $settings, ['operation_id' => $operation->getKey(), 'revision' => $settings->getAttribute('revision')], $ipAddress);
            if ($unanswered !== []) {
                Protection::override($actor, $settings, ['name' => $name, 'addresses' => array_column($unanswered, 'address'), 'domains' => Domain::query()->verified()->count()], $ipAddress);
            }

            return $operation;
        });
        ApplyPlatformDnsSettings::dispatch($operation->getKey())->afterCommit();

        return $operation;
    }
}
