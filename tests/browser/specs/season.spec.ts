import { expect, test } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn, userPassword } from './helpers';

// The browser stack runs with CDNF_SEASON=preview: a page is decorated only when its address names a season.
const seasons = [
    { name: 'new-year', greeting: /Happy (holidays|New Year)/ },
    { name: 'lunar-new-year', greeting: /Happy Lunar New Year/ },
    { name: 'nowruz', greeting: /Happy Nowruz/ },
] as const;

test.describe('seasonal decoration', () => {
    for (const { name, greeting } of seasons) {
        test(`${name} greets on the sign-in page`, async ({ page }) => {
            await page.goto(`/admin/login?season=${name}`);
            await settle(page);
            await expect(page.getByTestId('season-banner')).toContainText(greeting);
            await expect(page.getByTestId('season-banner').locator('svg')).toBeVisible();
            // A drawing whose colors do not resolve is laid out but not painted.
            expect(await page.getByTestId('season-banner').locator('.season-red').first().evaluate((node) => getComputedStyle(node).fill)).not.toMatch(/none|rgb\(0, 0, 0\)/);
            await expectAccessible(page);
            await expect(page).toHaveScreenshot(`season-${name}-sign-in.png`);
        });

        for (const panel of ['admin', 'app'] as const) {
            test(`${name} decorates the ${panel} dashboard without covering it`, async ({ page }) => {
                await signIn(page, panel, panel === 'admin' ? 'admin@browser.test' : 'user@browser.test', panel === 'admin' ? adminPassword : userPassword);
                await page.goto(`/${panel}?season=${name}`);
                await settle(page);
                await expect(page.getByTestId('season-banner')).toContainText(greeting);
                for (const layer of ['season-banner', 'season-fall']) {
                    await expect(page.getByTestId(layer)).toHaveCSS('pointer-events', 'none');
                }
                expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
                await expectAccessible(page);
                await expect(page).toHaveScreenshot(`season-${name}-${panel}.png`);
            });
        }
    }

    test('the button hides it, and the browser remembers', async ({ page }) => {
        await signIn(page, 'admin', 'admin@browser.test', adminPassword);
        await page.goto('/admin?season=nowruz');
        const button = page.getByTestId('season-toggle');
        await expect(button).toHaveAttribute('aria-pressed', 'true');
        await button.press('Enter');
        await expect(page.getByTestId('season-banner')).toBeHidden();
        await expect(page.getByTestId('season-fall')).toBeHidden();
        await page.reload();
        await expect(button).toHaveAttribute('aria-pressed', 'false');
        await expect(page.getByTestId('season-banner')).toBeHidden();
        await button.click();
        await expect(page.getByTestId('season-banner')).toBeVisible();
    });

    test('nothing moves when the system asks for less motion', async ({ page }) => {
        await page.emulateMedia({ reducedMotion: 'reduce' });
        await page.goto('/admin/login?season=lunar-new-year');
        await expect(page.getByTestId('season-banner')).toBeVisible();
        await expect(page.getByTestId('season-fall')).toBeHidden();
        expect(await page.locator('.cdn-season').first().evaluate((node) => node.getAnimations({ subtree: true }).length)).toBe(0);
    });

    test('out of season nothing is shown', async ({ page }) => {
        await signIn(page, 'admin', 'admin@browser.test', adminPassword);
        await page.goto('/admin');
        await expect(page.locator('.cdn-season, [data-season-toggle]')).toHaveCount(0);
    });
});
