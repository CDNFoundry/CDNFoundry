<?php

namespace App\Support;

use App\Enums\DomainLifecycleState;
use App\Jobs\DispatchOriginTest;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\EdgeTask;
use App\Models\Operation;
use App\Models\User;
use Illuminate\Support\Arr;
use Illuminate\Support\Carbon;
use Illuminate\Support\Collection;

/**
 * Tests the certificate of an origin from an edge before the origin is saved, so a certificate that verification would refuse is
 * explained in the form and not seen first by a visitor. It is the same bounded origin test a saved record has, for a candidate.
 *
 * Only a certificate problem stops a save. An origin nobody could test (no edge with a worker, a budget that is used up, an origin
 * that does not answer) is saved as before.
 */
final class OriginCertificateCheck
{
    /** An answer that takes longer than this no longer holds up the form. */
    public const WAIT_SECONDS = 45;

    /** The agent's words for what verification found. */
    public const RESULTS = ['valid', 'expired', 'not_yet_valid', 'wrong_name', 'unknown_issuer', 'invalid'];

    private const IDENTITY = ['host', 'port', 'scheme', 'host_header', 'sni', 'verify_tls'];

    /** Whether saving this origin turns verification on for something that was not verified the same way before. */
    public static function needed(array $origin, ?array $stored): bool
    {
        return ($origin['scheme'] ?? null) === 'https' && (bool) ($origin['verify_tls'] ?? false)
            && Arr::only($origin, self::IDENTITY) != Arr::only($stored ?? [], self::IDENTITY);
    }

    public static function key(array $origin): string
    {
        return hash('sha256', ArtifactSigner::encode($origin));
    }

    /** Starts the test, or returns null when nothing can run it. `$name` is the record or pool name the origin is for. */
    public static function start(Domain $domain, User $actor, array $origin, string $name): ?Operation
    {
        if ($domain->lifecycle_state !== DomainLifecycleState::Active || $domain->nameservers_verified_at === null || $domain->disabled_at !== null
            || ! OriginMonitoring::manualAllowed()) {
            return null;
        }
        $addresses = OriginData::resolveAndValidate($origin['host']);
        $fresh = now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'));
        $able = self::edges($domain)->contains(fn (Edge $edge): bool => $edge->last_heartbeat_at !== null && $edge->last_heartbeat_at >= $fresh
            && collect(OriginProbePlanner::families($addresses))->contains(fn (int $family): bool => OriginProbePlanner::supports($edge, $family, $fresh)));
        if (! $able || OriginMonitoring::allowance(OriginMonitoring::destination($origin), (int) $domain->id, 1) < 1) {
            return null;
        }
        $operation = Operation::query()->create(['type' => 'edge.origin_test', 'status' => 'pending', 'actor_id' => $actor->id, 'input' => [
            'domain_id' => $domain->id, 'candidate' => $origin, 'candidate_name' => $name, 'origin_role' => 'primary',
            'origin_checksum' => self::key($origin), 'addresses' => $addresses, 'edge_ids' => [],
        ]]);
        DispatchOriginTest::dispatch($operation->id)->afterCommit();

        return $operation;
    }

    /**
     * The edges that may test a candidate: those that serve the domain, and for a domain without a placement those of the shared
     * pools it would be placed on. A user can never aim another edge at an address.
     *
     * @return Collection<int, Edge>
     */
    public static function edges(Domain $domain): Collection
    {
        $placed = $domain->placementEdgeIds();

        return Edge::query()->where('enabled', true)->where('drained', false)->whereNull('identity_revoked_at')->whereNotNull('registered_at')
            ->when($placed !== [], fn ($query) => $query->whereIn('id', $placed), fn ($query) => $query->whereHas('cells', fn ($cells) => $cells
                ->whereIn('edge_pool_id', EdgePool::query()->where('enabled', true)->where('withdrawn', false)->where('kind', 'shared')->select('id'))))
            ->orderBy('id')->get();
    }

    /**
     * What a started test found.
     *
     * @return array{state: 'checking'|'passed'|'unknown'|'problem', message: string}
     */
    public static function result(string $operationId, User $actor, array $origin): array
    {
        $operation = Operation::query()->where('type', 'edge.origin_test')->where('actor_id', $actor->id)->find($operationId);
        if ($operation === null || ! hash_equals(self::key($origin), (string) ($operation->input['origin_checksum'] ?? ''))) {
            return ['state' => 'unknown', 'message' => ''];
        }
        if (in_array($operation->status, ['pending', 'running'], true)) {
            return ['state' => $operation->created_at?->gt(now()->subSeconds(self::WAIT_SECONDS)) ? 'checking' : 'unknown', 'message' => ''];
        }
        $answer = EdgeTask::query()->where('type', 'origin_test')->where('payload->operation_id', $operation->id)->first()->result ?? [];
        $problem = self::problem($answer, (string) ($origin['sni'] ?? $origin['host_header'] ?? ''));

        return match (true) {
            $problem !== null => ['state' => 'problem', 'message' => $problem],
            ($answer['certificate'] ?? null) === 'valid' => ['state' => 'passed', 'message' => ''],
            default => ['state' => 'unknown', 'message' => ''],
        };
    }

    /** What is wrong with the certificate and how to fix it, or null when nothing is known to be wrong. */
    public static function problem(array $answer, string $name): ?string
    {
        $until = isset($answer['certificate_expires_at']) ? Carbon::parse($answer['certificate_expires_at'])->utc()->format('Y-m-d') : null;
        $names = self::names($answer);

        return match ($answer['certificate'] ?? null) {
            'expired' => 'The certificate of your server expired'.($until === null ? '' : " on {$until}").'. Renew it on the server.',
            'not_yet_valid' => 'The certificate of your server is not valid yet. Check the clock of the server and the certificate\'s start date.',
            'wrong_name' => "The certificate of your server is not for {$name}".($names === [] ? '' : ', it is for '.implode(', ', $names)).'. Enter a name it covers as the TLS server name, or install a certificate for this name.',
            'unknown_issuer' => 'The certificate of your server is not from an authority the edges trust. It may be self-signed, or the server does not send the intermediate certificate. Install a certificate from a public authority with its full chain.',
            'invalid' => 'The certificate of your server cannot be verified. Install a certificate from a public authority with its full chain.',
            default => null,
        };
    }

    /** @return list<string> the plain hostnames an edge reported, as an array or as the stored comma list */
    public static function names(array $answer): array
    {
        $names = $answer['certificate_names'] ?? [];

        return array_slice(array_values(array_filter(is_string($names) ? explode(',', $names) : (array) $names,
            fn (mixed $name): bool => is_string($name) && preg_match('/^(\*\.)?[A-Za-z0-9]([A-Za-z0-9.-]{0,250}[A-Za-z0-9])?$/D', $name) === 1)), 0, 5);
    }
}
