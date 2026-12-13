<?php

namespace App\Ai;

use App\Models\User;
use League\CommonMark\Environment\Environment;
use League\CommonMark\Extension\CommonMark\CommonMarkCoreExtension;
use League\CommonMark\Extension\CommonMark\Node\Block\Heading;
use League\CommonMark\Extension\CommonMark\Node\Inline\Code;
use League\CommonMark\Node\Block\Paragraph;
use League\CommonMark\Node\Inline\Newline;
use League\CommonMark\Node\Inline\Text;
use League\CommonMark\Parser\MarkdownParser;

final class AssistantDocumentation
{
    private const DOMAIN_PAGES = [
        'guides/domain-panel', 'guides/domains', 'guides/dns', 'guides/geo-dns',
        'guides/tls', 'guides/proxy-and-origins', 'guides/cache', 'guides/compression',
        'guides/request-rules', 'guides/security', 'guides/managed-waf', 'guides/analytics',
        'guides/log-push', 'guides/notifications', 'guides/assistant', 'guides/logs', 'guides/upload-scanning',
        'reference/dns-records', 'reference/request-rules', 'reference/security-rules', 'reference/security-verdicts',
        'reference/waf', 'reference/limits', 'reference/glossary',
        // The handbook names each screen, tab and button; troubleshooting maps a symptom to its cause.
        'handbook/domain-user/index', 'handbook/domain-user/domains', 'handbook/domain-user/domain-page',
        'handbook/domain-user/domain-tabs', 'handbook/domain-user/analytics-and-logs', 'handbook/domain-user/account',
        'troubleshooting/by-symptom', 'troubleshooting/dns', 'troubleshooting/edge-and-origin', 'troubleshooting/tls-and-cache',
    ];

    private const ADMIN_PAGES = [
        'guides/admin-panel', 'guides/users-and-access', 'guides/edges', 'guides/incident-response',
        'reference/configuration', 'reference/platform-settings', 'reference/services-and-ports',
        'reference/cli-and-scheduler', 'reference/fleet-cli', 'reference/telemetry-schema',
        'reference/grafana-dashboards', 'reference/alerts',
        'handbook/admin/index', 'handbook/admin/domains', 'handbook/admin/infrastructure', 'handbook/admin/monitoring',
        'handbook/admin/overview-and-operations', 'handbook/admin/security-and-access', 'handbook/admin/settings',
        'troubleshooting/telemetry',
        // Operator procedures: backups, upgrades, scaling and fleet changes.
        'operations/backup-and-recovery', 'operations/runbooks', 'operations/scaling', 'operations/monitoring',
        'operations/fleet-rollouts', 'operations/dns-nodes', 'operations/security-updates', 'operations/signing-key-rotation',
        'deployment/upgrade', 'deployment/production-fleet-operator-guide',
    ];

    private const PAGE_BYTES = 98304;

    private const QUERY_BYTES = 960;

    private const RESULT_COUNT = 4;

    private const QUESTION_WORDS = ['about', 'all', 'an', 'and', 'any', 'are', 'be', 'by', 'can', 'could', 'did', 'do', 'does',
        'for', 'from', 'get', 'has', 'have', 'how', 'if', 'in', 'is', 'it', 'its', 'me', 'my', 'of', 'on', 'or', 'please',
        'should', 'so', 'that', 'the', 'there', 'this', 'to', 'was', 'were', 'what', 'when', 'where', 'which', 'who', 'why',
        'will', 'with', 'would', 'you', 'your'];

    /** A how-to answer needs the steps after the matching paragraph, so an excerpt runs on through its section. */
    private const EXCERPT_CHARACTERS = 900;

    /** @return list<array{version: string, page: string, title: string, section: string, excerpt: string}> */
    public function search(User $actor, string $query): array
    {
        if ($actor->isDisabled() || strlen($query) > self::QUERY_BYTES) {
            return [];
        }

        $terms = array_slice(array_diff(array_keys($this->words($query)), array_map(self::stem(...), self::QUESTION_WORDS)), 0, 12);
        $root = realpath((string) config('assistant.documentation_path'));
        if ($terms === [] || $root === false) {
            return [];
        }

        $version = $this->version($root);
        if ($version === null) {
            return [];
        }

        $environment = new Environment(['max_nesting_level' => 20]);
        $environment->addExtension(new CommonMarkCoreExtension);
        $parser = new MarkdownParser($environment);
        $pages = $actor->isAdmin() ? [...self::DOMAIN_PAGES, ...self::ADMIN_PAGES] : self::DOMAIN_PAGES;
        $matches = [];

        foreach ($pages as $page) {
            $path = realpath("$root/$page.md");
            if ($path === false || ! str_starts_with($path, $root.'/') || ! is_file($path)) {
                continue;
            }

            $source = @file_get_contents($path, false, null, 0, self::PAGE_BYTES + 1);
            if ($source === false || strlen($source) > self::PAGE_BYTES || ! mb_check_encoding($source, 'UTF-8')) {
                continue;
            }

            $best = $this->bestPassage($parser, $source, $terms);
            if ($best !== null) {
                $matches[] = ['version' => $version, 'page' => "/$page", ...$best];
            }
        }

        usort($matches, static fn (array $left, array $right): int => $right['score'] <=> $left['score']);

        return array_map(static function (array $match): array {
            unset($match['score']);

            return $match;
        }, array_slice($matches, 0, self::RESULT_COUNT));
    }

