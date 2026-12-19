<?php

namespace Tests\Feature;

use App\Ai\AssistantDirectAnswer;
use App\Ai\AssistantDomainHealth;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

class AssistantDirectAnswerTest extends TestCase
{
    /** @return array<string, mixed> */
    private function domain(array $records = [['type' => 'A', 'mode' => 'proxied', 'ttl' => 300, 'origin_status' => 'stale']], array $conditions = [], bool $cache = true, string $lifecycle = 'active'): array
    {
        return [
            'availability' => 'available', 'lifecycle' => $lifecycle,
            'tls' => ['mode' => 'managed', 'certificate_kind' => 'managed', 'certificate_status' => 'active', 'expires_at' => '2027-02-10T00:00:00+00:00'],
            'configured_cache' => ['enabled' => $cache, 'mode' => 'standard'],
            'configured_security' => ['state' => 'normal'],
            'conditions' => $conditions, 'origin_summary_at' => '2026-12-14T08:00:00+00:00',
            'dns_records' => $records, 'dns_records_truncated' => false,
        ];
    }

    /** @return array<string, mixed> */
    private function traffic(int $badGateway = 0): array
    {
        return [
            'availability' => 'available', 'source' => 'analytics', 'partial' => false,
            'from' => '2026-12-13T08:00:00+00:00', 'to' => '2026-12-14T08:00:00+00:00',
            'requests' => 124857, 'origin_errors' => $badGateway, 'responses_502' => $badGateway,
            'cache_hit_ratio' => 0.4312, 'bytes_out' => 2_400_000_000, 'security_blocks' => 31,
            'responses_by_status' => [['status' => 200, 'requests' => 120000], ['status' => 304, 'requests' => 4857 - $badGateway], ['status' => 502, 'requests' => $badGateway]],
            'origin_response_average_ms' => 182.4,
            'previous_24_hours' => ['requests' => 100000],
        ];
    }

    public function test_a_stale_origin_check_is_not_reported_as_a_fault(): void
    {
        $answer = AssistantDirectAnswer::for('domain is healthy ?', $this->domain(), $this->traffic());

        $this->assertStringStartsWith('No problem is reported.', $answer);
        $this->assertStringContainsString('valid until 2027-02-10 UTC', $answer);
        $this->assertStringNotContainsString('dig', $answer);
        $origin = collect(AssistantDomainHealth::facts($this->domain()))->firstWhere('key', 'origin');
        $this->assertSame('Not checked recently', $origin['value']);
    }

    public function test_health_lists_each_problem_in_the_words_of_the_panel(): void
    {
        $domain = $this->domain([['type' => 'A', 'mode' => 'proxied', 'ttl' => 300, 'origin_status' => 'unhealthy']], ['origin_needs_attention', 'active_certificate_expiring'], lifecycle: 'pending_verification');

        $answer = AssistantDirectAnswer::for('Is my domain ok?', $domain, null);

        $this->assertSame("The domain needs attention:\n\n- The domain is pending verification, not active.\n- Recent origin health signals show a problem.\n- The active TLS certificate is approaching expiry.", $answer);
        $this->assertSame(AssistantDomainHealth::problems($domain), ['Recent origin health signals show a problem.', 'The active TLS certificate is approaching expiry.']);
    }

    public function test_status_codes_list_every_code_with_its_share(): void
    {
        $answer = AssistantDirectAnswer::for('Which status codes did the domain return?', $this->domain(), $this->traffic());

        $this->assertStringStartsWith('Responses by status code from 2026-12-13 08:00 UTC to 2026-12-14 08:00 UTC:', $answer);
        $this->assertStringContainsString('- **200**: 120,000 requests (96.1%)', $answer);
        $this->assertStringContainsString('- **304**: 4,857 requests (3.9%)', $answer);
    }

