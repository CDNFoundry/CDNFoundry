<?php

namespace App\Console\Commands;

use App\Models\SecurityPatchRun;
use App\Models\UpdateRequest;
use App\Models\UpstreamRelease;
use Carbon\CarbonImmutable;
use Illuminate\Console\Command;
use Illuminate\Support\Arr;
use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\Rule;

/** The database side of `cdnfoundry-fleet updates`. Fleet runs it on the control node over SSH. */
class UpdateRequests extends Command
{
    protected $signature = 'cdnf:updates
        {action : list|report|available|patched}
        {id? : Update request}
        {--status= : deploying|succeeded|failed|rejected|rolled_back}
        {--release= : Release Fleet deployed}
        {--manifest= : SHA-256 of the signed release manifest}
        {--detail= : Short outcome}
        {--ruleset= : Rule engine and rule set commits of a deployed edge image, as JSON}
        {--image= : Digest-pinned image Fleet is deploying}
        {--hosts= : How each host ended up, as JSON}
        {--data= : Newest upstream releases, or a security patch run, as JSON}';

    protected $description = 'Read update requests and record what Fleet did and saw upstream (used by cdnfoundry-fleet)';

    public function handle(): int
    {
        return match ($this->argument('action')) {
            'list' => $this->list(),
            'report' => $this->report(),
            'available' => $this->available(),
            'patched' => $this->patched(),
            default => $this->fail('Unknown action.'),
        };
    }

    private function list(): int
    {
        $this->line((string) json_encode(UpdateRequest::query()->whereIn('status', UpdateRequest::OPEN)->orderBy('created_at')
            ->get(['id', 'component', 'status', 'note', 'release', 'created_at'])->toArray()));

        return self::SUCCESS;
    }

    private function report(): int
    {
        $input = ['id' => $this->argument('id'), 'status' => $this->option('status'), 'release' => $this->option('release'),
            'manifest_sha256' => $this->option('manifest'), 'detail' => $this->option('detail'),
            'ruleset' => $this->option('ruleset') === null ? null : json_decode((string) $this->option('ruleset'), true, 2),
            'image' => $this->option('image'),
            'hosts' => $this->option('hosts') === null ? null : json_decode((string) $this->option('hosts'), true, 2)];
        if (($this->option('ruleset') !== null && $input['ruleset'] === null) || ($this->option('hosts') !== null && $input['hosts'] === null)) {
            $this->error('The ruleset and hosts must be valid JSON.');

            return self::FAILURE;
        }
        $validator = Validator::make($input, [
            'id' => ['required', 'uuid'],
            // Cancelling belongs to the administrator who asked, so Fleet cannot report it.
            'status' => ['required', Rule::in(['deploying', 'succeeded', 'failed', 'rejected', 'rolled_back'])],
            'release' => ['nullable', 'string', 'max:100', 'regex:/^[A-Za-z0-9._+-]+$/'],
            'manifest_sha256' => ['nullable', 'regex:/^[a-f0-9]{64}$/'],
            'detail' => ['nullable', 'string', 'max:500'],
            'ruleset' => ['nullable', 'array:crs,modsecurity'],
            'ruleset.crs' => ['required_with:ruleset', 'regex:/^[a-f0-9]{40}$/'],
            'ruleset.modsecurity' => ['required_with:ruleset', 'regex:/^[a-f0-9]{40}$/'],
            'image' => ['nullable', 'max:200', 'regex:/^[a-z0-9._\/-]+@sha256:[a-f0-9]{64}$/'],
            'hosts' => ['nullable', 'array', 'max:200'],
            'hosts.*' => ['required', Rule::in(['updated', 'unchanged', 'failed', 'rolled_back'])],
        ]);
        if ($validator->fails()) {
            $this->error($validator->errors()->first());

            return self::FAILURE;
        }
        if (array_filter(array_keys($input['hosts'] ?? []), fn (int|string $host): bool => preg_match('/^[a-z0-9][a-z0-9-]{0,62}$/', (string) $host) !== 1) !== []) {
            $this->error('A host name is not valid.');

            return self::FAILURE;
        }
        $update = UpdateRequest::query()->find($input['id']);
        if ($update === null || ! $update->transition($input['status'], Arr::except($input, ['id', 'status']), null)) {
            $this->error($update === null ? 'No such update request.' : "A {$update->status} request cannot become {$input['status']}.");

            return self::FAILURE;
        }
        $this->line($update->status);

        return self::SUCCESS;
    }

