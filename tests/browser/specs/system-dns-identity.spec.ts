import { expect, test } from '@playwright/test';
import { adminPassword, animationsFinished, expectAccessible, settle, signIn } from './helpers';

// The form of the platform's DNS identity. Nothing is saved here.

test('each nameserver of a customer pair has a line of its own', async ({ page }, info) => {
    await signIn(page, 'admin', 'admin@browser.test', adminPassword);
    await page.goto('/admin/system-dns-identity');
    await settle(page);
    await page.getByRole('button', { name: 'Add pair' }).click();
    const pair = page.locator('.fi-fo-repeater-item').filter({ has: page.getByRole('textbox', { name: 'First hostname' }) }).first();
    // With an IPv6 address the line holds one field more, and still stays one line.
    await pair.getByRole('textbox', { name: 'First IPv6' }).fill('2001:db8::53');
    await pair.getByRole('textbox', { name: 'First IPv6' }).blur();
    await expect(pair.getByText('First IPv6 routing')).toBeVisible();
    await animationsFinished(page);
    if (info.project.name.endsWith('-desktop')) {
        const top = async (label: string) => Math.round((await pair.getByText(label, { exact: false }).first().boundingBox())!.y);
        const [first, second] = [await top('First hostname'), await top('Second hostname')];
        for (const label of ['First IPv4', 'First IPv6', 'First IPv4 routing', 'First IPv6 routing']) {
            expect(Math.abs(await top(label) - first), label).toBeLessThan(4);
        }
        for (const label of ['Second IPv4', 'Second IPv6', 'Second IPv4 routing']) {
            expect(Math.abs(await top(label) - second), label).toBeLessThan(4);
        }
        expect(second).toBeGreaterThan(first + 40);
    }
    await expectAccessible(page);
    await pair.scrollIntoViewIfNeeded();
    await expect(pair).toHaveScreenshot('admin-dns-identity-pair.png');
});
