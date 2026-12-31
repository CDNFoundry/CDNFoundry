import { expect, test } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

test('the inventory shows each feature on one line, opens its facts with the keyboard, and leads to its setting', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/optional-features');
    await settle(page);
    const platform = page.getByTestId('features-platform');
    const row = platform.getByTestId('feature-row').filter({ hasText: 'Monitor origins actively' });
    await expect(row.getByText('Changes operations')).toBeVisible();
    await expect(page.getByTestId('features-domain').getByText('Default: Off').first()).toBeVisible();
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('optional-features.png', { fullPage: true });

    await row.locator('summary').focus();
    await page.keyboard.press('Enter');
    await expect(row.getByText('Only an origin whose record has a health check is checked.')).toBeVisible();
    await expectAccessible(page);
    await row.getByRole('link', { name: /Platform settings/ }).click();
    await expect(page).toHaveURL(/platform-settings#settings-origin-monitoring$/);
});
