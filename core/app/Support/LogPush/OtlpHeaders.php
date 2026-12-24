<?php

namespace App\Support\LogPush;

use Illuminate\Validation\ValidationException;

/** The custom headers of an OTLP destination. Names and values are secrets: they are stored encrypted and never returned. */
final class OtlpHeaders
{
    public const MAX = 10;

    /** Headers the sender sets itself, or that would change how the request is framed or routed. */
    private const REFUSED = ['host', 'content-type', 'content-length', 'content-encoding', 'transfer-encoding', 'connection', 'keep-alive', 'te',
        'trailer', 'upgrade', 'expect', 'user-agent', 'accept-encoding'];

    /**
     * @param  list<array{name?: mixed, value?: mixed}>  $input
     * @return array<string, string>
     */
    public static function validate(array $input): array
    {
        $headers = [];
        $seen = [];
        foreach (array_values($input) as $index => $header) {
            $name = is_array($header) ? (string) ($header['name'] ?? '') : '';
            $value = is_array($header) ? (string) ($header['value'] ?? '') : '';
            $lower = strtolower($name);
            $error = match (true) {
                preg_match('/^[A-Za-z0-9!#$%&\'*+.^_`|~-]{1,64}$/D', $name) !== 1 => 'A header name is 1 to 64 letters, digits, or token characters, without spaces or colons.',
                in_array($lower, self::REFUSED, true) || str_starts_with($lower, 'proxy-') => "The {$name} header is set by the platform and cannot be changed.",
                isset($seen[$lower]) => "The {$name} header is listed twice.",
                preg_match('/^[\x21-\x7E]([\x20-\x7E]{0,2046}[\x21-\x7E])?$/D', $value) !== 1 => 'A header value is 1 to 2048 printable ASCII characters, without leading or trailing spaces.',
                default => null,
            };
            if ($error !== null) {
                throw ValidationException::withMessages(['headers' => 'Header '.($index + 1).': '.$error]);
            }
            $seen[$lower] = true;
            $headers[$name] = $value;
        }

        return $headers;
    }
}
