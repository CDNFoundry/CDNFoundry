<x-filament-panels::page>
    <x-filament::section heading="Password or two-factor code" description="A recovery code works too and is used up." data-testid="confirm-identity">
        <form wire:submit="confirm" class="cdn-token-form">
            <div class="cdn-token-field cdn-token-field--wide">
                <label class="cdn-field-label" for="confirm-secret">Password or code</label>
                <x-filament::input.wrapper :valid="! $errors->has('secret')">
                    <x-filament::input id="confirm-secret" type="password" wire:model="secret" maxlength="200" autocomplete="current-password" autofocus required data-testid="confirm-secret" />
                </x-filament::input.wrapper>
                @error('secret') <p class="cdn-field-error" role="alert">{{ $message }}</p> @enderror
            </div>
            <div class="cdn-token-actions">
                <x-filament::button type="submit" icon="phosphor-shield-check" wire:loading.attr="disabled" wire:target="confirm" data-testid="confirm-submit">Confirm</x-filament::button>
            </div>
        </form>
    </x-filament::section>
</x-filament-panels::page>
