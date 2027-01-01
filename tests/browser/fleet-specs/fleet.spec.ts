import { expect, test, type Page } from '@playwright/test';
import { expectAccessible } from '../specs/helpers';

/*
 * The local fleet web: every page loads, is accessible, fits the width, and every action behaves. Nothing reaches a real
 * host: the fixture's nodes point at a closed local port, so checks fail fast the way an outage would.
 */

// The seasonal decoration follows the date, so these pages load without it. season.spec.ts covers it.
test.beforeEach(async ({ page }) => page.route('**/assets/season.js', (route) => route.fulfill({ contentType: 'text/javascript', body: '' })));

const pages = [
    ['overview', '/'], ['nodes', '/nodes'], ['inventory', '/inventory'], ['topology', '/topology'], ['design', '/design'], ['security', '/security'], ['upgrade', '/upgrade'], ['rollout', '/rollout'],
    ['config', '/config'], ['rollback', '/rollback'], ['backups', '/backups'], ['ha', '/ha'], ['secrets', '/secrets'], ['history', '/history'],
    ['node-detail', '/nodes/pop-singapore-a'], ['network', '/network'], ['databases', '/databases'], ['clusters', '/clusters'],
] as const;

function collect(page: Page): string[] {
    const problems: string[] = [];
    page.on('pageerror', (e) => problems.push(`script error: ${e.message}`));
    page.on('console', (m) => m.type() === 'error' && problems.push(`console: ${m.text()}`));
    page.on('response', (r) => r.status() >= 500 && problems.push(`${r.url()} returned ${r.status()}`));
    return problems;
}

/** Neither the page nor any box in it scrolls sideways, also in the sections that are closed at first. */
async function noHorizontalOverflow(page: Page): Promise<void> {
    const sections = await page.locator('main details:not([open])').elementHandles();
    await Promise.all(sections.map((section) => section.evaluate((details) => ((details as HTMLDetailsElement).open = true))));
    await expect.poll(() => page.evaluate(() => [...document.querySelectorAll('body *')]
        .filter((box) => ['auto', 'scroll'].includes(getComputedStyle(box).overflowX) && box.scrollWidth > box.clientWidth + 1)
        .map((box) => `${box.tagName.toLowerCase()}.${box.className} ${box.getAttribute('aria-label') ?? ''}: ${box.scrollWidth} in ${box.clientWidth}`)), 'a box scrolls sideways').toEqual([]);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow, 'the page scrolls sideways').toBeLessThanOrEqual(0);
    await Promise.all(sections.map((section) => section.evaluate((details) => ((details as HTMLDetailsElement).open = false))));
}

/** On a phone the links stand behind the Menu button. */
async function navigate(page: Page, label: string): Promise<void> {
    const menu = page.getByRole('button', { name: 'Menu', exact: true });
    if (await menu.isVisible()) await menu.click();
    await page.getByRole('navigation', { name: 'Fleet' }).getByRole('link', { name: label, exact: true }).click();
}

for (const [name, path] of pages) {
    test(`page ${name}`, async ({ page }) => {
        const problems = collect(page);
        const response = await page.goto(path);
        expect(response?.status()).toBe(200);
        await expect(page.locator('h1')).toHaveCount(1);
        await expect(page.locator('main')).toBeVisible();
        await expectAccessible(page);
        await noHorizontalOverflow(page);
        await expect(page).toHaveScreenshot(`${name}.png`, { fullPage: true });
        expect(problems).toEqual([]);
    });
}

