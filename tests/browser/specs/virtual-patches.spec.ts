import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

// Virtual patches: off for the platform at first, turned on by an administrator, then chosen on one domain. The seeded
// database is shared by every project, so the test leaves both switches off again.

async function setPlatform(page: Page, on: boolean): Promise<void> {
    await page.goto('/admin/platform-settings#settings-virtual-patches');
    await settle(page);
    const offer = page.getByRole('switch', { name: /Offer virtual patches/ });
    if (await offer.getAttribute('aria-checked') !== String(on)) {
        await offer.click();
        await page.getByTestId('settings-save-button').click();
        await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
        await page.reload();
        await settle(page);
    }
}

test('a domain can watch with virtual patches only when the platform offers them', async ({ page }) => {
    // Two rounds of platform settings and three sheets take more than a minute on a busy machine.
    test.setTimeout(120_000);
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);

    await setPlatform(page, false);
    await page.goto('/admin/domains/1');
    await settle(page);
    await expect(page.getByTestId('overview-action-virtual-patches')).toBeHidden();

    await setPlatform(page, true);
    await page.goto('/admin/domains/1');
    await settle(page);
    await page.getByTestId('overview-action-virtual-patches').click();
    const modal = page.locator('.fi-modal-window:visible');
    await expect(modal.getByRole('heading', { name: 'Watch for requests that exploit known vulnerabilities' })).toBeVisible();
    await expect(modal.getByText('Blocking is not offered yet.')).toBeVisible();
    // Blocking waits for approved accuracy limits, so it is not a choice.
    await expect(modal.locator('select option', { hasText: 'Block' })).toHaveCount(0);
    await expectAccessible(page);
    await expect(modal).toHaveScreenshot('virtual-patches-form.png');

    await modal.getByRole('checkbox', { name: /CVE-2021-43798, Grafana/ }).check();
    await modal.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText('Virtual patches saved')).toBeVisible();
    await expect(page.getByText('Logging, 1 turned off', { exact: true })).toBeVisible();

    await page.getByTestId('overview-action-virtual-patches').click();
    await modal.getByRole('button', { name: 'Turn off', exact: true }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Turn off', exact: true }).click();
    await expect(page.getByText('Virtual patches turned off')).toBeVisible();

    await setPlatform(page, false);
});
