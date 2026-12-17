// Browser preferences only. Never persist names, text or network identifiers.
class MessageNotifications {
    static key = 'meshpoint:message-alerts:v1';
    static defaults = {
        dmPopup: true, channelPopup: false, preview: false,
        sound: false, dmSound: true, channelSound: false, background: true,
        tone: 'chime', volume: 50, cooldown: 10,
    };

    constructor(open) {
        this.open = open;
        this.seen = new Set();
        this.button = document.getElementById('message-inbox');
        this.button.onclick = () => { this.dismiss(); this.open(); };
        this.popup = document.getElementById('message-popup');
        this.popup.querySelector('[data-dismiss]').onclick = () => this.dismiss();
        this.popup.querySelector('[data-view]').onclick = () => {
            this.open(this.target);
            this.dismiss();
        };
        this.form = document.getElementById('message-preferences');
        this.load();
        this.form.oninput = e => {
            const field = e.target;
            if (!Object.hasOwn(this.prefs, field.name)) return;
            this.prefs[field.name] = field.type === 'checkbox' ? field.checked :
                field.name === 'tone' ? field.value : Number(field.value);
            this.render();
            if (['preview', 'dmPopup', 'channelPopup'].includes(field.name)) this.dismiss();
            if (this.prefs.sound) window.soundEngine?.unlockMessageAudio();
            try {
                localStorage.setItem(MessageNotifications.key, JSON.stringify(this.prefs));
                this.status('Saved in this browser.');
            } catch { this.status('Storage unavailable. Changes apply to this tab only.'); }
        };
        this.form.querySelector('button').onclick = async () => {
            const { tone, volume } = this.prefs;
            if (!volume) return this.status('Raise the volume to test the sound.');
            const played = await window.soundEngine.playMessage(tone, volume, true);
            this.status(played ? 'Sample played.' : 'Audio unavailable. Check browser permissions.');
        };
        window.addEventListener('storage', e => {
            if (e.key === MessageNotifications.key || e.key === null) {
                this.dismiss();
                this.load();
            }
        });
        const unlock = () => {
            if (this.prefs.sound) window.soundEngine?.unlockMessageAudio();
        };
        document.addEventListener('click', unlock);
        document.addEventListener('keydown', unlock);
    }

    status(text) {
        this.form.querySelector('[role=status]').textContent = text;
    }

    load() {
        this.prefs = { ...MessageNotifications.defaults };
        try {
            const saved = JSON.parse(localStorage.getItem(MessageNotifications.key));
            for (const [name, value] of Object.entries(this.prefs)) {
                const v = saved?.[name];
                if (typeof v !== typeof value) continue;
                if (name === 'tone' && !['chime', 'double', 'ping'].includes(v)) continue;
                if (name === 'volume' && !(v >= 0 && v <= 100)) continue;
                if (name === 'cooldown' && ![0, 5, 10, 30, 60].includes(v)) continue;
                this.prefs[name] = v;
            }
        } catch { /* Keep quiet defaults when storage is inaccessible. */ }
        this.render();
    }

    render() {
        for (const [name, value] of Object.entries(this.prefs)) {
            const field = this.form.elements.namedItem(name);
            if (field.type === 'checkbox') field.checked = value;
            else field.value = value;
        }
        this.form.querySelector('output').textContent = this.prefs.volume + '%';
    }

    setCount(count) {
        const badge = this.button.querySelector('span');
        badge.hidden = !count;
        badge.textContent = count > 99 ? '99+' : String(count);
        const label = count ? 'Messages, ' + count + ' unread direct messages' : 'Messages';
        this.button.setAttribute('aria-label', label);
        this.button.title = label;
    }

    accept(data) {
        if (!data.id) return true;
        if (this.seen.has(data.id)) return false;
        this.seen.add(data.id);
        if (this.seen.size > 512) this.seen.delete(this.seen.values().next().value);
        return true;
    }

    dismiss(nodeId, through) {
        if (nodeId && (this.target?.node_id !== nodeId || this.lastRow > through)) return;
        clearTimeout(this.timer);
        this.popup.hidden = true;
        this.target = null;
        this.popup.querySelector('span').textContent = '';
        this.popup.querySelector('strong').textContent = '';
    }

    notify(data) {
        if (data.direction !== 'received') return;
        const channel = data.node_id.startsWith('broadcast:');
        const prefs = this.prefs;
        if (channel ? prefs.channelPopup : prefs.dmPopup) {
            this.lastRow = data.id;
            const same = this.target?.node_id === data.node_id;
            this.count = same ? this.count + 1 : 1;
            this.target = {
                node_id: data.node_id, node_name: data.node_name,
                protocol: data.protocol, is_broadcast: channel,
                channel: Number(data.node_id.split(':')[2]) || 0,
            };
            const kind = channel ? 'channel' : 'direct';
            const title = this.count === 1 ? 'New ' + kind + ' message' :
                this.count + ' new ' + kind + ' messages';
            this.popup.querySelector('strong').textContent = title;
            this.popup.querySelector('span').textContent = [
                data.protocol === 'meshcore' ? 'MeshCore' : 'Meshtastic',
                MessagingContacts.keyedChannelTitle(data.node_id) || data.node_name,
                prefs.preview && data.text?.slice(0, 100),
            ].filter(Boolean).join(' · ');
            this.popup.hidden = false;
            clearTimeout(this.timer);
            this.timer = setTimeout(() => this.dismiss(), 6000);
        }
        if (prefs.sound && (channel ? prefs.channelSound : prefs.dmSound)) {
            this.playOnce(data.id);
        }
    }

    async playOnce(id) {
        const prefs = this.prefs;
        if (window.soundEngine?.canPlayMessage?.() === false) return;
        if (!prefs.volume || (prefs.background && !document.hidden && document.hasFocus())) return;
        const key = 'meshpoint:message-tone';
        const play = async () => {
            const now = Date.now();
            let last = this.last || {};
            try { last = JSON.parse(localStorage.getItem(key)) || last; } catch {}
            if (now - last.time < prefs.cooldown * 1000 ||
                (id && last.id === id && now - last.time < 30000)) return;
            // LAN HTTP dashboards may have no Web Locks. Claim the event and
            // recheck after other tabs have had a chance to handle the same row.
            this.last = { id, time: now, token: Math.random() };
            const claim = this.last;
            try {
                localStorage.setItem(key, JSON.stringify(claim));
                await new Promise(resolve => setTimeout(resolve, 60));
                if (JSON.parse(localStorage.getItem(key))?.token !== claim.token) return;
            } catch { /* Use the per-tab cooldown instead. */ }
            const eligible = prefs === this.prefs && prefs.sound && prefs.volume &&
                (!prefs.background || document.hidden || !document.hasFocus());
            if (eligible && await window.soundEngine.playMessage(prefs.tone, prefs.volume)) return;
            // A locked tab must not consume the cooldown for an audible tab.
            if (this.last === claim) this.last = null;
            try {
                if (JSON.parse(localStorage.getItem(key))?.token === claim.token) localStorage.removeItem(key);
            } catch {}
        };
        if (navigator.locks) await navigator.locks.request(key, play);
        else await play();
    }
}
window.MessageNotifications = MessageNotifications;