test('backup history refresh shows full snapshot IDs and remains usable on a phone', async ({ page }) => {
    await page.goto('/backups');
    await page.getByRole('button', { name: 'Refresh backups' }).click();
    await expect(page).toHaveURL(/\/jobs\//);
    await expect(page.getByText('Finished')).toBeVisible({ timeout: 30_000 });
    await page.goto('/backups');
    const history = page.getByRole('region', { name: 'Recent backups' });
    await expect(history.getByText('a'.repeat(64), { exact: true })).toBeVisible();
    await expect(history.getByText('Succeeded', { exact: true })).toBeVisible();
    await expect(history.getByText('Failed', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Back up now', exact: true })).toBeVisible();
    await noHorizontalOverflow(page);
    await expectAccessible(page);
    await expect(page).toHaveScreenshot('backups-history.png', { fullPage: true });
});

test('navigation reaches every page and marks the current one', async ({ page }) => {
    await page.goto('/');
    for (const [label, path] of [['Nodes', '/nodes'], ['Inventory', '/inventory'], ['Topology', '/topology'], ['Design', '/design'], ['Network', '/network'], ['Databases', '/databases'], ['Clusters', '/clusters'], ['Security', '/security'], ['Upgrade', '/upgrade'], ['Rollout', '/rollout'], ['Config', '/config'], ['Rollback', '/rollback'],
        ['Backups', '/backups'], ['HA', '/ha'], ['Secrets', '/secrets'], ['History', '/history'], ['Overview', '/']] as const) {
        await navigate(page, label);
        await expect(page).toHaveURL(new RegExp(`${path === '/' ? '/$' : path}$`));
        await expect(page.locator('nav a[aria-current=page]')).toHaveText(label);
    }
});

test('keyboard users can tab to the navigation with a visible focus ring', async ({ page }) => {
    await page.goto('/');
    await page.keyboard.press('Tab');
    const outline = await page.evaluate(() => getComputedStyle(document.activeElement as Element).outlineStyle);
    expect(outline).not.toBe('none');
});

test('the phone menu opens from its button and closes with Escape', async ({ page }, info) => {
    await page.goto('/');
    const menu = page.locator('[data-menu-toggle]');
    const links = page.locator('#fleet-nav');
    if (info.project.name.endsWith('desktop')) {
        await expect(menu).toBeHidden();
        await expect(links).toBeVisible();
        return;
    }
    await expect(links).toBeHidden();
    await menu.click();
    await expect(links).toBeVisible();
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    await expect(page.locator('.side')).toHaveScreenshot('menu.png');
    await page.keyboard.press('Escape');
    await expect(links).toBeHidden();
    await expect(menu).toBeFocused();
});

test('overview draws the topology with an accessible name and every seeded node', async ({ page }) => {
    await page.goto('/');
    const svg = page.getByRole('group', { name: /^Fleet map: / });
    await expect(svg).toBeVisible();
    await expect(svg).toHaveAttribute('aria-label', /control-1 \(control, /);
    await expect(svg).toHaveAttribute('aria-label', /pop-frankfurt-with-a-very-long-point-of-presence-name \(edge, /);
});

test('run check starts a job, shows its progress page, and ends with the unreachable nodes under needs attention', async ({ page }) => {
    await page.goto('/');
    await expect(page.getByText('Nothing has been checked in this session')).toBeVisible();
    await page.getByRole('button', { name: 'Run check of the whole stack' }).click();
    await expect(page).toHaveURL(/\/jobs\//);
    await expect(page.getByText('Finished')).toBeVisible({ timeout: 30_000 });
    await expectAccessible(page);
    // Every host is a task on the page, all ticked, and the progress count says so.
    await expect(page.getByTestId('job-tasks').locator('li[data-step]')).toHaveCount(6);
    await expect(page.getByTestId('job-tasks').locator('li[data-state=failed], li[data-state=ok]')).toHaveCount(6);
    await expect(page.getByTestId('job-count')).toHaveText('6 of 6 steps');
    await page.goto('/');
    await expect(page.getByText(/control-1: Host reachable/)).toBeVisible();
    await expect(page.getByText('Healthy at last check')).toBeVisible();
    await expect(page.locator('.attention li').first()).toBeVisible();
});

test('adding a node whose host cannot be reached reports the error and keeps the form usable', async ({ page }) => {
    await page.goto('/nodes');
    const form = page.locator('form[action="/nodes/add"]');
    await form.getByLabel('Name').fill('pop-new');
    await form.getByLabel('Role').selectOption('edge');
    await form.getByLabel('Public IPv4').fill('127.0.0.1');
    await form.getByLabel('SSH port').fill('1');
    await form.getByRole('button', { name: 'Add node and show plan' }).click();
    await expect(page.getByRole('alert')).toContainText(/host key|Could not read/i);
    await expectAccessible(page);
});

test('the nodes page shows the one Fleet public key to copy to a host before adding it, and never a private key', async ({ page }) => {
    await page.goto('/nodes');
    const key = page.getByLabel('Fleet SSH public key');
    await expect(key).toContainText(/^ssh-ed25519 \S+ cdnfoundry-fleet$/);
    await expect(page.getByText('before you add it here')).toBeVisible();
    await expect(page.getByLabel('SSH private key')).toHaveCount(0);
    expect(await page.content()).not.toContain('PRIVATE KEY');
    await expectAccessible(page);
});

test('node page shows the plan with the PoP enrollment step and asks for its location', async ({ page }) => {
    await page.goto('/nodes/pop-singapore-a');
    await expect(page.getByText('pop-singapore-a: enroll')).toBeVisible();
    await expect(page.locator('form[action$="/bootstrap"]').getByLabel('Country code')).toHaveValue('US');
    await expect(page.getByRole('button', { name: 'Install and start this node' })).toBeEnabled();
});

test('destructive actions cannot be submitted without their typed confirmation', async ({ page }) => {
    await page.goto('/secrets');
    const form = page.locator('form').filter({ has: page.getByRole('button', { name: 'Rotate and deploy' }) });
    const field = form.getByLabel(/Type ROTATE to confirm/);
    await field.fill('yes');
    await page.getByRole('button', { name: 'Rotate and deploy' }).click();
    await expect(page).toHaveURL(/\/secrets$/);
    expect(await field.evaluate((el: HTMLInputElement) => el.validity.patternMismatch)).toBe(true);
    await page.goto('/ha');
    await expect(page.getByText(/Deploy .* first|Add exactly one control node/)).toBeVisible();
});

test('restore refuses a wrong confirmation with a readable error', async ({ page }) => {
    await page.goto('/backups');
    const form = page.locator('form[action="/backups/restore"]');
    await form.getByLabel(/^Snapshot ID/).fill('a'.repeat(64));
    await form.getByLabel(/Type RESTORE/).fill('RESTORE');
    // The pattern needs the phrase and a snapshot ID, so the browser blocks a bare word before it is sent.
    await form.getByRole('button', { name: 'Restore' }).click();
    await expect(page).toHaveURL(/\/backups$/);
    expect(await form.getByLabel(/Type RESTORE/).evaluate((el: HTMLInputElement) => el.validity.patternMismatch)).toBe(true);
    // A well-formed phrase for a different snapshot passes the browser; the server wants the exact snapshot it was given.
    await form.getByLabel(/^Snapshot ID/).fill('a'.repeat(64));
    await form.getByLabel(/Type RESTORE/).fill('RESTORE ' + 'b'.repeat(64));
    await form.getByRole('button', { name: 'Restore' }).click();
    await expect(page.getByRole('alert')).toContainText('Type exactly: RESTORE ' + 'a'.repeat(64));
    await expectAccessible(page);
});

test('upgrade offers the release of the checkout with one button, and refuses an unsigned pasted manifest', async ({ page }) => {
    await page.goto('/upgrade');
    await expect(page.getByRole('button', { name: /^Use release .* for the first install$/ })).toBeVisible();
    await expect(page.getByLabel('Release public key (PEM)')).toBeHidden();
    await page.getByText('I sign releases myself').click();
    const form = page.locator('form').filter({ has: page.getByRole('button', { name: 'Use this manifest' }) });
    await form.getByLabel('Signed release manifest (JSON)').fill('{"manifest": {"release": "v9"}}');
    await page.getByRole('button', { name: 'Use this manifest' }).click();
    await expect(page.getByRole('alert')).toContainText(/signed|release/);
    await expectAccessible(page);
});

test('history lists the seeded action with its operator', async ({ page }) => {
    await page.goto('/history');
    await expect(page.getByText('fixture: Seed the browser fixture')).toBeVisible();
});

test('a link or button on every page leads somewhere that exists', async ({ page, request }) => {
    // Each target is requested once: the map and the menu repeat the same links on several pages.
    const checked = new Set<string>();
    for (const [, path] of pages) {
        await page.goto(path);
        const hrefs = await page.locator('main a[href]').evaluateAll((links) => links.map((l) => (l as HTMLAnchorElement).getAttribute('href') ?? ''));
        for (const href of hrefs.filter((h) => h.startsWith('/') && !checked.has(h))) {
            checked.add(href);
            expect((await request.get(href)).status(), `${path} links to ${href}`).toBe(200);
        }
    }
});


test('the action page filters its log and offers the log as a download', async ({ page }) => {
    await page.goto('/');
    await page.getByRole('button', { name: 'Run check of the whole stack' }).click();
    await expect(page.getByText('Finished')).toBeVisible({ timeout: 30_000 });
    const log = page.getByTestId('job-log');
    await expect(log).toContainText('control-1:');
    await page.getByLabel('Filter the log').fill('monitoring-1');
    await expect(log).toContainText('monitoring-1');
    await expect(log).not.toContainText('dns-2');
    await page.getByLabel('Filter the log').fill('no such line');
    await expect(log).toHaveText('No log line matches the filter.');
    await expect(page.getByRole('link', { name: 'Download log' })).toHaveAttribute('href', /\/jobs\/\w+\/log\.txt$/);
});

test('once the result of an action was opened, no page keeps announcing it', async ({ page }) => {
    await page.goto('/');
    await page.getByRole('button', { name: 'Run check of the whole stack' }).click();
    await expect(page).toHaveURL(/\/jobs\//);
    await expect(page.getByText('Finished')).toBeVisible({ timeout: 30_000 });
    await page.goto('/nodes');
    await expect(page.getByTestId('running-banner')).toHaveCount(0);
    await expect(page.getByTestId('finished-banner')).toHaveCount(0);
});

test('inventory asks for a first read and the nodes page lists the live columns', async ({ page }) => {
    await page.goto('/inventory');
    await expect(page.getByText('has not read any host')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Read hardware of every host' })).toBeVisible();
    await page.goto('/nodes');
    // A phone shows one card per node, with the column name over each value.
    for (const name of ['Memory', 'Cores']) {
        await expect(page.getByRole('columnheader', { name }).or(page.locator(`.is-stacked td[data-label="${name}"]`)).first()).toBeVisible();
    }
});

test('the topology page lists the finding of the seeded fleet with its fix and names the next node', async ({ page }) => {
    await page.goto('/topology');
    const finding = page.locator('[data-rule="nameservers-locations"]');
    await expect(finding).toContainText('ns1 and ns2 depend on frankfurt');
    await expect(finding.getByRole('link', { name: 'dns-1' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Next node' })).toBeVisible();
    await expect(page.getByLabel('Commands to add the next node')).toContainText('add-node --node dns-');
    await expect(page.getByRole('region', { name: 'How each role is installed' })).toContainText('Its own commands');
    await page.getByRole('button', { name: 'Read the nameserver pairs' }).click();
    await expect(page).toHaveURL(/\/jobs\//);
    await expect(page.getByTestId('job-state')).toContainText('Failed', { timeout: 30_000 });
    await page.goto('/topology');
    await expect(page.getByText('were not read')).toBeVisible();
});

test('the private network links show every path and state, and the check runs', async ({ page }) => {
    const problems = collect(page);
    await page.goto('/fixture/links');
    const links = page.getByRole('region', { name: 'Private network links' });
    await expect(links.getByRole('row').filter({ hasText: 'fx-standby' })).toContainText('Up');
    await expect(links.getByRole('row').filter({ hasText: 'fx-edge-as-1' })).toContainText('no recent handshake');
    await expect(links.getByRole('row').filter({ hasText: 'fx-usage' })).toContainText('Not checked');
    await expect(links.getByRole('row').filter({ hasText: 'fx-hub-as' })).toContainText('network apply');
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    await expect(page).toHaveScreenshot('network-links.png', { fullPage: true });
    await page.getByRole('button', { name: 'Check the links' }).click();
    await expect(page).toHaveURL(/\/jobs\//);
    await expect(page.getByTestId('job-state')).toContainText('Finished', { timeout: 30_000 });
    expect(problems).toEqual([]);
});

test('every map host opens its details, with a link to its page', async ({ page }) => {
    await page.goto('/');
    await page.getByRole('button', { name: 'Reset view' }).click();
    await page.getByRole('button', { name: /^pop-singapore-a, / }).click();
    await expect(page.locator('.map-detail:not([hidden])')).toContainText('Version');
    await page.getByRole('link', { name: 'Open the node page' }).click();
    await expect(page).toHaveURL(/\/nodes\/pop-singapore-a$/);
    await expect(page.getByRole('heading', { name: 'Hardware and system' })).toBeVisible();
});

test('the config page saves the backup setting and refuses a log host that does not exist', async ({ page }) => {
    await page.goto('/config');
    await noHorizontalOverflow(page);
    const backups = page.locator('form[action="/config/feature/backups"]');
    await backups.getByLabel('Backups').selectOption('control');
    await backups.getByLabel(/^Repository/).fill('s3:https://storage.example/bucket/cdnfoundry');
    await backups.getByRole('button', { name: 'Save backups' }).click();
    await expect(page.locator('.flash')).toContainText('Backups settings saved');
    await expect(page.locator('form[action="/config/feature/backups"] select[name="mode"]')).toHaveValue('control');
    await backups.getByLabel('Backups').selectOption('disabled');
    await backups.getByRole('button', { name: 'Save backups' }).click();
    await expect(page.locator('.flash')).toContainText('Backups settings saved');
    const logs = page.locator('form[action="/config/feature/logs"]');
    await logs.getByLabel('Central logs').selectOption('centralized');
    await logs.getByRole('button', { name: 'Save central logs' }).click();
    await expect(page.getByRole('alert')).toContainText('existing log host');
    await expectAccessible(page);
});

test('management networks take several CIDRs and are added and removed one at a time', async ({ page }) => {
    await page.goto('/config');
    await expect(page.getByTestId('management-networks-open')).toBeVisible();
    await page.getByTestId('management-network-input').fill('198.51.100.0/24, 2001:db8::/32 203.0.113.7');
    await page.getByRole('button', { name: 'Add', exact: true }).click();
    await expect(page.locator('.flash')).toContainText('Management networks updated');
    const table = page.getByRole('region', { name: 'Management networks' });
    await expect(table.locator('code')).toHaveText(['198.51.100.0/24', '2001:db8::/32', '203.0.113.7/32']);
    await noHorizontalOverflow(page);
    await expectAccessible(page);
    await page.getByRole('button', { name: 'Remove 203.0.113.7/32' }).click();
    await expect(table.locator('code')).toHaveText(['198.51.100.0/24', '2001:db8::/32']);
    await page.getByTestId('management-network-input').fill('0.0.0.0/0');
    await page.getByRole('button', { name: 'Add', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('0.0.0.0/0');
    await page.goto('/config');
    await page.getByRole('button', { name: 'Remove 198.51.100.0/24' }).click();
    await page.getByRole('button', { name: 'Remove 2001:db8::/32' }).click();
    await expect(page.getByTestId('management-networks-open')).toBeVisible();
});

test('recovery offers the fleet and one host, and reports missing saved keys', async ({ page }) => {
    await page.goto('/nodes/pop-singapore-a');
    await expect(page.getByRole('button', { name: 'Recover this host', exact: true })).toBeEnabled();
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    await page.goto('/nodes');
    await page.getByRole('button', { name: 'Recover all enabled hosts', exact: true }).click();
    await expect(page).toHaveURL(/\/jobs\//);
    await expect(page.locator('[data-state="failed"]')).toBeVisible({ timeout: 30_000 });
    await expect(page.locator('main')).toContainText('existing runtime material is missing from the vault');
    await expectAccessible(page);
    await noHorizontalOverflow(page);
});

test('the config plan button answers with the plan or says plainly why it cannot render one', async ({ page }) => {
    await page.goto('/config');
    await page.getByRole('button', { name: 'Show the plan' }).click();
    // The seeded fleet has a node name too long for a certificate, so the render fails and the page must say so with a way back.
    await expect(page.getByRole('heading', { name: /^(Plan|Action failed)$/ })).toBeVisible();
    await expect(page.getByRole('link', { name: /^Back to/ })).toBeVisible();
    await noHorizontalOverflow(page);
    await expectAccessible(page);
});

test('the security page shows a verified patch with its fixes and checks, then its install plan', async ({ page }) => {
    const problems = collect(page);
    await page.goto('/fixture/security-patch');
    await page.getByRole('link', { name: 'Open Security' }).click();
    await expect(page).toHaveURL(/\/security$/);
    const fixes = page.getByRole('region', { name: 'Fixes in the patch' });
    await expect(page.getByRole('heading', { name: 'Security patch v2.0.2', level: 2 })).toBeVisible();
    await expect(page.getByText('Includes v2.0.1, v2.0.2.')).toBeVisible();
    await expect(fixes.getByRole('link', { name: 'GHSA-aaaa-bbbb-cccc' })).toHaveAttribute('href', 'https://github.com/advisories/GHSA-aaaa-bbbb-cccc');
    await expect(fixes.getByText('postgres@eeeeeeeeeeee')).toBeVisible();
    for (const check of ['Signed by the project', 'Built by CDNFoundry CI', 'Only dependencies and image digests change', 'No database change', 'No configuration change']) {
        await expect(page.getByRole('list', { name: 'Checks Fleet made' }).getByText(check, { exact: true })).toBeVisible();
    }
    await expect(page.getByRole('heading', { name: 'Needs attention' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Turn on automatic security patches' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Known vulnerabilities', level: 2 })).toBeVisible();
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    await expect(page).toHaveScreenshot('security-patches-verified.png', { fullPage: true });

    await page.getByRole('button', { name: 'Show the plan for v2.0.2' }).click();
    await expect(page.locator('h1')).toHaveText('Install plan for v2.0.2');
    await expect(page.getByText('CDNF_CORE_IMAGE:')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Install v2.0.2' })).toBeVisible();
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    expect(problems).toEqual([]);
});

test('the old Security patches address opens the Security page', async ({ page }) => {
    await page.goto('/patches');
    await expect(page).toHaveURL(/\/security$/);
    await expect(page.locator('nav a[aria-current=page]')).toHaveText('Security');
});

test('turning on automatic security patches asks for a window in the right shape and a private passphrase file', async ({ page }) => {
    await page.goto('/security');
    const window = page.getByLabel('Maintenance window');
    await window.fill('2am');
    await page.getByLabel('Vault passphrase file').fill('/nonexistent/fleet-passphrase');
    await page.getByRole('button', { name: 'Turn on automatic security patches' }).click();
    expect(await window.evaluate((input: HTMLInputElement) => input.validity.patternMismatch)).toBe(true);
    await window.fill('02:00-04:00');
    await page.getByRole('button', { name: 'Turn on automatic security patches' }).click();
    await expect(page.getByText('/nonexistent/fleet-passphrase does not exist')).toBeVisible();
});

test('rollout settings are saved on their own page, not on Upgrade', async ({ page }) => {
    await page.goto('/upgrade');
    await expect(page.getByRole('button', { name: 'Save rollout settings' })).toHaveCount(0);
    await navigate(page, 'Rollout');
    await expect(page).toHaveURL(/\/rollout$/);
    await page.getByLabel('Rollout mode').selectOption({ label: 'In waves' });
    await expect(page.getByLabel('Take a PoP out of DNS before its restart')).toHaveValue('on');
    await page.getByLabel('Take a PoP out of DNS before its restart').selectOption({ label: 'No' });
    await page.getByLabel('Soak after each wave (seconds)').fill('60');
    await page.getByRole('button', { name: 'Save rollout settings' }).click();
    await expect(page).toHaveURL(/\/rollout/);
    await expect(page.getByText('Rollout settings saved')).toBeVisible();
    await expect(page.getByLabel('Soak after each wave (seconds)')).toHaveValue('60');
    await expect(page.getByLabel('Rollout mode')).toHaveValue('waves');
    await expect(page.getByLabel('Take a PoP out of DNS before its restart')).toHaveValue('off');
    await page.getByLabel('Soak after each wave (seconds)').fill('99999');
    await page.getByRole('button', { name: 'Save rollout settings' }).click();
    await expect(page.getByText(/soak_seconds/)).toBeVisible();
    await noHorizontalOverflow(page);
});

test('field help shows on hover and focus, and Escape hides it', async ({ page }) => {
    await page.goto('/rollout');
    const field = page.getByLabel('Soak after each wave (seconds)');
    const label = page.locator('label', { has: field });
    const help = label.locator('.tip > span');
    await expect(help).toHaveText('0 to 3600. Fleet waits this long before it reads the limits.');
    await expect(help).toHaveCSS('opacity', '0');
    await label.locator('.tip').hover();
    await expect(help).toHaveCSS('opacity', '1');
    await page.mouse.move(0, 0);
    await expect(help).toHaveCSS('opacity', '0');
    await field.focus();
    await expect(help).toHaveCSS('opacity', '1');
    await page.keyboard.press('Escape');
    await expect(help).toHaveCSS('opacity', '0');
    await page.keyboard.press('Tab');
    await field.focus();
    await expect(help).toHaveCSS('opacity', '1');
    await expectAccessible(page);
    await noHorizontalOverflow(page);
});

/* The fleet map, drawn from a fixture fleet with every role, a stale edge, a failed hub, and one host being rolled out. */
const MAP = '/fixture/map';

test('a selected host can be unselected again', async ({ page }) => {
    await page.goto(MAP);
    await page.locator('[data-map-act=reset]').click();
    const node = page.locator('.fleet-map .node[data-node]').first();
    const side = page.locator('.map-side');
    await node.click();
    await expect(side).toBeVisible();
    await node.click();
    await expect(side).toBeHidden();
    await expect(page.locator('.fleet-map .node.selected')).toHaveCount(0);

    await node.click();
    await expectAccessible(page);
    await side.getByRole('button', { name: 'Close' }).press('Enter');
    await expect(side).toBeHidden();
    await expect(node).toBeFocused();

    await node.click();
    const at = (await page.locator('.fleet-map .map-view').boundingBox())!;
    await page.mouse.move(at.x + 4, at.y + at.height - 4);
    await page.mouse.down();
    await page.mouse.move(at.x + 60, at.y + at.height - 30);
    await page.mouse.up();
    await expect(side, 'a drag keeps the details open').toBeVisible();
    await page.mouse.click(at.x + 4, at.y + at.height - 4);
    await expect(side).toBeHidden();
});

test('the map draws every role, and no line moves', async ({ page }) => {
    const problems = collect(page);
    await page.goto(MAP);
    await expect(page.getByTestId('fleet-map')).toBeVisible();
    for (const name of ['fx-control', 'fx-standby', 'fx-dns-a', 'fx-dns-edge', 'fx-hub-eu', 'fx-hub-as', 'fx-store', 'fx-usage', 'fx-monitoring', 'fx-edge-as-1']) {
        await expect(page.locator(`.node[data-node="${name}"]`)).toHaveCount(1);
    }
    await expect(page.locator('.node.counted')).toHaveCount(1);
    await expect(page.locator('.node[data-node="fx-hub-as"]')).toHaveAttribute('data-health', 'offline');
    const state = (id: string) => page.locator(`path.link[data-link="${id}"]`);
    await expect(state('heartbeat:fx-edge-as-1>fx-control')).toHaveAttribute('data-activity', 'live');
    await expect(state('heartbeat:fx-edge-as-2>fx-control')).toHaveAttribute('data-activity', 'stale');
    await expect(state('heartbeat:fx-hub-as>fx-control')).toHaveAttribute('data-activity', 'failed');
    await expect(state('heartbeat:fx-edge-eu-2>fx-control')).toHaveAttribute('data-activity', 'updating');
    await expect(state('replication:fx-control>fx-standby')).toHaveAttribute('data-activity', 'live');
    const animated = await page.locator('path.link').evaluateAll((els) => els.filter((el) => getComputedStyle(el).animationName !== 'none').length);
    expect(animated).toBe(0);
    await expect(page.getByRole('list', { name: 'Line states' })).toContainText('Stale');
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    await expect(page.getByTestId('fleet-map')).toHaveScreenshot('map.png');
    expect(problems).toEqual([]);
});

test('every line state is named', async ({ page }) => {
    await page.goto(MAP);
    await expect(page.locator('path.link[data-activity="failed"] title').first()).toHaveText(/Failed/);
    await expect(page.locator('path.link[data-activity="stale"] title').first()).toHaveText(/Stale/);
});

test('zoom, pan, full screen, and details work with the mouse', async ({ page }) => {
    await page.goto(MAP);
    const svg = page.locator('.map-view svg');
    const box = async () => (await svg.getAttribute('viewBox'))!.split(' ').map(Number);
    // A phone starts zoomed in, so the view is reset first and compared with itself.
    await page.getByRole('button', { name: 'Reset view' }).click();
    const first = await box();
    await page.getByRole('button', { name: 'Zoom in' }).click();
    const zoomed = await box();
    expect(zoomed[2]).toBeLessThan(first[2]);
    const view = await page.locator('.map-view').boundingBox();
    await page.mouse.move(view!.x + 6, view!.y + view!.height - 6);
    await page.mouse.down();
    await page.mouse.move(view!.x + 90, view!.y + view!.height - 40, { steps: 4 });
    await page.mouse.up();
    const panned = await box();
    expect(panned[0]).not.toBe(zoomed[0]);
    expect(panned[2]).toBe(zoomed[2]);
    await page.getByRole('button', { name: 'Zoom out' }).click();
    await page.getByRole('button', { name: 'Reset view' }).click();
    expect(await box()).toEqual(first);
    await page.getByRole('button', { name: 'Full screen' }).click();
    await expect(page.getByTestId('fleet-map')).toHaveClass(/is-full/);
    await page.keyboard.press('Escape');
    await expect(page.getByTestId('fleet-map')).not.toHaveClass(/is-full/);
    await page.locator('.node[data-node="fx-edge-as-2"]').click();
    const detail = page.locator('.map-detail:not([hidden])');
    await expect(detail).toContainText('fx-edge-as-2');
    await expect(detail).toContainText('8 cores');
    await expect(detail).toContainText('v2.1.0');
    await expect(detail).toContainText('Stale');
    await expect(detail.getByRole('link', { name: 'Open the node page' })).toHaveAttribute('href', '/nodes/fx-edge-as-2');
});

test('the first view of the overview map shows a whole host', async ({ page }) => {
    await page.goto('/');
    const view = (await page.locator('.fleet-map .map-view').boundingBox())!;
    const hosts = await Promise.all((await page.locator('.fleet-map .node[data-node] rect').all()).map((host) => host.boundingBox()));
    // A host box is 175 units wide; below 100 px its name cannot be read.
    expect(hosts.some((h) => h && h.width > 100 && h.x >= view.x && h.y >= view.y && h.x + h.width <= view.x + view.width && h.y + h.height <= view.y + view.height)).toBe(true);
});

test('the map works from the keyboard', async ({ page }) => {
    await page.goto(MAP);
    const svg = page.locator('.map-view svg');
    await page.getByRole('button', { name: 'Reset view' }).click();
    const start = (await svg.getAttribute('viewBox'))!;
    await page.locator('.map-view').focus();
    await page.keyboard.press('+');
    expect(await svg.getAttribute('viewBox')).not.toBe(start);
    await page.keyboard.press('ArrowRight');
    await page.keyboard.press('0');
    expect(await svg.getAttribute('viewBox')).toBe(start);
    await page.keyboard.press('f');
    await expect(page.getByTestId('fleet-map')).toHaveClass(/is-full/);
    await page.keyboard.press('Escape');
    await page.keyboard.press('+');
    await page.keyboard.press('+');
    await page.locator('.node[data-node="fx-hub-eu"]').focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('.map-detail:not([hidden]) h3')).toHaveText('fx-hub-eu');
    await page.keyboard.press('Escape');
    await expect(page.locator('.map-detail:not([hidden])')).toHaveCount(0);
});

test('a relation kind can be hidden', async ({ page }) => {
    await page.goto(MAP);
    const shown = (kind: string) => page.locator(`path.link[data-kind="${kind}"]`).evaluateAll((links) => links.map((link) => getComputedStyle(link).display !== 'none'));
    // One line per host would cover the map, so these start hidden.
    expect(await shown('telemetry')).not.toContain(true);
    expect(await shown('heartbeat')).not.toContain(true);
    expect(await shown('changelog')).not.toContain(false);
    await page.getByLabel('Heartbeat to control').check();
    expect(await shown('heartbeat')).not.toContain(false);
    await page.getByLabel('Heartbeat to control').uncheck();
    expect(await shown('heartbeat')).not.toContain(true);
    // The selected host shows its own lines.
    await page.getByRole('button', { name: 'Reset view' }).click();
    await page.locator('.node[data-node="fx-hub-eu"]').click();
    await expect(page.locator('path.link[data-link="heartbeat:fx-hub-eu>fx-control"]')).not.toHaveAttribute('hidden');
    expect((await shown('heartbeat')).filter(Boolean)).toHaveLength(1);
});

test('dragging pans from anywhere, selects no text, and opens nothing', async ({ page }) => {
    await page.goto(MAP);
    await page.getByRole('button', { name: 'Reset view' }).click();
    const svg = page.locator('.map-view svg');
    const before = await svg.getAttribute('viewBox');
    const at = (await page.locator('.fleet-map .node[data-node="fx-control"]').boundingBox())!;
    await page.mouse.move(at.x + at.width / 2, at.y + at.height / 2);
    await page.mouse.down();
    await page.mouse.move(at.x + at.width / 2 + 60, at.y + at.height / 2 + 40, { steps: 5 });
    await page.mouse.up();
    expect(await svg.getAttribute('viewBox')).not.toBe(before);
    await expect(page.locator('.map-side')).toBeHidden();
    expect(await page.evaluate(() => getSelection()!.toString())).toBe('');
});

test('the theme toggle follows the system and keeps the choice', async ({ page }) => {
    await page.goto('/');
    const toggle = page.getByRole('button', { name: /^Theme: / });
    const shows = async (name: string, icon: string) => {
        await expect(toggle).toHaveAccessibleName(`Theme: ${name}`);
        await expect(toggle).toHaveAttribute('title', `Theme: ${name}`);
        await expect(toggle.locator('svg:visible')).toHaveAttribute('data-icon', icon);
    };
    await shows('System', 'system');
    await toggle.click();
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
    await shows('Light', 'light');
    await toggle.press('Enter');
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
    await shows('Dark', 'dark');
    await page.reload();
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
    await shows('Dark', 'dark');
    await toggle.click();
    await shows('System', 'system');
    await expect(page.locator('html')).not.toHaveAttribute('data-theme', /.+/);
});

test('the deploy page lists its steps, and the navigation has four groups', async ({ page }) => {
    await page.goto('/deploy');
    await expect(page.locator('details.step')).toHaveCount(3);
    await expect(page.locator('details.step[data-state="open"]').first()).toHaveAttribute('open', '');
    await expect(page.locator('.nav-label')).toHaveText(['Set up', 'Nodes', 'Operate', 'Security']);
    await expectAccessible(page);
});

test('a command form opens with the keyboard, runs, and shows its output', async ({ page }) => {
    await page.goto('/nodes');
    const form = page.getByTestId('command-show-start-order');
    await form.locator('summary').focus();
    await page.keyboard.press('Enter');
    await page.getByTestId('command-show-start-order-submit').click();
    await expect(page).toHaveURL(/\/jobs\//);
    await expect(page.getByTestId('job-state')).toContainText('Finished', { timeout: 30_000 });
    await expect(page.getByTestId('job-log')).toContainText('pop-singapore-a');
});

test('the key exchange of a direction is changed for one host and set back', async ({ page }) => {
    await page.goto('/network');
    const form = page.getByTestId('command-key-exchange-set');
    const change = async (value: string): Promise<void> => {
        await page.goto('/network');
        await form.locator('summary').click();
        await form.getByLabel('Connections').selectOption({ label: 'Edges to the origins' });
        await form.getByLabel('Key exchange').selectOption({ label: value });
        await form.getByLabel('Only this host').selectOption('pop-singapore-a');
        await expectAccessible(page);
        await form.getByRole('button', { name: 'Change', exact: true }).click();
        await expect(page.getByText('Finished')).toBeVisible({ timeout: 30_000 });
    };
    await change('Classic only');
    await expect(page.getByTestId('job-log')).toContainText('"pop-singapore-a": "classic"');
    await change('Same as the fleet');
    await expect(page.getByTestId('job-log')).not.toContainText('pop-singapore-a": "classic"');
});

test('an open command form is accessible, fits the width, and asks for its word', async ({ page }) => {
    await page.goto('/databases');
    await expect(page.locator('h3.command-group')).toHaveCount(6);
    await page.getByTestId('command-database-switchover').locator('summary').click();
    await page.getByTestId('command-configure-database').locator('summary').click();
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    await expect(page).toHaveScreenshot('databases-open.png', { fullPage: true });
    await page.getByTestId('command-database-switchover-submit').click();
    await expect(page).toHaveURL(/\/databases$/);
    await expect(page.getByTestId('command-database-switchover-confirm')).toBeFocused();
});

// Runs last: it keeps a design in the vault, which the pages above must not inherit.
test('a design is compared, chosen, and filled one server at a time', async ({ page }) => {
    const problems = collect(page);
    await page.goto('/design?goal=multi-region&regions=eu:frankfurt,amsterdam;as:singapore');
    await expect(page.getByTestId('proposed-counts')).toHaveCount(0);
    await expect(page.getByTestId('design-multi-region')).toBeVisible();
    await expectAccessible(page);
    await noHorizontalOverflow(page);

    await page.getByTestId('design-multi-region').getByRole('button', { name: /^Choose/ }).click();
    await expect(page.getByTestId('place-map')).toBeVisible();
    await expect(page.getByTestId('stage-1')).toBeVisible();
    await expect(page.locator('[data-testid^="place-"][data-state="in-service"], [data-testid^="place-"][data-state="assigned"]').first()).toBeVisible();

    const free = page.locator('li.place[data-state="free"]').first();
    const id = await free.getAttribute('data-testid');
    await free.getByRole('button', { name: 'Skip' }).click();
    await expect(page.getByTestId(id!)).toHaveAttribute('data-state', 'skipped');
    await page.getByTestId(id!).getByRole('button', { name: 'Take back' }).click();
    await expect(page.getByTestId(id!)).toHaveAttribute('data-state', 'free');
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    await expect(page).toHaveScreenshot('design-map.png', { fullPage: true });

    const form = page.getByTestId('design-propose');
    await form.getByLabel('Node name').fill('pop-ams');
    await form.getByLabel('Public IPv4 address').fill('192.0.2.21');
    await form.getByLabel(/^Location/).fill('amsterdam');
    await form.getByLabel('Region', { exact: true }).fill('eu');
    // The address is a documentation address, so the hardware is typed and no login is tried.
    await form.getByLabel(/Read its hardware/).uncheck();
    await form.getByLabel(/^CPU cores/).fill('8');
    await form.getByLabel(/^Memory in GB/).fill('16');
    await form.getByRole('button', { name: 'Propose a place' }).click();
    await expect(page.getByTestId('proposal')).toContainText('amsterdam');
    await expectAccessible(page);
    await noHorizontalOverflow(page);
    await page.getByRole('button', { name: 'Add to this place' }).click();
    await expect(page.getByTestId('place-map').getByRole('link', { name: 'pop-ams' })).toBeVisible();
    expect(problems).toEqual([]);
});
