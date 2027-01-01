import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

// The checks that stop one change from taking the platform down, and the way back to earlier values.

async function openAdmin(page: Page, path: string): Promise<void> {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto(path);
    await settle(page);
}

test('a new platform rule records first and enforcing it at once asks for the ruleset name', async ({ page }) => {
    await openAdmin(page, '/admin/platform-rulesets');
    await page.locator('table tbody tr').filter({ hasText: 'Known scanner paths' }).getByRole('link', { name: 'Edit' }).click();
    await settle(page);
    await page.getByRole('button', { name: 'Add rule' }).click();
    const sheet = page.locator('.fi-modal-window:visible');
    // Only an action that can stop a request has a mode, and a new rule starts by recording.
    await sheet.getByRole('combobox', { name: /^Action/ }).selectOption({ label: 'Block' });
    const mode = sheet.getByRole('combobox', { name: /^Mode/ });
    await expect(mode).toContainText('Shadow');
    await sheet.getByRole('combobox', { name: /^Field/ }).selectOption('path');
    await settle(page);
    await sheet.getByRole('textbox', { name: 'Value', exact: true }).fill('/probe');
    await sheet.getByRole('textbox', { name: 'Value', exact: true }).press('Tab');
    await settle(page);
    await expect(sheet.getByTestId('safeguard-confirm-name')).toHaveCount(0);
    await mode.click();
    await page.getByRole('option', { name: /^Enforce/ }).click();
    await settle(page);
    await expect(sheet.getByTestId('safeguard-confirm-name')).toBeVisible();
    await expectAccessible(page);
});

test('switching off the only DNS primary shows what stops and asks for its name', async ({ page }) => {
    await openAdmin(page, '/admin/dns-clusters');
    await page.locator('table tbody tr').first().getByRole('link').first().click();
    await settle(page);
    await page.getByRole('switch', { name: /^Enabled/ }).click();
    await settle(page);
    await expect(page.getByTestId('safeguard-confirm-name')).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
    await expectAccessible(page);
});

test('a pool returns to the values it had before a change', async ({ page }) => {
    await openAdmin(page, '/admin/edge-pools');
    await page.locator('table tbody tr a').first().click();
    await settle(page);
    const limit = page.getByRole('spinbutton', { name: /^Maximum domains per cell/ });
    const before = await limit.inputValue();
    await limit.fill(String(Number(before) + 1));
    await page.getByRole('button', { name: 'Save changes' }).click();
    await settle(page);
    await page.reload();
    await settle(page);
    await page.getByRole('button', { name: 'Earlier values' }).click();
    const modal = page.locator('.fi-modal-window:visible');
    await modal.getByRole('combobox', { name: /Values as they were before/ }).click();
    // The page also holds closed selects, whose options exist but are not shown.
    await page.getByRole('option').filter({ visible: true }).first().click();
    await settle(page);
    await expect(modal).toContainText('Maximum Domains Per Cell');
    await expectAccessible(page);
    await modal.getByRole('button', { name: 'Return to these values' }).click();
    await expect(limit).toHaveValue(before);
});

/** Withdraws or restores the quarantine pool every installation starts with. */
async function switchQuarantinePool(page: Page, action: 'Withdraw' | 'Restore'): Promise<void> {
    await page.goto('/admin/edge-pools');
    await settle(page);
    const row = page.locator('table tbody tr').filter({ hasText: 'quarantine-default' });
    await row.getByRole('button', { name: 'More' }).click();
    await page.getByRole('menuitem', { name: action, exact: true }).filter({ visible: true }).click();
    if (action === 'Withdraw') {
        await page.locator('.fi-modal-window:visible').getByRole('button', { name: 'Confirm' }).click();
    }
    await settle(page);
    if (action === 'Withdraw') {
        await expect(row).toContainText('Withdrawn');
    } else {
        await expect(row).not.toContainText('Withdrawn');
    }
}

test('quarantine without a serving quarantine pool says why and changes nothing', async ({ page }) => {
    await openAdmin(page, '/admin');
    await switchQuarantinePool(page, 'Withdraw');
    // Only a domain with a proxied record can be quarantined.
    await page.goto('/admin/domains');
    await settle(page);
    await page.getByPlaceholder('Search domains', { exact: true }).fill('tenant-30.example.net');
    await settle(page);
    await page.getByRole('link', { name: 'tenant-30.example.net', exact: true }).click();
    await settle(page);
    // The request limit of the whole domain is named next to the limit of one client.
    await expect(page.getByText('req/s per client').first()).toBeVisible();
    await expect(page.getByText('req/s per cell').first()).toBeVisible();
    await page.getByRole('button', { name: 'More actions' }).first().click();
    await page.getByRole('menuitem', { name: 'Quarantine domain' }).click();
    await page.locator('.fi-modal-window:visible').getByRole('button', { name: 'Confirm' }).click();
    await expect(page.getByText('Nothing was changed')).toBeVisible();
    await expect(page.getByText('The quarantine service pool "quarantine-default" is withdrawn.')).toBeVisible();
    await expectAccessible(page);
    await page.reload();
    await settle(page);
    await expect(page.getByText('Quarantined', { exact: true })).toHaveCount(0);
    await switchQuarantinePool(page, 'Restore');
});
