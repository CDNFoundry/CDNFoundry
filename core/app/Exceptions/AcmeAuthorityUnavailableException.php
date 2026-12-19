<?php

namespace App\Exceptions;

use RuntimeException;

/** The certificate authority could not take the request (unreachable, HTTP 5xx or a rate limit), so another authority may issue instead. */
class AcmeAuthorityUnavailableException extends RuntimeException {}
