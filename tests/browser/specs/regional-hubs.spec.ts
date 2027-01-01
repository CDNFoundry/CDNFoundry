import { expect, test, type Page } from '@playwright/test';
import { adminPassword, column, expectAccessible, openTab, settle, signIn } from './helpers';

// A row starts with the edge's own name, so a row that only mentions another host in its Reads from cell does not match.
// Where the list shows one card per row, the name of the column comes before the name of the edge.
const rowOf = (page: Page, name: string) => page.getByRole('row').filter({ hasText: new RegExp(`^[A-Za-z\\s]*?${name}\\b`) });

// Relative times such as "13 seconds ago" change with the run time, so the pictures mask them.
const volatile = (page: Page) => [page.getByText(/\d+ (seconds?|minutes?) ago/)];

// Hubs sit in the Edges list next to the PoPs. The seed has a current hub with one reader and a hub that is behind
// the newest segment and has no reader while its region has PoPs.

test('the Edges list marks hubs, filters by kind, and says where each edge reads from', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await settle(page);

    const hub = rowOf(page, 'hub-singapore-a');
    await expect(hub.getByTestId('edge-kind-hub').getByText('Hub', { exact: true })).toBeVisible();
    const reader = rowOf(page, 'edge-singapore-a');
    await expect(reader.getByTestId('edge-kind-pop').getByText('PoP', { exact: true })).toBeVisible();
    await expect(reader.getByTestId('edge-reads-from')).toContainText('hub-singapore-a');
    await expect(rowOf(page, 'edge-singapore-b').getByTestId('edge-reads-from')).toContainText('Control');
    await expect(rowOf(page, 'edge-frankfurt-a').getByTestId('edge-reads-from')).toContainText('Not reported');
    await expect(column(page, /Reads from/)).toBeVisible();
    await expectAccessible(page);
    await page.mouse.move(0, 0);
    await page.mouse.move(0, 0);
    await expect(page).toHaveScreenshot('edges-with-hubs.png', { fullPage: true, mask: volatile(page) });

    await page.getByRole('button', { name: 'Filter', exact: true }).click();
    await page.locator('[id="tableFiltersForm.kind.value"]').selectOption('hub');
    await page.getByRole('button', { name: 'Apply filters' }).click();
    await settle(page);
    await expect(rowOf(page, 'hub-frankfurt-a')).toBeVisible();
    await expect(rowOf(page, 'hub-singapore-a')).toBeVisible();
    await expect(rowOf(page, 'edge-singapore-a')).toHaveCount(0);
});

test('a hub page shows its report and the edges that read from it', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await rowOf(page, 'hub-singapore-a').getByRole('link').first().click();
    await settle(page);

    const report = page.getByTestId('hub-report');
    await expect(report.getByText('Verified sequence')).toBeVisible();
    await expect(report.getByText('Newest published segment')).toBeVisible();
    await expect(report.getByText('700.0 MiB')).toBeVisible();
    await expect(page.getByTestId('hub-attention')).toHaveCount(0);
    await expect(page.getByRole('tab', { name: /^Cells/ })).toHaveCount(0);
    await expect(page.getByRole('tab', { name: /Edges reading from this hub/ })).toBeVisible();
    await expectAccessible(page);
    await page.mouse.move(0, 0);
    await page.mouse.move(0, 0);
    await expect(page).toHaveScreenshot('hub-page.png', { fullPage: true, mask: volatile(page) });

    await openTab(page.getByRole('tab', { name: /Edges reading from this hub/ }));
    await settle(page);
    await expect(rowOf(page, 'edge-singapore-a')).toBeVisible();
    await expect(rowOf(page, 'edge-singapore-b')).toHaveCount(0);
    await expectAccessible(page);
});

test('a hub that is behind and has no reader says so under Needs attention', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await rowOf(page, 'hub-frankfurt-a').getByRole('link').first().click();
    await settle(page);

    const attention = page.getByTestId('hub-attention');
    await expect(attention.getByText('Needs attention')).toBeVisible();
    await expect(attention.getByTestId('hub-attention-item')).toHaveCount(2);
    await expect(attention.getByText('Hub is behind the change log')).toBeVisible();
    await expect(attention.getByText('No edge reads from this hub')).toBeVisible();
    await expectAccessible(page);
    await page.mouse.move(0, 0);
    await page.mouse.move(0, 0);
    await expect(page).toHaveScreenshot('hub-page-needs-attention.png', { fullPage: true, mask: volatile(page) });

    await openTab(page.getByRole('tab', { name: /Edges reading from this hub/ }));
    await settle(page);
    await expect(page.getByText('No edge reads from this hub').nth(1)).toBeVisible();
});

test('a PoP page says which log sequence it serves and how far behind that is', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/edges');
    await rowOf(page, 'edge-singapore-a').getByRole('link').first().click();
    await settle(page);

    await expect(page.getByText('Served log sequence')).toBeVisible();
    await expect(page.getByText('118', { exact: true })).toBeVisible();
    await expect(page.getByText('Behind the log')).toBeVisible();
    await expect(page.getByText('2 entries', { exact: true })).toBeVisible();
    await expectAccessible(page);
});
