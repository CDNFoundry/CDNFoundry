import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

// Verified crawlers: off for the platform at first, turned on by an administrator, then chosen on one domain. The seeded
// database is shared by every project, so the test leaves both switches off again.

async function setPlatform(page: Page, on: boolean): Promise<void> {
    await page.goto('/admin/platform-settings#settings-crawlers');
    await settle(page);
    const verify = page.getByRole('switch', { name: /Verify crawlers/ });
    if (await verify.getAttribute('aria-checked') !== String(on)) {
        await verify.click();
        await page.getByTestId('settings-save-button').click();
        await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
        await page.reload();
        await settle(page);
    }
}

test('the address lists and the domain choice appear only when the platform turns the feature on', async ({ page }) => {
    // One long path through both panels and the platform settings, close to the usual limit on a phone.
    test.setTimeout(120_000);
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);

    await setPlatform(page, false);
    await expect(page.getByTestId('crawler-lists')).toBeHidden();
    await page.goto('/admin/domains/1');
    await settle(page);
    await expect(page.getByText('Platform reputation', { exact: true })).toBeVisible();
    await expect(page.getByText('Verified crawlers', { exact: true })).toBeHidden();

    await setPlatform(page, true);
    const lists = page.getByTestId('crawler-lists');
    await expect(lists).toContainText('Bingbot');
    await expect(lists).toContainText('Perplexity-User');
    await expect(lists).not.toContainText('Google');
    await expectAccessible(page);

    await page.goto('/admin/domains/1');
    await settle(page);
    await page.getByTestId('overview-action-crawlers').click();
    const modal = page.locator('.fi-modal-window:visible');
    await expect(modal.getByRole('heading', { name: 'Let verified crawlers skip the challenge' })).toBeVisible();
    await expect(modal.getByText('It skips the challenge only')).toBeVisible();
    // DuckDuckGo calls its list full, so a false crawler can be named. Nothing but a log entry happens until someone chooses more.
    await expect(modal.getByText('False crawlers')).toBeVisible();
    await expect(modal.getByRole('combobox', { name: /False crawlers/ })).toHaveValue('log');
    await expect(modal.getByRole('switch', { name: /Search engines/ })).toHaveAttribute('aria-checked', 'true');
    await expect(modal.getByRole('switch', { name: /AI crawlers/ })).toHaveAttribute('aria-checked', 'false');
    await expectAccessible(page);
    await expect(modal).toHaveScreenshot('verified-crawlers-form.png');

    // Choosing neither group is allowed while false crawlers can be named: the domain then only acts on those.
    await modal.getByRole('switch', { name: /Search engines/ }).click();
    await modal.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText('Verified crawlers saved')).toBeVisible();
    await expect(page.getByText('Marking false crawlers', { exact: true })).toBeVisible();

    await page.reload();
    await settle(page);
    await page.getByTestId('overview-action-crawlers').click();
    await expect(modal.getByRole('switch', { name: /Search engines/ })).toHaveAttribute('aria-checked', 'false');
    await modal.getByRole('switch', { name: /Search engines/ }).click();
    await modal.getByRole('switch', { name: /AI crawlers/ }).click();
    await modal.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText('Verified crawlers saved')).toBeVisible();
    await expect(page.getByText('Search engines and AI crawlers', { exact: true })).toBeVisible();

    await page.getByTestId('overview-action-crawlers').click();
    await modal.getByRole('button', { name: 'Turn off', exact: true }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Turn off', exact: true }).click();
    await expect(page.getByText('Verified crawlers turned off')).toBeVisible();

    await setPlatform(page, false);
});
