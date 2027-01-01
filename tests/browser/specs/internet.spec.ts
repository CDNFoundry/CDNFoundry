import { expect, test, type Page } from '@playwright/test';
import { adminPassword, animationsFinished, expectAccessible, openTab, settle, signIn } from './helpers';
import { internetAnswer, internetOff, internetOn, internetReset } from './internet-fixture';
import { measureTabs } from './sideways';

// Internet Intelligence for administrators, with its own data, which is removed again at the end.

test.describe.configure({ mode: 'serial' });

test.beforeAll(() => internetOn());
test.afterAll(() => internetReset());
test.beforeEach(async ({ page }) => signIn(page, 'admin', 'admin@browser.test', adminPassword));

async function sheet(page: Page, name: string): Promise<void> {
    await animationsFinished(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot(name);
    await page.locator('.fi-modal-window:visible').getByRole('button', { name: 'Close' }).last().click();
    await expect(page.locator('.fi-modal-window:visible')).toHaveCount(0);
}

test('the overview says how the targets are reached and routed', async ({ page }) => {
    internetOn();
    await page.goto('/admin/internet');
    await settle(page);
    await expect(page.getByTestId('internet-open-incidents').locator('tbody tr')).toHaveCount(2);
    await expect(page.getByTestId('internet-connectivity')).toContainText('2 of 3 edges');
    await expect(page.getByTestId('internet-routing')).toContainText('Not announced');
    await expect(page.getByTestId('internet-edges')).toContainText('edge-singapore-a');
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-internet-overview.png', { fullPage: true });
    await page.getByTestId('internet-open-incidents').getByRole('link').first().click();
    await expect(page).toHaveURL(/internet-targets\/\d+/);
});

test('a target shows its measurements, routes, changes and incidents', async ({ page }) => {
    await page.goto('/admin/internet-targets');
    await settle(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-internet-targets.png', { fullPage: true });
    await page.getByText('Office network').first().click();
    await expect(page).toHaveURL(/internet-targets\/\d+/);
    await settle(page);
    await expect(page.locator('main')).toContainText('Did not answer');
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-internet-target.png', { fullPage: true });
    await openTab(page.getByRole('tab', { name: /^Routing$/ }));
    await page.getByTestId('internet-route-details').first().click();
    await expect(page.getByTestId('internet-route-detail')).toBeVisible();
    await sheet(page, 'admin-internet-route.png');
});

test('a target is added, refused and removed', async ({ page }) => {
    await page.goto('/admin/internet-targets');
    await settle(page);
    await page.getByTestId('internet-target-create').click();
    const modal = page.locator('.fi-modal-window:visible');
    await modal.getByLabel(/What to watch/).fill('10.0.0.1');
    await modal.getByRole('button', { name: 'Watch target' }).click();
    await expect(modal).toContainText('It is not measured or looked up');
    await formSheet(page);
    await modal.getByLabel(/What to watch/).fill('AS64501');
    await modal.getByRole('button', { name: 'Watch target' }).click();
    await expect(modal).toHaveCount(0);
    const row = page.getByRole('row').filter({ hasText: 'AS64501' });
    await expect(row).toBeVisible();
    await row.locator('.fi-dropdown-trigger, .fi-ac-icon-btn-group').first().click();
    await page.getByRole('button', { name: 'Delete' }).or(page.getByRole('menuitem', { name: 'Delete' })).last().click();
    await page.locator('.fi-modal-window:visible').getByRole('button', { name: 'Delete target' }).click();
    await expect(row).toHaveCount(0);
});

async function formSheet(page: Page): Promise<void> {
    await animationsFinished(page);
    await expectAccessible(page);
    // Playwright scrolls the sheet when its click is briefly covered, which a reader's click never does. The picture starts at the top.
    await page.locator('.fi-modal-window:visible').evaluate((sheet) => [sheet, ...sheet.querySelectorAll('*')].forEach((element) => { element.scrollTop = 0; }));
    await expect(page).toHaveScreenshot('admin-internet-target-form.png');
}

test('an incident keeps what was measured apart from what is concluded', async ({ page }) => {
    await page.goto('/admin/internet-incidents');
    await settle(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-internet-incidents.png', { fullPage: true });
    await page.getByRole('row').filter({ hasText: 'does not answer from some edges' }).getByTestId('internet-incident-details').click();
    await expect(page.getByTestId('internet-incident-detail')).toContainText('Likely cause');
    await sheet(page, 'admin-internet-incident.png');
});

test('the history lists every measurement and routing change', async ({ page }) => {
    await page.goto('/admin/internet-measurements');
    await settle(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-internet-measurements.png', { fullPage: true });
    await page.getByTestId('internet-measurement-details').first().click();
    await expect(page.getByTestId('internet-measurement-detail')).toContainText('Path');
    await animationsFinished(page);
    await expectAccessible(page);
    await page.goto('/admin/internet-routing-changes');
    await settle(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-internet-routing-changes.png', { fullPage: true });
});

test('one address is measured from the edges and looked up', async ({ page }) => {
    await page.goto('/admin/internet-lookup');
    await settle(page);
    await page.getByTestId('internet-query').fill('127.0.0.1');
    await page.getByTestId('internet-measure').click();
    await expect(page.getByTestId('internet-refused')).toBeVisible();
    await page.getByTestId('internet-query').fill('8.8.8.8');
    await page.getByTestId('internet-measure').click();
    await expect(page.getByTestId('internet-results')).toBeVisible();
    await page.getByTestId('internet-lookup').click();
    await expect(page.getByTestId('internet-refused')).toHaveCount(0);
    internetAnswer();
    await expect(page.getByTestId('internet-lookup-result')).toContainText('Example Holdings');
    await expect(page.getByTestId('internet-results')).toContainText('No answer');
    await settle(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-internet-lookup.png', { fullPage: true });
    await page.getByTestId('internet-result-details').first().click();
    await expect(page.getByTestId('internet-measurement-detail')).toContainText('Path MTU');
    await animationsFinished(page);
    await expectAccessible(page);
});

test('no page of it scrolls sideways', async ({ page }, info) => {
    test.skip(info.project.name !== 'light-desktop', 'layout is the same in every project');
    test.setTimeout(300_000);
    const problems: string[] = [];
    await page.goto('/admin/internet-targets');
    await settle(page);
    const target = await page.locator('table tbody a').first().getAttribute('href');
    for (const path of ['/admin/internet', '/admin/internet-lookup', '/admin/internet-targets', '/admin/internet-incidents', '/admin/internet-measurements', '/admin/internet-routing-changes', target!]) {
        await measureTabs(page, path, problems);
    }
    expect(problems).toEqual([]);
});

test('the pages are gone while the feature is off', async ({ page }) => {
    internetOff();
    expect((await page.goto('/admin/internet'))?.status()).toBe(403);
    await page.goto('/admin');
    await settle(page);
    await expect(page.locator('.fi-sidebar-nav').getByText('Internet', { exact: true })).toHaveCount(0);
});
