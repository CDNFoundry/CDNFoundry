import { expect, test } from '@playwright/test';
import { expectAccessible } from '../specs/helpers';

// The page follows the date of the browser, so each test sets one. Both ends of every season are checked by the shared rules.
const days = [
    { name: 'new-year', day: '2027-01-01', greeting: 'Happy New Year' },
    { name: 'lunar-new-year', day: '2028-01-26', greeting: 'Happy Lunar New Year' },
    { name: 'nowruz', day: '2027-03-21', greeting: 'Happy Nowruz' },
] as const;

for (const { name, day, greeting } of days) {
    test(`Fleet web greets on ${name}`, async ({ page }) => {
        await page.clock.setFixedTime(new Date(`${day}T12:00:00`));
        await page.goto('/');
        const banner = page.getByTestId('season-banner').first();
        await expect(banner).toHaveAttribute('data-season', name);
        await expect(banner).toContainText(greeting);
        // The header of a phone has no free space, so only the flakes and the button show there.
        await expect(banner).toBeVisible({ visible: page.viewportSize()!.width > 760 });
        await expect(page.getByTestId('season-fall')).toHaveCSS('pointer-events', 'none');
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        await expectAccessible(page);
        await expect(page).toHaveScreenshot(`season-${name}.png`);
    });
}

test('the button hides the decoration, and the browser remembers', async ({ page }) => {
    await page.clock.setFixedTime(new Date('2027-03-21T12:00:00'));
    await page.goto('/');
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
    await page.goto('/');
    await page.waitForLoadState('networkidle');
    await expect(page.locator('.cdn-season, .cdn-season-toggle')).toHaveCount(0);
});

test('the rules of the shared script name every new year of the next twenty years', async ({ page }) => {
    await page.route('**/assets/season.js', (route) => route.fulfill({ contentType: 'text/javascript', body: '' }));
    await page.goto('/');
    const years = await page.evaluate(async () => {
        const { seasonOn } = await import(/* @vite-ignore */ String('/assets/season/season.js'));
        const found: Record<number, string[]> = {};
        for (let year = 2027; year <= 2047; year++) {
            const runs: string[] = [];
            for (let day = 10; day < 375; day++) {
                const name = seasonOn(new Date(year, 0, day))?.name;
                if (name && runs.at(-1) !== name) runs.push(name);
            }
            found[year] = runs;
        }
        return found;
    });
    expect(Object.keys(years)).toHaveLength(21);
    for (const runs of Object.values(years)) expect(runs).toEqual(['lunar-new-year', 'nowruz', 'new-year']);
});
