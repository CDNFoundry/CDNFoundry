import { expect, test, type Page } from '@playwright/test';
import { adminPassword, animationsFinished, expectAccessible, settle, signIn, userPassword } from './helpers';

// The Investigate page in both panels. It is on in a new installation, so it is turned off for one test only and on again after it.

test.describe.configure({ mode: 'serial' });

async function setInvestigate(page: Page, on: boolean): Promise<void> {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/platform-settings#settings-investigate');
    await settle(page);
    const enabled = page.getByRole('switch', { name: /Investigate is available/ });
    if ((await enabled.getAttribute('aria-checked')) !== String(on)) {
        await enabled.click();
        await page.getByTestId('settings-save-button').click();
        await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
    }
}

test.afterEach(async ({ page }) => {
    await page.context().clearCookies();
    await setInvestigate(page, true);
});

test('the page is missing while the feature is off', async ({ page }) => {
    await setInvestigate(page, false);
    await page.context().clearCookies();
    await signIn(page, 'app', 'user@browser.test', userPassword);
    const response = await page.goto('/app/investigate');
    expect(response?.status()).toBe(403);
});

test('an administrator searches, reads the report and is told what an input lacks', async ({ page }) => {
    await setInvestigate(page, true);
    await page.goto('/admin/investigate');
    await settle(page);
    // The summary loads after the search box and names what was refused most.
    await expect(page.getByTestId('investigate-query')).toBeVisible();
    const summary = page.getByTestId('investigate-summary');
    await expect(summary).toContainText('3.1 times the day before');
    await expect(page.getByTestId('investigate-top-rules')).toContainText('Managed WAF');
    await settle(page);
    // A long hostname gives way; the counts beside it are never cut off, and nothing widens the page.
    const hostnames = page.getByTestId('investigate-top-hostnames').getByRole('region');
    expect(await hostnames.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-investigate-summary.png', { fullPage: true });

    // A value opens its report, which replaces the summary.
    await page.getByTestId('investigate-top-networks').getByRole('link', { name: '198.51.100.0/24' }).click();
    await expect(page.getByTestId('investigate-subject')).toContainText('198.51.100.0/24');
    await expect(summary).toHaveCount(0);

    await page.getByTestId('investigate-query').fill('not a value');
    await page.getByTestId('investigate-search').click();
    await expect(page.getByTestId('investigate-invalid')).toBeVisible();

    await page.getByTestId('investigate-query').fill('198.51.100.7');
    await page.getByTestId('investigate-search').click();
    await expect(page.getByTestId('investigate-subject')).toContainText('198.51.100.7');
    await expect(page.getByRole('button', { name: 'Block', exact: true })).toBeVisible();
    // Wide tables scroll inside their own box and never widen the page.
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
    await expectAccessible(page);

    await expect(page.locator('main')).toContainText('3,980');
    // A long path gives way; the counts beside it are never cut off.
    const paths = page.getByTestId('investigate-paths').getByRole('region');
    expect(await paths.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);

    await page.getByTestId('investigate-block').first().click();
    const modal = page.locator('.fi-modal-window:visible');
    await expect(modal.getByRole('heading', { name: 'Block 198.51.100.7' })).toBeVisible();
    await animationsFinished(page);
    await expectAccessible(page);
});

test('a domain user sees the masked network for one address', async ({ page }) => {
    await setInvestigate(page, true);
    await page.context().clearCookies();
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto('/app/investigate?q=198.51.100.7');
    await settle(page);
    await expect(page.getByTestId('investigate-widened')).toBeVisible();
    await expect(page.getByTestId('investigate-subject')).toContainText('198.51.100.0/24');
    await expectAccessible(page);
});

test('a quiet day shows its totals and examples that search', async ({ page }) => {
    await setInvestigate(page, true);
    await page.context().clearCookies();
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto('/app/investigate');
    await settle(page);
    await expect(page.getByTestId('investigate-summary-quiet')).toBeVisible();
    await expect(page.getByTestId('investigate-summary')).toContainText('18,240');
    await expect(page.getByTestId('investigate-example')).toHaveCount(3);
    await settle(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('app-investigate-quiet.png', { fullPage: true });

    await page.getByTestId('investigate-example').nth(1).click();
    await expect(page.getByTestId('investigate-subject')).toContainText('AS64500');
});