    public function test_no_bad_gateway_responses_is_said_plainly(): void
    {
        $answer = AssistantDirectAnswer::for('How many requests returned 502?', $this->domain(), $this->traffic());

        $this->assertSame('No requests returned 502 from 2026-12-13 08:00 UTC to 2026-12-14 08:00 UTC.', $answer);
    }

    public function test_bad_gateway_responses_come_with_origin_figures_and_where_to_look(): void
    {
        $answer = AssistantDirectAnswer::for('How many requests returned 502?', $this->domain(), $this->traffic(250));

        $this->assertStringStartsWith('250 requests (0.2% of all requests) returned 502 from 2026-12-13 08:00 UTC', $answer);
        $this->assertStringContainsString('- **Origin health**: not checked recently', $answer);
        $this->assertStringContainsString('- **Average origin response time**: 182.4 ms', $answer);
        $this->assertStringContainsString('Open **Request logs** and filter on status 502', $answer);
    }

    public function test_why_which_path_and_when_questions_go_to_the_model_and_its_tools(): void
    {
        foreach (['Why are requests returning 502?', 'Which paths return 502?', 'When did the 502 responses start?', 'Which pages return error status codes?'] as $question) {
            $this->assertNull(AssistantDirectAnswer::for($question, $this->domain(), $this->traffic(250)), $question);
        }
    }

    public function test_traffic_volume_compares_with_the_day_before(): void
    {
        $answer = AssistantDirectAnswer::for('How much traffic did this domain serve?', $this->domain(), $this->traffic());

        $this->assertStringStartsWith('The domain served 124,857 requests from 2026-12-13 08:00 UTC to 2026-12-14 08:00 UTC. 24.9% more than the 24 hours before (100,000).', $answer);
        $this->assertStringContainsString('- **Data sent**: 2.4 GB', $answer);
        $this->assertStringContainsString('- **Cache hit ratio**: 43.1%', $answer);
    }

    public function test_cache_and_origin_questions_read_the_configured_state(): void
    {
        $this->assertSame('Caching is on for this domain.', AssistantDirectAnswer::for('Is the cache enabled for this domain?', $this->domain(), null));
        $this->assertStringStartsWith('Caching is off', AssistantDirectAnswer::for('Is the cache enabled for this domain?', $this->domain(cache: false), null));
        $this->assertStringStartsWith('The origin has no recent health check', AssistantDirectAnswer::for('Is my origin healthy?', $this->domain(), null));
        $healthy = $this->domain([['type' => 'A', 'mode' => 'proxied', 'ttl' => 300, 'origin_status' => 'healthy']]);
        $this->assertSame('Yes. The latest origin health checks passed.', AssistantDirectAnswer::for('Is my origin healthy?', $healthy, null));
    }

    /** @return array<string, array{string}> */
    public static function modelQuestions(): array
    {
        return [
            'how-to' => ['How do I enable the cache?'],
            'reachability' => ['Is [your domain] reachable from [address]?'],
            'vague' => ['Check upstream availability?'],
            'latency' => ['Why is the domain slow?'],
        ];
    }

    #[DataProvider('modelQuestions')]
    public function test_explanations_and_procedures_are_left_to_the_model(string $question): void
    {
        $this->assertNull(AssistantDirectAnswer::for($question, $this->domain(), $this->traffic()));
    }

    public function test_traffic_figures_missing_from_the_evidence_are_left_to_the_model(): void
    {
        $accounting = ['availability' => 'available', 'source' => 'accounting', 'partial' => true, 'requests' => 10, 'from' => '2026-12-13T08:00:00+00:00', 'to' => '2026-12-14T08:00:00+00:00'];

        $this->assertNull(AssistantDirectAnswer::for('Why is this domain returning 502?', $this->domain(), $accounting));
        $this->assertNull(AssistantDirectAnswer::for('Which status codes did the domain return?', $this->domain(), null));
        $this->assertStringEndsWith('partial hourly accounting total.', AssistantDirectAnswer::for('How much traffic did this domain serve?', $this->domain(), $accounting));
    }
}
