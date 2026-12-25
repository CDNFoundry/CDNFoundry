import { mkdirSync } from 'node:fs';
import { expect, test } from '@playwright/test';
import { documentationCaptureDirectory as output } from '../specs/documentation-artifacts';

// Captures the Fleet web screenshots the documentation shows, from the disposable fixture vault, in both themes.
// Only an explicit documentation publication run writes to the documentation tree.

// The seasonal decoration follows the date, so these pages load without it. season.spec.ts covers it.
test.beforeEach(async ({ page }) => page.route('**/assets/season.js', (route) => route.fulfill({ contentType: 'text/javascript', body: '' })));

const scenes = [['overview', '/'], ['nodes', '/nodes'], ['topology', '/topology'], ['map', '/fixture/map'], ['backups', '/backups'], ['security', '/fixture/security-patch'], ['design', '/fixture/design']] as const;

for (const [name, path] of scenes) {
    test(`documentation screenshot fleet ${name}`, async ({ page }, info) => {
        test.skip(!info.project.name.endsWith('-desktop'), 'documentation screenshots use the desktop width');
        const scheme = info.project.name.startsWith('dark') ? 'dark' : 'light';
        await page.goto(path);
        await page.waitForLoadState('networkidle');
        if (name === 'backups') {
            await page.getByRole('button', { name: 'Refresh backups' }).click();
            await expect(page.getByText('Finished', { exact: true })).toBeVisible({ timeout: 30_000 });
            await page.goto('/backups');
            await expect(page.getByRole('region', { name: 'Recent backups' })).toContainText('Succeeded');
        }
        if (name === 'security') {
            // The fixture leaves a verified patch as a check would; no check reaches GitHub or the checkout.
            await page.getByRole('link', { name: 'Open Security' }).click();
            await expect(page.getByRole('region', { name: 'Fixes in the patch' })).toBeVisible();
        }
        if (name === 'design') {
            // The fixture chooses a design for the seeded nodes, so the picture shows filled and free places.
            await page.getByRole('link', { name: 'Open the design' }).click();
            await expect(page.getByTestId('place-map')).toBeVisible();
        }
        mkdirSync(`${output}/${scheme}`, { recursive: true });
        await page.screenshot({ path: `${output}/${scheme}/fleet-${name}.png` });
    });
}

test('documentation screenshot fleet node changes', async ({ page }, info) => {
    test.skip(!info.project.name.endsWith('-desktop'), 'documentation screenshots use the desktop width');
    const scheme = info.project.name.startsWith('dark') ? 'dark' : 'light';
    const capture = async (name: string) => {
        await page.locator('#change').evaluate((heading) => heading.scrollIntoView());
        mkdirSync(`${output}/${scheme}`, { recursive: true });
        await page.screenshot({ path: `${output}/${scheme}/fleet-${name}.png` });
    };
    // A host that is planned and not installed shows the plan of adding it; an installed PoP shows removal and role changes.
    await page.goto('/nodes/dns-2');
    await expect(page.getByRole('heading', { name: 'Add to the fleet' })).toBeVisible();
    await capture('node-add');
    await page.goto('/fixture/installed');
    await page.getByRole('link', { name: 'Open the installed PoP' }).click();
    await expect(page.getByRole('heading', { name: 'Remove from the fleet' })).toBeVisible();
    await capture('node-change');
});

// Runs last: it starts an action that holds the fixture's write lock until the server stops.
test('documentation screenshot fleet rolling upgrade', async ({ page }, info) => {
    test.skip(!info.project.name.endsWith('-desktop'), 'documentation screenshots use the desktop width');
    const scheme = info.project.name.startsWith('dark') ? 'dark' : 'light';
    await page.goto('/fixture/rolling-upgrade');
    await page.getByRole('link', { name: 'Open the rolling upgrade' }).click();
    await expect(page.getByTestId('job-state')).toContainText('Running');
    await expect(page.locator('[data-step][data-state="running"]')).toHaveCount(1);
    await page.waitForLoadState('load');
    mkdirSync(`${output}/${scheme}`, { recursive: true });
    await page.screenshot({ path: `${output}/${scheme}/fleet-rolling-upgrade.png` });
});
