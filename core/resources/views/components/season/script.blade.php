{{-- In the head, so a hidden decoration never shows for a moment. The choice stays in this browser. --}}
<script nonce="{{ \Illuminate\Support\Facades\Vite::cspNonce() }}">
    if (! window.cdnSeason) {
        window.cdnSeason = true
        const key = 'cdn-season', root = document.documentElement
        const show = () => {
            const off = root.hasAttribute('data-season-off')
            document.querySelectorAll('[data-season-toggle]').forEach((button) => button.setAttribute('aria-pressed', String(! off)))
        }
        const read = () => {
            try { root.toggleAttribute('data-season-off', localStorage.getItem(key) === 'off') } catch {}
            show()
        }
        read()
        document.addEventListener('DOMContentLoaded', read)
        document.addEventListener('livewire:navigated', read)
        document.addEventListener('click', (event) => {
            if (! event.target.closest('[data-season-toggle]')) return
            const off = root.toggleAttribute('data-season-off')
            try { localStorage.setItem(key, off ? 'off' : 'on') } catch {}
            show()
        })
    }
</script>
