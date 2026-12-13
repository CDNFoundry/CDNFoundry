<?php

namespace App\Exceptions;

use Illuminate\Validation\ValidationException;

/**
 * A change would take a user or a domain past one of the platform's account limits. In the panels it shows as a form
 * error; the API answers 409 `account_limit_reached` and names the limit, so a client can tell it from bad input.
 */
final class AccountLimitReachedException extends ValidationException
{
    public function __construct(public readonly string $limit, public readonly int $maximum, string $field, string $message)
    {
        $validator = validator([], []);
        $validator->errors()->add($field, $message);
        parent::__construct($validator);
    }
}
