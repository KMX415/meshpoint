/**
 * Configuration → MQTT card.
 *
 * One instance per broker. Share only the saved configuration for
 * Home Assistant endpoint checks, never the other form's draft.
 */

class MqttConfigCard {
    constructor(api, { secondary = false } = {}) {
        this._api = api;
        this._secondary = secondary;
        this._key = secondary ? 'mqtt_secondary' : 'mqtt';
        this._label = secondary ? 'Secondary' : 'Primary';
        this._url = secondary ? '/api/config/mqtt/secondary' : '/api/config/mqtt';
        this._root = null;
        this._runtimeRequest = 0;
        this._unsubDisplayUnits = null;
        this._runtimeInterval = null;
    }

    mount(root) {
        this._root = root;
        this._root.innerHTML = `
            <article class="cfg-card">
                <header class="cfg-card__head">
                    <h3 class="cfg-card__title">${this._label} broker</h3>
                </header>
                <div class="mqtt-runtime mqtt-runtime--disabled" data-mqtt-runtime hidden>
                    <span class="mqtt-runtime__label">BROKER</span>
                    <span class="mqtt-runtime__state" data-mqtt-runtime-text>Loading…</span>
                </div>
                <form class="cfg-form" data-mqtt-form aria-label="${this._label} MQTT">
                    <label class="cfg-field cfg-field--toggle">
                        <input type="checkbox" data-mqtt-enabled>
                        <span class="cfg-field__label">Enable ${this._label.toLowerCase()} connection</span>
                    </label>
                    <fieldset class="cfg-fieldset">
                        <legend class="cfg-fieldset__legend">Broker</legend>
                        <div class="cfg-row">
                            <label class="cfg-field">
                                <span class="cfg-field__label">Host</span>
                                <input class="cfg-field__input" type="text"
                                       placeholder="Broker hostname or IP" data-mqtt-host>
                            </label>
                            <label class="cfg-field cfg-field--narrow">
                                <span class="cfg-field__label">Port</span>
                                <input class="cfg-field__input" type="number"
                                       min="1" max="65535" required data-mqtt-port>
                            </label>
                        </div>
                        <label class="cfg-field cfg-field--toggle">
                            <input type="checkbox" data-mqtt-tls>
                            <span class="cfg-field__label">Use TLS (mqtts)</span>
                        </label>
                        <label class="cfg-field">
                            <span class="cfg-field__label">Username</span>
                            <input class="cfg-field__input" type="text" data-mqtt-user
                                   autocomplete="off">
                        </label>
                        <label class="cfg-field">
                            <span class="cfg-field__label">Password</span>
                            <input class="cfg-field__input" type="password" data-mqtt-pass
                                   autocomplete="new-password">
                        </label>
                        <label class="cfg-field cfg-field--toggle" data-mqtt-clear-row hidden>
                            <input type="checkbox" data-mqtt-clear-password>
                            <span class="cfg-field__label">Clear saved password</span>
                        </label>
                        <p class="cfg-note" data-mqtt-password-warning hidden>
                            The host, port or TLS setting changed. Enter the password for this
                            connection or select “Clear saved password” to connect without one.
                        </p>
                    </fieldset>
                    <fieldset class="cfg-fieldset">
                        <legend class="cfg-fieldset__legend">Outputs</legend>
                        <label class="cfg-field cfg-field--toggle">
                            <input type="checkbox" data-mqtt-packets>
                            <span class="cfg-field__label">Publish Meshtastic and MeshCore packets</span>
                        </label>
                        <label class="cfg-field cfg-field--toggle">
                            <input type="checkbox" data-mqtt-json>
                            <span class="cfg-field__label">Also publish a Meshtastic JSON mirror</span>
                        </label>
                        <label class="cfg-field cfg-field--toggle">
                            <input type="checkbox" data-mqtt-ha>
                            <span class="cfg-field__label">Home Assistant discovery and state</span>
                        </label>
                        <p class="cfg-field__hint">
                            Home Assistant works without packet publishing. Its topics are shared,
                            so enable it on only one connection per broker.
                        </p>
                    </fieldset>
                    <fieldset class="cfg-fieldset">
                        <legend class="cfg-fieldset__legend">Topics</legend>
                        <label class="cfg-field">
                            <span class="cfg-field__label">Topic root</span>
                            <input class="cfg-field__input" type="text" placeholder="msh"
                                   data-mqtt-topic-root>
                            <span class="cfg-field__hint">The default topic root is <code>msh</code>.</span>
                        </label>
                        <label class="cfg-field">
                            <span class="cfg-field__label">Region segment</span>
                            <input class="cfg-field__input" type="text" placeholder="Optional"
                                   data-mqtt-region>
                            <span class="cfg-field__hint">Leave blank to publish directly under the topic root.
                                This does not change the radio region.</span>
                        </label>
                        <label class="cfg-field">
                            <span class="cfg-field__label">Gateway ID (optional)</span>
                            <input class="cfg-field__input" type="text"
                                   placeholder="auto-derived if blank" data-mqtt-gateway>
                        </label>
                    </fieldset>
                    <fieldset class="cfg-fieldset">
                        <legend class="cfg-fieldset__legend">Packet and Home Assistant privacy</legend>
                        <label class="cfg-field">
                            <span class="cfg-field__label">Publish channels</span>
                            <textarea class="cfg-field__input cfg-field__textarea"
                                      rows="4" data-mqtt-channels
                                      placeholder="One channel name per line"></textarea>
                            <span class="cfg-field__hint">Only decoded broadcasts on listed channels
                                are eligible. Enter a Meshtastic channel name or <code>MeshCore</code>
                                per line. Use private channels only on a trusted broker.</span>
                        </label>
                        <label class="cfg-field">
                            <span class="cfg-field__label">Location on MQTT</span>
                            <select class="cfg-field__input" data-mqtt-loc-precision>
                                <option value="exact">Exact coordinates</option>
                                <option value="approximate" data-approximate-option>Approximate</option>
                                <option value="none">None (strip from MQTT)</option>
                            </select>
                        </label>
                    </fieldset>
                    ${this._secondary ? '' : `
                    <fieldset class="cfg-fieldset">
                        <legend class="cfg-fieldset__legend">Official map</legend>
                        <label class="cfg-field cfg-field--toggle">
                            <input type="checkbox" data-mqtt-map-report>
                            <span class="cfg-field__label">
                                Publish this Meshpoint on the official Meshtastic map
                            </span>
                        </label>
                        <p class="cfg-field__hint">
                            This sends the node name and approximate location in a public,
                            unencrypted MQTT MapReport, independently of the packet settings above.
                        </p>
                        <div class="cfg-row">
                            <label class="cfg-field">
                                <span class="cfg-field__label">Interval (seconds)</span>
                                <input class="cfg-field__input" type="number"
                                       min="3600" max="604800" step="60"
                                       data-mqtt-map-interval>
                            </label>
                            <label class="cfg-field">
                                <span class="cfg-field__label">Position precision</span>
                                <select class="cfg-field__input"
                                        data-mqtt-map-precision>
                                    <option value="12">12 bits (most private)</option>
                                    <option value="13">13 bits</option>
                                    <option value="14">14 bits (recommended)</option>
                                    <option value="15">15 bits (most precise)</option>
                                </select>
                            </label>
                        </div>
                    </fieldset>`}
                    <div class="cfg-preview" data-mqtt-previews>
                        <span class="cfg-preview__label">Packet topic preview</span>
                        <code class="cfg-preview__value" data-mqtt-preview-mt>--</code>
                        <code class="cfg-preview__value" data-mqtt-preview-mc>--</code>
                        <code class="cfg-preview__value" data-mqtt-preview-json style="display:none">--</code>
                    </div>
                    <div class="cfg-card__actions">
                        <button class="terminal-button terminal-button--primary" type="submit">
                            Save ${this._label.toLowerCase()} connection
                        </button>
                    </div>
                    <p class="cfg-status" data-mqtt-status aria-live="polite"></p>
                </form>
            </article>
        `;
        this._form = this._root.querySelector('[data-mqtt-form]');
        this._enabled = this._root.querySelector('[data-mqtt-enabled]');
        this._host = this._root.querySelector('[data-mqtt-host]');
        this._port = this._root.querySelector('[data-mqtt-port]');
        this._user = this._root.querySelector('[data-mqtt-user]');
        this._pass = this._root.querySelector('[data-mqtt-pass]');
        this._clearRow = this._root.querySelector('[data-mqtt-clear-row]');
        this._clearPassword = this._root.querySelector('[data-mqtt-clear-password]');
        this._passwordWarning = this._root.querySelector('[data-mqtt-password-warning]');
        this._topicRoot = this._root.querySelector('[data-mqtt-topic-root]');
        this._region = this._root.querySelector('[data-mqtt-region]');
        this._gateway = this._root.querySelector('[data-mqtt-gateway]');
        this._channels = this._root.querySelector('[data-mqtt-channels]');
        this._locPrecision = this._root.querySelector('[data-mqtt-loc-precision]');
        this._packets = this._root.querySelector('[data-mqtt-packets]');
        this._json = this._root.querySelector('[data-mqtt-json]');
        this._ha = this._root.querySelector('[data-mqtt-ha]');
        this._tls = this._root.querySelector('[data-mqtt-tls]');
        this._mapReport = this._root.querySelector('[data-mqtt-map-report]');
        this._mapInterval = this._root.querySelector('[data-mqtt-map-interval]');
        this._mapPrecision = this._root.querySelector('[data-mqtt-map-precision]');
        this._previews = this._root.querySelector('[data-mqtt-previews]');
        this._previewMt = this._root.querySelector('[data-mqtt-preview-mt]');
        this._previewMc = this._root.querySelector('[data-mqtt-preview-mc]');
        this._previewJson = this._root.querySelector('[data-mqtt-preview-json]');
        this._statusEl = this._root.querySelector('[data-mqtt-status]');
        this._runtimeEl = this._root.querySelector('[data-mqtt-runtime]');
        this._runtimeText = this._root.querySelector('[data-mqtt-runtime-text]');

        for (const field of [this._host, this._port, this._tls]) {
            field.addEventListener('input', () => this._resetPassword());
        }
        this._clearPassword.addEventListener('change', () => {
            this._pass.value = '';
            this._pass.disabled = this._clearPassword.checked;
        });
        this._enabled.addEventListener('change', () => this._syncMap());
        this._form.addEventListener('submit', (e) => this._onSubmit(e));
        ['input', 'change'].forEach((ev) => {
            this._form.addEventListener(ev, () => this._renderPreviews());
        });
        this._refreshApproximateOptionLabels();
        if (window.MeshpointDisplayUnits) {
            this._unsubDisplayUnits = window.MeshpointDisplayUnits.onChange(
                () => this._refreshApproximateOptionLabels(),
            );
        }
    }

