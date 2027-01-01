<?php

namespace Tests\Feature;

use App\Filament\Admin\Resources\Edges\Pages\ListEdges;
use App\Models\Edge;
use App\Models\User;
use App\Support\ArtifactSigner;
use App\Support\EdgeCertificateAuthority;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Testing\TestResponse;
use Livewire\Livewire;
use Tests\TestCase;

/** The authority behind edge identities changes while every host stays enrolled: announce, issue, then finish. */
class IdentityAuthorityReplacementTest extends TestCase
{
    use RefreshDatabase;

    protected function tearDown(): void
    {
        EdgeCertificateAuthority::replaceInTesting(null);
        parent::tearDown();
    }

    public function test_every_host_moves_to_the_next_authority_and_back_without_enrolling_again(): void
    {
        [$pop, $headers] = $this->enrolled('pop-1');
        $this->enrolled('pop-offline');
        $this->assertFalse($this->replacement()['replacing']);

        EdgeCertificateAuthority::replaceInTesting('start');
        $this->assertSame(['pop-1', 'pop-offline'], $this->replacement()['not_informed']);
        $document = $this->read($headers);
        $this->assertCount(2, $document['authorities']);
        $this->assertSame(EdgeCertificateAuthority::fingerprint($document['authorities'][0]), $document['issuer'], 'the announcement alone changes no issuer');
        $this->assertSame(['pop-offline'], $this->replacement()['not_informed'], 'a host that sent the checksum of the document has accepted it');
        $this->assertSame('current', EdgeCertificateAuthority::signerOf($this->renew($pop, $headers)['identity_certificate']));

        config(['edge.identity_issuer' => 'next']);
        $this->assertSame(['pop-1', 'pop-offline'], $this->replacement()['not_informed'], 'each step has to reach every host again');
        $document = $this->read($headers);
        $this->assertSame(EdgeCertificateAuthority::fingerprint($document['authorities'][1]), $document['issuer']);
        $moved = $this->renew($pop, $headers);
        $this->assertSame('next', EdgeCertificateAuthority::signerOf($moved['identity_certificate']));
        $this->withHeaders($headers)->getJson('/edge/v1/tasks')->assertOk();
        $headers = $this->headersFor($moved);
        $this->withHeaders($headers)->getJson('/edge/v1/tasks')->assertOk();
        $this->assertSame([['pop-offline'], ['pop-1']], [$this->replacement()['on_current'], $this->replacement()['on_next']]);

        // Halfway, the operator goes back: identities come from the old authority again.
        config(['edge.identity_issuer' => 'current']);
        $back = $this->renew($pop, $headers);
        $this->assertSame('current', EdgeCertificateAuthority::signerOf($back['identity_certificate']));
        $headers = $this->headersFor($back);
        $this->withHeaders($headers)->getJson('/edge/v1/tasks')->assertOk();

        config(['edge.identity_issuer' => 'next']);
        $headers = $this->headersFor($this->renew($pop, $headers));
        $this->withHeaders($headers)->getJson('/edge/v1/tasks')->assertOk();
        EdgeCertificateAuthority::replaceInTesting('finish');
        $this->assertCount(1, $this->read($headers)['authorities']);
        $status = $this->replacement();
        $this->assertSame([false, ['pop-1'], []], [$status['replacing'], $status['on_current'], $status['on_next']]);
        $this->assertNull(collect($status['hosts'])->firstWhere('name', 'pop-offline')['authority'], 'a host that never came back has to enroll again');
    }

    public function test_the_document_is_signed_for_this_purpose_only(): void
    {
        [, $headers] = $this->enrolled('pop-1');
        $answer = $this->fetch($headers, '')->json();

        $key = hex2bin(ArtifactSigner::publicKey());
        $message = fn (string $scope): string => "{$scope}|{$answer['checksum']}|0|{$answer['expires_at']}";
        $this->assertTrue(sodium_crypto_sign_verify_detached(hex2bin($answer['delivery_signature']), $message('identity-authorities'), $key));
        $this->assertFalse(sodium_crypto_sign_verify_detached(hex2bin($answer['delivery_signature']), $message('control-addresses'), $key));
        $this->assertStringNotContainsString('PRIVATE', base64_decode($answer['encoded_payload']));
        $this->flushHeaders()->getJson('/edge/v1/identity-authorities')->assertUnauthorized();
    }

