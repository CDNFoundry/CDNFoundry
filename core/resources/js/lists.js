/*
 * No list scrolls sideways. A table whose columns do not fit its box first lets its cells wrap (`cdn-tight`), and if that is not
 * enough it is laid out as one card per row, with the column name over each value (`cdn-stacked` in theme.css). It is measured, because the width a table needs depends on its rows and on the columns
 * the reader has chosen.
 */
const TABLES = '.fi-ta-table, .cdn-data-table';
const watched = new Set();

/** Every value of a stacked row carries its column name. Filament writes its own; the panel's plain tables take it from their header. */
function label(table) {
    const headers = [...(table.tHead?.rows[table.tHead.rows.length - 1]?.cells ?? [])].map((cell) => cell.innerText.trim());
    for (const body of table.tBodies) {
        for (const row of body.rows) {
            let column = 0;
            for (const cell of row.cells) {
                if (cell.colSpan === 1 && column > 0 && headers[column]) {
                    cell.dataset.label = headers[column];
                }
                column += cell.colSpan;
            }
        }
    }
}

function fit(table) {
    const box = table.parentElement;
    if (!box || box.clientWidth === 0) {
        return;
    }
    table.classList.remove('cdn-tight', 'cdn-stacked');
    if (table.matches('.cdn-data-table')) {
        label(table);
    }
    const phone = table.matches('.fi-ta-table') && window.innerWidth < 640;
    if (phone) {
        table.classList.add('cdn-stacked');
    } else if (!fits(table, box)) {
        table.classList.add('cdn-tight');
        if (!fits(table, box)) {
            table.classList.replace('cdn-tight', 'cdn-stacked');
        }
    }
}

/** A table of fixed columns never outgrows its box; it squeezes the first column, the name of the row, to nothing instead. */
function fits(table, box) {
    const squeezed = table.matches('.cdn-data-table--fixed') && (table.tBodies[0]?.rows[0]?.cells[0]?.offsetWidth ?? 96) < 96;

    return !squeezed && table.offsetWidth <= box.clientWidth + 1;
}

function fitAll() {
    document.querySelectorAll(TABLES).forEach((table) => {
        if (!watched.has(table.parentElement)) {
            watched.add(table.parentElement);
            sizes.observe(table.parentElement);
        }
        fit(table);
    });
    // The changes made here are not news.
    changes.takeRecords();
}

// Only a change of width matters: stacking changes the height.
const widths = new WeakMap();
const sizes = new ResizeObserver((entries) => {
    let changed = false;
    for (const { target, contentRect } of entries) {
        if (!target.isConnected) {
            sizes.unobserve(target);
            watched.delete(target);
        } else if (widths.get(target) !== contentRect.width) {
            widths.set(target, contentRect.width);
            changed = true;
        }
    }
    if (changed) {
        fitAll();
    }
});

const changes = new MutationObserver((records) => {
    if (records.some(({ target }) => target.nodeType === 1 && (target.closest(TABLES) || target.querySelector(TABLES)))) {
        fitAll();
    }
});

changes.observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ['class'] });
fitAll();