    _refreshApproximateOptionLabels() {
        const Units = window.MeshpointDisplayUnits;
        if (!Units || !this._locPrecision) return;
        const opt = this._locPrecision.querySelector('option[value="approximate"]');
        if (opt) opt.textContent = Units.approximateLocationOptionLabel();
    }

    render(config) {
        this._config = config || {};
        const mqtt = this._config[this._key] || {};
        if (this._enabled) this._enabled.checked = !!mqtt.enabled;
        if (this._host) this._host.value = mqtt.broker_host || '';
        if (this._port) this._port.value = mqtt.broker_port ?? 1883;
        if (this._user) this._user.value = mqtt.username || '';
        if (this._topicRoot) this._topicRoot.value = mqtt.topic_root || 'msh';
        if (this._region) this._region.value = mqtt.region_segment ?? 'US';
        if (this._gateway) {
            this._gateway.value = mqtt.gateway_override ?? mqtt.gateway_id ?? '';
            this._derivedGateway = mqtt.gateway_override === '' ? mqtt.gateway_id : '';
        }
        if (this._channels) {
            const list = mqtt.publish_channels ?? (this._secondary ? [] : ['LongFast', 'MeshCore']);
            this._channels.value = list.join('\n');
        }
        if (this._locPrecision) {
            this._locPrecision.value = mqtt.location_precision || (this._secondary ? 'none' : 'exact');
        }
        if (this._packets) this._packets.checked = mqtt.publish_packets ?? !this._secondary;
        if (this._json) this._json.checked = !!mqtt.publish_json;
        if (this._ha) this._ha.checked = !!mqtt.homeassistant_discovery;
        if (this._tls) this._tls.checked = !!mqtt.tls_enabled;
        if (this._mapReport) {
            this._mapReport.checked = !!mqtt.map_reporting_enabled;
        }
        if (this._mapInterval) {
            this._mapInterval.value = mqtt.map_report_interval_seconds ?? 3600;
        }
        if (this._mapPrecision) {
            this._mapPrecision.value = mqtt.map_report_position_precision ?? 14;
        }
        this._resetPassword();
        this._syncMap();
        this._renderPreviews();
        this._refreshRuntime();
        this._startRuntimePolling();
    }

