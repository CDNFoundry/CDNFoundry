<?php

namespace App\Models\Concerns;

use Illuminate\Database\Eloquent\ModelNotFoundException;

/**
 * Treat a route value that cannot be one of this model's integer keys as a missing record.
 *
 * Without the check PostgreSQL rejects "abc", "1.5", or a value past the bigint range while
 * the route binds, and the request ends as a server error instead of a 404.
 */
trait BindsIntegerRouteKeys
{
    public function resolveRouteBindingQuery($query, $value, $field = null)
    {
        $column = $field === null ? $this->getRouteKeyName() : substr((string) strrchr('.'.$field, '.'), 1);
        if ($column === $this->getKeyName() && $this->getKeyType() === 'int' && ! self::isIntegerRouteKey($value)) {
            throw (new ModelNotFoundException)->setModel(static::class, [$value]);
        }

        return parent::resolveRouteBindingQuery($query, $value, $field);
    }

    public static function isIntegerRouteKey(mixed $value): bool
    {
        if (is_int($value)) {
            return $value > 0;
        }
        if (! is_string($value) || preg_match('/^[1-9][0-9]{0,18}$/D', $value) !== 1) {
            return false;
        }

        return strlen($value) < 19 || strcmp($value, (string) PHP_INT_MAX) <= 0;
    }
}
