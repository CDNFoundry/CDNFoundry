// Decorates the page while a new year is celebrated, by the date of this browser. Out of season it adds nothing.
import { banner, fall, restore, seasonOn, toggle } from '/assets/season/season.js';

const season = seasonOn();
const head = document.querySelector('.page-head');
const brand = document.querySelector('.side .brand');
if (season && head && brand) {
    restore();
    const sheet = Object.assign(document.createElement('link'), { rel: 'stylesheet', href: '/assets/season/season.css' });
    const styled = new Promise((resolve) => { sheet.onload = resolve; });
    document.head.append(sheet);
    const [drawing] = await Promise.all([fetch(`/assets/season/${season.name}.svg`).then((response) => response.text()), styled]);
    // The scene stands on the line of the page header, in space the header leaves free, so nothing moves.
    head.append(banner(season, drawing));
    // The brand row has room for the button on a phone, where the sidebar is that row. On a desktop it follows the menu.
    if (window.matchMedia('(max-width: 760px)').matches) brand.querySelector('[data-theme-toggle]')?.before(toggle());
    else document.querySelector('.side').append(toggle());
    if (location.pathname === '/') document.body.append(fall(season));
}
