<?php

namespace App\Support;

use Illuminate\Support\Facades\Http;
use Throwable;

/**
 * What Prometheus last measured about the telemetry pipeline, for the topology map: one bounded instant query of totals
 * over the last five minutes. It names no domain or client. Without Prometheus there is no measurement, and the answer is null.
 */
class TelemetryMetrics
{
    private const QUERY = <<<'PROMQL'
        label_replace(sum(rate(vector_component_sent_events_total{component_id=~"clickhouse_.*"}[5m])) * 60, "measure", "sent", "", "")
        or label_replace(sum(rate(vector_component_discarded_events_total{component_id=~"clickhouse_.*",intentional!="true"}[5m])) * 60, "measure", "lost", "", "")
        or label_replace(count(count by (pop) (rate(cdnf_edge_requests_total[5m]) > 0 or rate(cdnf_dns_queries_total[5m]) > 0)), "measure", "pops", "", "")
        or label_replace(min by (job) (up{job=~"vector|clickhouse|loki"}), "measure", "up_$1", "job", "(.*)")
        PROMQL;

    /** @return array{sent: float, lost: float, pops: int, up: array<string, bool>}|null events per minute, sending PoPs, and whether each scrape succeeded */
    public function read(): ?array
    {
        try {
            $rows = Http::connectTimeout(1)->timeout(2)->get(config('services.prometheus.url').'/api/v1/query', ['query' => self::QUERY])->throw()->json('data.result');
        } catch (Throwable) {
            return null;
        }
        if (! is_array($rows)) {
            return null;
        }
        $values = [];
        foreach ($rows as $row) {
            $value = $row['value'][1] ?? null;
            if (is_string($row['metric']['measure'] ?? null) && is_numeric($value) && is_finite((float) $value)) {
                $values[$row['metric']['measure']] = (float) $value;
            }
        }
        $up = [];
        foreach (['vector', 'clickhouse', 'loki'] as $job) {
            if (isset($values['up_'.$job])) {
                $up[$job] = $values['up_'.$job] >= 1.0;
            }
        }

        return ['sent' => $values['sent'] ?? 0.0, 'lost' => $values['lost'] ?? 0.0, 'pops' => (int) ($values['pops'] ?? 0), 'up' => $up];
    }
}
