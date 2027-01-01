import { expect, test, type Locator, type Page } from '@playwright/test';
import { expectAccessible, openTab, settle, signIn, userPassword } from './helpers';
import { run } from './internet-fixture';

// The certificate of an origin: the test an edge runs before a record is saved, what the form says about a bad certificate, and how a
// record that is used without verification is found. Nothing is sent anywhere: the fixture answers as the edge would.

const DOMAIN = "App\\Models\\Domain::query()->where('name', 'tenant-30.example.net')->first()";

/** Lets two seeded edges run origin tests, and keeps what they were. */
function edgesReady(): void {
    run(`$edges = App\\Models\\Edge::query()->whereIn('name', ['edge-singapore-a', 'edge-singapore-b'])->get();
        if (! is_file('/tmp/certificate-edges.json')) { file_put_contents('/tmp/certificate-edges.json', json_encode($edges->map(fn ($edge) => collect($edge->getAttributes())->only(['id', 'last_heartbeat_at', 'origin_probe_worker_ready', 'origin_probe_ipv4', 'origin_probe_ipv6', 'origin_probe_reported_at'])->all()))); }
        $edges->each(fn ($edge) => $edge->update(['last_heartbeat_at' => now(), 'origin_probe_worker_ready' => true, 'origin_probe_ipv4' => true, 'origin_probe_ipv6' => true, 'origin_probe_reported_at' => now()])); echo 'done';`);
}

function reset(): void {
    run(`foreach (json_decode((string) @file_get_contents('/tmp/certificate-edges.json'), true) ?? [] as $edge) { Illuminate\\Support\\Facades\\DB::table('edges')->where('id', $edge['id'])->update($edge); } @unlink('/tmp/certificate-edges.json');
        ${DOMAIN}->dnsRecords()->where('name', 'like', 'shop%')->delete(); App\\Models\\EdgeTask::query()->where('type', 'origin_test')->delete(); App\\Models\\Operation::query()->where('type', 'edge.origin_test')->delete(); echo 'done';`);
}

/** Answers every waiting test with this certificate result. */
function answer(result: string): void {
    run(`foreach (App\\Models\\Operation::query()->where('type', 'edge.origin_test')->where('status', 'pending')->get() as $asked) {
        App\\Models\\EdgeTask::query()->create(['id' => (string) Illuminate\\Support\\Str::uuid(), 'edge_id' => App\\Models\\Edge::query()->where('name', 'edge-singapore-a')->value('id'), 'type' => 'origin_test', 'status' => 'succeeded', 'payload' => ['operation_id' => $asked->id], 'finished_at' => now(),
            'result' => ['status' => 'unhealthy', 'certificate' => '${result}', 'certificate_expires_at' => '2026-05-01T00:00:00Z', 'certificate_names' => ['shop.example.org']]]);
        $asked->update(['status' => 'failed', 'finished_at' => now()]);
    } echo 'done';`);
}

async function openRecords(page: Page): Promise<void> {
    await signIn(page, 'app', 'user@browser.test', userPassword);
    await page.goto('/app/domains');
    await settle(page);
    await page.getByPlaceholder('Search domains', { exact: true }).fill('tenant-30.example.net');
    await settle(page);
    await page.getByRole('link', { name: 'tenant-30.example.net', exact: true }).click();
    await settle(page);
    await openTab(page.getByRole('tab', { name: /DNS records/ }));
    await settle(page);
}

async function fillOrigin(page: Page): Promise<Locator> {
    await page.getByRole('button', { name: 'Add record' }).first().click();
    const sheet = page.locator('.fi-modal-window:visible');
    await sheet.getByRole('textbox', { name: /^Name/ }).fill('shop');
    await sheet.getByRole('textbox', { name: /^Name/ }).blur();
    await settle(page);
    await sheet.getByRole('combobox', { name: /^Type/ }).selectOption('A');
    await settle(page);
    await sheet.getByRole('combobox', { name: /^Mode/ }).selectOption('proxied');
    await settle(page);
    await sheet.getByRole('textbox', { name: /^Origin server/ }).fill('8.8.8.8');
    return sheet;
}

test.describe.configure({ mode: 'serial', timeout: 150_000 });
test.beforeAll(reset);
test.afterAll(reset);

