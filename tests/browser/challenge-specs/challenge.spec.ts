import { expect, test, type Page } from '@playwright/test';
import { expectAccessible } from '../specs/helpers';

// The browser check a visitor sees while a site is under attack mode or a challenge rule matches. The cells are real OpenResty cells:
// base is 16 bits, max is the default cap of 17 bits.
const base = 'http://localhost:18090';
const max = 'http://localhost:18091';

/** Checks what the visitor can send to the site owner, then puts fixed values in its place, because the reference, the time, and the
 * address of the test network differ on every run. */
async function checkDetails(page: Page): Promise<void> {
    await expect(page.locator('.ref')).toHaveText(/^[0-9a-f]{32}$/);
    await expect(page.locator('.ip')).toHaveText(/^(\d{1,3}\.){3}\d{1,3}$/);
    await expect(page.locator('.time')).toHaveText(/^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC$/);
    await expect(page.locator('footer')).toContainText('Your IP address');
    await page.evaluate(() => {
        for (const [name, value] of [['ref', '0'.repeat(32)], ['ip', '203.0.113.42'], ['time', '2026-01-01 12:00:00 UTC']]) document.querySelector(`.${name}`)!.textContent = value;
    });
}

/** Holds the answer to the challenge, so the page stays in the state the visitor sees while the work is being done. */
async function holdAnswer(page: Page): Promise<void> {
    await page.route('**/.chk/verify', () => undefined);
}

test('the check page says what is happening, shows progress, and fits every width', async ({ page }) => {
    await holdAnswer(page);
    await page.goto(`${base}/`);
    await expect(page.getByRole('heading', { name: 'Please be patient' })).toBeVisible();
    await expect(page.locator('.site')).toHaveText('localhost');
    await expect(page.getByRole('status')).toHaveText(/We are checking your browser. This takes a few seconds, and the page continues on its own.|Confirming with the site./);
    const progress = page.getByRole('progressbar', { name: 'Progress of the check' });
    await expect(progress).toBeVisible();
    // The bar never claims the check is complete before the site accepted the answer. How it moves with the work is checked in
    // challenge_solver.test.mjs, since a lucky search finds the answer before the first progress report.
    expect(Number(await progress.getAttribute('value'))).toBeLessThanOrEqual(95);
    await expect(page.getByRole('alert')).toBeHidden();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(0);
    await expectAccessible(page);
    await expect(page.getByRole('status')).toHaveText('Confirming with the site.');
    await progress.evaluate((element) => { (element as HTMLProgressElement).value = 50; });
    await checkDetails(page);
    await expect(page).toHaveScreenshot('checking.png');
});

test('the page solves the check on its own and lands on the site with a token cookie it cannot read', async ({ page, context }) => {
    await page.goto(`${base}/`);
    await expect(page.getByRole('heading', { name: 'Origin reached' })).toBeVisible();
    const [cookie] = (await context.cookies()).filter((item) => item.name === '_chk');
    expect(cookie.httpOnly).toBe(true);
    expect(cookie.sameSite).toBe('Lax');
    expect(await page.evaluate(() => document.cookie)).not.toContain('_chk');
});

test('after the check the visitor lands on the page they asked for, on the same site', async ({ page }) => {
    const asked = `${base}/catalog/shoes?size=42&colour=blue`;
    await page.goto(asked);
    await expect(page.getByRole('heading', { name: 'Origin reached' })).toBeVisible();
    expect(page.url()).toBe(asked);
});

test('a refused answer is said plainly and Try again is ready for the keyboard', async ({ page }) => {
    let refusals = 0;
    await page.route('**/.chk/verify', (route) => { refusals++; return refusals === 1 ? route.fulfill({ status: 403, body: '' }) : route.continue(); });
    await page.goto(`${base}/`);
    await expect(page.getByRole('alert')).toHaveText('The site did not accept the check. Choose Try again to start a new one.');
    const retry = page.getByRole('button', { name: 'Try again' });
    await expect(retry).toBeFocused();
    await expect(page.getByRole('progressbar')).toBeHidden();
    await expectAccessible(page);
    await expect(page.getByRole('heading', { name: 'The check did not finish' })).toBeVisible();
    await checkDetails(page);
    await expect(page).toHaveScreenshot('refused.png');
    // Enter on the focused button starts a new check, which is accepted this time.
    await page.keyboard.press('Enter');
    await expect(page.getByRole('heading', { name: 'Origin reached' })).toBeVisible({ timeout: 30_000 });
});

