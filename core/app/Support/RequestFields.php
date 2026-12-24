<?php

namespace App\Support;

use Attribute;

/**
 * Names request fields that code checks by hand, so the OpenAPI contract can list them. Put it on the method that checks them.
 *
 * Each field has a list of Laravel rules. Three more are understood here: a list or map of values is the set of accepted values (of a
 * map, its keys), "map" marks an object with free keys whose values follow the `field.*` rules, and "description:..." is the text
 * shown with the field. With $partial, every top-level field may be left out.
 */
#[Attribute(Attribute::TARGET_METHOD)]
final class RequestFields
{
    /** @param  array<string, list<string|array<array-key, mixed>>>  $rules */
    public function __construct(public array $rules = [], public bool $partial = false) {}
}
