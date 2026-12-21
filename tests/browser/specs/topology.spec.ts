import { expect, test } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn, userPassword } from './helpers';

// The administrator Topology page: the control plane, DNS clusters, hubs, PoPs, and telemetry drawn from the bounded graph.
// The seed's heartbeats age during a long run, so a test never depends on a PoP still being fresh: it checks that a line
// moves exactly when its activity is "live", and that the PoPs seeded as silent for days are failed.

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
        await expect(map).toHaveScreenshot('topology-map.png', { mask: [page.locator('.cdn-topology-side')] });
    });

    test('only current lines move, and a failed line never does', async ({ page }) => {
        const rows = await page.locator('.cdn-topology-link').evaluateAll((links) =>
            links.map((link) => ({ activity: (link as SVGElement).dataset.activity, animated: getComputedStyle(link).animationName !== 'none' })),
        );
        expect(rows.length).toBeGreaterThan(0);
        for (const row of rows) expect(row.animated, `a ${row.activity} line`).toBe(row.activity === 'live');
        const failed = page.locator('.cdn-topology-link[data-activity="failed"]').first();
        await expect(failed).toHaveCount(1);
        await expect(failed.locator('title')).toHaveText(/Failed/);
        // The seeded PoP that reads from a hub has its own line, labelled with its relation.
        await expect(page.locator('.cdn-topology-link[data-kind="changelog"] title').first()).toHaveText(/Reads the change log from its hub: edge-singapore-a to hub-singapore-a/);
    });

    test('under reduced motion nothing moves and every state keeps its name', async ({ page }) => {
        await page.emulateMedia({ reducedMotion: 'reduce' });
        await page.goto('/admin/topology');
        await settle(page);
        const moving = await page.locator('.cdn-topology-link').evaluateAll((links) => links.filter((l) => getComputedStyle(l).animationName !== 'none').length);
        expect(moving).toBe(0);
        await expect(page.locator('.cdn-topology-link[data-activity="failed"] title').first()).toHaveText(/Failed/);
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
        const view = page.locator('.cdn-topology-view');
        const at = await view.boundingBox();
        const zoomed = await box();
        await page.mouse.move(at!.x + 20, at!.y + at!.height - 20);
        await page.mouse.down();
        await page.mouse.move(at!.x + 120, at!.y + at!.height - 60);
        await page.mouse.up();
        const panned = await box();
        expect(panned[0]).not.toBe(zoomed[0]);
        expect(panned[2]).toBe(zoomed[2]);
        await page.getByRole('button', { name: 'Reset view' }).click();
        await page.getByRole('button', { name: 'Full screen' }).click();
        await expect(page.getByTestId('topology-map')).toHaveClass(/is-full/);
        await page.keyboard.press('Escape');
        await expect(page.getByTestId('topology-map')).not.toHaveClass(/is-full/);
        await page.locator('.cdn-topology-node[data-node^="edge:"]').filter({ hasText: 'edge-singapore-a' }).click();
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

    test('a kind of line can be hidden', async ({ page }) => {
        await page.getByLabel('Heartbeat to control').uncheck();
        await expect(page.locator('.cdn-topology-link[data-kind="heartbeat"]').first()).toBeHidden();
        await expect(page.locator('.cdn-topology-link[data-kind="telemetry"]').first()).toBeVisible();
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