    _syncMap() {
        if (!this._mapReport) return;
        this._mapReport.disabled = !this._enabled.checked;
        if (this._mapReport.disabled) this._mapReport.checked = false;
    }

    _matchesBroker(saved) {
        const host = value => (value || '').trim().toLowerCase().replace(/\.+$/, '');
        return host(this._host.value) === host(saved.broker_host)
            && Number(this._port.value) === (saved.broker_port ?? 1883);
    }

    _needsNewPassword() {
        const saved = this._config[this._key];
        return saved?.password_set && (this._host.value.trim() !== saved.broker_host
            || Number(this._port.value) !== saved.broker_port
            || this._tls.checked !== !!saved.tls_enabled);
    }

    _resetPassword() {
        if (!this._pass) return;
        // A password typed for one endpoint must never follow a later switch.
        const saved = this._config[this._key]?.password_set;
        const changed = this._needsNewPassword();
        this._pass.value = '';
        this._pass.disabled = false;
        this._pass.placeholder = saved && !changed
            ? 'Leave blank to keep current password' : 'Broker password';
        this._clearPassword.checked = false;
        this._clearRow.hidden = !saved;
        this._passwordWarning.hidden = !changed;
    }

    _startRuntimePolling() {
        if (this._runtimeInterval) return;
        this._runtimeInterval = setInterval(() => {
            const section = document.querySelector('[data-section="configuration/mqtt"]');
            if (section && section.classList.contains('section--active')) {
                this._refreshRuntime();
            } else {
                clearInterval(this._runtimeInterval);
                this._runtimeInterval = null;
            }
        }, 10000);
    }

