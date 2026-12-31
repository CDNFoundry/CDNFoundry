import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

// Listed networks: off for the platform at first, turned on by an administrator together with a list, then chosen on one
// domain. The seeded database is shared by every spec of a project, so the test leaves the switches off again.

async function setPlatform(page: Page, on: boolean): Promise<void> {
    await page.goto('/admin/platform-settings#settings-threat-lists');
    await settle(page);
    let changed = false;
    for (const name of [/Spamhaus DROP/, /Let domains act on listed networks/]) {
        const control = page.getByRole('switch', { name });
        if (await control.getAttribute('aria-checked') !== String(on)) {
            await control.click();
            changed = true;
        }
    }
    if (changed) {
        await page.getByTestId('settings-save-button').click();
        await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
        await page.reload();
        await settle(page);
    }
}

test('a domain chooses what happens to listed networks, starting with log', async ({ page }) => {
    // One long path through the platform settings and the domain page, close to the usual limit on a phone.
    test.setTimeout(120_000);
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);

    await setPlatform(page, false);
    await page.goto('/admin/domains/1');
    await settle(page);
    await expect(page.getByTestId('overview-action-listed-networks')).toBeHidden();

    await setPlatform(page, true);
    await expectAccessible(page);
    await page.goto('/admin/domains/1');
    await settle(page);
    await page.getByTestId('overview-action-listed-networks').click();
    const modal = page.locator('.fi-modal-window:visible');
    await expect(modal.getByRole('heading', { name: 'Act on visitors from listed networks' })).toBeVisible();
    await expect(modal.getByText('Start with Log.')).toBeVisible();
    await expect(modal.getByTestId('listed-networks-recent')).toBeHidden();
    const action = modal.getByRole('combobox', { name: 'A visitor from a listed network' });
    await expect(action).toHaveValue('log');
    await expectAccessible(page);
    await expect(modal).toHaveScreenshot('listed-networks-form.png');
    await modal.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText('Listed networks saved')).toBeVisible();
    await expect(page.getByText('Logging', { exact: true })).toBeVisible();

    // The seeded stack has no ClickHouse here, so the sheet says so and the choice still works.
    await page.getByTestId('overview-action-listed-networks').click();
    await expect(modal.getByTestId('listed-networks-recent')).toBeVisible();
    await action.selectOption('block');
    await expect(modal).toHaveScreenshot('listed-networks-chosen.png');
    await modal.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText('Blocking', { exact: true })).toBeVisible();

    await page.getByTestId('overview-action-listed-networks').click();
    await modal.getByRole('button', { name: 'Turn off', exact: true }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Turn off', exact: true }).click();
    await expect(page.getByText('Listed networks turned off')).toBeVisible();

    await setPlatform(page, false);
});
