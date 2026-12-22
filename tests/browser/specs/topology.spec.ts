import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn, userPassword } from './helpers';

// The administrator Topology page: the control plane, DNS clusters, hubs, PoPs, and telemetry drawn from the bounded graph.
// The seed's heartbeats age during a long run, so a test never depends on a PoP still being fresh: it checks that the PoPs
// seeded as silent for days are failed.

// The whole map must be on screen before the mouse is moved to a point of it: a point outside the window reaches nothing.
const mapBox = async (page: Page) => {
    const view = page.locator('.cdn-topology-view');
    await view.evaluate((el) => el.scrollIntoView({ block: 'end', behavior: 'instant' }));
    return (await view.boundingBox())!;
};

test.describe('topology', () => {
    test.beforeEach(async ({ page }) => {
        await signIn(page, 'admin', 'admin@browser.test', adminPassword);
        await page.goto('/admin/topology');
        await settle(page);
    });

    test('draws every kind of node with its health as a word, and is accessible', async ({ page }) => {
        const map = page.getByTestId('topology-map');
        await expect(map).toBeVisible();
        await expect(map.getByRole('button', { name: /^Control plane, control, / })).toBeVisible();
        await expect(map.getByRole('button', { name: /^hub-singapore-a, hub, / })).toBeVisible();
        await expect(map.getByRole('button', { name: /^edge-singapore-a, edge, / })).toBeVisible();
        await expect(map.getByRole('button', { name: /^ClickHouse, telemetry, / })).toBeVisible();
        // Seeded 2 days stale: failed, in words, whatever the clock says.
        await expect(map.getByRole('button', { name: /^edge-frankfurt-a, edge, Failed/ })).toBeVisible();
        await expect(page.getByRole('list', { name: 'Line states' })).toContainText('Stale');
        await expectAccessible(page);
        // Tall enough for the whole map, so the sticky top bar does not cover a part of it.
        await page.setViewportSize({ width: page.viewportSize()!.width, height: 1200 });
        await expect(map).toHaveScreenshot('topology-map.png', { mask: [page.locator('.cdn-topology-side')] });
    });

    test('no line moves, and every state is named', async ({ page }) => {
        const rows = await page.locator('.cdn-topology-link').evaluateAll((links) =>
            links.map((link) => getComputedStyle(link).animationName),
        );
        expect(rows.length).toBeGreaterThan(0);
        expect(new Set(rows)).toEqual(new Set(['none']));
        const failed = page.locator('.cdn-topology-link[data-activity="failed"]').first();
        await expect(failed).toHaveCount(1);
        await expect(failed.locator('title')).toHaveText(/Failed/);
        // The seeded PoP that reads from a hub has its own line, labelled with its relation.
        await expect(page.locator('.cdn-topology-link[data-kind="changelog"] title').first()).toHaveText(/Reads the change log from its hub: edge-singapore-a to hub-singapore-a/);
    });

    test('zoom, pan, full screen, and details work with the mouse', async ({ page }) => {
        const svg = page.locator('.cdn-topology-view svg');
        const box = async () => (await svg.getAttribute('viewBox'))!.split(' ').map(Number);
        // A phone starts zoomed in, so the view is reset first and compared with itself.
        await page.getByRole('button', { name: 'Reset view' }).click();
        const first = await box();
        await page.getByRole('button', { name: 'Zoom in' }).click();
        expect((await box())[2]).toBeLessThan(first[2]);
        await page.getByRole('button', { name: 'Reset view' }).click();
        expect(await box()).toEqual(first);
        await page.getByRole('button', { name: 'Zoom in' }).click();
        const at = await mapBox(page);
        const zoomed = await box();
        await page.mouse.move(at.x + 20, at.y + at.height - 20);
        await page.mouse.down();
        await page.mouse.move(at.x + 120, at.y + at.height - 60);
        await page.mouse.up();
        const panned = await box();
        expect(panned[0]).not.toBe(zoomed[0]);
        expect(panned[2]).toBe(zoomed[2]);
        await page.getByRole('button', { name: 'Reset view' }).click();
        await page.getByRole('button', { name: 'Full screen' }).click();
        await expect(page.getByTestId('topology-map')).toHaveClass(/is-full/);
        await page.keyboard.press('Escape');
        await expect(page.getByTestId('topology-map')).not.toHaveClass(/is-full/);
        const pop = page.locator('.cdn-topology-node[data-node^="edge:"]').filter({ hasText: 'edge-singapore-a' });
        // Focus brings a node below the visible part of the map into view.
        await pop.focus();
        await pop.click();
        const side = page.locator('.cdn-topology-side');
        await expect(side.getByRole('heading', { name: 'edge-singapore-a' })).toBeVisible();
        await expect(side).toContainText('Health');
        await expect(side).toContainText('Cells');
        await expect(side.getByRole('link', { name: 'Open the edge page' })).toHaveAttribute('href', /\/admin\/edges\//);
        await expect(side).toContainText('Reads the change log from its hub: hub-singapore-a');
    });

    test('works from the keyboard', async ({ page }) => {
        const svg = page.locator('.cdn-topology-view svg');
        await page.getByRole('button', { name: 'Reset view' }).click();
        const start = await svg.getAttribute('viewBox');
        await page.locator('.cdn-topology-view').focus();
        await page.keyboard.press('+');
        expect(await svg.getAttribute('viewBox')).not.toBe(start);
        await page.keyboard.press('ArrowRight');
        await page.keyboard.press('0');
        expect(await svg.getAttribute('viewBox')).toBe(start);
        await page.keyboard.press('f');
        await expect(page.getByTestId('topology-map')).toHaveClass(/is-full/);
        await page.keyboard.press('Escape');
        await page.locator('.cdn-topology-node[data-node^="edge:"]').filter({ hasText: 'hub-singapore-a' }).focus();
        await page.keyboard.press('Enter');
        await expect(page.locator('.cdn-topology-side h3')).toHaveText('hub-singapore-a');
        await page.keyboard.press('Escape');
        await expect(page.locator('.cdn-topology-side h3')).toHaveCount(0);
    });

    test('a selected node can be unselected again', async ({ page }) => {
        await page.getByRole('button', { name: 'Reset view' }).click();
        const node = page.locator('.cdn-topology-node').filter({ hasText: 'Control plane' });
        const side = page.locator('.cdn-topology-side');
        const open = async () => {
            await node.click();
            await expect(side).toBeVisible();
            await expect(node).toHaveClass(/is-selected/);
        };
        const closed = async () => {
            await expect(side).toBeHidden();
            await expect(page.locator('.cdn-topology-node.is-selected')).toHaveCount(0);
        };
        await open();
        await node.click();
        await closed();

        await open();
        await expectAccessible(page);
        await side.getByRole('button', { name: 'Close details' }).click();
        await closed();

        await open();
        await side.getByRole('button', { name: 'Close details' }).press('Enter');
        await closed();
        await expect(node).toBeFocused();

        await open();
        const at = await mapBox(page);
        await page.mouse.move(at.x + 4, at.y + at.height - 4);
        await page.mouse.down();
        await page.mouse.move(at.x + 60, at.y + at.height - 30);
        await page.mouse.up();
        await expect(side, 'a drag keeps the details open').toBeVisible();
        await page.mouse.click(at.x + 4, at.y + at.height - 4);
        await closed();
    });

    test('a tab that stayed open across an update runs the script of the page it shows', async ({ page }) => {
        // What an older release left in the tab: a map without a way to close the details.
        await page.evaluate(() => {
            const current = (window as any).cdnfTopologyMap;
            (window as any).cdnfTopologyMap = (config: unknown) => ({ ...current(config), deselect: undefined });
            (window as any).Livewire.navigate('/admin/edges');
        });
        await page.waitForURL(/\/admin\/edges/);
        await page.evaluate(() => (window as any).Livewire.navigate('/admin/topology'));
        await page.waitForURL(/\/admin\/topology/);
        await settle(page);
        await page.getByRole('button', { name: 'Reset view' }).click();
        await page.locator('.cdn-topology-node').filter({ hasText: 'Control plane' }).click();
        const side = page.locator('.cdn-topology-side');
        await expect(side).toBeVisible();
        await side.getByRole('button', { name: 'Close details' }).click();
        await expect(side).toBeHidden();
    });

    test('the telemetry row shows the path of events and what Prometheus measured', async ({ page }) => {
        const map = page.getByTestId('topology-map');
        await expect(map.locator('.cdn-topology-volume')).toHaveText('1.2K events/min');
        await expect(page.locator('.cdn-topology-link[data-kind="telemetry"][data-activity="live"]')).toHaveCount(2);
        await expect(page.locator('.cdn-topology-link[data-kind="metrics"][data-activity="live"]')).toHaveCount(3);
        await page.getByRole('button', { name: 'Reset view' }).click();
        await page.locator('.cdn-topology-node').filter({ hasText: 'ClickHouse' }).click();
        await expect(page.locator('.cdn-topology-side')).toContainText('Telemetry events: Vector, 1.2K events/min');
        await page.keyboard.press('Escape');
        await page.getByLabel('Telemetry events').uncheck();
        await expect(map.locator('.cdn-topology-volume')).toBeHidden();
    });

    test('a kind of line can be hidden', async ({ page }) => {
        const shown = (kind: string) => page.locator(`.cdn-topology-link[data-kind="${kind}"]`).evaluateAll((links) => links.filter((link) => getComputedStyle(link).display !== 'none').length);
        // One heartbeat line per PoP would cover the map, so that kind starts hidden.
        expect(await shown('heartbeat')).toBe(0);
        expect(await shown('telemetry')).toBe(2);
        await page.getByLabel('Heartbeat to control').check();
        expect(await shown('heartbeat')).toBeGreaterThan(1);
        await page.getByLabel('Heartbeat to control').uncheck();
        expect(await shown('heartbeat')).toBe(0);
        // The selected node shows its own lines.
        await page.getByRole('button', { name: 'Reset view' }).click();
        const hub = page.locator('.cdn-topology-node').filter({ hasText: 'hub-singapore-a' });
        await hub.focus();
        await hub.click();
        expect(await shown('heartbeat')).toBe(1);
    });

    test('dragging pans from anywhere, selects no text, and opens nothing', async ({ page }) => {
        await page.getByRole('button', { name: 'Reset view' }).click();
        const svg = page.locator('.cdn-topology-view svg');
        const before = await svg.getAttribute('viewBox');
        const at = (await page.locator('.cdn-topology-node').filter({ hasText: 'Control plane' }).boundingBox())!;
        await page.mouse.move(at.x + at.width / 2, at.y + at.height / 2);
        await page.mouse.down();
        await page.mouse.move(at.x + at.width / 2 + 60, at.y + at.height / 2 + 40, { steps: 5 });
        await page.mouse.up();
        expect(await svg.getAttribute('viewBox')).not.toBe(before);
        await expect(page.locator('.cdn-topology-side')).toBeHidden();
        expect(await page.evaluate(() => getSelection()!.toString())).toBe('');
    });

    test('the page is in the Infrastructure group', async ({ page, isMobile }) => {
        test.skip(isMobile === true || page.viewportSize()!.width < 1024, 'the sidebar is a drawer on narrow screens');
        await expect(page.locator('.fi-sidebar-nav').getByRole('button', { name: 'Infrastructure' })).toHaveAttribute('aria-expanded', 'true');
        await expect(page.locator('.fi-sidebar-nav').getByRole('link', { name: 'Topology' })).toBeVisible();
    });
});

test('a domain user cannot open the page', async ({ page }) => {
    await signIn(page, 'app', 'user@browser.test', userPassword);
    const response = await page.goto('/admin/topology');
    expect(response?.status()).toBeGreaterThanOrEqual(300);
    await expect(page.getByTestId('topology-map')).toHaveCount(0);
});