    async _refreshRuntime() {
        if (!this._runtimeEl) return;
        const request = ++this._runtimeRequest;
        try {
            const res = await fetch(this._url + '/runtime');
            if (!res.ok) return;
            const data = await res.json();
            if (request === this._runtimeRequest) this._renderRuntime(data);
        } catch (_) {
            /* non-fatal */
        }
    }

    _renderRuntime(data) {
        if (!this._runtimeEl || !this._runtimeText) return;
        this._runtimeEl.hidden = false;
        this._runtimeEl.classList.remove(
            'mqtt-runtime--offline',
            'mqtt-runtime--disabled',
        );

        if (data.restart_required) {
            this._runtimeEl.classList.add('mqtt-runtime--disabled');
            this._runtimeText.textContent = data.config_enabled
                ? 'Paused until Meshpoint restarts'
                : 'Disabled · restart pending';
            return;
        }

        if (!data.config_enabled) {
            this._runtimeEl.classList.add('mqtt-runtime--disabled');
            this._runtimeText.textContent = 'MQTT disabled in config';
            return;
        }

        if (!data.publisher_active) {
            this._runtimeEl.classList.add('mqtt-runtime--offline');
            this._runtimeText.textContent =
                'Enabled but publisher not running (restart Meshpoint after save)';
            return;
        }

        const host = data.broker_host || 'broker';
        const port = data.broker_port ?? 1883;
        const saved = this._config?.[this._key];
        const outputs = [];
        if (saved?.publish_packets ?? !this._secondary) outputs.push(data.topic_prefix || 'msh');
        if (saved?.homeassistant_discovery) outputs.push('Home Assistant');
        if (saved?.map_reporting_enabled) outputs.push('MapReport');
        const prefix = outputs.length ? ' · ' + outputs.join(' + ') : '';
        const pub = data.publish_count ?? 0;
        const disc = data.disconnect_count ?? 0;

        if (!data.connected) {
            this._runtimeEl.classList.add('mqtt-runtime--offline');
            const rc = data.last_disconnect_rc ?? data.last_connect_rc;
            const rcLabel = rc != null ? ` · rc ${rc}` : '';
            this._runtimeText.textContent =
                `${host}:${port} · disconnected${rcLabel} · ${disc} drops · ${pub} published`;
            return;
        }

        const since = data.connected_since
            ? `since ${new Date(data.connected_since).toLocaleTimeString()}`
            : 'connected';
        const lastPub = data.last_publish_at
            ? ` · last pub ${new Date(data.last_publish_at).toLocaleTimeString()}`
            : '';
        this._runtimeText.textContent =
            `${host}:${port} · ${since}${prefix} · ${pub} published · ${disc} drops${lastPub}`;
    }

