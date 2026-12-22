<x-filament-panels::page>
    @php
        $map = $this->map;
        $layout = $map['layout'];
        $statusWords = ['healthy' => 'Healthy', 'degraded' => 'Degraded', 'failed' => 'Failed', 'pending' => 'Pending', 'disabled' => 'Disabled', 'unknown' => 'Unknown'];
        $activityWords = ['live' => 'Current', 'stale' => 'Stale', 'failed' => 'Failed', 'recorded' => 'Recorded', 'unknown' => 'Not reported'];
        $kindWords = ['heartbeat' => 'Heartbeat to control', 'changelog' => 'Reads the change log from its hub', 'zone' => 'Zone updates from control', 'replication' => 'Control replication', 'telemetry' => 'Telemetry events', 'metrics' => 'Metrics read by Prometheus', 'cells' => 'Cells'];
        $nodeKinds = ['control' => 'Control node', 'dns' => 'DNS cluster', 'hub' => 'Regional hub', 'edge' => 'PoP', 'telemetry' => 'Telemetry service', 'group' => 'Several nodes'];
        $nodeById = collect($layout['nodes'])->keyBy('id');
        $details = $nodeById->map(fn (array $node): array => [
            'id' => $node['id'], 'label' => $node['label'], 'kind' => $nodeKinds[$node['kind']] ?? $node['kind'], 'status' => $statusWords[$node['status']] ?? $node['status'], 'detail' => $node['detail'],
            'version' => $node['version'], 'region' => $node['region'], 'cells' => $node['cells'], 'reportedAt' => $node['reported_at'] === null ? null : \Illuminate\Support\Carbon::parse($node['reported_at'])->diffForHumans(), 'url' => $node['url'], 'members' => $node['members'] ?? [],
            'links' => collect($layout['links'])->filter(fn (array $link): bool => in_array($node['id'], [$link['from'], $link['to']], true))
                ->map(fn (array $link): array => ['id' => $link['id'], 'text' => $kindWords[$link['kind']].': '.$nodeById[$link['from'] === $node['id'] ? $link['to'] : $link['from']]['label'], 'note' => $link['label']])->values()->all(),
        ])->all();
        // One heartbeat line per PoP would cover the map, so that kind starts hidden and shows for the selected node.
        $hiddenKinds = ['heartbeat'];
        $config = ['hidden' => $hiddenKinds, 'details' => $details, 'ids' => md5($nodeById->keys()->implode(',')), 'statusWords' => $statusWords, 'activityWords' => $activityWords];
    @endphp

    {{-- Inline, with the request's CSP nonce: @assets writes its script without one, and the panel policy would block it. --}}
    <script nonce="{{ \Illuminate\Support\Facades\Vite::cspNonce() }}">
        // Set on every visit: a tab that stays open across an update would otherwise keep the script of the old page.
        window.cdnfTopologyMap = function (config) {
            return {
                details: config.details, hidden: config.hidden, selected: null, full: false, changed: false, box: null, base: null, moving: null, dragged: false, timer: null,
                init() {
                    const svg = this.$refs.svg;
                    this.base = svg.getAttribute('viewBox').split(' ').map(Number);
                    // A map taller than its view opens at full width from the top, so its names stay readable.
                    const shape = svg.getBoundingClientRect();
                    if (shape.width > 0) { this.base[3] = Math.min(this.base[3], this.base[2] * shape.height / shape.width); }
                    this.box = [...this.base];
                    if (this.$refs.view.clientWidth < 700) { this.zoom(2.2, this.base[0], this.base[1]); }
                    this.timer = setInterval(() => { if (!document.hidden) { this.refresh(); } }, 10000);
                    document.addEventListener('visibilitychange', () => { if (!document.hidden) { this.refresh(); } });
                },
                destroy() { clearInterval(this.timer); },
                put() { this.$refs.svg.setAttribute('viewBox', this.box.map((n) => Math.round(n * 10) / 10).join(' ')); },
                zoom(factor, cx, cy) {
                    const w = Math.min(this.base[2] * 4, Math.max(this.base[2] / 6, this.box[2] / factor));
                    const k = w / this.box[2];
                    cx = cx ?? this.box[0] + this.box[2] / 2;
                    cy = cy ?? this.box[1] + this.box[3] / 2;
                    this.box = [cx - (cx - this.box[0]) * k, cy - (cy - this.box[1]) * k, w, this.box[3] * k];
                    this.put();
                },
                pan(dx, dy) { this.box[0] += dx * this.box[2]; this.box[1] += dy * this.box[3]; this.put(); },
                reset() { this.box = [...this.base]; this.put(); },
                toggleFull() { this.full = !this.full; },
                reveal(event) {
                    const rect = event.target.closest('.cdn-topology-node')?.querySelector('rect');
                    if (!rect) { return; }
                    const [x, y, w, h] = ['x', 'y', 'width', 'height'].map((name) => Number(rect.getAttribute(name)));
                    if (x < this.box[0] || y < this.box[1] || x + w > this.box[0] + this.box[2] || y + h > this.box[1] + this.box[3]) {
                        this.box[0] = x + w / 2 - this.box[2] / 2; this.box[1] = y + h / 2 - this.box[3] / 2; this.put();
                    }
                },
                select(id) {
                    if (id === this.selected) { this.deselect(); return; }
                    this.selected = id;
                    this.paint();
                    this.$nextTick(() => this.$refs.detailTitle?.focus());
                },
                // Focus returns to the node only when it was inside the details, which are about to close.
                deselect() {
                    const id = this.selected;
                    const inside = this.$refs.side.contains(document.activeElement);
                    this.selected = null;
                    this.paint();
                    if (id && inside) { [...this.$refs.svg.querySelectorAll('.cdn-topology-node')].find((node) => node.dataset.node === id)?.focus({ preventScroll: true }); }
                },
                wheel(event) {
                    if (!event.ctrlKey && !event.metaKey) { return; }
                    event.preventDefault();
                    const r = this.$refs.svg.getBoundingClientRect();
                    this.zoom(event.deltaY < 0 ? 1.2 : 1 / 1.2, this.box[0] + (event.clientX - r.left) / r.width * this.box[2], this.box[1] + (event.clientY - r.top) / r.height * this.box[3]);
                },
                // A drag may start on a node. The pointer is captured only once it moves, so a plain press still reaches the node.
                down(event) { this.dragged = false; this.start = this.moving = [event.clientX, event.clientY]; },
                move(event) {
                    if (!this.moving || event.buttons === 0) { this.cancel(); return; }
                    if (!this.dragged) {
                        if (Math.hypot(event.clientX - this.start[0], event.clientY - this.start[1]) <= 4) { return; }
                        this.dragged = true;
                        this.$refs.view.setPointerCapture(event.pointerId);
                    }
                    const r = this.$refs.svg.getBoundingClientRect();
                    this.box[0] -= (event.clientX - this.moving[0]) / r.width * this.box[2];
                    this.box[1] -= (event.clientY - this.moving[1]) / r.height * this.box[3];
                    this.moving = [event.clientX, event.clientY];
                    this.put();
                },
                // A press on the empty map that is not a drag closes the details.
                up(event) { if (this.moving && !this.dragged && !event.target.closest('.cdn-topology-node')) { this.deselect(); } this.cancel(); },
                cancel() { this.moving = null; setTimeout(() => { this.dragged = false; }); },
                key(event) {
                    if (event.key === 'Escape') { if (this.full) { this.full = false; } else { this.deselect(); } return; }
                    const onView = event.target === this.$refs.view;
                    if (event.key === '+' || event.key === '=') { this.zoom(1.4); }
                    else if (event.key === '-') { this.zoom(1 / 1.4); }
                    else if (event.key === '0') { this.reset(); }
                    else if (onView && event.key.toLowerCase() === 'f') { this.toggleFull(); }
                    else if (onView && event.key === 'ArrowLeft') { this.pan(-0.1, 0); }
                    else if (onView && event.key === 'ArrowRight') { this.pan(0.1, 0); }
                    else if (onView && event.key === 'ArrowUp') { this.pan(0, -0.1); }
                    else if (onView && event.key === 'ArrowDown') { this.pan(0, 0.1); }
                    else if (event.target.closest('.cdn-topology-node') && (event.key === 'Enter' || event.key === ' ')) { this.select(event.target.closest('.cdn-topology-node').dataset.node); }
                    else { return; }
                    event.preventDefault();
                },
                hideKind(event) {
                    const kind = event.target.value;
                    this.hidden = event.target.checked ? this.hidden.filter((name) => name !== kind) : [...this.hidden, kind];
                    this.paint();
                },
                // The selected node always shows its own lines, and the others step back.
                paint() {
                    this.$refs.svg.querySelectorAll('.cdn-topology-link, .cdn-topology-volume').forEach((el) => {
                        const own = this.selected !== null && [el.dataset.from, el.dataset.to].includes(this.selected);
                        el.classList.toggle('is-own', own);
                        el.classList.toggle('is-hidden', !own && this.hidden.includes(el.dataset.kind));
                    });
                },
                async refresh() {
                    const state = await this.$wire.liveState();
                    this.changed = state.ids !== config.ids;
                    this.$refs.svg.querySelectorAll('.cdn-topology-node').forEach((el) => { if (state.nodes[el.dataset.node]) { el.dataset.status = state.nodes[el.dataset.node]; } });
                    this.$refs.svg.querySelectorAll('.cdn-topology-link').forEach((el) => {
                        const link = state.links[el.dataset.link];
                        if (link) { el.dataset.activity = link.activity; el.dataset.status = link.status; }
                    });
                    this.$refs.svg.querySelectorAll('.cdn-topology-lane-count').forEach((el) => { el.textContent = state.lanes[el.dataset.lane] ?? ''; });
                    this.$refs.svg.querySelectorAll('.cdn-topology-volume').forEach((el) => {
                        const link = state.links[el.dataset.volume];
                        if (link) { el.textContent = link.label ?? ''; el.dataset.activity = link.activity; }
                    });
                    this.$refs.svg.querySelectorAll('.cdn-topology-node[data-node^="telemetry:"] .cdn-topology-sub').forEach((el) => { el.textContent = state.notes[el.closest('.cdn-topology-node').dataset.node] ?? ''; });
                    this.details = Object.fromEntries(Object.entries(this.details).map(([id, d]) => [id, { ...d, status: config.statusWords[state.nodes[id]] ?? d.status, detail: state.notes[id] ?? d.detail, links: d.links.map((link) => ({ ...link, note: state.links[link.id]?.label ?? null })) }]));
                },
            };
        };
    </script>

    @if ($layout['nodes'] === [])
        <x-ui.empty-state title="Nothing to draw yet" description="Enroll an edge or add a DNS cluster and it appears here." />
    @else
        <section class="cdn-topology" data-testid="topology-map" x-data="cdnfTopologyMap(@js($config))" x-bind:class="{ 'is-full': full }" x-on:keydown="key($event)" aria-label="Platform topology">
            <div class="cdn-topology-tools" role="toolbar" aria-label="Map controls">
                <x-filament::button color="gray" size="sm" icon="phosphor-magnifying-glass-plus" x-on:click="zoom(1.4)" aria-label="Zoom in">Zoom in</x-filament::button>
                <x-filament::button color="gray" size="sm" icon="phosphor-magnifying-glass-minus" x-on:click="zoom(1 / 1.4)" aria-label="Zoom out">Zoom out</x-filament::button>
                <x-filament::button color="gray" size="sm" icon="phosphor-arrows-counter-clockwise" x-on:click="reset()">Reset view</x-filament::button>
                <x-filament::button color="gray" size="sm" icon="phosphor-corners-out" x-on:click="toggleFull()" x-bind:aria-pressed="full"><span x-text="full ? 'Exit full screen' : 'Full screen'">Full screen</span></x-filament::button>
                <span class="cdn-topology-hint">Select a node for its details, and again to close them. Drag to pan.</span>
            </div>
            <div class="cdn-topology-body">
                <div class="cdn-topology-view" x-ref="view" tabindex="0" role="group" aria-label="Topology map. Use the arrow keys to pan and plus and minus to zoom." wire:ignore
                     x-on:wheel="wheel($event)" x-on:pointerdown="down($event)" x-on:pointermove="move($event)" x-on:pointerup="up($event)" x-on:pointercancel="cancel()">
                    <svg x-ref="svg" x-bind:class="{ 'has-selection': selected }" x-on:focusin="reveal($event)" viewBox="0 0 {{ $layout['width'] }} {{ $layout['height'] }}" width="{{ $layout['width'] }}" height="{{ $layout['height'] }}" role="group"
                         aria-label="Platform topology: {{ $nodeById->take(30)->map(fn ($n) => $n['label'].' ('.$n['kind'].', '.($statusWords[$n['status']] ?? $n['status']).')')->implode(', ') }}">
                        @foreach ($layout['lanes'] as $lane)
                            <rect class="cdn-topology-lane" x="4" y="{{ $lane['y'] }}" width="{{ $layout['width'] - 8 }}" height="{{ $lane['h'] }}" rx="8" />
                            <text class="cdn-topology-lane-name" x="14" y="{{ $lane['y'] + 19 }}">{{ $lane['name'] }}<tspan class="cdn-topology-lane-count" dx="8" data-lane="{{ $lane['name'] }}">{{ $lane['summary'] }}</tspan></text>
                        @endforeach
                        @foreach ($layout['columns'] as $column)
                            <text class="cdn-topology-column" x="{{ $column['x'] }}" y="{{ $column['y'] }}">{{ $column['title'] }}</text>
                        @endforeach
                        @foreach ($layout['links'] as $link)
                            <path @class(['cdn-topology-link', 'is-hidden' => in_array($link['kind'], $hiddenKinds, true)]) data-from="{{ $link['from'] }}" data-to="{{ $link['to'] }}" data-link="{{ $link['id'] }}" data-kind="{{ $link['kind'] }}" data-status="{{ $link['status'] }}" data-activity="{{ $link['activity'] }}" d="{{ $link['d'] }}">
                                <title>{{ $kindWords[$link['kind']] }}: {{ $nodeById[$link['from']]['label'] }} to {{ $nodeById[$link['to']]['label'] }}, {{ $activityWords[$link['activity']] }}</title>
                            </path>
                        @endforeach
                        @foreach (collect($layout['links'])->where('id', 'telemetry:telemetry:vector>telemetry:clickhouse') as $link)
                            <text class="cdn-topology-volume" data-from="{{ $link['from'] }}" data-to="{{ $link['to'] }}" data-volume="{{ $link['id'] }}" data-kind="{{ $link['kind'] }}" data-activity="{{ $link['activity'] }}" x="{{ $link['lx'] }}" y="{{ $link['ly'] }}">{{ $link['label'] }}</text>
                        @endforeach
                        @foreach ($layout['nodes'] as $node)
                            <g class="cdn-topology-node" data-node="{{ $node['id'] }}" data-status="{{ $node['status'] }}" data-group="{{ $node['kind'] === 'group' ? 'true' : 'false' }}" tabindex="0" role="button"
                               aria-label="{{ $node['label'] }}, {{ $node['kind'] === 'group' ? 'grouped' : $node['kind'] }}, {{ $statusWords[$node['status']] ?? $node['status'] }}. Open details."
                               x-on:click="dragged || select(@js($node['id']))" x-bind:class="{ 'is-selected': selected === @js($node['id']) }">
                                <rect x="{{ $node['x'] }}" y="{{ $node['y'] }}" width="{{ $node['w'] }}" height="{{ $node['h'] }}" rx="6" />
                                <circle class="cdn-topology-dot" cx="{{ $node['x'] + 14 }}" cy="{{ $node['y'] + 15 }}" r="5" />
                                <text class="cdn-topology-name" x="{{ $node['x'] + 28 }}" y="{{ $node['y'] + 19 }}">{{ \Illuminate\Support\Str::limit($node['label'], 20, '…') }}</text>
                                <text class="cdn-topology-sub" x="{{ $node['x'] + 14 }}" y="{{ $node['y'] + 35 }}">{{ \Illuminate\Support\Str::limit($node['detail'] ?? '', 26, '…') }}</text>
                            </g>
                        @endforeach
                    </svg>
                </div>
                <aside class="cdn-topology-side" x-ref="side" aria-live="polite" aria-label="Node details" x-show="selected" x-cloak>
                    <template x-if="selected && details[selected]">
                        <div>
                            <div class="cdn-topology-side-head">
                                <h3 x-ref="detailTitle" tabindex="-1" x-text="details[selected].label"></h3>
                                <x-filament::icon-button icon="phosphor-x" color="gray" size="sm" label="Close details" x-on:click="deselect()" data-testid="topology-close" />
                            </div>
                            <dl class="cdn-topology-facts">
                                <div><dt>Kind</dt><dd x-text="details[selected].kind"></dd></div>
                                <div><dt>Health</dt><dd x-text="details[selected].status"></dd></div>
                                <div x-show="details[selected].version"><dt>Version</dt><dd x-text="details[selected].version"></dd></div>
                                <div x-show="details[selected].region"><dt>Region</dt><dd x-text="details[selected].region"></dd></div>
                                <div x-show="details[selected].cells !== null"><dt>Cells</dt><dd x-text="details[selected].cells"></dd></div>
                                <div x-show="details[selected].reportedAt"><dt>Last report</dt><dd x-text="details[selected].reportedAt"></dd></div>
                                <div x-show="details[selected].detail"><dt>Note</dt><dd x-text="details[selected].detail"></dd></div>
                            </dl>
                            <template x-if="details[selected].members.length"><p class="cdn-topology-members" x-text="'Includes ' + details[selected].members.join(', ')"></p></template>
                            <h4>Relations</h4>
                            <ul><template x-for="link in details[selected].links" :key="link.id"><li x-text="link.note ? link.text + ', ' + link.note : link.text"></li></template></ul>
                            <template x-if="details[selected].url"><a class="cdn-topology-open" :href="details[selected].url">Open the edge page</a></template>
                        </div>
                    </template>
                </aside>
            </div>
            <p class="cdn-topology-changed" x-show="changed" x-cloak role="status">The platform changed since this map was drawn. <a href="{{ url()->current() }}" wire:navigate>Reload the map</a></p>
            <ul class="cdn-topology-legend" aria-label="Line states">
                @foreach ($activityWords as $activity => $word)
                    <li><span class="cdn-topology-key" data-activity="{{ $activity }}" aria-hidden="true"></span>{{ $word }}</li>
                @endforeach
            </ul>
            <div class="cdn-topology-kinds">
                @foreach (collect($layout['links'])->pluck('kind')->unique()->sort() as $kind)
                    <label><input type="checkbox" value="{{ $kind }}" @checked(! in_array($kind, $hiddenKinds, true)) x-on:change="hideKind($event)"> {{ $kindWords[$kind] }}</label>
                @endforeach
            </div>
            @if ($layout['counted'] > 0 || $map['truncated'])
                <p class="cdn-topology-note">Nodes over the map's bound are grouped into counted boxes. @if ($map['truncated'])The platform has more than {{ \App\Support\TopologyGraph::MAX_EDGES }} PoPs; the first {{ \App\Support\TopologyGraph::MAX_EDGES }} by name are drawn. @endif Use the Edges page for the full list.</p>
            @endif
        </section>
    @endif
</x-filament-panels::page>
