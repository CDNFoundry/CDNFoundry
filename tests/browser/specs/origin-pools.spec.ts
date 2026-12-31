import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn, userPassword } from './helpers';

// Origin load balancing: the platform switch, the pools tab of a domain, and the choice of pools on a proxied record.

async function offerPools(page: Page, on: boolean): Promise<void> {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/platform-settings#settings-load_balancing');
    await settle(page);
    const offer = page.getByRole('switch', { name: /Offer origin pools \(LB\)/ });
    if (await offer.getAttribute('aria-checked') !== String(on)) {
        await offer.click();
        await page.getByTestId('settings-save-button').click();
        await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
    }
    await page.context().clearCookies();
}

/** Opens a tab and scrolls to its list. A list loads when it scrolls into view, and on a phone it is below the fold. */
async function openTab(page: Page, name: RegExp): Promise<void> {
    const tab = page.getByRole('tab', { name });
    await tab.click();
    await expect(tab).toHaveAttribute('aria-selected', 'true');
    await page.getByRole('tabpanel', { name }).scrollIntoViewIfNeeded();
    await settle(page);
    await page.getByRole('tabpanel', { name }).scrollIntoViewIfNeeded();
}

/** The seeded domain with proxied records. */
async function openProxiedDomain(page: Page, tab: RegExp): Promise<void> {
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto('/app/domains');
    await settle(page);
    await page.getByPlaceholder('Search domains', { exact: true }).fill('tenant-30.example.net');
    await settle(page);
    await page.getByRole('link', { name: 'tenant-30.example.net', exact: true }).click();
    await settle(page);
    await openTab(page, tab);
}

test.describe.configure({ mode: 'serial' });

test.beforeAll(async ({ browser }) => {
    const page = await browser.newPage();
    await offerPools(page, true);
    await page.close();
});

test.afterAll(async ({ browser }) => {
    const page = await browser.newPage();
    await offerPools(page, false);
    await page.close();
});

test('a pool is added with weighted origins, chosen on a record, and removed again', async ({ page }) => {
    test.setTimeout(120_000);
    await openProxiedDomain(page, /^Origin pools \(LB\)(?: [0-9]+)?$/);
    await expectAccessible(page);
    await page.getByRole('button', { name: 'Add pool' }).click();
    const sheet = page.locator('.fi-modal-window:visible');
    await sheet.getByRole('textbox', { name: /^Name/ }).fill('singapore');
    await sheet.getByRole('textbox', { name: /^Address or hostname/ }).fill('127.0.0.1');
    await sheet.getByRole('textbox', { name: /^Host header/ }).fill('www.example.com');
    await sheet.getByRole('button', { name: 'Add pool' }).click();
    await settle(page);
    await expect(sheet).toContainText('Origin 1: The origin address is blocked by the destination-safety policy.');
    await sheet.getByRole('textbox', { name: /^Address or hostname/ }).fill('8.8.8.8');
    // The same scroll position each time: the form is longer than the sheet.
    await sheet.getByRole('textbox', { name: /^Name/ }).evaluate((field) => field.scrollIntoView({ block: 'center', behavior: 'instant' }));
    await expect(sheet).toHaveScreenshot('origin-pool-form.png');
    await expectAccessible(page);
    await sheet.getByRole('button', { name: 'Add pool' }).click();
    await settle(page);
    const row = page.locator('table tbody tr').filter({ hasText: 'singapore' });
    await expect(row).toContainText('8.8.8.8 × 1');
    await expect(row).toContainText('No records');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);

    await openTab(page, /^DNS/);
    const record = page.locator('table tbody tr').filter({ hasText: 'Proxied' }).first();
    await record.getByRole('button', { name: 'Load balancing' }).click();
    const choice = page.locator('.fi-modal-window:visible');
    await choice.getByRole('combobox', { name: /^Default pool/ }).selectOption({ label: 'singapore' });
    await settle(page);
    await expectAccessible(page);
    await choice.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText('Load balancing saved', { exact: true })).toBeVisible();

    await record.getByRole('button', { name: 'Load balancing' }).click();
    await choice.getByRole('combobox', { name: /^Default pool/ }).selectOption('');
    await settle(page);
    await choice.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText('The record uses its own origin', { exact: true })).toBeVisible();

    await openTab(page, /^Origin pools/);
    await row.getByRole('button', { name: 'Delete' }).click();
    await page.locator('.fi-modal-window:visible').getByRole('button', { name: 'Delete' }).click();
    await settle(page);
    await expect(row).toHaveCount(0);
});