    _renderPreviews() {
        const packets = this._packets?.checked ?? !this._secondary;
        const channels = packets ? this._parseChannels() : [];
        if (this._json) this._json.disabled = !packets;
        if (this._previews) this._previews.hidden = !channels.length;
        const meshtasticChannels = channels.filter(
            (name) => name.toLowerCase() !== 'meshcore',
        );
        const meshcoreAllowed = channels.some(
            (name) => name.toLowerCase() === 'meshcore',
        );
        if (this._previewMt) {
            this._previewMt.style.display = meshtasticChannels.length ? '' : 'none';
            this._previewMt.textContent = meshtasticChannels.map(
                (name) => this._exampleTopic('e', name),
            ).join('\n');
        }
        if (this._previewMc) {
            this._previewMc.style.display = meshcoreAllowed ? '' : 'none';
            this._previewMc.textContent = meshcoreAllowed
                ? this._exampleTopic('c', 'MeshCore') : '';
        }
        if (this._previewJson) {
            const show = this._json && this._json.checked
                && meshtasticChannels.length > 0;
            this._previewJson.style.display = show ? '' : 'none';
            if (show) {
                this._previewJson.textContent = meshtasticChannels.map(
                    (name) => this._exampleTopic('json', name),
                ).join('\n');
            } else {
                this._previewJson.textContent = '';
            }
        }
    }

    _exampleTopic(segment, channel) {
        // Match the publisher's _build_topic_prefix, including nested roots.
        const root = (this._topicRoot?.value.trim() || 'msh').replace(/^\/+|\/+$/g, '');
        const region = (this._region?.value ?? 'US').trim().replace(/^\/+|\/+$/g, '');
        const rootLower = root.toLowerCase();
        const suffix = region.toLowerCase();
        let prefix = root || region || 'msh/US';
        if (root && region && rootLower !== suffix && !rootLower.endsWith('/' + suffix)) {
            prefix = root + '/' + region;
        }
        const gw = (this._gateway?.value.trim() || this._derivedGateway || '').replace(/^!/, '');
        const gateway = gw.length === 8 ? `!${gw}` : '!xxxxxxxx';
        return `${prefix}/2/${segment}/${channel}/${gateway}`;
    }

