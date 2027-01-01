<div wire:poll.2s="continueCertificateCheck" x-data x-init="$nextTick(() => $el.scrollIntoView({ block: 'nearest' }))" role="status" class="flex items-center gap-2" data-testid="origin-certificate-check">
    <x-filament::loading-indicator class="h-4 w-4" aria-hidden="true" />
    <span>Testing the certificate of your server from an edge. The form saves by itself when the test passes.</span>
</div>
