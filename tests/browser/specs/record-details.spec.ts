import { expect, test } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

// A click on an audit or operation row opens its details sheet: every stored value, named and grouped.
for (const [path, name, button, detail, sections] of [
    ['/admin/audit-logs', 'audit', 'audit-row-details', 'audit-row-detail', ['Who', 'Subject', 'Record']],
    ['/admin/operations', 'operations', 'operation-row-details', 'operation-row-detail', ['Summary', 'Timing']],
] as const) {
    test(`${name} rows open their details sheet`, async ({ page }, info) => {
        await signIn(page, 'admin', 'admin@browser.test', adminPassword);
        await page.goto(path);
        await settle(page);

        await page.getByTestId(button).first().click();
        const sheet = page.getByTestId(detail);
        await expect(sheet).toBeVisible();
        for (const section of sections) {
            await expect(sheet.getByRole('region', { name: section, exact: true })).toBeVisible();
        }
        await expect(sheet).not.toContainText('_id');
        await expect(sheet).not.toContainText('{"');
        await expectAccessible(page);
        if (process.env.CDNF_BROWSER_REVIEW) {
            await page.screenshot({ path: `review/${info.project.name}-${name}-details.png`, fullPage: true });
        }
        await page.keyboard.press('Escape');
        await expect(sheet).toBeHidden();
    });
}

test('an audit subject is named, not numbered', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/audit-logs');
    await settle(page);
    const rows = page.locator('table tbody tr');
    await expect(rows.first()).toBeVisible();
    // A subject names the record (a domain, user, or setting group); it never falls back to a type and a number.
    await expect(page.getByRole('cell', { name: /^[A-Z][a-z ]+ #\d+$/ })).toHaveCount(0);
});
