import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn, userPassword } from './helpers';

// The Request rows dialog on the Delivery card: an administrator chooses between every row and a sample, and a domain user has no button.
// Saving is proven server-side; this spec never submits, because a domain that was sampled once keeps its notice for days and would change the screens later specs compare.

async function openDialog(page: Page) {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/domains/1');
    await settle(page);
    await page.getByTestId('overview-action-raw-request-rows').click();
    const modal = page.locator('.fi-modal-window:visible');
    await expect(modal.getByRole('heading', { name: 'Which request rows are kept' })).toBeVisible();
    return modal;
}

test('an administrator sees what a sample keeps before choosing it', async ({ page }) => {
    const modal = await openDialog(page);
    const keep = modal.getByRole('combobox', { name: /^Keep/ });
    const share = modal.getByRole('combobox', { name: /^Sample of the other requests/ });
    await expect(modal).toContainText('Totals, traffic charts and usage stay exact either way.');
    await expect(keep.locator('option:checked')).toHaveText('Every request');
    await expect(share).toHaveCount(0);

    await keep.selectOption({ label: 'Errors, security events and a sample' });
    await expect(share).toBeVisible();
    await expect(share.locator('option')).toHaveText(['1%', '2%', '4%', '5%', '10%', '20%', '25%', '50%']);
    await expect(share.locator('option:checked')).toHaveText('5%');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
    await expectAccessible(page);
    await expect(modal).toHaveScreenshot('request-rows-dialog.png');

    await keep.selectOption({ label: 'Every request' });
    await expect(share).toHaveCount(0);
    await page.keyboard.press('Escape');
    await expect(modal).toHaveCount(0);
});

test('a domain user has no button for request rows', async ({ page }) => {
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto('/app/domains/1');
    await settle(page);
    await expect(page.getByTestId('overview-action-cache-settings')).toBeVisible();
    await expect(page.getByTestId('overview-action-raw-request-rows')).toHaveCount(0);
});
