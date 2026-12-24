import { readdirSync, readFileSync, statSync } from 'node:fs';
import { dirname, join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect, test, type Page } from '@playwright/test';
import { expectAccessible } from '../specs/helpers';

// Every published page that draws a diagram, with the number of diagrams its source holds.
function diagramPages(): Array<[string, number]> {
    const root = join(dirname(fileURLToPath(import.meta.url)), '..', '..', '..', 'docs');
    const found: Array<[string, number]> = [];
    const walk = (directory: string): void => {
        for (const name of readdirSync(directory)) {
            if (name === 'node_modules' || name.startsWith('.')) {
                continue;
            }
            const path = join(directory, name);
            if (statSync(path).isDirectory()) {
                walk(path);
            } else if (name.endsWith('.md')) {
                const count = (readFileSync(path, 'utf8').match(/^```mermaid/gm) ?? []).length;
                if (count > 0) {
                    found.push([relative(root, path).replace(/\.md$/, ''), count]);
                }
            }
        }
    };
    walk(root);
    return found.sort();
}

async function expectNoOverflow(page: Page): Promise<void> {
    const wide = await page.evaluate(() => {
        if (document.documentElement.scrollWidth <= window.innerWidth + 1) {
            return '';
        }
        const clipped = (element: Element): boolean => {
            for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
                if (['auto', 'scroll', 'hidden', 'clip'].includes(getComputedStyle(parent).overflowX)) {
                    return true;
                }
            }
            return false;
        };
        const offender = [...document.querySelectorAll('body *')].find((element) => element.getBoundingClientRect().right > window.innerWidth + 1 && !clipped(element));
        return offender ? `${offender.tagName}.${String(offender.className)} ${offender.parentElement?.tagName} ${(offender.textContent ?? "").slice(0, 80)}` : 'unknown';
    });
    expect(wide, 'element wider than the viewport').toBe('');
}

// A summer day, so no snapshot depends on the day of the run. season.spec.ts covers the days of a new year.
test.beforeEach(async ({ page }) => page.clock.setFixedTime(new Date('2027-07-01T12:00:00')));

test('a newcomer can find request rules and use the panel and API instructions', async ({ page }, info) => {
    await page.goto('guides/request-rules');
    await expect(page.getByRole('heading', { level: 1 })).toHaveText('Redirects, rewrites, headers, and cache rules');
    const image = page.locator('.cdnf-shot-open img');
    await expect.poll(() => image.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0)).toBe(true);
    await expect(image).toHaveAttribute('src', new RegExp(`/screenshots/${info.project.name.startsWith('dark') ? 'dark' : 'light'}/app-request-rules.png$`));
    const api = page.getByRole('tab', { name: 'API', exact: true });
    await page.getByRole('tab', { name: 'Domain panel', exact: true }).focus();
    await page.keyboard.press('ArrowRight');
    await expect(api).toBeFocused();
    await expect(page.getByRole('tabpanel', { name: 'API', exact: true })).toContainText('/request-rules');
    await api.press('ArrowLeft');
    await expect(page.getByRole('tab', { name: 'Domain panel', exact: true })).toBeFocused();
    await expect(page.getByRole('tab', { name: 'Domain panel', exact: true })).toHaveAttribute('aria-selected', 'true');
    await page.evaluate(() => window.scrollTo(0, 0));
    await expectNoOverflow(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('documentation-request-rules.png');
});

test('architecture diagrams render and their larger view supports the keyboard', async ({ page }) => {
    await page.goto('architecture/data-flows');
    await expect(page.locator('.cdnf-diagram')).toHaveCount(6);
    await expect(page.locator('.cdnf-diagram svg')).toHaveCount(6, { timeout: 30_000 });
    await expect(page.locator('.cdnf-diagram-failed')).toHaveCount(0);
    const first = page.getByRole('button', { name: 'View larger', exact: true }).first();
    await first.click();
    await expect(page.getByRole('button', { name: 'Close large view' })).toHaveAttribute('aria-expanded', 'true');
    await page.keyboard.press('Escape');
    await expect(page.getByRole('button', { name: 'Close large view' })).toHaveCount(0);
    await expectNoOverflow(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('documentation-data-flows.png');
});

test('home navigation and local search expose the feature guide', async ({ page }) => {
    await page.goto('./');
    await expect(page.getByRole('link', { name: 'Choose your starting point', exact: true })).toBeVisible();
    await page.getByRole('button', { name: /Search/ }).first().click();
    const search = page.locator('.VPLocalSearchBox');
    await expect(search).toBeVisible();
    await search.locator('input').fill('redirects rewrites');
    await expect(search.locator('a[href*="/guides/request-rules"]').first()).toBeVisible({ timeout: 20_000 });
    await search.locator('a[href*="/guides/request-rules"]').first().click();
    await expect(page).toHaveURL(/\/guides\/request-rules(?:#.*)?$/);
    await expectNoOverflow(page);
});

test('home shows sponsorship tiers with accessible payment links', async ({ page }) => {
    await page.goto('./');
    const heading = page.getByRole('heading', { name: /^Support CDNFoundry/ });
    await heading.scrollIntoViewIfNeeded();
    const table = page.getByRole('table').filter({ hasText: 'Sponsorship tier' });
    await expect(table).toBeVisible();
    for (const [amount, invoice] of [['$10', '6197093183'], ['$100', '4356260277'], ['$1,000', '5697188206']]) {
        const link = table.getByRole('link', { name: amount, exact: true });
        await expect(link).toHaveAttribute('href', `https://nowpayments.io/payment/?iid=${invoice}`);
        await link.focus();
        await expect(link).toBeFocused();
    }
    await expect(page.getByText('Feature sponsorship is subject to technical review and roadmap alignment.', { exact: true })).toBeVisible();
    await expectNoOverflow(page);
    await expectAccessible(page);
    await expect(table).toHaveScreenshot('documentation-support.png');
});

test('every page with a diagram renders it without a fallback, an error, or overflow', async ({ page }) => {
    test.setTimeout(480_000);
    const errors: string[] = [];
    page.on('console', (message) => {
        if (message.type() === 'error') {
            errors.push(message.text());
        }
    });
    page.on('pageerror', (error) => errors.push(error.message));
    const pages = diagramPages();
    expect(pages.length).toBeGreaterThan(25);
    for (const [path, count] of pages) {
        await page.goto(path);
        await expect(page.locator('.cdnf-diagram svg'), path).toHaveCount(count, { timeout: 60_000 });
        await expect(page.locator('.cdnf-diagram-failed'), path).toHaveCount(0);
        await expect(page.locator('.cdnf-diagram-fallback'), path).toHaveCount(0);
        await expectNoOverflow(page);
        await expectAccessible(page, '.cdnf-diagram');
    }
    expect(errors).toEqual([]);
});

test('step mode follows a flow one hop at a time with the keyboard', async ({ page }) => {
    await page.goto('architecture/data-flows');
    const diagram = page.locator('.cdnf-diagram').first();
    await expect(diagram.locator('svg')).toBeVisible({ timeout: 30_000 });
    const status = diagram.getByRole('status');
    await expect(status).toContainText('Step mode');
    const step = diagram.getByRole('button', { name: 'Step', exact: true });
    await step.focus();
    await page.keyboard.press('Enter');
    await expect(status).toContainText(/^Step 1 of \d+/);
    await expect(diagram.locator('.cdnf-step-active').first()).toBeAttached();
    await page.keyboard.press('Enter');
    await expect(status).toContainText(/^Step 2 of \d+/);
    await diagram.getByRole('button', { name: 'Back', exact: true }).click();
    await expect(status).toContainText(/^Step 1 of \d+/);
    await diagram.getByRole('button', { name: 'Play', exact: true }).click();
    await expect(diagram.getByRole('button', { name: 'Pause', exact: true })).toHaveAttribute('aria-pressed', 'true');
    await expect(status).toContainText(/^Step [2-9] of \d+/, { timeout: 10_000 });
    await diagram.getByRole('button', { name: 'Pause', exact: true }).click();
    await diagram.getByRole('button', { name: 'Reset', exact: true }).click();
    await expect(status).toContainText('Step mode');
    await expect(diagram.locator('.cdnf-step-active')).toHaveCount(0);
});

test('zoom and the large view work with the keyboard and return focus', async ({ page }) => {
    await page.goto('guides/proxy-and-origins');
    const diagram = page.locator('.cdnf-diagram').first();
    await expect(diagram.locator('svg')).toBeVisible({ timeout: 30_000 });
    const width = async (): Promise<number> => diagram.locator('svg').evaluate((svg) => svg.getBoundingClientRect().width);
    const before = await width();
    await diagram.getByRole('button', { name: 'Zoom in' }).click();
    await expect.poll(width).toBeGreaterThan(before * 1.1);
    await diagram.getByRole('button', { name: /^Fit to width/ }).click();
    await expect.poll(width).toBeLessThanOrEqual(before + 1);
    const open = diagram.getByRole('button', { name: 'View larger' });
    await open.focus();
    await page.keyboard.press('Enter');
    await expect(diagram.getByRole('button', { name: 'Close large view' })).toHaveAttribute('aria-expanded', 'true');
    await expect(diagram.locator('.cdnf-diagram-svg')).toBeFocused();
    await page.keyboard.press('+');
    await page.keyboard.press('0');
    await page.keyboard.press('Escape');
    await expect(diagram.getByRole('button', { name: 'View larger' })).toBeFocused();
    await expectNoOverflow(page);
});

test('the marked main path moves only on request and only while visible', async ({ page }) => {
    await page.goto('guides/proxy-and-origins');
    const diagram = page.locator('.cdnf-diagram').first();
    await expect(diagram.locator('svg')).toBeVisible({ timeout: 30_000 });
    const running = (): Promise<number> => page.evaluate(() => document.querySelectorAll('.cdnf-diagram svg').length && [...document.querySelectorAll('.cdnf-diagram svg')].flatMap((svg) => svg.getAnimations({ subtree: true })).filter((animation) => animation.playState === 'running').length);
    expect(await running()).toBe(0);
    const animate = diagram.getByRole('button', { name: 'Animate main path' });
    await animate.click();
    await expect.poll(running).toBeGreaterThan(0);
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await expect(diagram).not.toHaveClass(/cdnf-diagram-live/);
    expect(await running()).toBe(0);
    await diagram.scrollIntoViewIfNeeded();
    await diagram.getByRole('button', { name: 'Stop main path' }).click();
    expect(await running()).toBe(0);
});

test('under reduced motion no diagram moves and step highlighting still works', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.goto('guides/proxy-and-origins');
    const diagram = page.locator('.cdnf-diagram').first();
    await expect(diagram.locator('svg')).toBeVisible({ timeout: 30_000 });
    await expect(diagram.getByRole('button', { name: 'Animate main path' })).toHaveCount(0);
    await expect(diagram.getByRole('button', { name: 'Play', exact: true })).toHaveCount(0);
    expect(await page.evaluate(() => [...document.querySelectorAll('.cdnf-diagram svg')].flatMap((svg) => svg.getAnimations({ subtree: true })).filter((animation) => animation.playState === 'running').length)).toBe(0);
    await diagram.getByRole('button', { name: 'Step', exact: true }).click();
    await expect(diagram.getByRole('status')).toContainText(/^Step 1 of \d+/);
    await expect(diagram.locator('.cdnf-step-active').first()).toBeAttached();
});

const mainFlows: Array<[string, string, number]> = [
    ['request', 'architecture/data-flows', 1],
    ['dns', 'architecture/data-flows', 0],
    ['purge', 'guides/cache', 1],
    ['failover', 'guides/proxy-and-origins', 1],
];
for (const [name, path, index] of mainFlows) {
    test(`the ${name} flow diagram looks right`, async ({ page }) => {
        await page.goto(path);
        const diagram = page.locator('.cdnf-diagram').nth(index);
        await expect(diagram.locator('svg')).toBeVisible({ timeout: 30_000 });
        await diagram.scrollIntoViewIfNeeded();
        await expect(diagram.locator('.cdnf-diagram-svg')).toHaveScreenshot(`documentation-diagram-${name}.png`);
    });
}