test('a new origin is verified, and a bad certificate is explained before the record is saved', async ({ page }) => {
    await openRecords(page);
    edgesReady();
    const sheet = await fillOrigin(page);
    const verify = sheet.getByRole('switch', { name: /^Verify origin TLS/ });
    await expect(verify).toHaveAttribute('aria-checked', 'true');
    await sheet.getByRole('button', { name: 'Create', exact: true }).click();
    const notice = sheet.getByTestId('origin-certificate-check');
    await expect(notice).toBeVisible();
    await expect(notice).toBeInViewport();
    await expectAccessible(page, '.fi-modal-window');
    answer('wrong_name');
    await expect(sheet).toContainText('The certificate of your server is not for shop.tenant-30.example.net, it is for shop.example.org.', { timeout: 30_000 });
    await expect(notice).toHaveCount(0);
    await expect(sheet).toContainText('Or turn verification off for this origin.');
    await settle(page);
    await expectAccessible(page, '.fi-modal-window');
    await expect(sheet.getByText('Or turn verification off for this origin.')).toBeInViewport();
    await expect(sheet).toHaveScreenshot('origin-certificate-problem.png');

    await verify.click();
    await settle(page);
    const keyExchange = sheet.getByRole('combobox', { name: /^Key exchange/ });
    await expect(keyExchange).toHaveValue('auto');
    await keyExchange.selectOption({ label: 'Classic only' });
    await sheet.getByRole('button', { name: 'Create', exact: true }).click();
    await expect(sheet).toBeHidden();
    await expect(page.locator('table tbody tr').filter({ hasText: 'shop' })).toBeVisible();
});

test('the key exchange of a saved origin is kept, and belongs to HTTPS only', async ({ page }) => {
    await openRecords(page);
    await page.locator('table tbody tr').filter({ hasText: 'shop' }).getByRole('button', { name: 'Edit', exact: true }).click();
    const sheet = page.locator('.fi-modal-window:visible');
    const keyExchange = sheet.getByRole('combobox', { name: /^Key exchange/ });
    await expect(keyExchange).toHaveValue('classic');
    await keyExchange.scrollIntoViewIfNeeded();
    await expectAccessible(page, '.fi-modal-window');
    await expect(sheet).toHaveScreenshot('origin-key-exchange.png');
    await sheet.getByRole('combobox', { name: /^Scheme/ }).selectOption('http');
    await settle(page);
    await expect(keyExchange).toHaveCount(0);
    await sheet.getByRole('combobox', { name: /^Scheme/ }).selectOption('https');
    await settle(page);
    await keyExchange.selectOption('auto');
    await sheet.getByRole('switch', { name: /^Verify origin TLS/ }).click();
    await sheet.getByRole('button', { name: /^Save/ }).click();
    await expect(sheet).toBeHidden();
    // Automatic is not stored, so the record looks as if nobody ever chose.
    run(`echo isset(${DOMAIN}->dnsRecords()->where('name', 'shop.tenant-30.example.net')->first()->origin['key_exchange']) ? 'stored' : 'done';`);
});

test('a good certificate saves the record by itself', async ({ page }) => {
    run(`${DOMAIN}->dnsRecords()->where('name', 'like', 'shop-verified.%')->delete(); echo 'done';`);
    await openRecords(page);
    edgesReady();
    const sheet = await fillOrigin(page);
    await sheet.getByRole('textbox', { name: /^Name/ }).fill('shop-verified');
    await sheet.getByRole('textbox', { name: /^Name/ }).blur();
    await settle(page);
    await sheet.getByRole('button', { name: 'Create', exact: true }).click();
    await expect(sheet.getByTestId('origin-certificate-check')).toBeVisible();
    answer('valid');
    await expect(sheet).toBeHidden({ timeout: 30_000 });
    await expect(page.locator('table tbody tr').filter({ hasText: 'shop-verified' })).toBeVisible();
});

test('a record used without verification is found, and its test says whether verification would pass', async ({ page }) => {
    run(`$record = ${DOMAIN}->dnsRecords()->where('name', 'shop.tenant-30.example.net')->first(); App\\Support\\OriginHealth::record($record, 'primary', 'manual', ['status' => 'healthy', 'at' => now()->toIso8601String(), 'latency_ms' => 24, 'http_status' => 200,
        'tls_result' => 'unverified', 'key_exchange' => 'classic_only', 'address_family' => 4, 'certificate' => 'valid', 'certificate_expires_at' => '2027-06-01T00:00:00Z', 'certificate_names' => 'shop.tenant-30.example.net', 'checksum' => App\\Support\\OriginHealth::checksum($record->origin)]); echo 'done';`);
    await openRecords(page);
    await page.getByRole('button', { name: /^Filter/ }).first().click();
    await page.getByRole('checkbox', { name: 'Origin certificate not verified (1)' }).check();
    const apply = page.getByRole('button', { name: /^Apply/ });
    if (await apply.isVisible()) await apply.click();
    await settle(page);
    await page.keyboard.press('Escape');
    const rows = page.locator('table tbody tr');
    await expect(rows).toHaveCount(1);
    await expect(rows).toContainText('shop');
    await rows.getByText('Healthy', { exact: true }).click();
    const sheet = page.locator('.fi-modal-window:visible');
    await expect(sheet.getByTestId('origin-health-certificate-primary')).toContainText('Verification would pass.');
    const keyExchange = sheet.getByTestId('origin-health-key-exchange-primary');
    await expect(keyExchange).toContainText('Your server does not support the newer key exchange. The connection is still encrypted.');
    await expectAccessible(page, '.fi-modal-window');
    await expect(keyExchange).toHaveScreenshot('origin-health-key-exchange.png');
    await expect(sheet.getByTestId('origin-health-certificate-primary')).toHaveScreenshot('origin-health-certificate.png');
});