test('a site that cannot be reached says so and Try again sends the answer again', async ({ page }) => {
    let attempts = 0;
    await page.route('**/.chk/verify', (route) => { attempts++; return attempts === 1 ? route.abort() : route.continue(); });
    await page.goto(`${base}/`);
    await expect(page.getByRole('alert')).toHaveText('The check could not reach the site. Check your connection, then choose Try again.');
    await expect(page.getByRole('button', { name: 'Try again' })).toBeFocused();
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByRole('heading', { name: 'Origin reached' })).toBeVisible({ timeout: 30_000 });
    expect(attempts).toBe(2);
});

test('a check that takes too long stops and offers Try again', async ({ page }) => {
    await page.clock.install();
    // Workers that never answer, so the page waits until its own time limit.
    await page.addInitScript(() => {
        Object.defineProperty(window, 'Worker', { value: class { onmessage = null; onerror = null; postMessage() {} terminate() {} } });
    });
    await page.goto(`${base}/`);
    await expect(page.getByRole('status')).toHaveText('We are checking your browser. This takes a few seconds, and the page continues on its own.');
    await page.clock.runFor(31_000);
    await expect(page.getByRole('alert')).toHaveText('This is taking longer than it should. Choose Try again to start a new check.');
    await expect(page.getByRole('button', { name: 'Try again' })).toBeFocused();
    await expectAccessible(page);
});

test('a browser that does not keep the token is told why instead of being sent round the check again', async ({ page }) => {
    // The page records a passed check for the tab; a check page that opens again a moment later means the cookie was not kept.
    await page.addInitScript(() => { sessionStorage.setItem('chk-passed', String(Date.now())); });
    await page.goto(`${base}/`);
    await expect(page.getByRole('alert')).toHaveText('Your browser did not keep the result of the check, so the site asked again. Allow cookies for this site, then choose Try again.');
    await expect(page.getByRole('progressbar')).toBeHidden();
    await expect(page.getByRole('button', { name: 'Try again' })).toBeFocused();
});

test('a browser with cookies turned off is told what to change', async ({ page }) => {
    await page.addInitScript(() => { Object.defineProperty(navigator, 'cookieEnabled', { value: false }); });
    await page.goto(`${base}/`);
    await expect(page.getByRole('alert')).toHaveText('This check needs cookies. Allow cookies for this site, then choose Try again.');
    await expect(page.getByRole('button', { name: 'Try again' })).toBeFocused();
});

test('with reduced motion the page runs no animation and still finishes', async ({ browser }) => {
    const context = await browser.newContext({ reducedMotion: 'reduce' });
    const held = await context.newPage();
    await holdAnswer(held);
    await held.goto(`${base}/`);
    await expect(held.getByRole('progressbar')).toBeVisible();
    expect(await held.evaluate(() => document.getAnimations().length)).toBe(0);
    await held.close();
    const page = await context.newPage();
    await page.goto(`${base}/`);
    await expect(page.getByRole('heading', { name: 'Origin reached' })).toBeVisible({ timeout: 30_000 });
    await context.close();
});

test('without JavaScript the page says why it needs it and what to do', async ({ browser }) => {
    const context = await browser.newContext({ javaScriptEnabled: false });
    const page = await context.newPage();
    await page.goto(`${base}/`, { waitUntil: 'domcontentloaded' });
    // Text inside noscript is not an element Playwright's text search reaches, so the rendered text (innerText) of the page is read instead.
    await expect(page.locator('body')).toContainText('needs JavaScript to confirm that a person is visiting', { useInnerText: true });
    await expect(page.locator('body')).toContainText('Turn JavaScript on and reload, or contact the site owner.', { useInnerText: true });
    await expect(page.locator('body')).not.toContainText('This takes a few seconds', { useInnerText: true });
    // The accessibility scan needs JavaScript, which this page is without; the page is one heading and one paragraph of plain text.
    await expect(page.getByRole('heading', { name: 'JavaScript is needed' })).toBeVisible();
    await context.close();
});

test('a browser that cannot start workers still solves the check on its own thread', async ({ page }) => {
    await page.addInitScript(() => { Object.defineProperty(window, 'Worker', { value: undefined }); });
    await page.goto(`${base}/`);
    await expect(page.getByRole('heading', { name: 'Origin reached' })).toBeVisible({ timeout: 30_000 });
});

