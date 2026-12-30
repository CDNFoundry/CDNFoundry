import { expect, test, type Page } from '@playwright/test';
import { adminPassword, settle, signIn, userPassword } from './helpers';

/*
 * No list, table, tab bar or page scrolls sideways at any width. Every sidebar screen, the first record of every list and
 * every tab of that record is measured from a small phone to a wide desktop. A code block (a command, a log) may scroll.
 * Layout does not depend on the theme and the test sets its own widths, so it runs in the light desktop project only.
 */
const WIDTHS = [360, 390, 640, 768, 1024, 1280, 1440];

async function sideways(page: Page): Promise<string[]> {
    return page.evaluate(() => {
        const found: string[] = [];
        const name = (element: Element) => {
            const label = element.getAttribute('aria-label') ?? element.getAttribute('data-testid') ?? element.querySelector('caption, th')?.textContent?.trim() ?? '';
            const own = element.closest('[data-testid], section, .fi-ta')?.querySelector('h2, h3, .fi-ta-header-heading')?.textContent?.trim() ?? '';
            return `${element.tagName.toLowerCase()}.${String((element as HTMLElement).className).split(' ').slice(0, 2).join('.')} "${label.slice(0, 40)}" in "${own.slice(0, 40)}"`;
        };
        if (document.documentElement.scrollWidth > window.innerWidth + 1) found.push(`page is ${document.documentElement.scrollWidth} wide`);
        for (const element of document.querySelectorAll('body *')) {
            if (element.closest('pre, textarea, .cm-editor, .cdn-enrollment-command')) continue;
            const box = element as HTMLElement;
            if (!box.checkVisibility({ visibilityProperty: true }) || box.clientWidth === 0) continue;
            const overflow = getComputedStyle(box).overflowX;
            if ((overflow === 'auto' || overflow === 'scroll') && box.scrollWidth > box.clientWidth + 1) {
                found.push(`${name(box)} holds ${box.scrollWidth} in ${box.clientWidth}`);
            }
            // A table wider than the box that hides its overflow would be cut instead of scrolled.
            if (box.tagName === 'TABLE' && box.parentElement && box.getBoundingClientRect().right > box.parentElement.getBoundingClientRect().right + 1) {
                found.push(`${name(box)} is wider than its box`);
            }
        }
        return found;
    });
}

async function measure(page: Page, where: string, problems: string[]): Promise<void> {
    for (const width of WIDTHS) {
        await page.setViewportSize({ width, height: 900 });
        await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
        for (const problem of await sideways(page)) problems.push(`${where} at ${width}: ${problem}`);
    }
    await page.setViewportSize({ width: 1440, height: 900 });
}

async function measureTabs(page: Page, path: string, problems: string[]): Promise<void> {
    await page.goto(path);
    await settle(page);
    await measure(page, path, problems);
    const tabs = page.locator('.fi-sc-tabs [role=tab]:visible, .fi-resource-relation-managers [role=tab]:visible, main .fi-tabs [role=tab]:visible, main .fi-tabs .fi-tabs-item:visible');
    const labels = [...new Set((await tabs.allInnerTexts()).map((text) => text.trim().split('\n')[0]).filter(Boolean))];
    for (const label of labels) {
        await page.locator('main .fi-tabs-item:visible', { hasText: label }).first().click();
        await settle(page);
        await measure(page, `${path} tab ${label}`, problems);
    }
}

// The screens are shared out over several tests, so the workers measure them at the same time.
const PARTS = 5;

test.describe.configure({ mode: 'parallel' });

for (const [panel, email, password] of [['admin', 'admin@browser.test', adminPassword], ['app', 'user@browser.test', userPassword]] as const) {
    for (let part = 0; part < PARTS; part += 1) {
        test(`no ${panel} screen scrolls sideways, part ${part + 1} of ${PARTS}`, async ({ page }, info) => {
            test.skip(info.project.name !== 'light-desktop', 'layout is the same in every project');
            test.setTimeout(300_000);
            const problems: string[] = [];
            await signIn(page, panel, email, password);
            await page.goto(`/${panel}`);
            await settle(page);
            const hrefs = await page.locator('.fi-sidebar-nav a[href]').evaluateAll((links) => links.map((link) => new URL((link as HTMLAnchorElement).href).pathname));
            const screens = [...new Set([`/${panel}`, `/${panel}/tokens`, `/${panel}/notifications`, `/${panel}/profile`, ...hrefs])].filter((path) => path.startsWith(`/${panel}`));
            expect(screens.length).toBeGreaterThan(4);
            for (const path of screens.filter((_, index) => index % PARTS === part)) {
                await measureTabs(page, path, problems);
                await page.goto(path);
                await settle(page);
                const record = await page.locator('main .fi-ta-row a[href], main .fi-ta-record a[href]').evaluateAll((links) => links.map((link) => new URL((link as HTMLAnchorElement).href).pathname)[0]);
                if (record?.startsWith(path)) await measureTabs(page, record, problems);
            }
            expect(problems).toEqual([]);
        });
    }
}
