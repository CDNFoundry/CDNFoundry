import { expect, test } from '@playwright/test';
import { adminPassword, expectAccessible, openTab, settle, signIn, userPassword } from './helpers';

// The Log push tab on a domain page: its destinations, their state, the add form, and the frontend rules.

async function openLogPush(page: import('@playwright/test').Page): Promise<void> {
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto('/app/domains');
    await settle(page);
    // The first assigned domain is the seeded one that carries the destinations.
    await page.locator('table tbody tr a').first().click();
    await settle(page);
    // A click before the page is ready to react is lost, so it is repeated until the tab is open.
    const tab = page.getByRole('tab', { name: /Log push/ });
    await expect(async () => {
        await openTab(tab);
        await expect(tab).toHaveAttribute('aria-selected', 'true', { timeout: 3000 });
    }).toPass({ timeout: 20000 });
    await settle(page);
}

test('the log push tab shows each destination with its state', async ({ page }) => {
    await openLogPush(page);
    const rows = page.locator('table tbody tr');
    await expect(rows).toHaveCount(2);
    await expect(rows.getByText('Failing', { exact: true })).toBeVisible();
    await expect(rows.getByText('Active', { exact: true })).toBeVisible();
    // Long names are cut, never widen the table, and nothing hides the row actions.
    await expect(rows.first().getByRole('button', { name: /Send test/ })).toBeVisible();
    await expectAccessible(page);
});

test('the add form has an example in every input and a tooltip on the complex fields', async ({ page }) => {
    await openLogPush(page);
    await page.getByRole('button', { name: 'Add destination' }).click();
    const modal = page.locator('.fi-modal-window:visible');
    await expect(modal.getByRole('heading', { name: 'Add destination' })).toBeVisible();
    for (const input of await modal.locator('input[type=text], input[type=password], input[type=url], input:not([type])').all()) {
        if (await input.isVisible()) {
            expect((await input.getAttribute('placeholder')) ?? '', 'every visible text input shows an example').not.toEqual('');
        }
    }
    expect(await modal.locator('[x-tooltip]').count()).toBeGreaterThanOrEqual(3);
    // A private address is refused with a reason.
    await modal.getByLabel('Name').fill('Loopback attempt');
    await modal.getByLabel('Endpoint URL').fill('https://127.0.0.1/ingest');
    await modal.getByRole('button', { name: /Submit|Add|Create|Confirm/ }).last().click();
    await expect(page.getByText(/loopback|private|link-local/i)).toBeVisible();
    await page.keyboard.press('Escape');
});

test('the tab matches its snapshot', async ({ page }) => {
    await openLogPush(page);
    await expect(page).toHaveScreenshot('log-push-tab.png', { fullPage: true });
});

test('administrators can find disabled Log push and enable it from settings', async ({ page }) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/platform-settings#settings-log-push');
    await settle(page);
    const permission = page.getByRole('switch', { name: /Domain users can push logs to their own endpoint/ });
    const save = page.getByTestId('settings-save-button');
    if (await permission.getAttribute('aria-checked') === 'false') {
        await permission.click();
        await save.click();
        await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
        await page.reload();
        await settle(page);
    }
    await expect(permission).toHaveAttribute('aria-checked', 'true');
    await expect(save).toBeDisabled();
    await permission.click();
    await expect(save).toBeEnabled();
    await save.click();
    await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();

    await page.goto('/admin/domains/3?relation=log-push');
    await settle(page);
    await expect(page.getByRole('tab', { name: /^Log push(?: |$)/ })).toHaveAttribute('aria-selected', 'true');
    await expect(page.getByText('No log push destinations', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Add destination', exact: true })).toHaveCount(0);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('admin-disabled-log-push.png', { fullPage: true });
    await page.getByTestId('log-push-settings-action').click();
    await settle(page);
    await expect(permission).toHaveAttribute('aria-checked', 'false');
    await permission.focus();
    await page.keyboard.press('Space');
    await expect(save).toBeEnabled();
    await save.click();
    await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
    await page.reload();
    await settle(page);
    await expect(permission).toHaveAttribute('aria-checked', 'true');
    await expect(save).toBeDisabled();
    await page.goto('/admin/domains/3?relation=log-push');
    await settle(page);
    await expect(page.getByRole('button', { name: 'Add destination', exact: true })).toBeVisible();
});

async function setOpenTelemetry(page: import('@playwright/test').Page, on: boolean): Promise<void> {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/platform-settings#settings-log-push');
    await settle(page);
    const permission = page.getByRole('switch', { name: /Domain users can add OpenTelemetry destinations/ });
    if ((await permission.getAttribute('aria-checked')) !== String(on)) {
        await permission.click();
        await page.getByTestId('settings-save-button').click();
        await expect(page.getByText('Platform settings saved', { exact: true })).toBeVisible();
    }
    await page.context().clearCookies();
}

test('OpenTelemetry is offered only when allowed, and header fields stay out of autofill', async ({ page }) => {
    // On in a new installation, and left on at the end.
    await setOpenTelemetry(page, false);
    await openLogPush(page);
    await page.getByRole('button', { name: 'Add destination' }).click();
    const modal = page.locator('.fi-modal-window:visible');
    await expect(modal.locator('option[value="otlp"]')).toHaveCount(0);
    await page.keyboard.press('Escape');
    await page.context().clearCookies();

    await setOpenTelemetry(page, true);
    try {
        await openLogPush(page);
        await page.getByRole('button', { name: 'Add destination' }).click();
        await modal.getByRole('combobox', { name: 'Type' }).selectOption('otlp');
        await expect(modal.getByLabel(/OTLP endpoint/)).toBeVisible();
        await modal.getByRole('button', { name: 'Add header' }).click();
        const value = modal.getByLabel(/Header value/);
        await expect(value).toHaveAttribute('type', 'password');
        await expect(value).toHaveAttribute('autocomplete', 'new-password');
        await expect(value).toHaveAttribute('data-1p-ignore', 'true');
        await expect(value).toHaveAttribute('data-lpignore', 'true');
        await expectAccessible(page);
        // The form is taller than a phone screen, and a picture of the form alone would show the page behind its end.
        await expect(page).toHaveScreenshot('log-push-otlp-form.png');
        await page.keyboard.press('Escape');
        await page.context().clearCookies();
    } finally {
        await setOpenTelemetry(page, true);
    }
});