    _parseChannels() {
        const raw = (this._channels?.value || '').split(/\r?\n/);
        const out = [];
        const seen = new Set();
        raw.forEach((line) => {
            const name = line.trim();
            if (!name) return;
            const key = name.toLowerCase();
            if (seen.has(key)) return;
            seen.add(key);
            out.push(name);
        });
        return out;
    }

    async _onSubmit(event) {
        event.preventDefault();
        if (this._form?.inert) return;
        const clear = this._clearPassword?.checked;
        const password = clear ? '' : this._pass?.value;
        const payload = {
            enabled: this._enabled.checked,
            broker_host: this._host.value.trim(),
            broker_port: Number(this._port.value),
            username: this._user.value.trim(),
            password_unchanged: !clear && !password,
            topic_root: this._topicRoot.value.trim() || 'msh',
            region_segment: this._region.value.trim(),
            gateway_id: this._gateway.value.trim(),
            publish_channels: this._parseChannels(),
            publish_packets: this._packets?.checked ?? !this._secondary,
            publish_json: this._json.checked,
            location_precision: this._locPrecision.value,
            homeassistant_discovery: this._ha.checked,
            tls_enabled: this._tls?.checked ?? false,
        };
        // Omit tls_ca_cert. The server preserves this slot's configured CA path.
        if (!this._secondary) {
            payload.map_reporting_enabled = payload.enabled && !!this._mapReport?.checked;
            payload.map_report_interval_seconds = Number(this._mapInterval?.value || 3600);
            payload.map_report_position_precision = Number(this._mapPrecision?.value || 14);
        }
        if (!payload.password_unchanged) payload.password = password;
        if (payload.password_unchanged && this._needsNewPassword()) {
            this._setStatus('error', 'Enter a password for this broker or select “Clear saved password”.');
            this._pass.focus();
            return;
        }
        if (payload.enabled) {
            const streams = payload.publish_packets || payload.homeassistant_discovery;
            const other = this._config[this._secondary ? 'mqtt' : 'mqtt_secondary'];
            if (!payload.broker_host) {
                return this._setStatus('error', 'Enter a broker hostname or IP address.');
            }
            if (!streams && !payload.map_reporting_enabled) {
                return this._setStatus('error', 'Choose at least one output.');
            }
            if (streams && !payload.publish_channels.length) {
                return this._setStatus('error', 'Add at least one publish channel.');
            }
            if (payload.homeassistant_discovery && other?.enabled
                && other.homeassistant_discovery && this._matchesBroker(other)) {
                return this._setStatus('error', 'The other connection already uses Home Assistant on this broker and port.');
            }
        }
        this._setStatus('pending', 'Saving…');
        if (this._form) this._form.inert = true;
        let result;
        try {
            result = await this._api.put(this._url, payload);
        } catch (_) {
            return this._setStatus('error', 'Save failed.');
        } finally {
            if (this._form) this._form.inert = false;
        }
        if (!result?.[this._key]) {
            return this._setStatus('error', this._api.lastError?.() || 'Save failed.');
        }
        this._config[this._key] = result[this._key];
        this.render(this._config);
        if (result.restart_required) {
            this._renderRuntime({ restart_required: true, config_enabled: payload.enabled });
            this._setStatus('success', 'Saved. Restart Meshpoint to apply changes.');
            this._api.signalRestart(`${this._label} MQTT settings saved.`);
        } else {
            this._setStatus('success', 'Saved. No restart needed.');
        }
    }

    _setStatus(kind, message) {
        if (!this._statusEl) return;
        this._statusEl.dataset.kind = kind;
        this._statusEl.textContent = message;
    }
}

window.MqttConfigCard = MqttConfigCard;
