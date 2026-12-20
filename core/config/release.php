<?php

// The release the source tree belongs to. Must equal the repository VERSION file; `make version-check` enforces it.
$source = '2.10.0';

// A release image carries the tag it was built from, such as v2.8.6. A security patch keeps VERSION at its base
// release, so only that tag names the patch a platform runs. Development and test builds carry no tag.
$tag = ltrim(trim((string) env('CDNF_RELEASE_VERSION', '')), 'v');

return [
    'source_version' => $source,
    'version' => preg_match('/\A\d+\.\d+\.\d+\z/D', $tag) === 1 ? $tag : $source,
];
