/**
 * Configuration → Radio — NodeInfo interval and messaging availability.
 *
 * Save only changed fields via ``PUT /api/config/nodeinfo``.
 */

class NodeInfoConfigCard {
    static PRESETS = [
        { minutes: 0, label: 'Off', off: true },
        { minutes: 5, label: '5m' },
        { minutes: 30, label: '30m' },
        { minutes: 60, label: '1h' },
        { minutes: 180, label: '3h' },
        { minutes: 360, label: '6h' },
        { minutes: 720, label: '12h' },
        { minutes: 1440, label: '24h' },
    ];

    constructor(api) {
        this._api = api;
        this._root = null;
        this._saved = { interval_minutes: 0, unmonitored: false };
    }

    mount(root) {
        this._root = root;
        this._root.innerHTML = `
            <article class="cfg-card" id="cfg-nodeinfo-interval">
                <header class="cfg-card__head">
                    <h3 class="cfg-card__title">NodeInfo settings</h3>
                    <p class="cfg-card__hint">
                        Choose how often this Meshpoint advertises its identity.
                        Interval changes take effect without a restart.
                    </p>
                </header>
                <form class="cfg-form" data-ni-form>
                    <div class="cfg-field">
                        <span class="cfg-field__label">Broadcast interval</span>
                        <div class="cfg-chip-row" data-ni-chips></div>
                    </div>
                    <label class="cfg-field cfg-field--narrow">
                        <span class="cfg-field__label">Custom (minutes)</span>
                        <input class="cfg-field__input" type="number"
                               min="0" max="1440" step="1" required data-ni-input>
                    </label>
                    <p class="cfg-card__hint">
                        Enter 5–1440 minutes, or 0 to pause periodic broadcasts.
                    </p>
                    <div data-ni-availability hidden>
                        <label class="cfg-field cfg-field--toggle">
                            <input type="checkbox" data-ni-unmonitored disabled
                                   aria-describedby="cfg-ni-unmonitored-help">
                            <span class="cfg-field__label">Mark this Meshpoint as unmonitored</span>
                        </label>
                        <p class="cfg-card__hint" id="cfg-ni-unmonitored-help">
                            Some Meshtastic apps may hide the direct message button.
                            Meshpoint still accepts messages. The next NodeInfo packet shares
                            this status. With transmit enabled, use Send Now to announce it sooner.
                        </p>
                    </div>
                    <div class="cfg-card__actions">
                        <button class="terminal-button terminal-button--primary"
                                type="submit" data-ni-save>Save NodeInfo</button>
                    </div>
                    <p class="cfg-status" data-ni-status aria-live="polite"></p>
                </form>
            </article>
        `;
        this._chipsEl = this._root.querySelector('[data-ni-chips]');
        this._inputEl = this._root.querySelector('[data-ni-input]');
        this._availability = this._root.querySelector('[data-ni-availability]');
        this._unmonitored = this._root.querySelector('[data-ni-unmonitored]');
        this._saveBtn = this._root.querySelector('[data-ni-save]');
        this._statusEl = this._root.querySelector('[data-ni-status]');
        this._form = this._root.querySelector('[data-ni-form]');
        this._renderChips();
        this._wire();
    }

    render(config) {
        const ni = (config && config.nodeinfo) || {};
        this._saved.interval_minutes = ni.interval_minutes || 0;
        this._inputEl.value = String(this._saved.interval_minutes);
        this._setActiveChip(this._saved.interval_minutes);
        this._availability.hidden = ni.unmonitored_supported !== true;
        this._unmonitored.disabled = this._availability.hidden || !!window.meshpointReadOnly;
        this._saved.unmonitored = !this._availability.hidden && ni.unmonitored === true;
        this._unmonitored.checked = this._saved.unmonitored;
        this._renderPendingCue();
        this._setStatus('', '');
    }

    _renderChips() {
        this._chipsEl.innerHTML = NodeInfoConfigCard.PRESETS.map((p) => {
            const offCls = p.off ? ' cfg-chip--off' : '';
            return `<button type="button" class="cfg-chip${offCls}"
                    data-minutes="${p.minutes}">${this._esc(p.label)}</button>`;
        }).join('');
        this._chipsEl.querySelectorAll('[data-minutes]').forEach((chip) => {
            chip.addEventListener('click', (e) => {
                e.preventDefault();
                const minutes = parseInt(chip.dataset.minutes, 10);
                this._inputEl.value = String(minutes);
                this._setActiveChip(minutes);
                this._renderPendingCue();
            });
        });
    }

    _wire() {
        this._form.addEventListener('submit', (e) => this._onSubmit(e));
        this._unmonitored.addEventListener('change', () => this._renderPendingCue());
        this._inputEl.addEventListener('input', () => {
            this._setActiveChip(this._inputEl.valueAsNumber);
            this._renderPendingCue();
        });
    }

    async _onSubmit(event) {
        event.preventDefault();
        if (window.meshpointReadOnly) return;
        const minutes = this._inputEl.valueAsNumber;
        if (!Number.isInteger(minutes) || (minutes !== 0 && (minutes < 5 || minutes > 1440))) {
            this._setStatus('error', 'Interval must be 0 or 5-1440 minutes.');
            return;
        }
        const changes = this._changes();
        if (!Object.keys(changes).length) return;
        this._setStatus('pending', 'Saving…');
        try {
            const result = await this._api.put('/api/config/nodeinfo', changes);
            if (!result?.saved) throw new Error('NodeInfo save failed');
        } catch {
            this._setStatus('error', 'Save failed.');
            return;
        }
        Object.assign(this._saved, changes);
        this._renderPendingCue();
        const message = changes.interval_minutes === 0
            ? 'NodeInfo settings saved. Broadcasts paused.'
            : 'NodeInfo settings saved.';
        this._setStatus('success', message);
        this._api.toast(message);
        await this._api.refresh();
    }

    _setActiveChip(minutes) {
        this._chipsEl.querySelectorAll('[data-minutes]').forEach((chip) => {
            const m = parseInt(chip.dataset.minutes, 10);
            chip.classList.toggle('cfg-chip--selected', m === minutes);
        });
    }

    _changes() {
        // Reapplying the interval can wake the broadcast timer during startup.
        const changes = {};
        const minutes = this._inputEl.valueAsNumber;
        if (minutes !== this._saved.interval_minutes) changes.interval_minutes = minutes;
        if (!this._availability.hidden && this._unmonitored.checked !== this._saved.unmonitored) {
            changes.unmonitored = this._unmonitored.checked;
        }
        return changes;
    }

    _renderPendingCue() {
        if (this._saveBtn) {
            const pending = Object.keys(this._changes()).length > 0;
            this._saveBtn.classList.toggle('cfg-btn--has-pending', pending);
            this._saveBtn.disabled = !pending || !!window.meshpointReadOnly;
        }
    }

    _setStatus(kind, message) {
        if (!this._statusEl) return;
        this._statusEl.dataset.kind = kind || '';
        this._statusEl.textContent = message;
    }

    _esc(str) {
        return this._api.escape ? this._api.escape(String(str)) : String(str);
    }
}

window.NodeInfoConfigCard = NodeInfoConfigCard;
