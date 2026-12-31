import { expect, test, type Page } from '@playwright/test';
import { adminPassword, settle, signIn, userPassword } from './helpers';
import { measureTabs } from './sideways';

/*
 * No list, table, tab bar or page scrolls sideways at any width. Every sidebar screen, the first record of every list and
 * every tab of that record is measured from a small phone to a wide desktop. A code block (a command, a log) may scroll.
 * Layout does not depend on the theme and the test sets its own widths, so it runs in the light desktop project only.
 */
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