test('a visitor who opens the site in two tabs at once gets through in both', async ({ browser }) => {
    const context = await browser.newContext();
    const tabs = await Promise.all([context.newPage(), context.newPage()]);
    await Promise.all(tabs.map((tab) => tab.goto(`${base}/`)));
    for (const tab of tabs) await expect(tab.getByRole('heading', { name: 'Origin reached' })).toBeVisible({ timeout: 30_000 });
    await context.close();
});

// Solve time at the highest default difficulty. The slowest device of the matrix is one worker (a phone with one or two cores) on a
// CPU six times slower than this host's. Chromium's CPU throttle slows the page's own thread but not a worker, so the slow device is
// measured two ways: end to end with one worker, and by the hash rate of the solver on a throttled thread, from which the 95th
// percentile of the search follows (the number of attempts is geometric, so p95 is -ln(0.05) = 3.0 times the mean).
test.describe('solve time at maximum difficulty', () => {
    test.beforeEach(({}, testInfo) => {
        test.skip(testInfo.project.name !== 'light-desktop', 'a timing measurement, run once');
    });

    test('one worker solves 17 bits in 3 seconds or less at the 95th percentile', async ({ browser }) => {
        const times: number[] = [];
        for (let run = 0; run < 15; run++) {
            const context = await browser.newContext();
            await context.addInitScript(() => Object.defineProperty(navigator, 'hardwareConcurrency', { value: 2 }));
            const page = await context.newPage();
            const started = Date.now();
            await page.goto(`${max}/`);
            await expect(page.getByRole('heading', { name: 'Origin reached' })).toBeVisible({ timeout: 30_000 });
            times.push((Date.now() - started) / 1000);
            await context.close();
            // The cell issues a limited number of seeds a minute to one client.
            
        }
        times.sort((a, b) => a - b);
        const p95 = times[Math.ceil(times.length * 0.95) - 1];
        console.log(`one worker, 17 bits, 15 solves: p95 ${p95.toFixed(2)} s, median ${times[7].toFixed(2)} s, max ${times[14].toFixed(2)} s`);
        expect(p95).toBeLessThanOrEqual(3);
    });

    test('a throttled thread at six times slower still solves the highest difficulty in 3 seconds at p95', async ({ page, context }) => {
        await page.goto('about:blank');
        const solver = await (await import('node:fs/promises')).readFile(new URL('../../../docker/openresty/challenge_solver.js', import.meta.url), 'utf8');
        await page.addScriptTag({ content: solver });
        const cdp = await context.newCDPSession(page);
        await cdp.send('Emulation.setCPUThrottlingRate', { rate: 6 });
        const perSecond = await page.evaluate(() => {
            const seed = 'k1.801.1700000000.17.aabbccddeeff.' + 'f'.repeat(64);
            const started = performance.now();
            (window as unknown as { chkSolver: { search: (...a: unknown[]) => number } }).chkSolver.search(seed, 40, 0, 1, 300000);
            return 300000 / ((performance.now() - started) / 1000);
        });
        const p95 = (3 * 2 ** 17) / perSecond;
        console.log(`6x throttled thread: ${Math.round(perSecond)} hashes per second, p95 at 17 bits ${p95.toFixed(2)} s`);
        expect(p95).toBeLessThanOrEqual(3);
    });
});

// The page the edge writes itself when it refuses a request: neutral, readable at every width, and free of any product or runtime name.
test('a refused request gets the neutral page with a reference and no product name', async ({ page }) => {
    const response = await page.goto(`${base}/blocked`);
    expect(response?.status()).toBe(403);
    await expect(page.getByRole('heading', { name: 'Access denied' })).toBeVisible();
    await expect(page.getByText('This request was not allowed.')).toBeVisible();
    await expect(page.locator('.code')).toHaveText('403');
    const text = await page.content();
    expect(text).not.toMatch(/cdnf|cdnfoundry|openresty|nginx|foundry/i);
    expect(response?.headers()['server']).toBeUndefined();
    expect(response?.headers()['cache-control']).toContain('no-store');
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(0);
    await expectAccessible(page);
    await checkDetails(page);
    await expect(page).toHaveScreenshot('refused-request.png');
});

test('a client that does not ask for HTML gets JSON with the same status and reference', async ({ request }) => {
    const response = await request.get(`${base}/blocked`, { headers: { Accept: 'application/json' } });
    expect(response.status()).toBe(403);
    const body = await response.json();
    expect(body.status).toBe(403);
    expect(body.reference).toMatch(/^[0-9a-f]{32}$/);
    expect(JSON.stringify(body)).not.toMatch(/cdnf|openresty|nginx/i);
});

