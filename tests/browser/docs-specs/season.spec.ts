import { expect, test } from '@playwright/test';
import { expectAccessible } from '../specs/helpers';

// The page follows the date of the browser, so each test sets one. Both ends of every season are checked by the shared rules.
const days = [
    { name: 'new-year', day: '2027-01-01', greeting: 'Happy New Year' },
    { name: 'lunar-new-year', day: '2028-01-26', greeting: 'Happy Lunar New Year' },
    { name: 'nowruz', day: '2027-03-21', greeting: 'Happy Nowruz' },
] as const;

for (const { name, day, greeting } of days) {
    test(`the documentation greets on ${name}`, async ({ page }) => {
        await page.clock.setFixedTime(new Date(`${day}T12:00:00`));
        await page.goto('./');
        const banner = page.getByTestId('season-banner').first();
        await expect(banner).toHaveAttribute('data-season', name);
        await expect(banner).toContainText(greeting);
        await expect(page.getByTestId('season-fall')).toHaveCSS('pointer-events', 'none');
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        await expectAccessible(page);
        await expect(page).toHaveScreenshot(`documentation-season-${name}.png`);
    });
}

test('the button hides the decoration, and the browser remembers', async ({ page }) => {
    await page.clock.setFixedTime(new Date('2027-03-21T12:00:00'));
    await page.goto('./');
    const button = page.getByTestId('season-toggle');
    await expect(button).toHaveAttribute('aria-pressed', 'true');
    await button.press('Enter');
    await expect(page.getByTestId('season-fall')).toBeHidden();
    await page.reload();
    await expect(button).toHaveAttribute('aria-pressed', 'false');
    await expect(page.getByTestId('season-banner').first()).toBeHidden();
});

test('out of season nothing is added', async ({ page }) => {
    await page.clock.setFixedTime(new Date('2027-07-01T12:00:00'));
    await page.goto('./');
    await page.waitForLoadState('networkidle');
    await expect(page.locator('.cdn-season, .cdn-season-toggle')).toHaveCount(0);
});
