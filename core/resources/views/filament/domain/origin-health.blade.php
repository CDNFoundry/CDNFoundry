@php
    $labels = ['none' => 'No observation', 'unknown' => 'Unknown', 'disabled' => 'Disabled', 'pending' => 'Pending', 'stale' => 'Stale', 'degraded' => 'Degraded', 'healthy' => 'Healthy', 'unhealthy' => 'Unhealthy'];
    $tone = fn (string $state): string => match ($state) { 'healthy' => 'success', 'unhealthy' => 'danger', 'degraded', 'stale' => 'warning', default => 'neutral' };
    $certificates = ['valid' => 'Valid', 'expired' => 'Expired', 'not_yet_valid' => 'Not valid yet', 'wrong_name' => 'Wrong name', 'unknown_issuer' => 'Unknown issuer', 'invalid' => 'Not valid'];
    $signals = [
        'active' => ['Scheduled probes', 'Timed check from the edges.'],
        'manual' => ['User tests', 'Last Test origin click, kept 24 hours.'],
        'passive' => ['Live traffic', 'Failures seen while serving, kept 15 minutes.'],
    ];
@endphp
<div class="space-y-4" data-testid="origin-health-details">
    @foreach ($health['roles'] as $role => $detail)
        <section class="cdn-panel" aria-label="{{ ucfirst($role) }} origin">
            <div class="cdn-panel-head">
                <h3 class="cdn-panel-title">{{ ucfirst($role) }} origin</h3>
                <x-ui.status-pill :tone="$tone($detail['state'])" appearance="dot">{{ $labels[$detail['state']] ?? 'Unknown' }}</x-ui.status-pill>
            </div>
            @if ($detail['state'] === 'disabled')
                <p class="cdn-dl-row cdn-dl-empty" data-testid="origin-health-disabled">Health check is off for this origin. Turn it on in the record's Health check section to see results.</p>
                @continue
            @endif
            <dl class="cdn-dl">
                @if (isset($detail['failing_since']))
                    @php($since = \Carbon\CarbonImmutable::parse($detail['failing_since'])->utc())
                    <div class="cdn-dl-row" data-testid="origin-health-down-time-{{ $role }}">
                        <dt>{{ $detail['state'] === 'unhealthy' ? 'Down for' : 'Failing for' }}</dt>
                        <dd>
                            <span>{{ \App\Support\OriginHealth::duration($detail['failing_seconds']) }}</span>
                            <span class="cdn-dl-empty">Since <time datetime="{{ $detail['failing_since'] }}">{{ $since->format('Y-m-d H:i').' UTC' }}</time></span>
                        </dd>
                    </div>
                @endif
                @foreach ($signals as $kind => [$label, $explanation])
                    @php($signal = $detail['signals'][$kind])
                    <div class="cdn-dl-row">
                        <dt>{{ $label }}<span class="block cdn-dl-empty">{{ $explanation }}</span></dt>
                        <dd>
                            <x-ui.status-pill :tone="$tone($signal['state'])" appearance="dot">{{ $labels[$signal['state']] ?? 'Unknown' }}</x-ui.status-pill>
                            @if ($signal['state'] === 'stale' && in_array($signal['last_result'] ?? null, ['healthy', 'unhealthy'], true))
                                <span class="cdn-dl-empty">Last result: {{ $labels[$signal['last_result']] }}</span>
                            @endif
                            @if (isset($signal['at']))
                                <time datetime="{{ $signal['at'] }}" title="{{ \Carbon\CarbonImmutable::parse($signal['at'])->utc()->format('Y-m-d H:i:s').' UTC' }}">{{ \Carbon\CarbonImmutable::parse($signal['at'])->diffForHumans() }}</time>
                            @endif
                        </dd>
                    </div>
                @endforeach
                @if (($certificate = $detail['certificate'] ?? null) !== null)
                    <div class="cdn-dl-row" data-testid="origin-health-certificate-{{ $role }}">
                        <dt>Certificate<span class="block cdn-dl-empty">{{ $certificate['verified'] ? 'The edges verify it.' : 'The edges do not verify it.' }}</span></dt>
                        <dd>
                            <x-ui.status-pill :tone="$certificate['result'] === 'valid' ? 'success' : ($certificate['verified'] ? 'danger' : 'warning')" appearance="dot">{{ $certificates[$certificate['result']] ?? 'Not valid' }}</x-ui.status-pill>
                            @if ($certificate['message'] !== null)
                                <span class="block">{{ $certificate['message'] }}</span>
                            @elseif (! $certificate['verified'])
                                <span class="block">Verification would pass. Edit the record and turn on {{ $role === 'backup' ? 'Verify backup TLS' : 'Verify origin TLS' }}.</span>
                            @elseif ($certificate['expires_at'] !== null)
                                <span class="cdn-dl-empty">Until {{ \Carbon\CarbonImmutable::parse($certificate['expires_at'])->utc()->format('Y-m-d') }}</span>
                            @endif
                        </dd>
                    </div>
                @endif
                @if (($keyExchange = $detail['key_exchange'] ?? null) !== null)
                    <div class="cdn-dl-row" data-testid="origin-health-key-exchange-{{ $role }}">
                        <dt>Key exchange</dt>
                        <dd>
                            <x-ui.status-pill tone="info" appearance="dot">Classic only</x-ui.status-pill>
                            <span class="block">{{ $keyExchange['message'] }}</span>
                        </dd>
                    </div>
                @endif
            </dl>
            @if (! empty($detail['signals']['active']['regions']))
                <div class="cdn-panel-head"><p class="cdn-panel-title">Scheduled probe groups</p></div>
                <x-ui.data-table fixed caption="Latest scheduled readings by probe group" role="region" aria-label="{{ ucfirst($role) }} probe groups" tabindex="0" data-testid="origin-health-groups-{{ $role }}">
                    <x-slot:header>
                        <tr>
                            <th scope="col" class="text-left">Probe group</th>
                            <th scope="col" class="text-left" style="width: 7rem">Status</th>
                            <th scope="col" class="text-end" style="width: 8rem">Observation</th>
                        </tr>
                    </x-slot:header>
                            @foreach ($detail['signals']['active']['regions'] as $region)
                                <tr class="align-top">
                                    <td>
                                        <span class="block truncate" x-data x-bind:title="$el.scrollWidth > $el.clientWidth ? $el.textContent.trim() : null">{{ $region['group'] }}</span>
                                        @if (isset($region['address_family']))
                                            <span class="block">IPv{{ $region['address_family'] }}</span>
                                        @endif
                                    </td>
                                    <td style="white-space: normal"><x-ui.status-pill :tone="$tone($region['state'])" appearance="dot">{{ $labels[$region['state']] ?? 'Unknown' }}</x-ui.status-pill></td>
                                    <td class="text-end" style="white-space: normal">
                                        @if ($region['at'] !== null)
                                            <time datetime="{{ $region['at'] }}" title="{{ \Carbon\CarbonImmutable::parse($region['at'])->utc()->format('Y-m-d H:i:s').' UTC' }}">{{ \Carbon\CarbonImmutable::parse($region['at'])->diffForHumans() }}</time>
                                        @else
                                            No observation
                                        @endif
                                        @if (isset($region['latency_ms']))
                                            <span class="block tabular-nums" title="Time to the first response bytes, including connection and TLS setup">{{ $region['latency_ms'] }} ms</span>
                                        @endif
                                    </td>
                                </tr>
                            @endforeach
                </x-ui.data-table>
            @endif
            @if (! empty($detail['outages']))
                <div class="cdn-panel-head">
                    <p class="cdn-panel-title">Recent down times</p>
                    @if (count($detail['outages']) >= \App\Support\OriginHealth::MAXIMUM_OUTAGES)
                        <span class="cdn-muted">Last {{ \App\Support\OriginHealth::MAXIMUM_OUTAGES }} are kept</span>
                    @endif
                </div>
                <x-ui.data-table fixed caption="Finished down times found by scheduled probes" role="region" aria-label="{{ ucfirst($role) }} down times" tabindex="0" data-testid="origin-health-outages-{{ $role }}">
                    <x-slot:header>
                        <tr>
                            <th scope="col" class="text-left" style="width: 36%">Started (UTC)</th>
                            <th scope="col" class="text-left" style="width: 36%">Ended (UTC)</th>
                            <th scope="col" class="text-end">Duration</th>
                        </tr>
                    </x-slot:header>
                    @foreach ($detail['outages'] as $outage)
                        <tr class="align-top">
                            @foreach (['from', 'to'] as $edge)
                                <td style="white-space: normal"><time datetime="{{ $outage[$edge] }}">{{ \Carbon\CarbonImmutable::parse($outage[$edge])->utc()->format('Y-m-d H:i') }}</time></td>
                            @endforeach
                            <td class="text-end whitespace-nowrap tabular-nums">{{ \App\Support\OriginHealth::shortDuration($outage['seconds']) }}</td>
                        </tr>
                    @endforeach
                </x-ui.data-table>
            @endif
        </section>
    @endforeach
    @if (collect($health['roles'])->contains(fn ($detail) => ! empty($detail['signals']['active']['regions'])))
    <p>Probe groups sample origin reachability. The time is a full request from the edge: connection, TLS setup, and the wait for the first response bytes from the health-check path, so it is longer than a ping. Live traffic can report a different result.</p>
    @endif
</div>
