<?php

namespace App\Filament\Domain\Pages;

use App\Filament\Shared\Pages\InvestigatePage;

/** Investigate within the domains assigned to the signed-in user. */
class Investigate extends InvestigatePage
{
    protected static string|\UnitEnum|null $navigationGroup = 'Observe';

    protected static ?int $navigationSort = 12;
}
