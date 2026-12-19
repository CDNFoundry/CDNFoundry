<?php

namespace App\Http\Controllers;

use App\Support\ControlPlaneGauges;
use App\Support\ControlPlaneMetrics;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

class MetricsController extends Controller
{
    public function __invoke(Request $request, ControlPlaneGauges $gauges): Response
    {
        $configured = (string) config('services.metrics.token');
        $tokenFile = config('services.metrics.token_file');
        if ($configured === '' && is_string($tokenFile) && is_readable($tokenFile)) {
            $configured = trim((string) file_get_contents($tokenFile));
        }
        abort_if($configured === '' || ! hash_equals($configured, (string) $request->bearerToken()), 404);

        // Gauges come from the stored snapshot; only the counters of this application's own traffic are read live.
        $lines = [...$gauges->stored(), ...ControlPlaneMetrics::lines()];

        return response(implode("\n", $lines)."\n", 200, ['Content-Type' => 'text/plain; version=0.0.4; charset=utf-8', 'Cache-Control' => 'no-store']);
    }
}