    /** What Fleet read upstream. It is untrusted text, so every value is held to a strict shape and the link to the project's own releases. */
    private function available(): int
    {
        $releases = json_decode((string) $this->option('data'), true, 3);
        $validator = Validator::make(['releases' => $releases], [
            'releases' => ['required', 'array', 'list', 'max:'.count(UpstreamRelease::NAMES)],
            'releases.*' => ['required', 'array:name,version,reference,released_at,source_url'],
            'releases.*.name' => ['required', 'distinct', Rule::in(array_keys(UpstreamRelease::NAMES))],
            'releases.*.version' => ['required', 'regex:/^\d{1,4}\.\d{1,4}\.\d{1,4}$/'],
            'releases.*.reference' => ['nullable', 'regex:/^(sha256:[a-f0-9]{64}|[a-f0-9]{40})$/'],
            'releases.*.released_at' => ['required', 'date_format:Y-m-d\TH:i:s\Z'],
            'releases.*.source_url' => ['required', 'string', 'max:200'],
        ]);
        if ($validator->fails()) {
            $this->error($validator->errors()->first());

            return self::FAILURE;
        }
        foreach ($releases as $release) {
            $expected = 'https://github.com/'.UpstreamRelease::REPOSITORIES[$release['name']].'/releases/tag/';
            if (! str_starts_with($release['source_url'], $expected) || preg_match('/^[A-Za-z0-9.-]+$/', substr($release['source_url'], strlen($expected))) !== 1) {
                $this->error('A release page is not on the project it belongs to.');

                return self::FAILURE;
            }
        }
        foreach ($releases as $release) {
            UpstreamRelease::query()->updateOrCreate(['name' => $release['name']], [
                ...Arr::except($release, ['name', 'released_at']), 'released_at' => CarbonImmutable::parse($release['released_at']), 'checked_at' => now(),
            ]);
        }
        $this->line((string) count($releases));

        return self::SUCCESS;
    }

    /** What a security patch install did. Fleet decided and acted already; this only shows it in the panel. */
    private function patched(): int
    {
        $run = json_decode((string) $this->option('data'), true, 2);
        $validator = Validator::make(['run' => $run], [
            'run' => ['required', 'array:release,result,detail,mode,at'],
            'run.release' => ['required', 'regex:/^v\d{1,6}\.\d{1,6}\.\d{1,6}$/'],
            'run.result' => ['required', Rule::in(array_keys(SecurityPatchRun::RESULTS))],
            'run.mode' => ['required', Rule::in(array_keys(SecurityPatchRun::MODES))],
            'run.detail' => ['nullable', 'string', 'max:500'],
            'run.at' => ['required', 'date_format:Y-m-d\TH:i:sP'],
        ]);
        if ($validator->fails()) {
            $this->error($validator->errors()->first());

            return self::FAILURE;
        }
        SecurityPatchRun::query()->create([...Arr::only($run, ['release', 'result', 'mode', 'detail']), 'ran_at' => CarbonImmutable::parse($run['at'])->utc()]);
        $keep = SecurityPatchRun::query()->orderByDesc('ran_at')->orderByDesc('id')->limit(SecurityPatchRun::KEPT)->pluck('id');
        SecurityPatchRun::query()->whereNotIn('id', $keep)->delete();
        $this->line($run['result']);

        return self::SUCCESS;
    }
}
