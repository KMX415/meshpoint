/** Passive USB inventory for the MeshCore capture form. The editable path
 * is the value saved to config. Scans never open ports or choose a radio. */
class MeshcoreUsbSelector {
    constructor(root, api) {
        this._api = api;
        const get = key => root.querySelector(`[data-mc-usb-${key}]`);
        this._container = get('picker');
        this._select = get('device');
        this._rescan = get('rescan');
        this._hint = get('hint');
        this._pin = get('port');
        this._auto = get('autodetect');
        this._include = get('enable');
        this._ports = [];
        this._generation = 0;
        this._rescan.addEventListener('click', () => this.scan());
        this._select.addEventListener('change', () => {
            const value = this._select.value;
            if (value === 'manual') {
                this._pin.focus();
                this._pin.select();
            } else if (value === 'auto') {
                this._pin.value = '';
                this._auto.checked = true;
            } else {
                this._pin.value = value;
            }
            this._describe();
        });
        this._pin.addEventListener('input', () => this._describe());
        this._auto.addEventListener('change', () => this._describe());
        this._include.addEventListener('change', () => this._describe());
    }

    render(config, available) {
        this._container.hidden = !available;
        if (!available) {
            this._generation++;
            this._ports = [];
            this._config = null;
            return;
        }
        const first = !this._config;
        const { capture, relay, transmit } = config;
        this._config = { capture, relay, transmit };
        if (first) return this.scan();
        this._options();
    }

    async scan() {
        if (!this._config) return;
        const generation = ++this._generation;
        this._rescan.disabled = true;
        this._hint.textContent = 'Looking for USB devices…';
        let result;
        try {
            result = await this._api.get('/api/config/serial-ports');
        } catch {
            result = null;
        }
        if (generation !== this._generation) return;
        this._rescan.disabled = false;
        this._failed = !Array.isArray(result?.ports);
        this._ports = this._failed ? [] : result.ports.filter(p => p?.device && (
            p.vid || p.by_id || p.by_path || /^\/dev\/tty(USB|ACM)\d+$/.test(p.device)
        ));
        this._options();
    }

    _unavailable(port) {
        const { capture, relay, transmit } = this._config;
        const aliases = [port.device, port.stable_path, port.by_id, port.by_path].filter(Boolean);
        if (port.port_class === 'gps_known') return 'GPS receiver';
        const serial = capture.serial?.length ? capture.serial : [capture];
        if (capture.sources?.includes('serial') && serial.some(d => aliases.includes(d.serial_port))) {
            return 'In use by Meshtastic';
        }
        if (relay?.enabled && !transmit?.enabled && aliases.includes(relay.serial_port)) {
            return 'In use by the relay';
        }
        return '';
    }

    _options() {
        const option = (value, label, disabled = false) => {
            const el = document.createElement('option');
            el.value = value;
            el.textContent = label;
            el.disabled = disabled;
            return el;
        };
        const choices = [option('auto', 'Automatic detection'), option('manual', 'Manual entry')];
        for (const port of this._ports) {
            const name = port.device.split('/').pop();
            const label = port.description && port.description !== port.device
                ? `${name} · ${port.description}` : name;
            const reason = this._unavailable(port);
            if (reason) {
                choices.push(option(port.device, `${reason} · ${label}`, true));
                continue;
            }
            if (port.by_id) {
                choices.push(option(port.by_id,
                    `${port.by_id_ambiguous ? 'Shared ID, use socket' : 'Device ID'} · ${label} — ${port.by_id.split('/').pop()}`,
                    port.by_id_ambiguous));
            }
            if (port.by_path) choices.push(option(port.by_path, `USB socket · ${label} — ${port.by_path.split('/').pop()}`));
            choices.push(option(port.device, `Temporary name · ${label}`));
        }
        this._select.replaceChildren(...choices);
        this._describe();
    }

    _describe() {
        if (!this._config) return;
        const path = this._pin.value.trim();
        const port = path && this._ports.find(p => [p.by_id, p.by_path, p.device].includes(path));
        const reason = port && this._unavailable(port);
        this._select.value = port && !reason ? path : (!path && this._auto.checked ? 'auto' : 'manual');
        const notes = [];
        if (this._failed) notes.push('USB list unavailable. Retry or enter the path manually.');
        else if (!this._ports.length) notes.push('No serial devices found.');
        else if (!path && this._ports.some(p => p.by_id || p.by_path)) {
            notes.push('Choose Device ID to follow one radio or USB socket to use a fixed port.');
        }
        if (reason) notes.push(reason + '. Choose another port.');
        else if (port && path === port.by_id && port.by_id_ambiguous) {
            notes.push('Several adapters share this ID. Choose the USB socket instead.');
        } else if (port && path === port.by_id) {
            notes.push(`Follows this device across sockets if its ID is unique. Currently ${port.device}.`);
        } else if (port && path === port.by_path) {
            notes.push(`Follows this USB socket, even if you change radios. Currently ${port.device}.`);
        } else if (port) {
            notes.push('Temporary port names can change after a reboot or reconnect.');
        } else if (path && !this._failed) {
            notes.push('Path not listed. Your pin will be kept while the device is offline.');
        }
        const implicit = this._auto.checked && !this._config.capture.meshcore_usb_auto_detect_suppressed;
        if (!this._include.checked && implicit) {
            notes.push('Auto-detect enables capture on this gateway even with Include unchecked.');
        } else if (!this._include.checked) {
            notes.push('Enable the MeshCore USB capture source to use this port.');
        }
        if (this._include.checked && !path && !this._auto.checked) {
            notes.push('Choose a port or turn on auto-detect for capture.');
        } else if (path && this._auto.checked) {
            notes.push('The pin takes priority over auto-detect.');
        }
        this._hint.textContent = notes.join(' ');
    }
}

window.MeshcoreUsbSelector = MeshcoreUsbSelector;
