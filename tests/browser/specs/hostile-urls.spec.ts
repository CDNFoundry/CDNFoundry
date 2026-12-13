import { expect, test, type Page } from '@playwright/test';
import { adminPassword, settle, signIn, userPassword } from './helpers';

// A hand-edited or stale link never breaks a screen: broken table state, filters, tabs, and IDs in the query string or
// path answer with the screen (ignoring what it cannot use), a 403, or a 404, never a server error.
const queries = [
    '?tableSortColumn=nonexistent&tableSortDirection=sideways', '?tableSearch=%00%27%22%3Cscript%3E', '?tableSearch=' + 'x'.repeat(5000),
    '?filters[status][values][]=%7B%7D&filters[unknown][x]=1', '?filters=notanarray', '?tableFilters[type][value][0][1]=1',
    '?page=-3', '?page=99999999999', '?tableRecordsPerPage=-1', '?tableRecordsPerPage=all', '?relation=999&activeTab=..%2F..',
    '?activeRelationManager=-1', '?tab=%F0%9F%92%A5', '?from=notadate&to=yesterday&window=-1', '?domain=abc&domain_id[]=1',
];
const adminScreens = [
    '/admin', '/admin/telemetry', '/admin/logs', '/admin/operations', '/admin/audit-logs', '/admin/users', '/admin/domains',
    '/admin/edges', '/admin/edge-pools', '/admin/dns-clusters', '/admin/platform-settings', '/admin/tokens', '/admin/domains/1',
];
const appScreens = ['/app', '/app/domains', '/app/analytics', '/app/logs', '/app/tokens', '/app/domains/1'];
const brokenPaths = [
    '/admin/domains/abc', '/admin/domains/-1', '/admin/domains/99999999999999999999', '/admin/edges/not-a-uuid', '/admin/users/%00',
    '/admin/edge-pools/1e9/edit', '/app/domains/abc', '/app/domains/99999999999999999999', '/app/domains/%27%20or%201%3D1',
];

async function expectNoServerError(page: Page, path: string): Promise<void> {
    const response = await page.goto(path);
    expect(response?.status(), path).toBeLessThan(500);
    await expect(page.locator('body'), path).not.toContainText(/Server Error|Internal Server Error|Whoops/);
}

for (const [panel, email, password, screens] of [
    ['admin', 'admin@browser.test', adminPassword, adminScreens],
    ['app', 'user@browser.test', userPassword, appScreens],
] as const) {
    test(`${panel} screens survive broken query strings`, async ({ page }) => {
        test.setTimeout(600_000);
        await signIn(page, panel, email, password);
        for (const screen of screens) {
            for (const query of queries) {
                await expectNoServerError(page, screen + query);
            }
        }
        await page.goto(screens[0]);
        await settle(page);
    });
}

test('broken record IDs answer not found, never a server error', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    for (const path of brokenPaths.filter((path) => path.startsWith('/admin'))) {
        await expectNoServerError(page, path);
    }
    await page.context().clearCookies();
    await signIn(page, 'app', 'user@browser.test', userPassword);
    for (const path of brokenPaths.filter((path) => path.startsWith('/app'))) {
        await expectNoServerError(page, path);
    }
});
