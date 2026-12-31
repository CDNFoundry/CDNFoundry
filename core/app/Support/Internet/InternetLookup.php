<?php

namespace App\Support\Internet;

use App\Models\AuditLog;
use App\Models\Operation;
use App\Models\User;
use App\Support\Investigate\Subject;

/** Registry and routing details of one public address, network, AS number or domain, read when an administrator asks. */
final class InternetLookup
{
    public const OPERATION = 'internet.lookup';

    public static function request(User $user, Subject $subject, ?string $ip): Operation
    {
        [$kind, $value] = self::public($subject);
        $operation = Operation::query()->create(['actor_id' => $user->id, 'type' => self::OPERATION, 'status' => 'pending', 'input' => ['user_id' => $user->id, 'kind' => $kind, 'value' => $value]]);
        AuditLog::record($user, 'internet.lookup_requested', null, ['value' => $value], $ip);

        return $operation;
    }

    /** @return array{0: string, 1: string} the kind and the value that may leave the platform */
    public static function public(Subject $subject): array
    {
        $value = $subject->type === 'url' ? (string) $subject->host : $subject->value;
        $kind = ['network' => 'prefix', 'asn' => 'asn', 'address' => 'address'][$subject->type] ?? (filter_var($value, FILTER_VALIDATE_IP) !== false ? 'address' : 'host');
        TargetData::requireAllowed($kind, $value);

        return [$kind, $value];
    }

    /** @return array<string, mixed> */
    public static function read(string $kind, string $value): array
    {
        $result = ['kind' => $kind, 'value' => $value, 'read_at' => now()->toIso8601String(), 'registry' => app(Registry::class)->read($kind, $value)];
        if ($kind === 'host') {
            return $result;
        }
        foreach (array_keys(RoutingSources::NAMES) as $source) {
            try {
                $result['routing'][$source] = app(RoutingSources::class)->read($source, $value);
            } catch (PublicSourceException $exception) {
                $result['routing'][$source] = ['state' => 'unavailable', 'reason' => $exception->reason];
            }
        }

        return $result;
    }
}
