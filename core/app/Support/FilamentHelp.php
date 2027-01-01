<?php

namespace App\Support;

use Filament\Forms\Components\Select;
use Illuminate\Support\HtmlString;
use Illuminate\Support\Js;

class FilamentHelp
{
    public static function label(string $label, ?string $help): string|HtmlString
    {
        if (blank($help)) {
            return $label;
        }

        // A sheet that opens by mouse focuses its first focusable element, often this label. Only a hover or a keyboard
        // focus (:focus-visible) opens the help, so it never pops up by itself when a form opens.
        return new HtmlString(
            '<span class="cursor-help" tabindex="0" x-tooltip="{ content: '
            .Js::from($help)->toHtml()
            .', theme: $store.theme, onTrigger(instance, event) { instance.cdnQuiet = event.type === \'focus\' && ! instance.reference.matches(\':focus-visible\') }, onShow(instance) { return ! instance.cdnQuiet } }">'
            .e($label)
            .'</span>'
        );
    }

    /** The key exchange of an HTTPS origin. An origin that never chose has no stored value, which reads as `auto`. */
    public static function keyExchange(string $name, string $label = 'Key exchange'): Select
    {
        return Select::make($name)->options(['auto' => 'Automatic', 'classic' => 'Classic only'])->default('auto')->selectablePlaceholder(false)
            ->formatStateUsing(fn (?string $state): string => $state ?? 'auto')
            ->label(self::label($label, 'Automatic offers the post-quantum key exchange too and falls back to the classic one by itself. Choose Classic only when your server still has trouble. The connection is encrypted either way.'));
    }
}
