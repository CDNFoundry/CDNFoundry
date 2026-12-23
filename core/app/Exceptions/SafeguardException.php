<?php

namespace App\Exceptions;

use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Symfony\Component\HttpKernel\Exception\HttpException;

/** A change that would stop the platform, refused until the administrator types the name of the object. */
class SafeguardException extends HttpException
{
    /** @param array<string, mixed> $details */
    public function __construct(public readonly string $errorCode, string $message, public readonly array $details)
    {
        parent::__construct(409, $message);
    }

    public function render(Request $request): ?JsonResponse
    {
        return $request->is('api/*')
            ? response()->json(['message' => $this->getMessage(), 'code' => $this->errorCode, 'details' => $this->details], 409)
            : null;
    }
}
