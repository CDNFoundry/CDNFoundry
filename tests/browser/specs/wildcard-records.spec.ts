import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn, userPassword } from './helpers';

// Wildcard records are off by default, so the run turns the setting on and off again, which keeps the
// record form of every other spec unchanged.

test.describe.configure({ mode: 'serial' });

async function setWildcards(page: Page, on: boolean): Promise<void> {
    await page.context().clearCookies();
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/platform-settings#settings-dns_records');
    await settle(page);
    const enabled = page.getByRole('switch', { name: /Wildcard records/ });
    if ((await enabled.getAttribute('aria-checked')) !== String(on)) {
        await enabled.click();
        await page.getByTestId('settings-save-button').click();
        await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
    }
    await page.context().clearCookies();
}

async function openRecordForm(page: Page, name: string): Promise<void> {
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto('/app/domains');
    await settle(page);
    await page.getByPlaceholder('Search domains', { exact: true }).fill('alpha-browser.example');
    await settle(page);
    await page.getByRole('link', { name: 'alpha-browser.example', exact: true }).click();
    await settle(page);
    await page.getByRole('tab', { name: /^DNS records/ }).click();
    await settle(page);
    await page.getByRole('button', { name: 'Add record' }).first().click();
    const field = page.locator('.fi-modal-window:visible').getByRole('textbox', { name: /^Name/ });
    await field.fill(name);
    await field.blur();
    await settle(page);
}

test.afterAll(async ({ browser }) => {
    const page = await browser.newPage();
    await setWildcards(page, false);
    await page.close();
});

test('the record form says wildcard records are off', async ({ page }) => {
    await setWildcards(page, false);
    await openRecordForm(page, '*');
    await expect(page.locator('.fi-modal-window:visible')).toContainText('Wildcard records are turned off.');
});

test('an administrator turns wildcard records on in Platform settings', async ({ page }) => {
    await setWildcards(page, true);
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/platform-settings#settings-dns_records');
    await settle(page);
    await expect(page.getByRole('switch', { name: /Wildcard records/ })).toHaveAttribute('aria-checked', 'true');
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-settings-wildcard-records.png', { fullPage: true });
});

test('a proxied wildcard states how far it reaches and what it sends the origin', async ({ page }) => {
    await setWildcards(page, true);
    await openRecordForm(page, '*.shop');
    const sheet = page.locator('.fi-modal-window:visible');
    await expect(sheet).toContainText('A wildcard answers every name below this point that has no record of its own.');
    await sheet.getByLabel(/^Mode/).selectOption('proxied');
    await settle(page);
    await expect(sheet).toContainText('Proxied: serves one label, such as name.shop.alpha-browser.example, not a.name.shop.alpha-browser.example.');
    await expect(sheet.getByRole('textbox', { name: /^Host header/ })).toHaveValue('*.shop.alpha-browser.example');
    await expect(sheet).toContainText('*.shop.alpha-browser.example sends the name the visitor asked for.');
    await expectAccessible(page, '.fi-modal-window');
    await expect(sheet).toHaveScreenshot('app-wildcard-proxied-record.png');
});
