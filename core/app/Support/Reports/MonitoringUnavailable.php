<?php

namespace App\Support\Reports;

use RuntimeException;

/** Prometheus gave no usable answer, which is not the same as an empty one. */
final class MonitoringUnavailable extends RuntimeException {}