    /**
     * @param  array<int, int|string>  $terms
     * @return array{title: string, section: string, excerpt: string, score: int}|null
     */
    private function bestPassage(MarkdownParser $parser, string $source, array $terms): ?array
    {
        $title = '';
        $sections = [];
        $body = preg_replace('/\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\z)/s', '', $source, 1) ?? '';
        foreach ($parser->parse($body)->iterator() as $node) {
            if ($node instanceof Heading) {
                $heading = $this->text($node);
                if ($node->getLevel() === 1) {
                    $title = $heading;
                }
                $sections[] = ['section' => $heading, 'title' => $title, 'paragraphs' => []];
            } elseif ($node instanceof Paragraph && $title !== '' && $sections !== []) {
                $sections[array_key_last($sections)]['paragraphs'][] = $this->text($node);
            }
        }

        // A section is scored as a whole, its heading counting most, so the steps of "Rate-limit rules" beat a limits
        // table that merely repeats the question's numbers. The excerpt starts where the section starts.
        $best = null;
        $query = array_flip(array_filter($terms, fn (int|string $term): bool => ! is_numeric($term)));
        foreach ($sections as $section) {
            $paragraphs = array_values(array_filter($section['paragraphs'],
                fn (string $text): bool => AssistantContentGuard::allowsDocumentationEvidence("{$section['title']} {$section['section']} $text")));
            if ($paragraphs === []) {
                continue;
            }
            $headingHits = count(array_intersect_key($this->words($section['section']), $query));
            $bodyHits = count(array_intersect_key($this->words(implode(' ', $paragraphs)), $query));
            if ($headingHits + $bodyHits === 0) {
                continue;
            }
            $score = 4 * $bodyHits + 6 * $headingHits + 2 * count(array_intersect_key($this->words($section['title']), $query));
            if ($best !== null && $score <= $best['score']) {
                continue;
            }
            $offset = 0;
            $mostHits = -1;
            foreach ($paragraphs as $index => $text) {
                $hits = count(array_intersect_key($this->words($text), $query));
                if ($hits > $mostHits) {
                    [$mostHits, $bestIndex, $bestOffset] = [$hits, $index, $offset];
                }
                $offset += mb_strlen($text) + 1;
            }
            $excerpt = implode(' ', $paragraphs);
            if ($bestOffset > self::EXCERPT_CHARACTERS / 2) {
                // The section's opening holds its steps; its best paragraph holds the detail that was asked about.
                $excerpt = mb_substr($excerpt, 0, intdiv(self::EXCERPT_CHARACTERS, 2)).' … '.$paragraphs[$bestIndex];
            }
            $best = [
                'title' => mb_substr($section['title'], 0, 120),
                'section' => mb_substr($section['section'], 0, 120),
                'excerpt' => mb_substr($excerpt, 0, self::EXCERPT_CHARACTERS),
                'score' => $score,
            ];
        }

        return $best;
    }

    /**
     * A hyphenated name such as "DNS-01" also counts as one word, so a question about DNS-01 finds the paragraph that
     * names it rather than any paragraph that mentions DNS.
     *
     * @return array<int|string, true>
     */
    private function words(string $text): array
    {
        $text = mb_strtolower($text);
        preg_match_all('/[\p{L}\p{N}]{2,}/u', $text, $matches);
        preg_match_all('/[\p{L}\p{N}]+(?:-[\p{L}\p{N}]+)+/u', $text, $compounds);

        return array_fill_keys(array_map(self::stem(...), [...$compounds[0], ...$matches[0]]), true);
    }

    /** A plural and its singular match each other: "requests" finds "request", "rules" finds "rule". */
    private static function stem(string $word): string
    {
        return mb_strlen($word) > 3 && str_ends_with($word, 's') && ! str_ends_with($word, 'ss') ? mb_substr($word, 0, -1) : $word;
    }

    private function text(Heading|Paragraph $node): string
    {
        $text = '';
        foreach ($node->iterator() as $inline) {
            if ($inline instanceof Text || $inline instanceof Code) {
                $text .= $inline->getLiteral();
            } elseif ($inline instanceof Newline) {
                $text .= ' ';
            }
        }

        return trim(preg_replace('/\s+/u', ' ', $text) ?? '');
    }

    private function version(string $root): ?string
    {
        $value = config('assistant.documentation_version') ?? @file_get_contents(dirname($root).'/VERSION', false, null, 0, 64);
        // Release images carry the tag name, such as v2.6.3, and the VERSION file carries 2.6.3.
        $version = is_string($value) ? ltrim(trim($value), 'v') : '';

        return preg_match('/\A(?:development|\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]+)?)\z/D', $version) === 1
            ? $version
            : null;
    }
}
