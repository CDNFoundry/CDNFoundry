import { execFileSync } from 'node:child_process';
import { expect, test } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

// The administrator Topology page with 200 edges: it renders in time, stays within its drawing bound and still zooms.
// The edges exist only while this file runs, so no other screen's counts or snapshots change. No snapshot is taken.

const EDGES = 200;
const RENDER_LIMIT_MS = 1000;
// An odd number: the median is one of the loads. One slow load of a busy machine does not decide.
const LOADS = 5;

const run = (php: string): void => {
    const output = execFileSync('docker', ['exec', '-e', 'HOME=/tmp', process.env.CDNF_BROWSER_CONTAINER ?? 'cdnfoundry-browser-app', 'php', 'artisan', 'tinker', `--execute=${php} echo 'seeded';`], { encoding: 'utf8', timeout: 120_000 });
    // Tinker reports an exception as text, so the last statement is the proof that every one before it ran.
    expect(output).toContain('seeded');
};

// Plain inserts: no heartbeat, placement or change log work runs for edges that only the map reads.
const create = `
$db = Illuminate\\Support\\Facades\\DB::class;
$pool = App\\Models\\EdgePool::query()->where('kind', 'shared')->firstOrFail();
$edge = (array) $db::table('edges')->where('name', 'edge-singapore-a')->first();
$cell = (array) $db::table('edge_cells')->where('edge_id', $edge['id'])->first();
unset($cell['id']);
$edges = [];
$cells = [];
foreach (range(1, ${EDGES} - App\\Models\\Edge::query()->count()) as $i) {
    $id = (string) Illuminate\\Support\\Str::uuid();
    $edges[] = [...$edge, 'id' => $id, 'name' => sprintf('scale-pop-%03d', $i), 'region' => 'region-'.($i % 4), 'last_heartbeat_at' => $i % 17 === 0 ? now()->subDay() : now()->addYear()];
    foreach (range(1, 8) as $slot) {
        $cells[] = [...$cell, 'edge_id' => $id, 'slot' => $slot, 'name' => sprintf('cell-%02d', $slot), 'edge_pool_id' => $pool->id];
    }
}
foreach (array_chunk($edges, 20) as $chunk) { $db::table('edges')->insert($chunk); }
foreach (array_chunk($cells, 50) as $chunk) { $db::table('edge_cells')->insert($chunk); }
`;

const remove = `
$db = Illuminate\\Support\\Facades\\DB::class;
$ids = $db::table('edges')->where('name', 'like', 'scale-pop-%')->pluck('id');
$db::table('edge_cells')->whereIn('edge_id', $ids)->delete();
$db::table('edges')->whereIn('id', $ids)->delete();
`;

test.describe('topology with 200 edges', () => {
    test.beforeAll(() => {
        run(remove);
        run(create);
    });

    test.afterAll(() => run(remove));

    test('renders in time, groups what does not fit, and still zooms', async ({ page }) => {
        await signIn(page, 'admin', 'admin@browser.test', adminPassword);
        // The first load compiles the views of this disposable server; the limit is about the page after that.
        await page.goto('/admin/topology');
        await settle(page);

        const timings: number[] = [];
        for (let i = 0; i < LOADS; i++) {
            // From an empty page: a reload also counts the time the browser needs to close the previous copy of the map.
            await page.goto('about:blank');
            await page.goto('/admin/topology', { waitUntil: 'domcontentloaded' });
            await expect(page.getByTestId('topology-map')).toBeVisible();
            timings.push(await page.evaluate(() => (performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming).domContentLoadedEventEnd));
        }
        const median = [...timings].sort((a, b) => a - b)[(LOADS - 1) / 2];
        test.info().annotations.push({ type: 'render', description: `${timings.map(Math.round).join(', ')} ms, median ${Math.round(median)} ms` });
        expect(median).toBeLessThan(RENDER_LIMIT_MS);

        await settle(page);
        const nodes = page.locator('.cdn-topology-node');
        // TopologyLayout draws at most 60 nodes and adds a counted box for each full column of a region.
        expect(await nodes.count()).toBeGreaterThan(10);
        expect(await nodes.count()).toBeLessThanOrEqual(80);
        await expect(nodes.filter({ hasText: /\+\d+ more pops/ }).first()).toBeAttached();

        const svg = page.locator('.cdn-topology-view svg');
        await page.getByRole('button', { name: 'Reset view' }).click();
        const before = await svg.getAttribute('viewBox');
        await page.getByRole('button', { name: 'Zoom in' }).click();
        expect(await svg.getAttribute('viewBox')).not.toBe(before);
        await expectAccessible(page);
    });
});