// A domain can show these pages in the language of the visitor's country. The test forwards an address of that country through a trusted proxy.
for (const [country, address, accept, language, direction, blocked, wait] of [
    ['Germany', '198.51.100.1', 'en', 'de', 'ltr', 'Zugriff verweigert', 'Bitte haben Sie Geduld'],
    ['Switzerland with a French browser', '198.51.100.2', 'fr-CH', 'fr', 'ltr', 'Accès refusé', 'Merci de patienter'],
    ['Saudi Arabia', '198.51.100.3', 'en', 'ar', 'rtl', 'تم رفض الوصول', 'يرجى الانتظار'],
    ['Iran', '198.51.100.6', 'en', 'fa', 'rtl', 'دسترسی مجاز نیست', 'لطفاً شکیبا باشید'],
    ['Sweden', '198.51.100.7', 'en', 'sv', 'ltr', 'Åtkomst nekad', 'Ha lite tålamod'],
    ['the United States', '198.51.100.4', 'de', 'en', 'ltr', 'Access denied', 'Please be patient'],
] as const) {
    test.describe(`a visitor from ${country}`, () => {
        // The browser writes its own Accept-Language header, so the test chooses it by locale.
        test.use({ locale: accept, extraHTTPHeaders: { 'X-Forwarded-For': address } });

        test('reads the pages in the language of the country', async ({ page }) => {
            await holdAnswer(page);
            for (const [path, heading] of [['/blocked', blocked], ['/', wait]]) {
                const response = await page.goto(`http://country.localhost:18090${path}`);
                expect(response?.headers()['content-language']).toBe(language);
                await expect(page.getByRole('heading', { name: heading })).toBeVisible();
                await expect(page.locator('html')).toHaveAttribute('lang', language);
                await expect(page.locator('html')).toHaveAttribute('dir', direction);
                await expect(page.locator('.ip')).toHaveText(address);
                expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
                await expectAccessible(page);
            }
        });
    });
}

test('a program gets the English message whatever the country is', async ({ request }) => {
    const response = await request.get('http://127.0.0.1:18090/blocked', { headers: { Host: 'country.localhost', Accept: 'application/json', 'X-Forwarded-For': '198.51.100.1' } });
    expect((await response.json()).message).toBe('This request was not allowed.');
});

// The real cell renders the same neutral template for origin failures and disabled sites.
for (const [site, status, heading, sentence] of [
    ['refused.localhost', 502, 'Site unavailable', 'The site could not be reached. Try again shortly.'],
    ['maintenance.localhost', 503, 'Temporarily unavailable', 'This site cannot answer right now. Try again shortly.'],
    ['slow.localhost', 504, 'Site did not answer', 'The site took too long to answer. Try again shortly.'],
] as const) {
    test(`a site failure (${status}) gets the neutral page, readable at every width`, async ({ page }) => {
        const response = await page.goto(`http://${site}:18090/page`);
        expect(response?.status()).toBe(status);
        await expect(page.getByRole('heading', { name: heading })).toBeVisible();
        await expect(page.getByText(sentence)).toBeVisible();
        await expect(page.locator('.code')).toHaveText(String(status));
        expect(await page.content()).not.toMatch(/cdnf|cdnfoundry|openresty|nginx|foundry/i);
        expect(response?.headers()['server']).toBeUndefined();
        expect(response?.headers()['cache-control']).toContain('no-store');
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
        expect(overflow).toBeLessThanOrEqual(0);
        await expectAccessible(page);
        await checkDetails(page);
        await expect(page).toHaveScreenshot(`origin-${status}.png`);
    });

    test(`a site failure (${status}) is JSON for a client that does not ask for HTML, and HEAD has no body`, async ({ request }) => {
        const json = await request.get('http://127.0.0.1:18090/page', { headers: { Host: site, Accept: 'application/json' } });
        expect(json.status()).toBe(status);
        const body = await json.json();
        expect(body.status).toBe(status);
        expect(body.reference).toMatch(/^[0-9a-f]{32}$/);
        expect(JSON.stringify(body)).not.toMatch(/cdnf|openresty|nginx/i);
        const head = await request.head('http://127.0.0.1:18090/page', { headers: { Host: site, Accept: 'text/html' } });
        expect(head.status()).toBe(status);
        expect((await head.body()).length).toBe(0);
    });
}
