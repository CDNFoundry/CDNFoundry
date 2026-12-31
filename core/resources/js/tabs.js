/*
 * A tab row is always one line. The tabs that do not fit move into the "More" menu at its end; the open tab always stays in the row.
 * The moved tabs are the same buttons, still in their tablist and only placed in the menu by theme.css, so their clicks, counts, arrow
 * keys, and names for a screen reader keep working. Which tabs fit is measured, because it depends on the labels, counts, and width.
 */
const ROWS = '.fi-sc-tabs:not(.fi-vertical) > .fi-tabs';
const MOVED = 'cdn-tab-moved';
const OPEN = 'cdn-tabs-open';
const watched = new Set();
let open = null;

const more = (row) => row.querySelector(':scope > .cdn-tabs-more');
const tabs = (row) => [...row.querySelectorAll('[data-tab-key]')].filter((tab) => tab.closest('.fi-tabs') === row && tab.style.display !== 'none');
const moved = (row) => tabs(row).filter((tab) => tab.classList.contains(MOVED));
const selected = (tab) => (tab.getAttribute('aria-selected') ?? tab.getAttribute('aria-pressed')) === 'true';
const width = (element) => element.getBoundingClientRect().width;

function fit(row) {
    const button = more(row);
    if (!button || row.clientWidth === 0) {
        return;
    }
    const all = tabs(row);
    all.forEach((tab) => tab.classList.remove(MOVED));
    button.hidden = false;

    const gap = parseFloat(getComputedStyle(row).columnGap) || 0;
    const widths = new Map(all.map((tab) => [tab, width(tab)]));
    const total = (list) => list.reduce((sum, tab) => sum + widths.get(tab) + gap, 0);
    // One pixel of slack, so a rounded width never wraps the row.
    const room = width(row) - 1;
    const inline = [...all];
    const menu = [];
    if (total(all) - gap > room) {
        const next = () => inline.findLastIndex((tab) => !selected(tab));
        // A menu never holds a single tab.
        while (next() !== -1 && (total(inline) + width(button) > room || menu.length < 2)) {
            menu.unshift(...inline.splice(next(), 1));
        }
    }

    button.hidden = menu.length === 0;
    menu.forEach((tab, index) => {
        tab.classList.add(MOVED);
        tab.style.setProperty('--cdn-tab-index', index);
    });
    if (menu.length === 0 && open === row) {
        open = null;
    }
    row.classList.toggle(OPEN, open === row);
    button.setAttribute('aria-expanded', String(open === row));

    if (open === row) {
        // The menu starts under its button and never passes the end of the row.
        const size = Math.min(Math.max(208, ...menu.map((tab) => widths.get(tab) + 48)), row.clientWidth);
        const start = button.getBoundingClientRect().left - row.getBoundingClientRect().left;
        row.style.setProperty('--cdn-tabs-count', menu.length);
        row.style.setProperty('--cdn-tabs-width', `${size}px`);
        row.style.setProperty('--cdn-tabs-start', `${Math.max(0, Math.min(start, row.clientWidth - size))}px`);
    }
}

function fitAll() {
    document.querySelectorAll(ROWS).forEach((row) => {
        if (!watched.has(row)) {
            watched.add(row);
            sizes.observe(row);
        }
        fit(row);
    });
    // The changes made here are not news.
    changes.takeRecords();
}

function show(row) {
    if (open !== row) {
        open = row;
        fitAll();
    }
}

// Opening the menu changes no width, so only a new width is measured again.
const seen = new WeakMap();
const sizes = new ResizeObserver((entries) => {
    let changed = false;
    for (const { target, contentRect } of entries) {
        if (!target.isConnected) {
            sizes.unobserve(target);
            watched.delete(target);
        } else if (seen.get(target) !== contentRect.width) {
            seen.set(target, contentRect.width);
            changed = true;
        }
    }
    if (changed) {
        fitAll();
    }
});

// A Livewire update writes the server's classes back, and a badge or the open tab can change.
const changes = new MutationObserver((records) => {
    if (records.some(({ target, type }) => target.nodeType === 1 && (target.closest(ROWS) || (type === 'childList' && target.querySelector(ROWS))))) {
        fitAll();
    }
});

document.addEventListener('click', (event) => {
    const button = event.target.closest?.('.cdn-tabs-more');
    const row = event.target.closest?.(ROWS);
    if (button) {
        if (open === row) {
            show(null);
            return;
        }
        show(row);
        moved(row)[0]?.focus({ preventScroll: true });
    } else if (open && (row !== open || event.target.closest('[data-tab-key]'))) {
        show(null);
    }
}, true);

// Arrow keys walk through every tab, so reaching a moved one opens the menu and leaving it closes the menu.
document.addEventListener('focusin', ({ target }) => {
    const row = target.closest?.(ROWS);
    if (target.classList?.contains(MOVED)) {
        show(row);
    } else if (open && !target.closest?.('.cdn-tabs-more')) {
        show(null);
    }
});

document.addEventListener('keydown', (event) => {
    if (!open) {
        return;
    }
    const menu = moved(open);
    const index = menu.indexOf(event.target);
    if (event.key === 'Escape') {
        const button = more(open);
        event.preventDefault();
        event.stopPropagation();
        show(null);
        button.focus();
    } else if (index !== -1 && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
        event.preventDefault();
        event.stopPropagation();
        menu.at((index + (event.key === 'ArrowDown' ? 1 : -1)) % menu.length).focus();
    }
}, true);

changes.observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ['class', 'style', 'hidden', 'aria-selected', 'aria-pressed'] });
fitAll();
document.fonts.ready.then(fitAll);
