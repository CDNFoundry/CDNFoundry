import { execFileSync } from 'node:child_process';
import { expect, test } from '@playwright/test';
import { adminPassword, column, expectAccessible, openTab, settle, signIn } from './helpers';

// Two facts per edge: when the control plane last heard from it, and whether other PoPs can reach it.
test('an edge with a stale heartbeat and passing probes shows both facts', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await settle(page);

    const quiet = page.getByRole('row').filter({ hasText: 'edge-with-a-very-long-point-of-presence-name' });
    await expect(quiet.locator('.fi-badge').getByText('Serving', { exact: true })).toBeVisible();
    await expect(quiet.getByText(/days? ago/)).toBeVisible();

    const unreachable = page.getByRole('row').filter({ hasText: 'edge-frankfurt-a' });
    await expect(unreachable.getByText('Not serving')).toBeVisible();

    await expectAccessible(page);
});

test('the edge page states the serving fact next to the heartbeat', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await page.getByRole('row').filter({ hasText: 'edge-with-a-very-long-point-of-presence-name' }).getByRole('link').first().click();
    await settle(page);
    await expect(page.getByText('Control last heard')).toBeVisible();
    await expect(page.getByText('Serving', { exact: true }).first()).toBeVisible();
    await expectAccessible(page);
});

test('the cells list states whether each cell runs the pinned rule set', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await page.getByRole('row').filter({ hasText: 'edge-with-a-very-long-point-of-presence-name' }).getByRole('link').first().click();
    await settle(page);
    await openTab(page.getByRole('tab', { name: /Cells/ }));
    await settle(page);
    await expect(column(page, /Rule set/)).toBeVisible();
    // The seeded cells never reported commits, so none of them can be called pinned.
    await expect(page.getByText('Not reported', { exact: true }).first()).toBeVisible();
    await expect(page.getByText('Pinned', { exact: true })).toHaveCount(0);
    await expect(column(page, /IP lists/)).toBeVisible();
    await expect(page.getByText('aaaaaaaaaaaa', { exact: true })).toBeVisible();
    await expectAccessible(page);
    await column(page, /IP lists/).scrollIntoViewIfNeeded();
    await expect(column(page, /IP lists/)).toBeInViewport();
    await expect(page).toHaveScreenshot('cell-datasets.png', { fullPage: true });
});

test('the pools list states whether each pool runs the pinned rule set', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edge-pools');
    await settle(page);
    await expect(column(page, /Rule set/)).toBeVisible();
    // The seeded shared pool holds cells that never reported commits; the reserved pool holds none.
    await expect(page.getByRole('row').filter({ hasText: 'shared-default' }).getByText('Not reported', { exact: true })).toBeVisible();
    await expect(page.getByRole('row').filter({ hasText: 'quarantine-pool-for-suspicious-traffic' }).getByText('No cells', { exact: true }).first()).toBeVisible();
    await expect(page.getByText('Pinned', { exact: true })).toHaveCount(0);
    const shared = page.getByRole('row').filter({ hasText: 'shared-default' });
    await expect(shared.getByText('3 of 4 cells reported', { exact: true })).toBeVisible();
    await expect(shared.getByText('aaaaaaaaaaaa', { exact: true })).toBeVisible();
    await expect(shared.getByText('bbbbbbbbbbbb', { exact: true })).toBeVisible();
    await expectAccessible(page);
    await column(page, /IP lists/).scrollIntoViewIfNeeded();
    await expect(column(page, /IP lists/)).toBeInViewport();
    await expect(page).toHaveScreenshot('pool-datasets.png', { fullPage: true });
});


test('a cell without a dataset report is visibly unknown', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await page.getByRole('row').filter({ hasText: 'edge-frankfurt-a' }).getByRole('link').first().click();
    await settle(page);
    await openTab(page.getByRole('tab', { name: /Cells/ }));
    await settle(page);
    const row = page.getByRole('row').filter({ hasText: 'cell-01' });
    await expect(column(page, /IP lists/)).toBeVisible();
    await expect(row.getByTestId('cell-ip-list-version')).toContainText('Not reported');
    await expectAccessible(page);
    await column(page, /IP lists/).scrollIntoViewIfNeeded();
    await expect(column(page, /IP lists/)).toBeInViewport();
    await expect(page).toHaveScreenshot('unreported-cell-datasets.png', { fullPage: true });
});

test('the edges list names the identity authority of each host while it is being replaced', async ({ page }) => {
    const replacement = (step: 'on' | 'off'): void => {
        const output = execFileSync('docker', ['exec', '-e', 'HOME=/tmp', '-e', `STEP=${step}`, process.env.CDNF_BROWSER_CONTAINER ?? 'cdnfoundry-browser-app',
            'php', 'artisan', 'tinker', "--execute=require '/tests/browser/identity-authorities.php'; echo 'changed';"], { encoding: 'utf8', timeout: 120_000 });
        expect(output).toContain('changed');
    };
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await settle(page);
    await expect(column(page, /Identity authority/)).toHaveCount(0);
    replacement('on');
    try {
        await page.goto('/admin/edges');
        await settle(page);
        await expect(page.getByTestId('edge-identity-authority-edge-frankfurt-a')).toContainText('New');
        await expect(page.getByTestId('edge-identity-authority-edge-with-a-very-long-point-of-presence-name')).toContainText('Old');
        await expect(page.getByTestId('edge-identity-authority-edge-singapore-a')).toContainText('Not enrolled');
        await column(page, /Identity authority/).scrollIntoViewIfNeeded();
        await expectAccessible(page);
        await expect(page).toHaveScreenshot('edge-identity-authority.png', { fullPage: true });
    } finally {
        replacement('off');
    }
    await page.goto('/admin/edges');
    await settle(page);
    await expect(column(page, /Identity authority/)).toHaveCount(0);
});
