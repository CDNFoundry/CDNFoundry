import { expect, test, type Page } from '@playwright/test';
import { adminPassword, expectAccessible, settle, signIn } from './helpers';

// Account protection: the settings, the freeze and its banner, confirming again, and token networks. Every test leaves
// the protections off and the freeze lifted, because the other specs share the stack.

async function openAdmin(page: Page, path: string): Promise<void> {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto(path);
    await settle(page);
}

async function expectNoSidewaysScroll(page: Page): Promise<void> {
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
}

test('requiring two-factor sign-in without having it is refused beside the field', async ({ page }) => {
    await openAdmin(page, '/admin/platform-settings#settings-protection');
    await page.getByRole('switch', { name: /^Require two-factor sign-in for administrators/ }).click();
    await page.getByTestId('settings-save-button').click();
    await settle(page);
    await expect(page.getByText('Set up two-factor sign-in on your own account before requiring it.')).toBeVisible();
    await expectNoSidewaysScroll(page);
    await expectAccessible(page);
});

test('the freeze shows a banner, refuses a change and is lifted again', async ({ page }) => {
    // Lifting the freeze must never run out of time: every later test on this stack would be refused.
    test.slow();
    await openAdmin(page, '/admin/platform-settings');
    await page.getByRole('button', { name: 'Freeze changes' }).click();
    const sheet = page.locator('.fi-modal-window:visible');
    await sheet.getByRole('textbox', { name: /^Reason/ }).fill('Examining an incident');
    await expectAccessible(page);
    await sheet.getByRole('button', { name: 'Freeze changes' }).click();
    await expect(page.getByTestId('freeze-banner')).toContainText('Examining an incident');
    await settle(page);
    try {
        await expectNoSidewaysScroll(page);
        await expectAccessible(page);
        await page.goto('/admin/tokens');
        await settle(page);
        await expect(page.getByTestId('freeze-banner')).toBeVisible();
        await page.getByTestId('token-name').fill('while-frozen');
        await page.getByTestId('token-create-button').click();
        await expect(page.getByText('Change refused')).toBeVisible();
    } finally {
        await page.goto('/admin/platform-settings');
        await settle(page);
        await page.getByRole('button', { name: 'Lift freeze' }).click();
        await page.locator('.fi-modal-window:visible').getByRole('button', { name: 'Lift freeze' }).click();
        // Lifting asks again when the sign-in is older than the confirmation window.
        const confirm = page.getByRole('link', { name: 'Confirm', exact: true }).or(page.getByRole('button', { name: 'Confirm', exact: true }));
        await Promise.race([confirm.waitFor(), page.getByTestId('freeze-banner').waitFor({ state: 'detached' })]);
        if (await confirm.isVisible()) {
            await confirm.click();
            await page.getByTestId('confirm-secret').fill(adminPassword);
            await page.getByTestId('confirm-submit').click();
            await settle(page);
            await page.getByRole('button', { name: 'Lift freeze' }).click();
            await page.locator('.fi-modal-window:visible').getByRole('button', { name: 'Lift freeze' }).click();
        }
    }
    await expect(page.getByTestId('freeze-banner')).toHaveCount(0);
});

test('the confirmation page refuses a wrong password and accepts the right one', async ({ page }) => {
    await openAdmin(page, '/admin/confirm?back=/admin/tokens');
    await expectNoSidewaysScroll(page);
    await expectAccessible(page);
    await page.getByTestId('confirm-secret').fill('not-the-password');
    await page.getByTestId('confirm-submit').click();
    await expect(page.getByRole('alert').filter({ hasText: 'That is not your password' })).toBeVisible();
    await page.getByTestId('confirm-secret').fill(adminPassword);
    await page.getByTestId('confirm-submit').click();
    await page.waitForURL((url) => url.pathname === '/admin/tokens');
});

test('a token limited to networks shows them and a bad network is refused', async ({ page }) => {
    await openAdmin(page, '/admin/tokens');
    await page.getByTestId('token-name').fill('office-only');
    await page.getByTestId('token-networks').fill('192.0.2.0/99');
    await page.getByTestId('token-create-button').click();
    await expect(page.getByText('Enter an IPv4 or IPv6 address or CIDR network.')).toBeVisible();
    await page.getByTestId('token-networks').fill('192.0.2.0/24 2001:db8::/32');
    await page.getByTestId('token-create-button').click();
    await expect(page.getByText('192.0.2.0/24, 2001:db8::/32')).toBeVisible();
    const token = page.getByTestId('token-secret-value');
    await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
    await page.getByTestId('token-secret-copy').click();
    await expect(page.getByTestId('token-secret').getByRole('status')).toHaveText('Copied');
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe((await token.textContent())?.trim());
    await page.evaluate(() => { navigator.clipboard.writeText = () => Promise.reject(new Error('denied')); });
    await page.getByTestId('token-secret-copy').click();
    await expect(page.getByTestId('token-secret').getByRole('status')).toContainText('Not copied');
    // The message stays while the pointer is on it. Otherwise it can fade out during the check, and half-faded text has too little contrast.
    await page.locator('.fi-no-notification', { hasText: 'Token created' }).hover();
    await expectNoSidewaysScroll(page);
    await expectAccessible(page);
});
