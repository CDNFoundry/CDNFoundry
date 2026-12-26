<?php

/*
 * Run by clickhouse_cluster.py inside a throwaway core container: every read the control plane makes, against a cluster.
 * CHC_MODE=up expects each to answer; CHC_MODE=down expects the analytics store to say it is unavailable.
 */

use App\Ai\AssistantBudget;
use App\Exceptions\AnalyticsUnavailableException;
use App\Models\Domain;
use App\Models\Operation;
use App\Support\ServedZonePublisher;
use App\Support\AnalyticsStore;
use App\Support\Investigate\Subject;
use App\Support\TelemetryDiskBudget;
use Carbon\CarbonImmutable;

require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();

if (config('database.default') !== 'sqlite' || config('database.connections.sqlite.database') !== ':memory:') {
    throw new RuntimeException('Refusing to run outside in-memory SQLite.');
}
Illuminate\Support\Facades\Artisan::call('migrate', ['--force' => true]);
$domain = Domain::query()->forceCreate(['id' => 701, 'name' => 'd701.example.test', 'display_name' => 'd701', 'revision' => 1, 'lifecycle_state' => 'active',
    'nameservers_verified_at' => now()->subDays(30), 'created_at' => now()->subDays(60)]);
// A refused query is only logged by its error code; print it, so a failed run says why.
Illuminate\Support\Facades\Log::listen(fn ($entry) => print "LOG {$entry->message} ".($entry->context['error_code'] ?? '')."\n");
$store = app(AnalyticsStore::class);
$to = CarbonImmutable::now('UTC');
$from = $to->subDay();
$range = [...AnalyticsStore::coveringHours($from, $to), 'raw' => false];
$raw = ['from' => $to->subHours(3), 'to' => $to->addMinute(), 'raw' => true];

if (getenv('CHC_MODE') === 'down') {
    try {
        $store->summary($domain, $range);
    } catch (AnalyticsUnavailableException) {
        echo "UNAVAILABLE_OK\n";

        return;
    }
    throw new RuntimeException('A stopped cluster must read as unavailable.');
}

try {
    $summary = $store->summary($domain, $range, true);
} catch (AnalyticsUnavailableException $exception) {
    echo 'SUMMARY_FAILED '.get_class($exception->getPrevious() ?? $exception).' '.$exception->getPrevious()?->getMessage()."\n";
    exit(1);
}
echo "REQUESTS={$summary['requests']}\n";
$calls = [];
foreach (['timeseries', 'status-codes', 'cache', 'countries', 'hostnames', 'origin', 'edges', 'domains', 'compression', 'volume-edges', 'volume-cells', 'volume-domains',
    'volume-countries', 'security-bands', 'security-actions', 'security-countries', 'security-asns', 'security-paths', 'security-agents', 'dns'] as $view) {
    $calls["aggregate {$view}"] = fn () => $store->aggregate($domain, $range, $view);
}
foreach (['traffic', 'cache', 'origin', 'dns'] as $view) {
    $calls["investigation {$view}"] = fn () => $store->investigation($domain, $range, $raw, $view);
}
$calls += [
    'logs requests' => fn () => $store->logs($domain, $raw, 'requests', null),
    'logs errors' => fn () => $store->logs($domain, $raw, 'errors', null),
    'logs security' => fn () => $store->logs($domain, $raw, 'security', null),
    'logs dns' => fn () => $store->logs($domain, $raw, 'dns', null),
    'traffic series' => fn () => $store->operationalTrafficSeries(null, $range),
    'dns series' => fn () => $store->operationalDnsSeries(null, $range),
    'response times' => fn () => $store->responseTimes($domain, $range),
    'top urls' => fn () => $store->topUrls($domain, $raw),
    'mitigations' => fn () => $store->mitigations($domain, $raw, []),
    'blocked minutes' => fn () => $store->blockedMinutes($domain, $range),
    'top blocked' => fn () => $store->topBlocked($domain, $raw, 'path'),
    'blocked breakdown' => fn () => $store->blockedBreakdown($domain, $raw, 'security_rule'),
    'false positives' => fn () => $store->falsePositiveCandidates($domain, $raw),
    // Over every domain, these read the sorted copies of the local tables and look their newest rows up on every shard.
    'subject traffic network' => fn () => $store->subjectTraffic(null, $raw, Subject::parse('198.51.100.0/24'), ['domain_id', 'country', 'asn', 'path']),
    'subject requests network' => fn () => $store->subjectRequests(null, $raw, Subject::parse('198.51.100.0/24')),
    'subject requests as number' => fn () => $store->subjectRequests(null, $raw, Subject::parse('AS64500')),
    'subject decisions' => fn () => $store->subjectDecisions(null, $raw, Subject::parse('AS64500')),
    'usage interval' => fn () => $store->usageInterval($from, $to, [701]),
    'usage by domain' => fn () => $store->usageByDomain($from, $to),
    'usage by region' => fn () => $store->usageByRegion($from, $to),
    'error hostnames' => fn () => $store->topErrorHostnames($from, $to),
    'origin errors' => fn () => $store->originErrorsByDomain($from, $to, 1),
    'traffic jumps' => fn () => $store->trafficJumpsByDomain($from, $to->subHour(), $to, 1),
    'client reports' => fn () => $store->clientReports([701], $from),
    'attacked hostnames' => fn () => $store->topAttackedHostnames($from, $to),
    'rule matches' => fn () => $store->ruleMatches(701, $from),
    'count events' => fn () => $store->countEvents(701, $from, "method = 'GET'", []),
];
$failed = [];
foreach ($calls as $label => $call) {
    try {
        $call();
    } catch (Throwable $exception) {
        $failed[] = "{$label}: ".get_class($exception).' '.($exception->getPrevious()?->getMessage() ?? $exception->getMessage());
    }
}
if ($failed !== []) {
    echo implode("\n", $failed)."\n";
    exit(1);
}
// The two things the control plane writes, with the account it writes them with.
Operation::query()->forceCreate(['type' => AssistantBudget::REPLY, 'status' => 'succeeded', 'input' => [], 'created_at' => now()->subDay()]);
if (app(ServedZonePublisher::class)->publish(true) !== 1 || Illuminate\Support\Facades\Artisan::call('cdnf:assistant:publish-usage') !== 0) {
    throw new RuntimeException('The served zones or the assistant usage were not written.');
}
// The emergency disk bound: nothing is dropped while there is room, and an old partition leaves every shard when there is not.
$budget = app(TelemetryDiskBudget::class);
if ($budget->enforce(1)['dropped'] !== []) {
    throw new RuntimeException('Dropped with room to spare.');
}
$dropped = array_column($budget->enforce(100)['dropped'], 'table');
if (! in_array('cdnf.edge_events_local', $dropped, true)) {
    throw new RuntimeException('The old raw partition was not dropped: '.implode(', ', $dropped));
}
echo 'QUERIES_OK '.count($calls)." reads\n";
