import AxeBuilder from '@axe-core/playwright';
import { expect, test, type Locator, type Page } from '@playwright/test';

export const adminPassword = process.env.CDNF_BROWSER_ADMIN_PASSWORD ?? '';
export const userPassword = process.env.CDNF_BROWSER_USER_PASSWORD ?? '';

// Filament throttles sign-in attempts, so each panel signs in once per run and later tests reuse the session cookies.
const sessions = new Map<string, Awaited<ReturnType<Page['context']>['cookies']> extends Promise<infer T> ? T : never>();

export async function signIn(page: Page, panel: 'admin' | 'app', email: string, password: string): Promise<void> {
    const known = sessions.get(panel);
    if (known) {
        await page.context().addCookies(known);
        return;
    }
    await page.goto(`/${panel}/login`);
    await page.getByLabel('Email address').fill(email);
    await page.locator('input[type=password]').fill(password);
    const submit = page.getByRole('button', { name: 'Sign in' });
    await submit.click();
    const signedIn = (url: URL): boolean => url.pathname.startsWith(`/${panel}`) && !url.pathname.endsWith('/login');
    // Each project starts a new worker, so a fast run can exceed five attempts a minute. Wait as long as the page says.
    const throttled = page.getByText(/Please try again in \d+ seconds/);
    const outcome = await Promise.race([
        page.waitForURL(signedIn).then(() => 'signed-in'),
        throttled.waitFor().then(() => 'throttled'),
    ]);
    if (outcome === 'throttled') {
        const seconds = Number((await throttled.innerText()).match(/\d+/)![0]);
        test.setTimeout(test.info().timeout + (seconds + 5) * 1000);
        await page.waitForTimeout((seconds + 1) * 1000);
        await submit.click();
        await page.waitForURL(signedIn);
    }
    await settle(page);
    sessions.set(panel, await page.context().cookies());
}

/** Opens a tab. One that does not fit the row is in the "More" menu, which opens when the tab is focused. */
export async function openTab(tab: Locator, timeout?: number): Promise<void> {
    if (await tab.evaluate((element) => element.classList.contains('cdn-tab-moved'), undefined, { timeout })) {
        await tab.focus({ timeout });
    }
    await tab.click({ timeout });
}

/** Remembers the cookies the page holds now as the panel's session, for a test that ends with a new session id (acting as another user and back regenerates it). */
export async function rememberSession(page: Page, panel: 'admin' | 'app'): Promise<void> {
    sessions.set(panel, await page.context().cookies());
}

/** Applies the project's color scheme through Filament's theme store so dark mode is deterministic. */
export async function settle(page: Page): Promise<void> {
    await page.waitForLoadState('networkidle');
    // Lazy panels (relation tables, widgets) load when scrolled into view.
    await page.evaluate(async () => {
        for (let y = 0; y < document.body.scrollHeight; y += 600) {
            window.scrollTo(0, y);
            await new Promise((resolve) => setTimeout(resolve, 80));
        }
        window.scrollTo(0, 0);
    });
    await page.waitForLoadState('networkidle');
    await page.waitForTimeout(400);
}

/**
 * The column of a list as the reader sees it: its header, or, where the list shows one card per row, the name over the value in
 * the first row. The accessible name of a hidden header is not enough, because the reader would not see it.
 */
export function column(page: Page | Locator, name: RegExp | string): Locator {
    return page.getByRole('columnheader', { name }).or(page.locator('.cdn-stacked .fi-ta-cell-label:visible, .cdn-stacked td[data-label]:visible').filter({ hasText: name })).first();
}

/** Waits until dialogs, menus and messages have finished fading: half-transparent text is not what a reader gets. Endless animations are not waited for. */
export async function animationsFinished(page: Page): Promise<void> {
    await page.waitForFunction(() => document.getAnimations().every((animation) => animation.playState !== 'running'
        || animation.effect?.getComputedTiming().endTime === Infinity));
}

export async function expectAccessible(page: Page, scope?: string): Promise<void> {
    await animationsFinished(page);
    const builder = new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']);
    const results = await (scope ? builder.include(scope) : builder).analyze();
    const serious = results.violations.filter((v) => v.impact === 'serious' || v.impact === 'critical');
    expect(serious.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).slice(0, 3).join(' | ')}`)).toEqual([]);
}
