import { expect, test, type Page } from '@playwright/test';
import { animationsFinished, expectAccessible, openTab, settle, signIn, userPassword } from './helpers';

/** The seeded domain that shows the most tabs. */
async function openDomain(page: Page, query = ''): Promise<void> {
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto(`/app/domains/3${query}`);
    await settle(page);
}

/** The heights at which the tabs and the More button of the row are drawn: one value is one line. */
async function lines(page: Page): Promise<number> {
    return page.locator('.fi-sc-tabs > .fi-tabs').first().evaluate((row) => new Set(
        [...row.querySelectorAll('.fi-tabs-item:not(.cdn-tab-moved):not([hidden])')].map((tab) => Math.round(tab.getBoundingClientRect().bottom)),
    ).size);
}

test('the tabs of a domain stay on one line at every width', async ({ page }) => {
    await openDomain(page);
    for (const width of [360, 390, 640, 768, 1024, 1180, 1280, 1440, 1920]) {
        await page.setViewportSize({ width, height: 900 });
        await expect.poll(() => lines(page), { message: `lines at ${width}` }).toBe(1);
        expect(await page.locator('.fi-sc-tabs .cdn-tab-moved').count(), `tabs in the menu at ${width}`).not.toBe(1);
    }
});

test('More holds the other tabs, and the one opened from it moves into the row', async ({ page }) => {
    await page.setViewportSize({ width: page.viewportSize()!.width > 640 ? 1180 : 390, height: 900 });
    await openDomain(page);
    const more = page.getByTestId('tabs-more').first();
    const logPush = page.getByRole('tab', { name: /^Log push/ });
    await expect(logPush).toHaveClass(/cdn-tab-moved/);

    await more.click();
    await expect(more).toHaveAttribute('aria-expanded', 'true');
    await more.scrollIntoViewIfNeeded();
    await animationsFinished(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('tab-row-more.png', { mask: [page.getByTestId('domain-summary')] });

    await logPush.click();
    await expect(logPush).toHaveAttribute('aria-selected', 'true');
    await expect(logPush).not.toHaveClass(/cdn-tab-moved/);
    await expect(more).toHaveAttribute('aria-expanded', 'false');
    await settle(page);
    expect(await lines(page)).toBe(1);
    await expect(page).toHaveURL(/relation=log-push/);

    // Escape and a click elsewhere close the menu.
    await more.click();
    await page.keyboard.press('Escape');
    await expect(more).toHaveAttribute('aria-expanded', 'false');
    await expect(more).toBeFocused();
    await more.click();
    await page.locator('h1').first().click();
    await expect(more).toHaveAttribute('aria-expanded', 'false');
});

test('the arrow keys reach the tabs in More', async ({ page }) => {
    await page.setViewportSize({ width: 1024, height: 900 });
    await openDomain(page);
    const more = page.getByTestId('tabs-more').first();
    await page.getByRole('tab', { name: 'Overview' }).focus();
    await page.keyboard.press('End');
    await expect(more).toHaveAttribute('aria-expanded', 'true');
    await page.keyboard.press('ArrowUp');
    await expect(page.locator('.cdn-tab-moved:focus')).toHaveCount(1);
    await page.keyboard.press('Home');
    await expect(page.getByRole('tab', { name: 'Overview' })).toBeFocused();
    await expect(more).toHaveAttribute('aria-expanded', 'false');
    await openTab(page.getByRole('tab', { name: /^History/ }));
    await expect(page.getByRole('tab', { name: /^History/ })).toHaveAttribute('aria-selected', 'true');
});

test('a tab opened by its address is in the row', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await openDomain(page, '?relation=log-push');
    const tab = page.getByRole('tab', { name: /^Log push/ });
    await expect(tab).toHaveAttribute('aria-selected', 'true');
    await expect(tab).not.toHaveClass(/cdn-tab-moved/);
    expect(await lines(page)).toBe(1);
});
