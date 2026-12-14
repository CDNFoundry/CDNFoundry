<?php

namespace App\Ai;

use App\Enums\AssistantTopic;
use App\Models\Domain;
use App\Models\User;
use Carbon\CarbonImmutable;
use Laravel\Ai\Tools\Request as ToolRequest;

/**
 * What the panel shows before the first question: the conditions that need attention and the current state of the
 * selected domain, or of the platform for an administrator. It reads the same scoped tool the assistant uses, so the
 * panel never shows a fact the assistant could not read, and nothing here is sent to the model provider.
 */
final class AssistantSessionContext
{
    private const GROUP_LABELS = [
        'dns' => 'DNS', 'edge' => 'Edge network', 'tls' => 'TLS', 'cache' => 'Cache',
        'security' => 'Security', 'telemetry' => 'Telemetry', 'control' => 'Control plane',
    ];

    private const STATUS_LABELS = ['operational' => 'Operational', 'degraded' => 'Degraded', 'outage' => 'Outage', 'unknown' => 'Unknown'];

    private const STATUS_TONES = ['operational' => 'success', 'degraded' => 'warning', 'outage' => 'danger', 'unknown' => 'neutral'];

    /**
     * @return array{
     *     available: bool, scope: string, heading: string, observed_at: ?CarbonImmutable,
     *     advisories: list<string>, facts: list<array{label: string, value: string, tone: string}>
     * }|null
     */
    public static function for(User $actor, ?Domain $domain): ?array
    {
        $topic = $domain === null ? AssistantTopic::Platform : AssistantTopic::Domain;
        $tool = PlatformAssistant::forPanelUser($actor, $domain)->toolFor($topic);
        // A domain user without a domain has no platform tool: there is nothing to load until they choose one.
        if ($tool === null) {
            return null;
        }

        $data = json_decode($tool->handle(new ToolRequest), true);
        $empty = ['available' => false, 'observed_at' => null, 'advisories' => [], 'facts' => []];
        if (! is_array($data) || ($data['availability'] ?? null) !== 'available') {
            return $empty + ['scope' => $topic->value, 'heading' => $domain === null ? __('Platform health') : __('Domain status')];
        }

        return $topic === AssistantTopic::Platform ? self::platform($data) : self::domain($data);
    }

    /** @param array<string, mixed> $data */
    private static function platform(array $data): array
    {
        $groups = array_filter($data['groups'], fn (string $status): bool => in_array($status, ['degraded', 'outage'], true));
        $advisories = $groups === [] ? [] : [__('Published platform health reports a problem with :groups.', ['groups' => implode(', ', array_map(fn (string $key): string => __(self::GROUP_LABELS[$key] ?? $key), array_keys($groups)))])];
        $pressuredCells = $data['operational_details']['counts']['edge_capacity']['pressured_cells'] ?? 0;
        if ($pressuredCells > 0) {
            $advisories[] = trans_choice('Capacity pressure was reported in :count edge cell.|Capacity pressure was reported in :count edge cells.', $pressuredCells);
        }
        $reportPeriod = $data['latest_operations_report']['period'] ?? null;
        if ($reportPeriod !== null) {
            $advisories[] = __('An operations report is available for :period.', ['period' => $reportPeriod]);
        }

        $facts = [];
        foreach ($data['groups'] as $key => $status) {
            $facts[] = ['label' => __(self::GROUP_LABELS[$key] ?? $key), 'value' => __(self::STATUS_LABELS[$status] ?? 'Unknown'), 'tone' => self::STATUS_TONES[$status] ?? 'neutral'];
        }

        return [
            'available' => true, 'scope' => 'platform', 'heading' => __('Platform health'),
            'observed_at' => CarbonImmutable::parse($data['observed_at']), 'advisories' => $advisories, 'facts' => $facts,
        ];
    }

    /** @param array<string, mixed> $data */
    private static function domain(array $data): array
    {
        $facts = array_map(fn (array $fact): array => array_diff_key($fact, ['key' => true]), AssistantDomainHealth::facts($data));

        return [
            'available' => true, 'scope' => 'domain', 'heading' => __('Domain status'),
            'observed_at' => CarbonImmutable::parse($data['origin_summary_at']),
            'advisories' => AssistantDomainHealth::problems($data), 'facts' => $facts,
        ];
    }
}
