// The seasonal decoration of the pages that have no server to ask: Fleet web, the documentation and the website. The
// dates come from the calendars of the browser, by the same rules as core/app/Support/Season.php, so every year has them.
const KEY = 'cdn-season';

// Days before the first day of the year, and days after it.
const SEASONS = [
    { name: 'new-year', calendar: 'gregory', before: 12, after: 2 },
    { name: 'lunar-new-year', calendar: 'chinese', before: 5, after: 14, greeting: 'Happy Lunar New Year', native: { text: '新年快乐', lang: 'zh-Hans', dir: 'ltr' } },
    { name: 'nowruz', calendar: 'persian', before: 5, after: 12, greeting: 'Happy Nowruz', native: { text: 'نوروز مبارک', lang: 'fa', dir: 'rtl' } },
];

/** The season of the local date, or null. */
export function seasonOn(date = new Date()) {
    // Noon UTC of the date, so the calendar and the date always name the same day.
    const noon = Date.UTC(date.getFullYear(), date.getMonth(), date.getDate(), 12);
    const found = SEASONS.find(({ calendar, before, after }) => {
        const format = new Intl.DateTimeFormat(`en-u-ca-${calendar}`, { month: 'numeric', day: 'numeric', timeZone: 'UTC' });
        for (let offset = -after; offset <= before; offset++) {
            const parts = Object.fromEntries(format.formatToParts(noon + offset * 86400000).map((part) => [part.type, part.value]));
            // A leap month reads "1bis", which is not the first month.
            if (parts.month === '1' && parts.day === '1') return true;
        }
        return false;
    });
    if (!found) return null;
    return { name: found.name, native: found.native ?? null, greeting: found.greeting ?? (date.getMonth() === 11 ? 'Happy holidays' : 'Happy New Year') };
}

function element(tag, className, season) {
    const node = document.createElement(tag);
    node.className = className;
    if (season) node.dataset.season = season.name;
    return node;
}

/** The scene, with the greeting beside it unless `greeting` is false. `svg` is the text of the season's own drawing. */
export function banner(season, svg, greeting = true) {
    const node = element('div', 'cdn-season cdn-season-banner', season);
    node.dataset.testid = 'season-banner';
    if (greeting) {
        const words = element('p', 'cdn-season-greeting');
        words.append(Object.assign(document.createElement('span'), { textContent: season.greeting }));
        if (season.native) {
            const { text, lang, dir } = season.native;
            words.append(Object.assign(element('span', 'cdn-season-native'), { textContent: text, lang, dir }));
        }
        node.append(words);
    }
    const scene = element('div', 'cdn-season-scene');
    scene.setAttribute('aria-hidden', 'true');
    scene.innerHTML = svg;
    node.append(scene);
    return node;
}

export function fall(season) {
    const node = element('div', 'cdn-season cdn-season-fall', season);
    node.dataset.testid = 'season-fall';
    node.setAttribute('aria-hidden', 'true');
    for (let i = 0; i < 26; i++) {
        const flake = document.createElement('i');
        const values = { x: (i * 37 + 11) % 100, size: 3 + ((i * 5) % 5), time: `${14 + ((i * 7) % 13)}s`, wait: `-${(i * 11) % 27}s`, drift: ((i * 13) % 9) - 4 };
        for (const [name, value] of Object.entries(values)) flake.style.setProperty(`--${name}`, value);
        node.append(flake);
    }
    return node;
}

/** Applies the choice this browser stored. Call it before the decoration is added. */
export function restore() {
    let off = false;
    try { off = localStorage.getItem(KEY) === 'off'; } catch { /* no storage: the decoration shows */ }
    document.documentElement.toggleAttribute('data-season-off', off);
}

/** The button that hides the decoration and brings it back. The choice stays in this browser. */
export function toggle(className = '') {
    const node = element('button', `cdn-season-toggle ${className}`.trim());
    const root = document.documentElement;
    const show = () => node.setAttribute('aria-pressed', String(!root.hasAttribute('data-season-off')));
    node.type = 'button';
    node.dataset.testid = 'season-toggle';
    node.title = 'Seasonal decoration';
    node.setAttribute('aria-label', 'Seasonal decoration');
    node.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M12 3v18M4.2 7.5l15.6 9M4.2 16.5l15.6-9M9.5 4.5 12 7l2.5-2.5M9.5 19.5 12 17l2.5 2.5M4 11l3.3-.9-.9-3.3M20 13l-3.3.9.9 3.3M4 13l3.3.9-.9 3.3M20 11l-3.3-.9.9-3.3"/></svg>';
    node.addEventListener('click', () => {
        const off = root.toggleAttribute('data-season-off');
        try { localStorage.setItem(KEY, off ? 'off' : 'on'); } catch { /* the choice applies to this page only */ }
        show();
    });
    show();
    return node;
}
