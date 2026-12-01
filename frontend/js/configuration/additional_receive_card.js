/** Receive-only listeners. Main radio settings and keys are managed separately. */
class AdditionalReceiveCard {
    constructor(api) { this.api = api; this.loaded = false; this.validated = null; }
    mount(root) {
        this.root = root;
        root.innerHTML = `<article class="cfg-card">
            <header class="cfg-card__head"><h3 class="cfg-card__title">Additional receive networks</h3>
            <p class="cfg-card__hint">Listen to nearby 125 kHz Meshtastic networks. These listeners never reply,
            relay or publish upstream. Your main radio stays unchanged. Saving requires a service restart.</p></header>
            <form class="cfg-form" data-receive-form>
              <label class="cfg-field"><span class="cfg-field__label">Listening plan</span>
                <select class="cfg-field__input" data-mode>
                  <option value="legacy">Existing automatic plan</option>
                  <option value="explicit">Choose receive-only networks</option>
                </select></label>
              <p class="cfg-card__hint">Up to eight listeners within two tuning windows. Not every frequency combination fits.
              LongFast and other 250/500 kHz networks cannot use these listeners. Presets help select the frequency;
              reception covers supported spreading factors at each frequency.</p>
              <div class="cfg-section" data-listeners></div>
              <div class="cfg-card__actions">
                <button class="terminal-button" type="button" data-add>Add listener</button>
                <button class="terminal-button" type="submit">Validate plan</button>
                <button class="terminal-button terminal-button--primary" type="button" data-save disabled>Save plan</button>
              </div>
              <p class="cfg-status" role="status" aria-live="polite" data-status></p>
              <div data-preview></div>
            </form>
            <h4>Active listeners</h4><p class="cfg-card__hint" data-active>Loading active plan...</p>
            <button class="terminal-button" type="button" data-refresh>Refresh status</button>
          </article>`;
        this.form = root.querySelector('form');
        this.rows = root.querySelector('[data-listeners]');
        this.form.addEventListener('input', () => this.invalidate());
        this.form.addEventListener('change', () => { this.invalidate(); this.toggle(); });
        root.querySelector('[data-add]').onclick = () => { this.add(); this.invalidate(); this.toggle(); };
        this.form.onsubmit = e => { e.preventDefault(); this.validate(); };
        root.querySelector('[data-save]').onclick = () => this.save();
        root.querySelector('[data-refresh]').onclick = () => this.load(false);
    }
    render() { if (!this.loaded) { this.loaded = true; this.load(true); } }
    async load(reset) {
        const data = await this.api.get('/api/config/additional-receive');
        if (!data) { this.status(this.api.lastError() || 'Could not load receive settings. Refresh to retry.', true); this.loaded = false; return; }
        if (reset) {
            this.root.querySelector('[data-mode]').value = data.configuration.mode;
            this.rows.replaceChildren();
            data.configuration.networks.forEach(n => this.add(n));
            this.invalidate(); this.toggle();
        }
        const active = data.active;
        const lines = !active ? ['Concentrator status unavailable.'] : [
            active.running ? 'Concentrator running.' : 'Concentrator stopped.',
            ...(active.error ? [active.error] : []),
            ...(data.restart_required ? ['Saved plan is not active. Restart the service to apply it.'] : []),
            ...active.listeners.map(n => `${n.label || n.id}: ${(n.frequency_hz / 1e6).toFixed(4)} MHz, ${n.packets || 0} packets; last received ${n.last_received || 'never'}`)
        ];
        this.root.querySelector('[data-active]').textContent = lines.join(' ');
    }
    add(n = null) {
        if (this.rows.children.length >= 8) return;
        n = n || {id: `rx-${Date.now()}-${this.rows.children.length}`, label: '', enabled: true,
            preset: 'LONG_SLOW', tuning: {kind: 'slot', slot: 1}};
        const row = document.createElement('fieldset'); row.className = 'cfg-fieldset'; row.dataset.id = n.id;
        row.innerHTML = `<legend>Receive-only listener</legend>
            <label class="cfg-field"><span class="cfg-field__label">Label (optional)</span><input class="cfg-field__input" data-label maxlength="80"></label>
            <label><input type="checkbox" data-enabled> Enabled</label>
            <label class="cfg-field"><span class="cfg-field__label">Preset</span><select class="cfg-field__input" data-preset>
                <option value="LONG_SLOW">LongSlow (125 kHz)</option><option value="LONG_MODERATE">LongModerate (125 kHz)</option>
                <option value="CUSTOM_125">Custom 125 kHz</option></select></label>
            <label class="cfg-field"><span class="cfg-field__label">Frequency selection</span><select class="cfg-field__input" data-kind>
                <option value="slot">Explicit Meshtastic slot</option><option value="frequency">Advanced: exact frequency</option></select></label>
            <label class="cfg-field" data-slot-wrap><span class="cfg-field__label">Slot (1 = lowest)</span><input class="cfg-field__input" data-slot type="number" step="1" min="1"></label>
            <label class="cfg-field" data-freq-wrap><span class="cfg-field__label">Frequency (MHz)</span><input class="cfg-field__input" data-freq type="number" step="0.000001"></label>
            <button class="terminal-button" type="button" data-remove>Remove listener</button>`;
        row.querySelector('[data-label]').value = n.label;
        row.querySelector('[data-enabled]').checked = n.enabled;
        row.querySelector('[data-preset]').value = n.preset;
        row.querySelector('[data-kind]').value = n.tuning.kind;
        row.querySelector('[data-slot]').value = n.tuning.slot || 1;
        row.querySelector('[data-freq]').value = n.tuning.frequency_hz ? n.tuning.frequency_hz / 1e6 : '';
        row.querySelector('[data-remove]').onclick = () => { row.remove(); this.invalidate(); this.toggle(); };
        this.rows.appendChild(row);
    }
    toggle() {
        const explicit = this.root.querySelector('[data-mode]').value === 'explicit';
        this.rows.hidden = !explicit;
        this.root.querySelector('[data-add]').disabled = !explicit || this.rows.children.length >= 8;
        for (const row of this.rows.children) {
            const slot = row.querySelector('[data-kind]').value === 'slot';
            row.querySelector('[data-slot-wrap]').hidden = !slot;
            row.querySelector('[data-freq-wrap]').hidden = slot;
        }
    }
    body() {
        const mode = this.root.querySelector('[data-mode]').value;
        return {version: 1, mode, networks: mode === 'legacy' ? [] : Array.from(this.rows.children, row => {
            const kind = row.querySelector('[data-kind]').value;
            return {id: row.dataset.id, label: row.querySelector('[data-label]').value,
                enabled: row.querySelector('[data-enabled]').checked, preset: row.querySelector('[data-preset]').value,
                tuning: kind === 'slot' ? {kind, slot: Number(row.querySelector('[data-slot]').value)} :
                    {kind, frequency_hz: Math.round(Number(row.querySelector('[data-freq]').value) * 1e6)}};
        })};
    }
    invalidate() { this.validated = null; this.root.querySelector('[data-save]').disabled = true; this.root.querySelector('[data-preview]').replaceChildren(); }
    status(text, error = false) { const el = this.root.querySelector('[data-status]'); el.textContent = text; el.dataset.kind = error ? 'error' : 'success'; }
    async validate() {
        const body = this.body(); const fingerprint = JSON.stringify(body);
        this.invalidate(); this.status('Checking frequencies and available receivers...');
        const data = await this.api.post('/api/config/additional-receive/preview', body);
        if (JSON.stringify(this.body()) !== fingerprint) return;
        if (!data) { this.status(this.api.lastError() || 'Plan is invalid. Check the frequencies and try again.', true); return; }
        this.validated = fingerprint;
        const list = document.createElement('ul');
        for (const n of data.listeners) { const li = document.createElement('li'); li.textContent = `${n.label || n.id}: ${(n.frequency_hz / 1e6).toFixed(4)} MHz (receiver ${n.if_chain}, RF${n.rf_chain})`; list.appendChild(li); }
        this.root.querySelector('[data-preview]').replaceChildren(list);
        this.root.querySelector('[data-save]').disabled = false;
        this.status(data.listeners.length ? 'Plan fits. Saving will not change the running radio until restart.' : 'No additional listeners will be enabled. The main channel stays active.');
    }
    async save() {
        if (this.validated !== JSON.stringify(this.body())) return;
        this.root.querySelector('[data-save]').disabled = true;
        const data = await this.api.put('/api/config/additional-receive', this.body());
        if (!data) { this.status(this.api.lastError() || 'Save failed. Validate and retry.', true); return; }
        this.invalidate(); this.status('Saved. Restart the service from Settings > System to apply.');
        this.api.signalRestart('Receive plan saved.'); await this.load(false);
    }
}
window.AdditionalReceiveCard = AdditionalReceiveCard;
