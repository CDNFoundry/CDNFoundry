<?php

namespace Tests\Feature;

use Tests\TestCase;

class OpenApiContractTest extends TestCase
{
    public function test_committed_openapi_contract_matches_routes(): void
    {
        $this->artisan('cdnf:api:openapi', ['--check' => true])->assertSuccessful();
    }

    public function test_every_request_body_lists_its_fields(): void
    {
        $bodies = $this->bodies();
        $empty = array_keys(array_filter($bodies, fn (?array $schema): bool => $schema !== null && ($schema['properties'] ?? []) === []));

        $this->assertSame([], $empty, 'These request bodies have no fields. Validate with literal rules, or name the fields with the RequestFields attribute.');
    }

    public function test_bodies_follow_the_input_through_helpers(): void
    {
        $bodies = $this->bodies();

        // A private helper that is told whether the record exists: required to create, optional to change.
        $this->assertContains('api_url', $bodies['post /admin/dns/clusters']['required']);
        $this->assertArrayNotHasKey('required', $bodies['patch /admin/dns/clusters/{cluster}']);
        // An abstract base controller whose subclass names the check.
        $this->assertSame(['endpoints', 'prompt_field'], $bodies['put /domains/{domain}/security/ai-protection']['required']);
        // Fields the code checks by hand.
        $this->assertSame(['RS256', 'ES256'], $bodies['put /domains/{domain}/security/jwt-validation']['properties']['keys']['items']['properties']['alg']['enum']);
        // Current settings fill what the client leaves out.
        $this->assertArrayNotHasKey('required', $bodies['patch /domains/{domain}/cache']);
        // One rule of an import is not the request.
        $this->assertSame(['rules', 'replace_existing'], array_keys($bodies['post /domains/{domain}/security/rules/import']['properties']));
        // Nothing is read from the client.
        $this->assertNull($bodies['post /domains/{domain}/deploy']);
        $this->assertNull($bodies['post /admin/backups']);
    }

    /** @return array<string, array<string, mixed>|null> the body schema of each POST, PUT and PATCH, or null when it has none */
    private function bodies(): array
    {
        $document = json_decode((string) file_get_contents(base_path('../docs/public/openapi.json')), true);
        $bodies = [];
        foreach ($document['paths'] as $path => $methods) {
            foreach (array_intersect_key($methods, ['post' => 1, 'put' => 1, 'patch' => 1]) as $method => $operation) {
                $bodies["$method $path"] = $operation['requestBody']['content']['application/json']['schema'] ?? null;
            }
        }

        return $bodies;
    }
}