    public function test_a_checksum_that_is_not_one_is_not_recorded(): void
    {
        [$pop, $headers] = $this->enrolled('pop-1');
        $this->fetch($headers, 'not-a-checksum')->assertOk();
        $this->assertNull($pop->refresh()->identity_authorities_checksum);
    }

    public function test_the_next_authority_signs_nothing_without_its_key(): void
    {
        [$pop, $headers] = $this->enrolled('pop-1');
        config(['edge.identity_issuer' => 'next']);
        $this->assertSame('current', EdgeCertificateAuthority::signerOf($this->renew($pop, $headers)['identity_certificate']), 'the setting alone does nothing without a replacement');
    }

    public function test_the_edges_list_shows_the_authority_only_while_it_is_being_replaced(): void
    {
        [$pop] = $this->enrolled('pop-1');
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        $this->actingAs(User::factory()->admin()->create());
        Livewire::test(ListEdges::class)->assertTableColumnHidden('identity_authority');

        EdgeCertificateAuthority::replaceInTesting('start');
        Livewire::test(ListEdges::class)->assertTableColumnVisible('identity_authority')->assertTableColumnFormattedStateSet('identity_authority', 'Old', $pop);
    }

    /** @return array<string, mixed> */
    private function replacement(): array
    {
        $this->assertSame(0, Artisan::call('cdnf:edge-identity:status'));

        return json_decode(Artisan::output(), true, flags: JSON_THROW_ON_ERROR);
    }

    /** What an agent does: read the document, then ask again with its checksum. @return array<string, mixed> */
    private function read(array $headers): array
    {
        $answer = $this->fetch($headers, '')->assertOk()->json();
        $this->fetch($headers, $answer['checksum'])->assertOk()->assertJsonPath('unchanged', true);

        return json_decode(base64_decode($answer['encoded_payload']), true, flags: JSON_THROW_ON_ERROR);
    }

    private function fetch(array $headers, string $checksum): TestResponse
    {
        return $this->withHeaders($headers)->getJson('/edge/v1/identity-authorities?checksum='.$checksum);
    }

    /** @return array<string, string> */
    private function renew(Edge $edge, array $headers): array
    {
        return $this->withHeaders($headers)->postJson('/edge/v1/identity/renew', ['certificate_request' => $this->request($edge->id)])->assertCreated()->json('data');
    }

    private function request(string $edgeId): string
    {
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        openssl_csr_export(openssl_csr_new(['commonName' => $edgeId], $key, ['digest_alg' => 'sha256']), $request);

        return $request;
    }

    /** @return array{0: Edge, 1: array<string, string>} */
    private function enrolled(string $name): array
    {
        $edge = Edge::query()->create(['name' => $name, 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now()]);
        $signed = EdgeCertificateAuthority::sign($this->request($edge->id), $edge->id);
        $edge->update(['identity_certificate' => $signed['certificate'], 'identity_certificate_serial' => $signed['serial'], 'identity_certificate_expires_at' => now()->addDay()]);

        return [$edge, $this->headersFor(['identity_certificate' => $signed['certificate'], 'identity_certificate_serial' => $signed['serial']])];
    }

    /** @return array<string, string> */
    private function headersFor(array $identity): array
    {
        return ['X-Edge-Proxy-Secret' => config('edge.proxy_secret'), 'X-Edge-Certificate-Verify' => 'SUCCESS',
            'X-Edge-Certificate-Serial' => $identity['identity_certificate_serial'], 'X-Edge-Certificate-Pem' => rawurlencode($identity['identity_certificate'])];
    }
}
