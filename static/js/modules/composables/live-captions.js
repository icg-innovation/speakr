// One instance per recorder. Never persist captions or send microphone data
// here. The server reads the same chunks Speakr already accepted.
export function createCaptions() {
    const state = Vue.reactive({ enabled: false, visible: false, message: '', lines: [] });
    const panel = Vue.ref(null);
    let active = null;

    function clear(discard = false) {
        const session = active;
        active = null;
        if (session) {
            clearTimeout(session.timer);
            session.controller?.abort();
            if (discard) send(session, 'cancel').catch(() => {});
        }
        state.visible = false;
        state.lines = [];
    }

    async function send(session, action) {
        const params = new URLSearchParams({ language: session.language, offset: state.lines.length });
        params.set(action, '1');
        const controller = session.controller = new AbortController();
        const limit = setTimeout(() => controller.abort(), action === 'finish' ? 3000 : 8000);
        try {
            const response = await fetch(session.url + '?' + params, {
                method: 'POST', signal: controller.signal, cache: 'no-store', redirect: 'error',
                headers: { 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || '' }
            });
            if (!response.ok) throw new Error('Captions unavailable');
            if (action !== 'cancel') return await response.json();
        } finally {
            clearTimeout(limit);
        }
    }

    async function poll(session, action = 'poll') {
        try {
            const data = await send(session, action);
            if (session !== active || session.finishing) return;
            if (data.parts.length) {
                const el = panel.value;
                const follow = !el || el.scrollHeight - el.scrollTop - el.clientHeight < 40;
                for (const part of data.parts) {
                    const seconds = Math.floor(part.start);
                    const time = Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
                    state.lines.push({ ...part, time });
                }
                state.message = 'Live transcript';
                await Vue.nextTick();
                if (follow && panel.value) panel.value.scrollTop = panel.value.scrollHeight;
            }
            if (data.gap) state.message = 'Live transcript · Missing speech will be rechecked when saved.';
        } catch {
            if (session !== active || session.finishing) return;
            state.message = 'Live transcript interrupted. Recording continues. Save for a full transcript.';
            return;
        }
        if (session === active && !session.finishing) session.timer = setTimeout(() => poll(session), 1000);
    }

    function start(id, language) {
        clear();
        if (!state.enabled) return;
        state.enabled = false;
        state.visible = true;
        if (!id) {
            state.message = 'Live transcript unavailable. Recording continues.';
            return;
        }
        state.message = 'Live transcript · Waiting for speech and a free worker…';
        active = {
            url: '/upload/session/' + encodeURIComponent(id) + '/captions',
            language: language && language !== 'auto' ? language : ''
        };
        poll(active, 'start');
    }

    function stop(uploader) {
        if (active) {
            active.finishing = true;
            clearTimeout(active.timer);
            active.controller?.abort();
            const session = active;
            session.seal = uploader.drain().then(async () => {
                if (session === active) await send(session, 'finish');
            }).catch(() => {});
        }
    }

    async function finish() {
        const session = active;
        if (!session) return;
        // Save always goes ahead. A missing seal forces normal transcription.
        await session.seal;
        if (session === active) clear();
    }

    return { state, panel, start, clear, finish, stop };
}
