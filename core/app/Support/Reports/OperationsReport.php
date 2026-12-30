<?php

namespace App\Support\Reports;

use App\Exceptions\AnalyticsUnavailableException;
use App\Models\EmergencyMode;
use App\Models\Operation;
use App\Support\AnalyticsStore;
use Carbon\CarbonImmutable;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Support\Facades\Http;

/** The weekly operations report: SLO results, incidents, top errors, top attacked domains, and the capacity forecast. */
final class OperationsReport
{
    public function __construct(private readonly AnalyticsStore $analytics) {}

    public function forWeek(CarbonImmutable $week): Report
    {
        $from = $week->utc()->startOfWeek();
        $to = $from->addWeek();

        $period = $from->toIso8601String().' to '.$to->toIso8601String();

        return new Report('CDNFoundry operations report '.$from->format('o-\WW'), [
            $this->section('SLO results (30 days)', 'Prometheus', '30 days before this report was built', ['slo', 'bad_ratio', 'budget_remaining'], $this->slos(...)),
            $this->section('Incidents', 'Control database', $period, ['when', 'kind', 'detail'], fn (): array => $this->incidents($from, $to)),
            $this->section('Top errors by domain', 'ClickHouse', $period, ['hostname', 'server_errors'], fn (): array => array_map(fn (array $row): array => [$row['hostname'], (int) $row['errors']], $this->analytics->topErrorHostnames($from, $to))),
            $this->section('Top attacked domains', 'ClickHouse', $period, ['hostname', 'blocked_requests'], fn (): array => array_map(fn (array $row): array => [$row['hostname'], (int) $row['blocked']], $this->analytics->topAttackedHostnames($from, $to))),
            $this->section('Capacity forecast (cache fill in 30 days)', 'Prometheus', '7 days before this report was built', ['pop', 'cell', 'forecast_fill_ratio'], $this->forecast(...)),
        ]);
    }

    /**
     * One section with its source, period, and whether the source answered, so a missing answer never reads as a quiet week.
     *
     * @param  list<string>  $headers
     * @param  callable(): list<list<int|float|string>>  $query
     * @return array{title: string, notes: list<list<string>>, headers: list<string>, rows: list<list<int|float|string>>}
     */
    private function section(string $title, string $source, string $period, array $headers, callable $query): array
    {
        try {
            $rows = $query();
            $status = $rows === [] ? 'answered, no entries' : 'answered';
        } catch (AnalyticsUnavailableException|MonitoringUnavailable) {
            $rows = [];
            $status = 'UNAVAILABLE, the figures are missing and not zero';
        }

        return ['title' => $title, 'notes' => [['Period', $period], [$source, $status]], 'headers' => $headers, 'rows' => $rows];
    }

    /** @return list<list<int|float|string>> */
    private function slos(): array
    {
        $rows = [];
        foreach ($this->prometheus('label_replace({__name__=~"slo:.*:bad_ratio_30d"}, "slo", "$1", "__name__", "slo:(.*):bad_ratio_30d")') as $series) {
            $slo = $series['metric']['slo'] ?? 'unknown';
            $budget = $this->prometheus("slo:{$slo}:budget_remaining")[0]['value'][1] ?? null;
            $rows[] = [$slo, round((float) $series['value'][1], 6), $budget === null ? 'unavailable' : round((float) $budget, 4)];
        }

        return $rows;
    }

    /** @return list<list<int|float|string>> */
    private function incidents(CarbonImmutable $from, CarbonImmutable $to): array
    {
        $rows = Operation::query()->where('status', 'failed')->where('updated_at', '>=', $from)->where('updated_at', '<', $to)->orderBy('updated_at')->limit(50)
            ->get(['type', 'error', 'updated_at'])->map(fn (Operation $operation): array => [$operation->updated_at->utc()->toIso8601String(), 'failed operation', $operation->type.': '.mb_substr((string) $operation->error, 0, 120)])->all();
        $modes = EmergencyMode::query()->where('created_at', '>=', $from)->where('created_at', '<', $to)->orderBy('created_at')->limit(50)
            ->get(['target_type', 'target_id', 'created_at'])->map(fn (EmergencyMode $mode): array => [$mode->created_at->utc()->toIso8601String(), 'emergency mode', $mode->target_type.' '.$mode->target_id])->all();

        // Every time is UTC in one format, so the text order is the time order; kind and detail settle a tie.
        $timeline = [...$rows, ...$modes];
        sort($timeline);

        return $timeline;
    }

    /** @return list<list<int|float|string>> */
    private function forecast(): array
    {
        $rows = [];
        foreach ($this->prometheus('sort_desc(predict_linear(cdnfoundry_cell_capacity_ratio{resource="cache"}[7d], 30 * 86400))') as $series) {
            $rows[] = [$series['metric']['pop'] ?? 'unknown', $series['metric']['cell'] ?? 'unknown', round((float) $series['value'][1], 3)];
        }

        return array_slice($rows, 0, 20);
    }

    /** @return list<array{metric: array<string, string>, value: array{0: float|int, 1: string}}> */
    private function prometheus(string $expression): array
    {
        try {
            $response = Http::timeout(10)->get(rtrim((string) config('services.prometheus.url'), '/').'/api/v1/query', ['query' => $expression]);
        } catch (ConnectionException $exception) {
            throw new MonitoringUnavailable('Prometheus did not answer.', previous: $exception);
        }
        $result = $response->successful() && $response->json('status') === 'success' ? $response->json('data.result') : null;

        return is_array($result) ? $result : throw new MonitoringUnavailable('Prometheus did not answer the query.');
    }
}
