@if ($this->canLookUp())
    @php
        $operation = $this->lookupOperation();
        $head = fn (array $columns): \Illuminate\Support\HtmlString => new \Illuminate\Support\HtmlString('<tr>'.implode('', array_map(fn (string $column): string => '<th scope="col">'.e($column).'</th>', $columns)).'</tr>');
    @endphp
    <section class="cdn-panel" aria-label="Outside details" data-testid="investigate-outside" @if ($operation && in_array($operation->status, ['pending', 'running'], true)) wire:poll.2s @endif>
        <h3 class="cdn-panel-title">Outside details</h3>
        @if ($operation === null)
            <p class="cdn-row-meta cdn-investigate-note">Asks DNS, the registry and the crt.sh certificate log about {{ \App\Support\Investigate\Subject::parse($this->asked)->host }}. Only the domain name is sent. Nothing at the domain is opened.</p>
            <div class="cdn-investigate-note"><x-filament::button color="gray" wire:click="lookUp" wire:loading.attr="disabled" wire:target="lookUp" data-testid="investigate-lookup">Look up</x-filament::button></div>
        @elseif (in_array($operation->status, ['pending', 'running'], true))
            <x-ui.widget-state state="delayed" title="Asking the outside services" description="This can take up to a minute." data-testid="investigate-lookup-running" />
        @elseif ($operation->status !== 'succeeded')
            <x-ui.widget-state state="unavailable" title="The lookup did not finish" :description="$operation->error === \App\Jobs\LookupOutsideDomain::BUSY ? $operation->error : 'Search again, then ask once more.'" data-testid="investigate-lookup-failed" />
        @elseif ($operation->result['state'] === 'dns_unavailable')
            <x-ui.widget-state state="unavailable" title="DNS gave no answer" description="Nothing else was asked, because the name could not be checked." data-testid="investigate-lookup-refused" />
        @elseif ($operation->result['state'] === 'internal_address')
            <x-ui.widget-state state="invalid" title="This name points to an internal address" description="It was not sent to the registry or the certificate log." data-testid="investigate-lookup-refused" />
        @else
            @php($registration = $operation->result['registration'])
            <p class="cdn-row-meta cdn-investigate-note" data-testid="investigate-lookup-result">{{ $operation->result['name'] }}, read {{ $this->formatTime($operation->result['read_at']) }}.</p>
            @if ($operation->result['dns_partial'])
                <p class="cdn-row-meta cdn-investigate-note">Some record types gave no answer in time and are missing.</p>
            @endif
            <x-ui.data-table caption="DNS records" role="region" tabindex="0" aria-label="DNS records">
                <x-slot name="header">{!! $head(['Type', 'Value', 'TTL']) !!}</x-slot>
                @forelse ($operation->result['dns'] as $record)
                    <tr><td>{{ $record['type'] }}</td><td class="cdn-investigate-cell" title="{{ $record['value'] }}">{{ $record['value'] }}</td><td>{{ $record['ttl'] }}</td></tr>
                @empty
                    <tr><td colspan="3">No DNS records were returned.</td></tr>
                @endforelse
            </x-ui.data-table>
            @if ($registration['state'] === 'found')
                <x-ui.data-table caption="Registration" role="region" tabindex="0" aria-label="Registration">
                    <x-slot name="header">{!! $head(['Registration of '.$registration['name'], 'Value']) !!}</x-slot>
                    <tr><td>Registrar</td><td>{{ $registration['registrar'] ?? 'Not published' }}</td></tr>
                    <tr><td>Registered</td><td>{{ $registration['created'] ?? 'Not published' }}</td></tr>
                    <tr><td>Last changed</td><td>{{ $registration['changed'] ?? 'Not published' }}</td></tr>
                    <tr><td>Expires</td><td>{{ $registration['expires'] ?? 'Not published' }}</td></tr>
                    <tr><td>Status</td><td>{{ implode(', ', $registration['statuses']) ?: 'Not published' }}</td></tr>
                    <tr><td>Nameservers</td><td>{{ implode(', ', $registration['nameservers']) ?: 'Not published' }}</td></tr>
                </x-ui.data-table>
            @else
                <p class="cdn-row-meta cdn-investigate-note">{{ $registration['state'] === 'unsupported' ? 'The registry of this ending publishes no registration service.' : 'The registry gave no answer.' }}</p>
            @endif
            @if ($operation->result['certificates']['state'] === 'ok')
                <x-ui.data-table caption="Certificates" role="region" tabindex="0" aria-label="Certificates">
                    <x-slot name="header">{!! $head(['Certificate names', 'Issuer', 'Valid from', 'Valid until']) !!}</x-slot>
                    @forelse ($operation->result['certificates']['entries'] as $certificate)
                        <tr>
                            <td class="cdn-investigate-cell" title="{{ implode(', ', $certificate['names']) }}">{{ implode(', ', $certificate['names']) }}</td>
                            <td class="cdn-investigate-cell" title="{{ $certificate['issuer'] }}">{{ $certificate['issuer'] }}</td>
                            <td>{{ $certificate['not_before'] }}</td>
                            <td>{{ $certificate['not_after'] }}</td>
                        </tr>
                    @empty
                        <tr><td colspan="4">The certificate log lists no certificate that is still valid.</td></tr>
                    @endforelse
                </x-ui.data-table>
            @else
                <p class="cdn-row-meta cdn-investigate-note">{{ $operation->result['certificates']['state'] === 'too_large' ? 'This name has too many certificates to show.' : 'The certificate log gave no answer.' }}</p>
            @endif
        @endif
    </section>
@endif
