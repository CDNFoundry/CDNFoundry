<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

return new class extends Migration
{
    /** Name => [default, minimum, maximum]. The ranges are the ones the Platform settings screen enforces. */
    private const CERTIFICATES = [
        'acme_order_budget_per_hour' => [20, 1, 300],
        'acme_renew_before_days' => [30, 7, 60],
        'acme_challenge_lifetime_minutes' => [30, 5, 240],
        'acme_dns_ttl' => [30, 1, 300],
        'acme_initial_jitter_seconds' => [300, 0, 3600],
        'tls_expiry_alert_days' => [14, 1, 60],
    ];

    private const MMDB_STALE_HOURS = [48, 1, 720];

    /**
     * Expand step: each value starts from the environment when the process has it and holds a valid value, else from the
     * default the code used, so an upgrade changes nothing. Existing rows are kept.
     */
    public function up(): void
    {
        $seed = (array) config('platform.environment_seed', []);
        $email = trim((string) ($seed['acme_contact_email'] ?? ''));
        $values = ['acme_contact_email' => filter_var($email, FILTER_VALIDATE_EMAIL) !== false && strlen($email) <= 254 ? $email : ''];
        foreach (self::CERTIFICATES as $key => $range) {
            $values[$key] = self::seeded($seed[$key] ?? null, $range);
        }
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'certificates', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode($values, JSON_THROW_ON_ERROR),
        ]);

        $row = DB::table('system_settings')->where('group', 'telemetry')->first();
        if ($row === null) {
            return;
        }
        $current = json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR);
        if (! array_key_exists('mmdb_stale_hours', $current)) {
            DB::table('system_settings')->where('group', 'telemetry')->update([
                'values' => json_encode([...$current, 'mmdb_stale_hours' => self::seeded($seed['mmdb_stale_hours'] ?? null, self::MMDB_STALE_HOURS)], JSON_THROW_ON_ERROR),
                'revision' => $row->revision + 1, 'updated_at' => now(),
            ]);
        }
    }

    public function down(): void
    {
        DB::table('system_settings')->where('group', 'certificates')->delete();
        $row = DB::table('system_settings')->where('group', 'telemetry')->first();
        if ($row === null) {
            return;
        }
        $current = array_diff_key(json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR), ['mmdb_stale_hours' => true]);
        DB::table('system_settings')->where('group', 'telemetry')->update([
            'values' => json_encode($current, JSON_THROW_ON_ERROR), 'revision' => $row->revision + 1, 'updated_at' => now(),
        ]);
    }

    /** @param array{0:int,1:int,2:int} $range */
    private static function seeded(mixed $environment, array $range): int
    {
        if (! is_string($environment) || ! preg_match('/^\d{1,6}$/', $environment)) {
            return $range[0];
        }
        $value = (int) $environment;

        return $value >= $range[1] && $value <= $range[2] ? $value : $range[0];
    }
};
