import { expect, test, type Page } from '@playwright/test';
import { expectAccessible, openTab, settle, signIn, userPassword } from './helpers';

async function openRecords(page: Page): Promise<void> {
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto('/app/domains');
    await settle(page);
    await page.getByPlaceholder('Search domains', { exact: true }).fill('tenant-30.example.net');
    await settle(page);
    await page.getByRole('link', { name: 'tenant-30.example.net', exact: true }).click();
    await settle(page);
    await openTab(page.getByRole('tab', { name: /DNS records/ }));
    await settle(page);
}

test('origin details show regional health, stale and missing readings without widening the page', async ({ page }) => {
    await openRecords(page);
    const row = page.locator('table tbody tr').filter({ has: page.getByText('observed', { exact: true }) });
    await row.getByText('Degraded', { exact: true }).click();
    const sheet = page.locator('.fi-modal-window:visible');
    await expect(sheet.getByRole('heading', { name: 'Origin health', exact: true })).toBeVisible();
    const groups = sheet.getByTestId('origin-health-groups-primary');
    await expect(groups.locator('thead th')).toHaveCount(3);
    await expect(groups.locator('tbody tr')).toHaveCount(4);
    await expect(groups.locator('tbody tr').nth(0)).toContainText('Healthy');
    await expect(groups.locator('tbody tr').nth(0)).toContainText('0 ms');
    await expect(groups.locator('tbody tr').nth(1)).toContainText('Unhealthy');
    await expect(groups.locator('tbody tr').nth(1)).toContainText('IPv6');
    await expect(groups.locator('tbody tr').nth(2)).toContainText('Stale');
    await expect(groups.locator('tbody tr').nth(3)).toContainText('No observation');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
    expect(await groups.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
    await expectAccessible(page);
    await sheet.getByRole('heading', { name: 'Primary origin', exact: true }).scrollIntoViewIfNeeded();
    // Each reading prints as "x minutes ago", which gains a character as the run goes on and rewraps the rows under
    // it. A mask hides those pixels but not their width, so the text itself is pinned before the shot is taken.
    await sheet.locator('time').evaluateAll((elements) => {
        for (const element of elements) {
            element.textContent = '3 minutes ago';
        }
    });
    await expect(page).toHaveScreenshot('origin-health-details.png');
    await page.keyboard.press('Escape');
    await expect(sheet).toBeHidden();
    await expect(row.getByRole('button', { name: 'Degraded', exact: true })).toBeFocused();
});

test('a failing origin shows how long it has been down and its recent down times', async ({ page }) => {
    await openRecords(page);
    const row = page.locator('table tbody tr').filter({ has: page.getByText('down', { exact: true }) });
    await row.getByText('Unhealthy', { exact: true }).click();
    const sheet = page.locator('.fi-modal-window:visible');
    const downTime = sheet.getByTestId('origin-health-down-time-primary');
    await expect(downTime).toContainText('Down for');
    await expect(downTime).toContainText(/[3-5] hours/);
    const outages = sheet.getByTestId('origin-health-outages-primary');
    await expect(outages.locator('tbody tr')).toHaveCount(2);
    await expect(outages.locator('tbody tr').nth(0)).toContainText('45 min 0 s');
    await expect(outages.locator('tbody tr').nth(1)).toContainText('2 h 0 min');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
    expect(await outages.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
    await expectAccessible(page);
    await sheet.getByRole('heading', { name: 'Primary origin', exact: true }).scrollIntoViewIfNeeded();
    await sheet.evaluate((element) => {
        for (const time of element.querySelectorAll('time')) {
            time.textContent = /ago$/.test(time.textContent ?? '') ? '5 minutes ago' : '2026-01-02 03:04';
        }
        element.querySelector('[data-testid="origin-health-down-time-primary"] dd span')!.textContent = '3 hours 12 minutes';
    });
    await expect(page).toHaveScreenshot('origin-health-down-time.png');
});

test('pending and disabled checks keep their empty evidence explicit', async ({ page }) => {
    await openRecords(page);
    for (const [record, state] of [['pending', 'Pending'], ['disabled', 'Health check disabled']]) {
        const row = page.locator('table tbody tr').filter({ has: page.getByText(record, { exact: true }) });
        await row.getByText(state, { exact: true }).click();
        const sheet = page.locator('.fi-modal-window:visible');
        await expect(sheet.getByTestId('origin-health-details')).toContainText(record === 'pending' ? 'No observation' : 'Health check is off');
        await expect(sheet.getByTestId('origin-health-groups-primary')).toHaveCount(0);
        await expectAccessible(page);
        await sheet.getByRole('button', { name: 'Close', exact: true }).last().click();
        await expect(sheet).toBeHidden();
    }
});
