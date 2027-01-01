import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';

export function run(code: string): void {
    const output = execFileSync('docker', ['exec', '-e', 'HOME=/tmp', process.env.CDNF_BROWSER_CONTAINER ?? 'cdnfoundry-browser-app', 'php', 'artisan', 'tinker', `--execute=${code}`], { encoding: 'utf8', timeout: 120_000 });
    if (!output.includes('done')) throw new Error(`the fixture did not finish: ${output.slice(-1500)}`);
}

function file(name: string): string {
    const code = readFileSync(new URL(`../${name}`, import.meta.url), 'utf8').replace('<?php', '');
    // A file may return early; its own function keeps the closing word after it.
    const uses = code.match(/^use .*;$/gm)?.join('\n') ?? '';
    return `${uses}\n(function (): void {${code.replace(/^use .*;$/gm, '')}\n})(); echo 'done';`;
}

/** Turns Internet Intelligence on with watched targets, history and incidents. */
export function internetOn(): void {
    run(file('internet-fixture.php'));
}

/** Turns it off, which hides its pages. */
export function internetOff(): void {
    run("$row = App\\Models\\SystemSetting::query()->findOrFail('internet'); $row->update(['values' => [...$row->values, 'enabled' => false]]); echo 'done';");
}

/** Back to a new installation: on, with nothing watched or measured, and the edges as they were. */
export function internetReset(): void {
    run(`$row = App\\Models\\SystemSetting::query()->findOrFail('internet'); $row->update(['values' => [...$row->values, 'enabled' => true, 'public_sources' => true]]);
        App\\Models\\NetworkTarget::query()->delete(); App\\Models\\NetworkMeasurement::query()->delete(); App\\Models\\Operation::query()->where('type', 'like', 'internet.%')->delete(); App\\Models\\AuditLog::query()->where('action', 'like', 'internet.%')->delete();
        $kept = '/tmp/internet-fixture-edges.json';
        if (is_file($kept)) { foreach (json_decode(file_get_contents($kept), true) as $edge) { Illuminate\\Support\\Facades\\DB::table('edges')->where('id', $edge['id'])->update($edge); } unlink($kept); } echo 'done';`);
}

/** Answers what the Look up and measure page asked last. */
export function internetAnswer(): void {
    run(file('internet-answer.php'));
}

/** Renames the address asked last to a documentation address, which the page itself refuses, so that no picture shows a real one. */
export function internetDocumentationAddress(address: string): void {
    run(`App\\Models\\Operation::query()->where('type', 'like', 'internet.%')->get()->each(function ($asked) { $asked->update(['input' => [...$asked->input, 'value' => '${address}']]);
        App\\Models\\NetworkMeasurement::query()->where('operation_id', $asked->id)->update(['address' => '${address}']); }); echo 'done';`);
}

/** Gives the origins of every pool documentation addresses, so that no picture shows a real one. */
export function originDocumentationAddresses(): void {
    run("App\\Models\\OriginPoolOrigin::query()->orderBy('id')->get()->each(fn ($origin, $index) => $origin->forceFill(['endpoint' => [...$origin->endpoint, 'host' => '203.0.113.'.(10 + $index)]])->save()); echo 'done';");
}
