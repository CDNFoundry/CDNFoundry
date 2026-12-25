#!/usr/bin/env python3
"""The change log reaches the private object store as signed, chained segments within one second of a commit.

Brings up the pinned object store and PostgreSQL from compose.prod.yml on a disposable network, migrates a throwaway
database with the control image, compiles a domain, and reads the result back through a second S3 client that
trusts nothing the publisher kept in memory: head, segment, digests, chain, and signature. It then stops the object
store mid-change and checks that the previous state stays valid and the pending segment is written again after the
store returns. Needs the control image with the S3 filesystem driver (CDNF_CORE_IMAGE) and its vendor volume
(CDNF_CORE_VENDOR_VOLUME). Uses generated keys and a disposable database only; nothing is persisted.
"""

import base64
import json
import os
import pathlib
import re
import secrets
import subprocess
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
CORE_IMAGE = os.environ.get("CDNF_CORE_IMAGE", "cdnfoundry-dev-core:latest")
VENDOR_VOLUME = os.environ.get("CDNF_CORE_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
RUN = secrets.token_hex(4)
NETWORK = f"cdnf-e2e-changelog-{RUN}"
STORE = f"cdnf-e2e-changelog-store-{RUN}"
DATABASE = f"cdnf-e2e-changelog-db-{RUN}"
ACCESS_KEY = "cdnf" + secrets.token_hex(12)
SECRET_KEY = secrets.token_hex(24)
DB_PASSWORD = secrets.token_hex(12)
APP_KEY = "base64:" + base64.b64encode(os.urandom(32)).decode()


def sh(*arguments: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(arguments[:6])} failed\n{result.stdout}\n{result.stderr}")
    return result


def pinned(service: str) -> str:
    compose = (ROOT / "compose.prod.yml").read_text(encoding="utf-8")
    match = re.search(rf"^  {re.escape(service)}:\n(?:(?!^  \S).*\n)*?    image: (\S+)\n", compose, re.MULTILINE)
    assert match, f"no image for {service}"
    return match.group(1)


def php(script: pathlib.Path, work: pathlib.Path, *arguments: str, detach: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
    environment = {
        "APP_ENV": "local", "APP_DEBUG": "true", "APP_KEY": APP_KEY, "DB_CONNECTION": "pgsql", "DB_HOST": DATABASE,
        "DB_PORT": "5432", "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": DB_PASSWORD, "CACHE_STORE": "array", "SESSION_DRIVER": "array",
        "QUEUE_CONNECTION": "sync", "OBJECT_STORE_ENABLED": "true", "OBJECT_STORE_ENDPOINT": f"http://{STORE}:8333", "OBJECT_STORE_ACCESS_KEY": ACCESS_KEY,
        "OBJECT_STORE_SECRET_KEY": SECRET_KEY, "LOG_CHANNEL": "stderr",
    }
    flags = [item for key, value in environment.items() for item in ("-e", f"{key}={value}")]
    command = ["docker", "run", "--rm", "--network", NETWORK, *flags, "-v", f"{ROOT / 'core'}:/app", "--mount", f"type=volume,src={VENDOR_VOLUME},dst=/app/vendor,readonly",
               "-v", f"{work}:/work:ro", "--tmpfs", "/app/storage:mode=1777", "--tmpfs", "/app/bootstrap/cache:mode=1777", "--tmpfs", "/tmp:mode=1777", "--entrypoint", "php",
               CORE_IMAGE, str(script), *arguments]
    return sh(*command, check=check)


def artisan(work: pathlib.Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return php(pathlib.Path("/app/artisan"), work, *arguments)


COMPILE = r"""<?php
// Compiles one domain and reports when its transaction committed and when a separate reader first saw it published.
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Event;

$name = $argv[1];
$domain = Domain::query()->create(['name' => $name, 'display_name' => $name, 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
$domain->dnsRecords()->create(['name' => "www.$name", 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'mode' => 'proxied', 'ttl' => 60,
    'origin' => ['host' => '8.8.8.8', 'port' => 80, 'scheme' => 'http', 'host_header' => "www.$name", 'sni' => null, 'verify_tls' => false, 'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => null]]);
$committed = null;
Event::listen(Illuminate\Database\Events\TransactionCommitted::class, function ($event) use (&$committed) {
    if ($event->connection->transactionLevel() === 0) { $committed = microtime(true); }
});
$error = null;
try { (new ReconcileEdgeDomain($domain->id))->handle(); } catch (Throwable $exception) { $error = get_class($exception); }
$last = (int) DB::table('change_log')->max('sequence');
$seen = null;
if ($error === null) {
    $reader = Illuminate\Support\Facades\Storage::build(config('filesystems.disks.change_log'));
    for ($try = 0; $try < 50 && $seen === null; $try++) {
        if ($reader->exists('head.json') && json_decode($reader->get('head.json'), true)['last_sequence'] >= $last) { $seen = microtime(true); } else { usleep(20000); }
    }
}
echo json_encode(['last_sequence' => $last, 'publisher_error' => $error, 'commit_to_published_ms' => $seen === null || $committed === null ? null : round(($seen - $committed) * 1000)]);
"""

VERIFY = r"""<?php
// Reads the log back from the object store alone and checks the chain, every digest, and every signature.
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Support\ArtifactSigner;
$disk = Illuminate\Support\Facades\Storage::build(config('filesystems.disks.change_log'));
$head = json_decode($disk->get('head.json'), true);
$publicKey = ArtifactSigner::publicKey();
$previous = null; $segments = 0; $entries = 0; $objects = 0; $last = 0;
foreach (collect($disk->files('segments'))->sort()->values() as $path) {
    $file = json_decode($disk->get($path), true);
    $document = $file['document'];
    if (hash('sha256', ArtifactSigner::encode($document)) !== $file['digest']) { throw new RuntimeException("digest mismatch in $path"); }
    if ($document['previous_digest'] !== $previous) { throw new RuntimeException("chain broken at $path"); }
    if (! ArtifactSigner::verifySegment($file['signature'], $file['digest'], $document['first_sequence'], $document['last_sequence'], $document['previous_digest'], $publicKey)) { throw new RuntimeException("bad signature in $path"); }
    if ($document['first_sequence'] <= $last) { throw new RuntimeException("sequence not increasing at $path"); }
    foreach ($document['entries'] as $entry) {
        if ($entry['digest'] !== null && hash('sha256', $disk->get('objects/'.substr($entry['digest'], 0, 2).'/'.$entry['digest'])) !== $entry['digest']) { throw new RuntimeException("object digest mismatch {$entry['digest']}"); }
        $entries++; $objects += $entry['digest'] === null ? 0 : 1;
    }
    $previous = $file['digest']; $last = $document['last_sequence']; $segments++;
}
if ($head['digest'] !== $previous || $head['last_sequence'] !== $last) { throw new RuntimeException('head does not name the last segment'); }
echo json_encode(['segments' => $segments, 'entries' => $entries, 'objects' => $objects, 'head' => $head['last_sequence']]);
"""

PUBLISH = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
(new App\Jobs\PublishChangeLogSegments)->handle();
echo 'published';
"""

APPEND = r"""<?php
// Appends 25 objects of its own, each in its own transaction, while other writers do the same.
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
for ($i = 0; $i < 25; $i++) { App\Actions\AppendChangeLogEntries::execute([['kind' => 'domain', 'key' => "writer-{$argv[1]}-$i.example.test", 'body' => ['n' => $i, 'writer' => $argv[1]]]]); }
"""

SNAPSHOT = r"""<?php
// Writes a full snapshot after many revisions, applies retention, and reads the result back from the store alone.
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Actions\AppendChangeLogEntries;
use App\Actions\PruneChangeLogHistory;
use App\Jobs\PublishChangeLogSegments;
use App\Jobs\WriteChangeLogSnapshot;
use App\Support\ArtifactSigner;
use Illuminate\Support\Facades\DB;

config(['change_log.retention.object_grace_minutes' => 0, 'change_log.retention.chunk' => 7, 'change_log.snapshot.part_entries' => 40]);
$revise = function (int $from, int $to): void {
    for ($revision = $from; $revision <= $to; $revision++) {
        $objects = [];
        foreach (range(0, 9) as $domain) {
            $objects[] = ['kind' => 'domain', 'key' => "busy-$domain.example.test", 'body' => ['domain' => $domain, 'v' => $revision]];
        }
        AppendChangeLogEntries::execute($objects);
        (new PublishChangeLogSegments)->handle();
    }
};
$disk = Illuminate\Support\Facades\Storage::build(config('filesystems.disks.change_log'));
$check = function () use ($disk): array {
    $file = json_decode($disk->get('snapshot.json'), true);
    $document = ArtifactSigner::encode($file['document']);
    if (hash('sha256', $document) !== $file['digest']) { throw new RuntimeException('snapshot digest mismatch'); }
    $message = "change-log-snapshot|{$file['digest']}|{$file['document']['sequence']}|{$file['document']['segment_digest']}";
    if (! sodium_crypto_sign_verify_detached(sodium_hex2bin($file['signature']), $message, sodium_hex2bin(ArtifactSigner::publicKey()))) { throw new RuntimeException('bad snapshot signature'); }
    $listed = 0;
    foreach ($file['document']['parts'] as $part) {
        $body = $disk->get('objects/'.substr($part['digest'], 0, 2).'/'.$part['digest']);
        if (hash('sha256', $body) !== $part['digest']) { throw new RuntimeException('snapshot part mismatch'); }
        foreach (json_decode($body, true)['entries'] as [$sequence, $kind, $key, $digest]) {
            $object = $disk->get('objects/'.substr($digest, 0, 2).'/'.$digest);
            if ($object === null || hash('sha256', $object) !== $digest) { throw new RuntimeException("snapshot names a missing object for $key"); }
            $listed++;
        }
    }
    if ($listed !== $file['document']['entries']) { throw new RuntimeException('entry count mismatch'); }
    return ['sequence' => $file['document']['sequence'], 'entries' => $listed, 'parts' => count($file['document']['parts'])];
};
$revise(1, 6);
(new WriteChangeLogSnapshot)->handle();
$first = $check();
// Every head that moved after the snapshot sequence is looked up in the entries.
$revise(7, 8);
(new WriteChangeLogSnapshot)->handle();
$second = $check();
$before = (int) DB::table('change_log')->count();
$floor = PruneChangeLogHistory::floor();
$result = PruneChangeLogHistory::execute();
$again = PruneChangeLogHistory::execute();
$kept = DB::table('change_log')->selectRaw('count(*) as revisions')->where('key', 'like', 'busy-%')->groupBy('key')->pluck('revisions')->unique()->values();
$revise(9, 9);
(new WriteChangeLogSnapshot)->handle();
$third = $check();
echo json_encode(['first' => $first, 'second' => $second, 'third' => $third, 'floor' => $floor, 'removed_entries' => $result['entries'], 'removed_segments' => count($result['segments']),
    'removed_objects' => count($result['objects']), 'again' => $again['entries'], 'before' => $before, 'revisions_kept' => $kept]);
"""


def wait(check, what: str, seconds: int = 90) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if check():
            return
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {what}")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-changelog-") as name:
        work = pathlib.Path(name)
        work.chmod(0o755)
        (work / "compile.php").write_text(COMPILE)
        (work / "verify.php").write_text(VERIFY)
        (work / "append.php").write_text(APPEND)
        (work / "publish.php").write_text(PUBLISH)
        (work / "snapshot.php").write_text(SNAPSHOT)
        s3 = {"identities": [{"name": "cdnfoundry", "credentials": [{"accessKey": ACCESS_KEY, "secretKey": SECRET_KEY}], "actions": ["Admin", "Read", "Write", "List"]}]}
        (work / "s3.json").write_text(json.dumps(s3))
        (work / "s3.json").chmod(0o644)
        sh("docker", "network", "create", "--internal", NETWORK)
        try:
            sh("docker", "run", "-d", "--name", DATABASE, "--network", NETWORK, "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf", "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}", pinned("control-db"))
            store = ["docker", "run", "-d", "--name", STORE, "--network", NETWORK, "--read-only", "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
                     "--cap-add", "SETGID", "--cap-add", "SETUID", "--security-opt", "no-new-privileges:true", "--tmpfs", "/tmp:size=64m", "-v", f"{work / 's3.json'}:/run/secrets/object-store-s3.json:ro",
                     pinned("object-store"), "server", "-dir=/data", "-ip.bind=0.0.0.0", "-master.volumeSizeLimitMB=256", "-volume.max=20", "-filer", "-s3", "-s3.config=/run/secrets/object-store-s3.json"]
            sh(*store)
            wait(lambda: sh("docker", "exec", STORE, "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8333/status", check=False).returncode == 0, "the object store")
            wait(lambda: sh("docker", "exec", DATABASE, "pg_isready", "-U", "cdnf", "-d", "cdnf", check=False).returncode == 0, "PostgreSQL")
            time.sleep(3)

            artisan(work, "migrate", "--force")
            # Constraints that only PostgreSQL enforces: immutability, the tombstone rule, and the digest format.
            digest = "a" * 64
            sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-c", f"INSERT INTO change_log_objects (digest, kind, body, size_bytes, created_at) VALUES ('{digest}', 'domain', '{{}}', 2, now())")
            for statement in ("UPDATE change_log_objects SET kind = 'x'", "INSERT INTO change_log (kind, key, digest, tombstone, created_at) VALUES ('domain', 'a', NULL, false, now())",
                              "INSERT INTO change_log_objects (digest, kind, body, size_bytes, created_at) VALUES ('NOT-HEX', 'domain', '{}', 2, now())"):
                refused = sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-c", statement, check=False)
                assert refused.returncode != 0, f"PostgreSQL accepted: {statement}"

            # One writer at a time: 4 concurrent writers, 25 appends each, no gap and no lost entry.
            writers = [subprocess.Popen(["docker", "run", "--rm", "--network", NETWORK, "-e", "APP_ENV=local", "-e", f"APP_KEY={APP_KEY}", "-e", "DB_CONNECTION=pgsql",
                                         "-e", f"DB_HOST={DATABASE}", "-e", "DB_DATABASE=cdnf", "-e", "DB_USERNAME=cdnf", "-e", f"DB_PASSWORD={DB_PASSWORD}", "-e", "CACHE_STORE=array", "-v", f"{ROOT / 'core'}:/app",
                                         "--mount", f"type=volume,src={VENDOR_VOLUME},dst=/app/vendor,readonly", "-v", f"{work}:/work:ro", "--tmpfs", "/app/storage:mode=1777", "--tmpfs", "/app/bootstrap/cache:mode=1777",
                                         "--entrypoint", "php", CORE_IMAGE, "/work/append.php", str(index)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for index in range(4)]
            for writer in writers:
                out, err = writer.communicate(timeout=240)
                assert writer.returncode == 0, out + err
            counts = sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", "SELECT count(*), min(sequence), max(sequence) FROM change_log").stdout.strip()
            count, low, high = (int(value) for value in counts.split("|"))
            assert count == 100 and high - low + 1 == 100, f"concurrent appends lost or skipped entries: {counts}"

            # A domain compile publishes within one second of its commit, and the log reads back verified.
            published = json.loads(php(pathlib.Path("/work/compile.php"), work, "first.example.test").stdout.strip().splitlines()[-1])
            assert published["commit_to_published_ms"] is not None and published["commit_to_published_ms"] <= 1000, published
            verified = json.loads(php(pathlib.Path("/work/verify.php"), work).stdout.strip().splitlines()[-1])
            assert verified["segments"] >= 1 and verified["head"] == published["last_sequence"], verified
            print(f"commit to published: {published['commit_to_published_ms']} ms; verified {verified['segments']} segments, {verified['entries']} entries")

            # The store goes away: the change is committed, the publisher reports the failure, the head still names the
            # last verified segment, and the one pending segment is kept as cut.
            def scalar(query: str) -> str:
                return sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", query).stdout.strip()

            head_before = scalar("SELECT max(digest) FROM change_log_segments WHERE published_at IS NOT NULL AND last_sequence = (SELECT max(last_sequence) FROM change_log_segments WHERE published_at IS NOT NULL)")
            sh("docker", "stop", STORE)
            failed = json.loads(php(pathlib.Path("/work/compile.php"), work, "second.example.test").stdout.strip().splitlines()[-1])
            assert failed["publisher_error"] is not None and failed["last_sequence"] > published["last_sequence"], failed
            pending = scalar("SELECT digest FROM change_log_segments WHERE published_at IS NULL")
            assert pending and scalar("SELECT count(*) FROM change_log_segments WHERE published_at IS NULL") == "1"
            assert scalar("SELECT previous_digest FROM change_log_segments WHERE published_at IS NULL") == head_before, "the pending segment must name the last published one"

            sh("docker", "start", STORE)
            wait(lambda: sh("docker", "exec", STORE, "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8333/status", check=False).returncode == 0, "the object store to return")
            time.sleep(3)
            php(pathlib.Path("/work/publish.php"), work)
            assert scalar("SELECT count(*) FROM change_log_segments WHERE published_at IS NULL") == "0"
            assert scalar(f"SELECT count(*) FROM change_log_segments WHERE digest = '{pending}' AND published_at IS NOT NULL") == "1", "the retry must write the segment that was cut, not another"
            verified = json.loads(php(pathlib.Path("/work/verify.php"), work).stdout.strip().splitlines()[-1])
            assert verified["head"] == failed["last_sequence"], verified

            # A store that was lost is rebuilt from PostgreSQL: every segment and object is written again and verifies.
            sh("docker", "rm", "-f", STORE)
            sh(*store)
            wait(lambda: sh("docker", "exec", STORE, "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8333/status", check=False).returncode == 0, "the replacement object store")
            time.sleep(3)
            artisan(work, "cdnf:change-log:republish")
            php(pathlib.Path("/work/publish.php"), work)
            rebuilt = json.loads(php(pathlib.Path("/work/verify.php"), work).stdout.strip().splitlines()[-1])
            assert rebuilt == verified, (rebuilt, verified)

            # A signed full snapshot and retention, on PostgreSQL and the real store: the snapshot reads back complete, 3
            # revisions of a busy object stay, the older snapshot bounds what goes, and every listed object is still there.
            snapshot = json.loads(php(pathlib.Path("/work/snapshot.php"), work).stdout.strip().splitlines()[-1])
            assert snapshot["second"]["sequence"] > snapshot["first"]["sequence"] == snapshot["floor"], snapshot
            assert snapshot["second"]["entries"] == snapshot["first"]["entries"] and snapshot["first"]["parts"] > 1, snapshot
            # At least the bodies of the removed entries go; earlier steps can leave a body no entry names, which goes too.
            assert snapshot["removed_entries"] == 50 and snapshot["removed_objects"] >= 50 and snapshot["removed_segments"] > 0 and snapshot["again"] == 0, snapshot
            assert snapshot["revisions_kept"] == [3], snapshot
            assert snapshot["third"]["entries"] == snapshot["first"]["entries"], snapshot
            print(f"snapshot: {snapshot['third']['entries']} objects; retention removed {snapshot['removed_entries']} entries and {snapshot['removed_segments']} segments")
        finally:
            sh("docker", "rm", "-f", STORE, DATABASE, check=False)
            sh("docker", "network", "rm", NETWORK, check=False)
    print("e2e change log publication passed")


if __name__ == "__main__":
    main()
