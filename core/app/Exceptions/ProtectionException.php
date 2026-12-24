<?php

namespace App\Exceptions;

use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Symfony\Component\HttpKernel\Exception\HttpException;

/** A change refused by account protection: a confirmation is missing, a token may not do it, or the platform is frozen. */
class ProtectionException extends HttpException
{
    /** @param array<string, mixed> $details */
    public function __construct(public readonly string $errorCode, string $message, int $status = 403, public readonly array $details = [])
    {
        parent::__construct($status, $message);
    }

    public function render(Request $request): ?JsonResponse
    {
        return $request->is('api/*')
            ? response()->json(['message' => $this->getMessage(), 'code' => $this->errorCode, 'details' => (object) $this->details], $this->getStatusCode())
            : null;
    }
}
