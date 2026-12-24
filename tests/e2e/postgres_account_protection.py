#!/usr/bin/env python3
"""Qualify the audit chain and the freeze on a disposable PostgreSQL, never PHPUnit.

SQLite serialises writers and has no advisory locks or JSONB, so the parts that depend on them are checked here:
concurrent writers and sealers, pruning beside writers, several freezes at one moment, and links over values as
PostgreSQL returns them. Uses the actual Laravel migrations. No existing database, container, or volume is mutated.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
PHP = r'''<?php
require getenv('CDNF_QUALIFICATION_ROOT').'/core/vendor/autoload.php';
$app = require getenv('CDNF_QUALIFICATION_ROOT').'/core/bootstrap/app.php';
$app->useStoragePath(getenv('CDNF_QUALIFICATION_STORAGE'));
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
if (app()->environment() !== 'qualification' || config('database.default') !== 'pgsql'
    || config('database.connections.pgsql.host') !== '127.0.0.1'
    || config('database.connections.pgsql.database') !== 'cdnf_protection_qualification'
    || ! str_starts_with(getenv('CDNF_QUALIFICATION_INSTANCE'), 'cdnf-protection-qualification-')) {
    throw new RuntimeException('Isolated PostgreSQL identity guard failed.');
}
Illuminate\Support\Facades\Queue::fake();
use App\Models\AuditLog;
use App\Models\Domain;
use App\Support\Audit\AuditChain;
use App\Support\Protection\Freeze;
use Illuminate\Support\Facades\DB;

$mode = $argv[1];
// Checked while others write, seal and prune: a clean full pass clears a break, so a passing false alarm would be lost.
$intact = function (): void {
    if (AuditChain::verify(500) !== null || AuditChain::isBroken()) {
        throw new RuntimeException('False alarm: '.json_encode(AuditChain::status()));
    }
};
$wait = function (): void {
    // Every process of a group starts its work at the same moment.
    while (microtime(true) < (float) getenv('CDNF_START_AT')) {
        usleep(1000);
    }
};
if ($mode === 'init') {
    if (Illuminate\Support\Facades\Artisan::call('migrate', ['--force' => true]) !== 0) {
        throw new RuntimeException('Disposable PostgreSQL migration failed: '.Illuminate\Support\Facades\Artisan::output());
    }
    App\Models\User::factory()->admin()->create(['email' => 'admin@example.test']);
    echo "initialized\n";
} elseif ($mode === 'old') {
    foreach (range(1, 300) as $n) {
        DB::table('audit_logs')->insert(['action' => 'old.entry', 'metadata' => '{}', 'created_at' => now()->subDays(400)]);
    }
    AuditChain::sealAll();
    echo "old\n";
} elseif ($mode === 'write') {
    $wait();
    foreach (range(1, (int) $argv[2]) as $n) {
        // Values PostgreSQL may give back differently from how they were written: key order, nesting, numbers, text, IPv6.
        AuditLog::record(App\Models\User::query()->first(), 'test.entry', null, [
            'zz' => $n, 'a' => ['b' => [], 'c' => (object) []], 'float' => 1.5, 'whole' => 2.0, 'big' => 9007199254740993,
            'text' => "Frankfurt \u{00fc} \"quoted\" / slash", 'list' => [3, 1, 2], 'flag' => false, 'none' => null,
        ], '2001:0db8:0000::1');
        $intact();
    }
    echo "written\n";
} elseif ($mode === 'seal') {
    $wait();
    $until = microtime(true) + 6;
    while (microtime(true) < $until) {
        AuditChain::seal(50);
        $intact();
        usleep(2000);
    }
    echo "sealed\n";
} elseif ($mode === 'prune') {
    $wait();
    $deleted = 0;
    foreach (range(1, 20) as $n) {
        $deleted += AuditChain::prune(now()->subDays(365), 40);
        $intact();
    }
    echo $deleted."\n";
} elseif ($mode === 'check') {
    AuditChain::sealAll(60);
    $broken = AuditChain::verify(100000, true);
    $sequences = DB::table('audit_logs')->orderBy('chain_sequence')->pluck('chain_sequence')->map(intval(...))->all();
    echo json_encode([
        'broken' => $broken, 'status' => AuditChain::status(), 'count' => count($sequences),
        'contiguous' => $sequences === range($sequences[0], $sequences[0] + count($sequences) - 1),
    ])."\n";
} elseif ($mode === 'old-release') {
    // What the prune of a release without the chain runs, on an application node not upgraded yet.
    $ids = DB::table('audit_logs')->where('created_at', '<', now()->addDay())->orderBy('id')->limit(10)->pluck('id');
    try {
        DB::table('audit_logs')->whereIn('id', $ids)->delete();
        $refused = false;
    } catch (Illuminate\Database\QueryException) {
        $refused = true;
    }
    AuditChain::sealAll(60);
    echo json_encode(['refused' => $refused, 'broken' => AuditChain::verify(100000, true)])."\n";
} elseif ($mode === 'tamper') {
    DB::table('audit_logs')->where('chain_sequence', AuditChain::status()['head_sequence'] - 5)->update(['metadata' => '{"zz":0}']);
    echo json_encode(['broken' => AuditChain::verify(100000, true)])."\n";
} elseif ($mode === 'freeze') {
    $wait();
    $freeze = Freeze::set('at the same moment', $argv[2]);
    echo $freeze->getKey()."\n";
} elseif ($mode === 'guard') {
    $active = DB::table('platform_freezes')->whereNull('lifted_at')->get();
    auth()->login(App\Models\User::query()->first());
    $refused = false;
    try {
        DB::transaction(fn () => Domain::query()->create(['name' => 'frozen.example.test', 'display_name' => 'Frozen']));
    } catch (App\Exceptions\ProtectionException) {
        $refused = true;
    }
    echo json_encode(['active' => $active->count(), 'source' => $active->first()?->source, 'refused' => $refused, 'domains' => Domain::query()->count()])."\n";
}
'''


def main() -> None:
    identifier = 'cdnf-protection-qualification-' + uuid.uuid4().hex[:12]
    image = 'postgres@sha256:9a8afca54e7861fd90fab5fdf4c42477a6b1cb7d293595148e674e0a3181de15'
    with tempfile.TemporaryDirectory(prefix=identifier) as directory:
        root = Path(directory)
        script = root / 'qualification.php'
        script.write_text(PHP)
        for path in ('framework/cache', 'framework/sessions', 'framework/views', 'logs'):
            (root / 'storage' / path).mkdir(parents=True, exist_ok=True)
        subprocess.run(['docker', 'run', '-d', '--name', identifier, '--label', 'cdnfoundry.qualification=account-protection',
                        '--tmpfs', '/var/lib/postgresql:rw,size=512m', '--memory', '512m', '--cpus', '2',
                        '-p', '127.0.0.1::5432', '-e', 'POSTGRES_PASSWORD=isolated-fixture-only',
                        '-e', 'POSTGRES_DB=cdnf_protection_qualification', image], check=True, capture_output=True)
        try:
            port = subprocess.check_output(['docker', 'port', identifier, '5432/tcp'], text=True).strip().rsplit(':', 1)[1]
            for _ in range(60):
                if subprocess.run(['docker', 'exec', identifier, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'], capture_output=True).returncode == 0:
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError('Disposable PostgreSQL did not become ready')
            env = {**os.environ, 'APP_ENV': 'qualification', 'APP_KEY': 'base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
                   'APP_CONFIG_CACHE': str(root / 'config.php'), 'DB_CONNECTION': 'pgsql', 'DB_URL': '',
                   'DB_HOST': '127.0.0.1', 'DB_PORT': port, 'DB_DATABASE': 'cdnf_protection_qualification',
                   'DB_USERNAME': 'postgres', 'DB_PASSWORD': 'isolated-fixture-only',
                   'CACHE_STORE': 'array', 'QUEUE_CONNECTION': 'sync', 'SESSION_DRIVER': 'array', 'LOG_CHANNEL': 'stderr',
                   'CDNF_QUALIFICATION_INSTANCE': identifier, 'CDNF_QUALIFICATION_ROOT': str(ROOT),
                   'CDNF_QUALIFICATION_STORAGE': str(root / 'storage')}

            def run(*args: str) -> str:
                done = subprocess.run(['php', str(script), *args], env=env, capture_output=True, text=True, timeout=180)
                assert done.returncode == 0, {'args': args, 'stdout': done.stdout[-3000:], 'stderr': done.stderr[-3000:]}
                return done.stdout.strip().splitlines()[-1]

            def together(commands: list[tuple[str, ...]]) -> list[str]:
                start = {**env, 'CDNF_START_AT': str(time.time() + 3)}
                processes = [subprocess.Popen(['php', str(script), *args], env=start, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                             for args in commands]
                results = []
                for process, args in zip(processes, commands):
                    out, err = process.communicate(timeout=180)
                    assert process.returncode == 0, {'args': args, 'stdout': out[-3000:], 'stderr': err[-3000:]}
                    results.append(out.strip().splitlines()[-1])
                return results

            assert run('init') == 'initialized'
            assert run('old') == 'old'
            results = together([('write', '150')] * 5 + [('seal',)] * 3 + [('prune',)] * 2)
            pruned = sum(int(value) for value in results[-2:])
            state = json.loads(run('check'))
            assert state['broken'] is None and state['contiguous'] and state['status']['unsealed'] == 0, state
            assert pruned == 300 and state['count'] == 750 and state['status']['anchor_sequence'] == 300, {'pruned': pruned, **state}
            assert json.loads(run('old-release')) == {'refused': True, 'broken': None}

            # A restored backup: dumped, loaded over the same database after more entries were written, then checked.
            def tool(*args: str, data: bytes | None = None) -> bytes:
                done = subprocess.run(['docker', 'exec', '-i', identifier, *args], input=data, capture_output=True, timeout=180)
                assert done.returncode == 0, {'args': args, 'stderr': done.stderr[-3000:]}
                return done.stdout

            dump = tool('pg_dump', '-U', 'postgres', '--format=custom', '--no-owner', '--no-privileges', 'cdnf_protection_qualification')
            assert run('write', '5') == 'written'
            tool('pg_restore', '-U', 'postgres', '--clean', '--if-exists', '--no-owner', '--no-privileges', '--exit-on-error',
                 '--dbname=cdnf_protection_qualification', data=dump)
            assert run('write', '5') == 'written'
            restored = json.loads(run('check'))
            assert restored['broken'] is None and restored['contiguous'] and restored['count'] == 755, restored

            tampered = json.loads(run('tamper'))
            assert tampered['broken'] == restored['status']['head_sequence'] - 5, tampered

            ids = together([('freeze', 'panel')] * 5 + [('freeze', 'host')])
            assert len(set(ids)) == 1, ids
            guard = json.loads(run('guard'))
            assert guard == {'active': 1, 'source': 'host', 'refused': True, 'domains': 0}, guard
            print(json.dumps({'entries': state['count'], 'after_restore': restored['count'], 'pruned': pruned, 'concurrent_freezes': len(ids), 'result': 'passed'}))
        finally:
            subprocess.run(['docker', 'rm', '-f', identifier], capture_output=True)


if __name__ == '__main__':
    main()
