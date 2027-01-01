<?php

namespace App\Filament\Domain\Resources\Domains\RelationManagers\Concerns;

use App\Support\OriginCertificateCheck;
use Filament\Schemas\Components\View;
use Filament\Support\Exceptions\Halt;
use Livewire\Attributes\Locked;

/**
 * Saving an origin whose certificate is to be verified first asks an edge whether verification would pass. The form stays open while
 * the edge answers and then saves by itself, or says what is wrong with the certificate.
 */
trait ChecksOriginCertificates
{
    /** @var array<string, string> the started test of each origin, by the key of that origin */
    #[Locked]
    public array $certificateChecks = [];

    /**
     * @param  array<string, array{origin: array<string, mixed>, stored: array<string, mixed>|null}>  $origins  by form field
     * @return array<string, string> what is wrong, by form field; empty when the origins can be saved
     *
     * @throws Halt while an edge has not answered yet
     */
    private function certificateProblems(array $origins, string $name): array
    {
        $user = auth()->user();
        $waiting = false;
        $problems = [];
        foreach ($origins as $field => ['origin' => $origin, 'stored' => $stored]) {
            if (! OriginCertificateCheck::needed($origin, $stored)) {
                continue;
            }
            $key = OriginCertificateCheck::key($origin);
            if (! isset($this->certificateChecks[$key])) {
                $operation = OriginCertificateCheck::start($this->domain(), $user, $origin, $name);
                if ($operation !== null) {
                    $this->certificateChecks[$key] = $operation->id;
                    $waiting = true;
                }

                continue;
            }
            $result = OriginCertificateCheck::result($this->certificateChecks[$key], $user, $origin);
            $waiting = $waiting || $result['state'] === 'checking';
            if ($result['state'] === 'problem') {
                $problems[$field] = $result['message'].' Or turn verification off for this origin.';
            }
        }
        if ($waiting) {
            throw new Halt;
        }
        // The next save asks again, so a certificate that was repaired meanwhile is seen.
        $this->certificateChecks = [];

        return $problems;
    }

    /** Called by the open form every two seconds while it waits. */
    public function continueCertificateCheck(): void
    {
        if ($this->certificateChecks !== [] && $this->mountedActions !== []) {
            $this->callMountedAction();

            return;
        }
        $this->certificateChecks = [];
    }

    private function certificateCheckNotice(): View
    {
        return View::make('filament.domain.certificate-check')->visible(fn (): bool => $this->certificateChecks !== []);
    }
}
