<?php

namespace App\Models\Scopes;

use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Scope;

/**
 * Every edge query means a PoP that serves traffic, unless it says otherwise. A regional hub only relays the change
 * log, so placement, DNS, health, metrics and purges never see it; code that handles hubs asks for them explicitly.
 */
final class ServingEdgesScope implements Scope
{
    public function apply(Builder $builder, Model $model): void
    {
        $builder->where($model->qualifyColumn('kind'), 'pop');
    }
}
