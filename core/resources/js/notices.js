/*
 * The top bar stays in place while the panel moves from page to page, and the sheet of the bell belongs to it. A notice that leads to
 * a domain would leave the sheet over the page it opened, so the sheet closes when the panel moves.
 */
document.addEventListener('livewire:navigating', () => {
    window.dispatchEvent(new CustomEvent('close-modal', { detail: { id: 'database-notifications' } }));
});
