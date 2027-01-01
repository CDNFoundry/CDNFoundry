import type { Page } from '@playwright/test';
import { openTab, settle } from './helpers';

// Measures whether anything on a page scrolls sideways or is cut, from a small phone to a wide desktop.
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

export async function measure(page: Page, where: string, problems: string[]): Promise<void> {
    for (const width of WIDTHS) {
        await page.setViewportSize({ width, height: 900 });
        await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
        for (const problem of await sideways(page)) problems.push(`${where} at ${width}: ${problem}`);
    }
    await page.setViewportSize({ width: 1440, height: 900 });
}

export async function measureTabs(page: Page, path: string, problems: string[]): Promise<void> {
    await page.goto(path);
    await settle(page);
    await measure(page, path, problems);
    const tabs = page.locator('.fi-sc-tabs [role=tab]:visible, .fi-resource-relation-managers [role=tab]:visible, main .fi-tabs [role=tab]:visible, main .fi-tabs .fi-tabs-item:visible');
    const labels = [...new Set((await tabs.allInnerTexts()).map((text) => text.trim().split('\n')[0]).filter(Boolean))];
    for (const label of labels) {
        await openTab(page.locator('main .fi-tabs-item:visible', { hasText: label }).first());
        await settle(page);
        await measure(page, `${path} tab ${label}`, problems);
    }
}
