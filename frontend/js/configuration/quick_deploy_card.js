/**
 * Configuration → Channels — Quick Deploy QR export.
 *
 * Fetches GET /api/config/export and renders a Meshtastic-compatible
 * channel URL as QR + downloadable JSON. Private PSKs are never shown.
 */

class QuickDeployCard {
    constructor(api) {
        this._api = api;
        this._root = null;
        this._exportData = null;
        this._renderId = 0;
    }

    mount(root) {
        this._root = root;
        this._root.innerHTML = `
            <article class="cfg-card cfg-card--quick-deploy">
                <header class="cfg-card__head">
                    <h3 class="cfg-card__title">Quick Deploy</h3>
                    <p class="cfg-card__hint">
                        Share public channel settings with field radios.
                        Only the standard Meshtastic default key is shared.
                        Private channel keys are never exported.
                    </p>
                </header>
                <p class="cfg-callout" role="note">
                    <strong>Check TX on the receiving radio after import.</strong>
                    If the radio has no region set, Meshtastic may enable TX even
                    with a receive-only export. Changing regions can also update
                    the radio’s default MQTT topic root.
                </p>
                <div class="cfg-quick-deploy">
                    <div class="cfg-quick-deploy__qr" data-qr-host>
                        <p class="cfg-quick-deploy__placeholder">Loading…</p>
                    </div>
                    <div class="cfg-quick-deploy__meta" data-export-meta></div>
                    <div class="cfg-card__actions">
                        <button type="button" class="terminal-button"
                                data-copy-url disabled>Copy URL</button>
                        <button type="button" class="terminal-button terminal-button--primary"
                                data-download-json disabled>Download JSON</button>
                    </div>
                    <p class="cfg-status" data-quick-deploy-status aria-live="polite"></p>
                </div>
            </article>
        `;

        this._qrHost = this._root.querySelector('[data-qr-host]');
        this._metaEl = this._root.querySelector('[data-export-meta]');
        this._statusEl = this._root.querySelector('[data-quick-deploy-status]');
        this._copyBtn = this._root.querySelector('[data-copy-url]');
        this._downloadBtn = this._root.querySelector('[data-download-json]');

        this._copyBtn.addEventListener('click', () => this._copyUrl());
        this._downloadBtn.addEventListener('click', () => this._downloadJson());
    }

    async render(_config) {
        // A settings save can start another refresh before this one finishes.
        const id = ++this._renderId;
        this._exportData = null;
        this._copyBtn.disabled = true;
        this._downloadBtn.disabled = true;
        this._qrHost.innerHTML = '';
        this._metaEl.innerHTML = '';
        this._setStatus('pending', 'Loading export…');
        const data = await this._api.get('/api/config/export');
        if (id !== this._renderId) return;
        if (!data?.meshtastic_url) {
            this._setStatus('error', this._api.lastError?.() || 'Could not load export.');
            return;
        }
        this._paintMeta(data);
        const ready = await this._paintQr(data.meshtastic_url, id);
        if (id !== this._renderId) return;
        this._exportData = data;
        this._copyBtn.disabled = false;
        this._downloadBtn.disabled = false;
        this._setStatus('success', ready ? 'Scan with the Meshtastic app.' : 'Use Copy URL to share these settings.');
    }

    _paintMeta(data) {
        const rows = [
            ['Channel', data.channel_name],
            ['Preset', data.modem_preset_display || data.modem_preset],
            ...(data.use_preset === false ? [
                ['Modem', `SF${data.spreading_factor} · ${data.bandwidth_khz} kHz · CR ${data.coding_rate}`],
            ] : []),
            ['Region', data.region],
            ['Frequency', data.frequency_mhz != null ? `${data.frequency_mhz} MHz` : 'n/a'],
            ['Tuning', data.slot == null ? 'Frequency override' : `Slot ${data.slot}`],
            ['Export TX', data.tx_enabled ? 'Enabled' : 'Disabled'],
            ['Hop limit', data.hop_limit],
        ];
        this._metaEl.innerHTML = rows.map(([k, v]) => `
            <div class="cfg-quick-deploy__row">
                <span class="cfg-quick-deploy__key">${this._api.escape(k)}</span>
                <span class="cfg-quick-deploy__val">${this._api.escape(String(v ?? 'n/a'))}</span>
            </div>
        `).join('');
    }

    async _paintQr(url, id) {
        if (typeof window.QRCode === 'undefined') {
            this._qrHost.innerHTML = `
                <p class="cfg-quick-deploy__url">${this._api.escape(url)}</p>
                <p class="cfg-quick-deploy__placeholder">QR library unavailable: use Copy URL.</p>
            `;
            return false;
        }
        this._qrHost.innerHTML = '<canvas data-qr-canvas></canvas>';
        const canvas = this._qrHost.querySelector('[data-qr-canvas]');
        try {
            // Keep dark modules and a clear border even on dark or custom themes.
            await window.QRCode.toCanvas(canvas, url, { width: 220, margin: 4 });
            return true;
        } catch (e) {
            if (id !== this._renderId) return false;
            console.error('QR render failed:', e);
            this._qrHost.innerHTML = '<p class="cfg-quick-deploy__placeholder">QR render failed.</p>';
            return false;
        }
    }

    async _copyUrl() {
        const url = this._exportData && this._exportData.meshtastic_url;
        if (!url) return;
        try {
            await navigator.clipboard.writeText(url);
            this._api.toast('Channel URL copied.');
        } catch (e) {
            this._setStatus('error', 'Copy failed: select URL manually.');
        }
    }

    _downloadJson() {
        if (!this._exportData) return;
        const blob = new Blob(
            [JSON.stringify(this._exportData, null, 2)],
            { type: 'application/json' },
        );
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'meshpoint-quick-deploy.json';
        a.click();
        URL.revokeObjectURL(a.href);
        this._api.toast('JSON downloaded.');
    }

    _setStatus(kind, message) {
        if (!this._statusEl) return;
        this._statusEl.dataset.kind = kind;
        this._statusEl.textContent = message;
    }
}

window.QuickDeployCard = QuickDeployCard;
