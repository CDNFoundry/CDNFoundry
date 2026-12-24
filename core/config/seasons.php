<?php

/*
 * The seasonal decoration of the panels. `auto` follows the control plane's date in the display timezone, `off` never
 * decorates, and `preview` decorates only a request that names a season (`?season=nowruz`), which is how the browser
 * suite looks at each one on any day of the year.
 */
return [
    'mode' => env('CDNF_SEASON', 'auto'),
];
