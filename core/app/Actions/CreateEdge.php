<?php

namespace App\Actions;

use App\Models\AuditLog;
use App\Models\Edge;
use App\Models\User;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Str;

/** Creates a PoP with its cell slots, or a regional hub or DNS node without any, and a one-time bootstrap token. The token is returned once and stored only as a hash. */
class CreateEdge
{
    /**
     * @param  array{name: string, country_code: string, continent_code: string, kind?: string}  $data
     * @return array{0: Edge, 1: string}
     */
    public function handle(array $data, ?User $actor, ?string $ip): array
    {
        $token = Str::random(64);
        $edge = DB::transaction(function () use ($data, $token, $actor, $ip): Edge {
            $edge = Edge::query()->create(array_merge($data, ['country_code' => strtoupper($data['country_code']), 'continent_code' => strtoupper($data['continent_code']), 'kind' => $data['kind'] ?? Edge::KIND_POP, 'cell_slot_count' => Edge::CELL_SLOT_COUNT, 'bootstrap_token_hash' => hash('sha256', $token), 'bootstrap_expires_at' => now()->addHours(Edge::BOOTSTRAP_TOKEN_HOURS)]));
            // A hub or DNS node holds no cells; the column keeps its fixed value because the database constrains it to 1 to 32.
            for ($slot = 1; $edge->isServing() && $slot <= $edge->cell_slot_count; $slot++) {
                $edge->cells()->create([
                    'slot' => $slot, 'edge_pool_id' => null, 'status' => 'unassigned',
                ]);
            }
            AuditLog::record($actor, match (true) {
                $edge->isHub() => 'edge.hub_created', $edge->isDnsNode() => 'edge.dns_node_created', default => 'edge.created',
            }, $edge, [], $ip);

            return $edge;
        });

        return [$edge, $token];
    }
}
