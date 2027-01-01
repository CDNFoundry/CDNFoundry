import { expect, test } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

// The Proxy defaults sheet: the diagnostic headers choice has a tooltip, three named options, and the sheet stays accessible.

test('the proxy defaults sheet offers the diagnostic headers choice with a tooltip', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/domains/1');
    await settle(page);
    await page.getByTestId('overview-action-proxy-defaults').first().click();
    const sheet = page.locator('.fi-modal-window:visible');
    await expect(sheet.getByText('Diagnostic headers').first()).toBeVisible();
    await expect(sheet.getByRole('combobox', { name: /^Diagnostic headers/ })).toContainText('Inherit the platform default');
    expect(await sheet.locator('[x-tooltip]').count()).toBeGreaterThanOrEqual(1);
    await sheet.getByRole('combobox', { name: /^Diagnostic headers/ }).click();
    await expect(page.getByRole('option', { name: 'On', exact: true })).toBeVisible();
    await expect(page.getByRole('option', { name: 'Off', exact: true })).toBeVisible();
    await page.keyboard.press('Escape');
    await expectAccessible(page);
});

test('the language of the error pages is chosen in the proxy defaults sheet and kept', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/domains/1');
    await settle(page);
    const sheet = page.locator('.fi-modal-window:visible');
    const language = sheet.getByRole('combobox', { name: /^Language of error pages/ });
    const choose = async (from: string, to: string) => {
        await page.getByTestId('overview-action-proxy-defaults').first().click();
        await expect(language).toContainText(from);
        await language.click();
        await page.getByRole('option', { name: to, exact: true }).click();
        await sheet.getByRole('button', { name: 'Save', exact: true }).click();
        await expect(sheet).toHaveCount(0);
        await settle(page);
    };
    await choose('Inherit the platform default', "Language of the visitor's country");
    await choose("Language of the visitor's country", 'Inherit the platform default');
});

test('HSTS starts with its shortest step and says why a longer one is refused', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/domains/1');
    await settle(page);
    await page.getByTestId('overview-action-proxy-defaults').first().click();
    const sheet = page.locator('.fi-modal-window:visible');
    const hsts = sheet.getByRole('combobox', { name: /^HTTPS only \(HSTS\)/ });
    const subdomains = sheet.getByRole('switch', { name: 'Include every subdomain' });
    await expect(hsts).toContainText('Off');
    await expect(subdomains).toHaveCount(0);

    const redirect = sheet.getByRole('switch', { name: /redirect/i });
    if (await redirect.getAttribute('aria-checked') !== 'true') await redirect.click();
    await hsts.click();
    await page.getByRole('option', { name: '1 year', exact: true }).click();
    await expect(subdomains).toBeVisible();
    await sheet.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(sheet.getByText('Choose 5 minutes (test) first.')).toBeVisible();
    await expectAccessible(page);
});
