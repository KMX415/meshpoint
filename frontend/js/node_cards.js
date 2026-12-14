/**
 * Rich node card list for the dashboard side panel.
 * Renders Meshtastic-app-style cards with avatar, signal,
 * telemetry chips, role, hardware, and online status.
 */
class NodeCards {
    /** Match Meshtastic-style "recently heard" (not cloud device heartbeat at 15 min). */
    static ONLINE_THRESHOLD_MS = 2 * 60 * 60 * 1000;
    static SORT_KEYS = new Set(['last_heard', 'signal', 'hops', 'packets', 'name']);
    static FILTER_KEYS = new Set(['all', 'direct', 'relayed']);
    static SORT_STORAGE_KEY = 'meshpoint.nodeCards.sortBy';
    static FILTER_STORAGE_KEY = 'meshpoint.nodeCards.filter';
    static FAVORITES_ONLY_STORAGE_KEY = 'meshpoint.nodeCards.favoritesOnly';

    constructor(containerId, onCardClick) {
        this._container = document.getElementById(containerId);
        this._onCardClick = onCardClick;
        this._nodes = [];
        this._tracerouteEnabled = false;
        this._nodeinfoEnabled = false;
        this._localNodeId = '';
        this._searchQuery = '';
        this._sortBy = this._loadSavedSort();
        this._filter = this._loadSavedFilter();
        this._favoritesOnly = this._loadSavedFavoritesOnly();

        const searchEl = document.getElementById('node-search');
        if (searchEl) {
            searchEl.addEventListener('input', (e) => {
                this._searchQuery = e.target.value.toLowerCase();
                this._render();
            });
        }
        this._wireSort();
        this._wireFilter();
        this._wireFavoritesToggle();
        if (window.MeshpointDisplayUnits) {
            window.MeshpointDisplayUnits.onChange(() => this._render());
        }
        if (window.MeshpointNodeFavorites) {
            window.MeshpointNodeFavorites.onChange(() => this._render());
        }
        document.addEventListener('meshpoint:radioView', () => this._render());
    }

    _loadSavedSort() {
        try {
            const v = localStorage.getItem(NodeCards.SORT_STORAGE_KEY);
            return NodeCards.SORT_KEYS.has(v) ? v : 'last_heard';
        } catch (_e) {
            return 'last_heard';
        }
    }

    _loadSavedFilter() {
        return window.MeshpointNodeCardsSort
            ? window.MeshpointNodeCardsSort.readSavedFilter()
            : 'all';
    }

    _loadSavedFavoritesOnly() {
        try {
            return localStorage.getItem(NodeCards.FAVORITES_ONLY_STORAGE_KEY) === '1';
        } catch (_e) {
            return false;
        }
    }

    _saveSort(value) {
        try { localStorage.setItem(NodeCards.SORT_STORAGE_KEY, value); }
        catch (_e) { /* private mode / quota -- best-effort */ }
    }

    _saveFilter(value) {
        try { localStorage.setItem(NodeCards.FILTER_STORAGE_KEY, value); }
        catch (_e) { /* private mode / quota -- best-effort */ }
    }

    _saveFavoritesOnly(value) {
        try {
            localStorage.setItem(NodeCards.FAVORITES_ONLY_STORAGE_KEY, value ? '1' : '0');
        } catch (_e) { /* private mode / quota -- best-effort */ }
    }

    _wireSort() {
        const select = document.getElementById('node-sort');
        if (!select) return;
        select.value = this._sortBy;
        select.addEventListener('change', (e) => {
            const next = e.target.value;
            if (!NodeCards.SORT_KEYS.has(next)) return;
            this._sortBy = next;
            this._saveSort(next);
            this._render();
        });
    }

    _wireFilter() {
        const buttons = document.querySelectorAll('[data-filter]');
        if (!buttons.length) return;
        buttons.forEach((btn) => {
            const value = btn.dataset.filter;
            btn.classList.toggle('nc-pill--active', value === this._filter);
            btn.addEventListener('click', () => {
                if (!NodeCards.FILTER_KEYS.has(value)) return;
                this._filter = value;
                this._saveFilter(value);
                buttons.forEach((b) => {
                    b.classList.toggle('nc-pill--active', b.dataset.filter === value);
                });
                this._render();
                document.dispatchEvent(new CustomEvent('meshpoint:nodeCardsFilter', {
                    detail: { filter: value },
                }));
            });
        });
    }

    _wireFavoritesToggle() {
        const btn = document.getElementById('node-favorites-toggle');
        if (!btn) return;
        this._reflectFavoritesToggle(btn);
        btn.addEventListener('click', () => {
            this._favoritesOnly = !this._favoritesOnly;
            this._saveFavoritesOnly(this._favoritesOnly);
            this._reflectFavoritesToggle(btn);
            this._render();
        });
    }

    _reflectFavoritesToggle(btn) {
        const on = this._favoritesOnly;
        btn.classList.toggle('nc-pill--active', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        btn.innerHTML = on ? '\u2605' : '\u2606';
        btn.title = on ? 'Showing favorites only (click to clear)' : 'Show only favorited nodes';
    }

    loadNodes(nodes, device) {
        if (device) {
            this._device = device;
            this._localNodeId = this._normalizeId(device.meshtastic_node_id);
        }
        this._nodes = nodes.filter(n => !this._isLocal(n));
        if (window.MeshpointRadioViewFilter) {
            MeshpointRadioViewFilter.noteNodes(this._nodes);
        }
        this._render();
    }

    updateFromPacket(packet) {
        if (!packet.source_id || this._isLocal({node_id: packet.source_id, protocol: packet.protocol})) return;
        const sig = packet.signal || {};
        const sf = sig.spreading_factor ?? packet.spreading_factor;
        const bw = sig.bandwidth_khz ?? packet.bandwidth_khz;
        const idx = this._nodes.findIndex(n => n.node_id === packet.source_id);
        if (idx >= 0) {
            const n = this._nodes[idx];
            n.last_heard = new Date().toISOString();
            if (packet.rssi != null) n.latest_rssi = packet.rssi;
            if (packet.snr != null) n.latest_snr = packet.snr;
            if (sf != null) n.latest_spreading_factor = sf;
            if (bw != null) n.latest_bandwidth_khz = bw;
            if (packet.nodeinfo_metadata_accepted !== false && packet.decoded_payload?.long_name) {
                n.long_name = packet.decoded_payload.long_name;
            }
            this._nodes.splice(idx, 1);
            this._nodes.unshift(n);
        } else {
            this._nodes.unshift({
                node_id: packet.source_id,
                long_name: packet.nodeinfo_metadata_accepted === false ? null : packet.decoded_payload?.long_name || null,
                short_name: packet.nodeinfo_metadata_accepted === false ? null : packet.decoded_payload?.short_name || null,
                protocol: packet.protocol || 'meshtastic',
                last_heard: new Date().toISOString(),
                latest_rssi: packet.rssi,
                latest_snr: packet.snr,
                latest_spreading_factor: sf,
                latest_bandwidth_khz: bw,
            });
        }
        this._render();
    }

    _localCard() {
        if (!this._localNodeId || !this._device) return null;
        const device = this._device;
        return {
            node_id: this._localNodeId, protocol: 'meshtastic',
            long_name: device.long_name || device.device_name, short_name: device.short_name,
            latitude: device.latitude, longitude: device.longitude, altitude: device.altitude,
            has_position: device.latitude != null && device.longitude != null,
        };
    }

    _render() {
        let working = this._nodes.filter(n => !this._isLocal(n));
        if (this._searchQuery) {
            working = working.filter(n => {
                const name = (n.long_name || n.short_name || '').toLowerCase();
                const id = (n.node_id || '').toLowerCase();
                return name.includes(this._searchQuery) || id.includes(this._searchQuery);
            });
        }
        working = this._applyFilter(working);
        working = this._applySort(working);
        const local = this._localCard();
        if (local) working.unshift(local);

        if (working.length === 0) {
            this._container.innerHTML =
                '<div class="nc-empty">No nodes found</div>';
            return;
        }

        this._container.innerHTML = working.map(n => this._buildCard(n)).join('');

        this._container.querySelectorAll('[data-favorite-toggle]').forEach((btn) => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const card = btn.closest('.nc-card');
                const nodeId = card?.dataset?.nodeId;
                if (nodeId && window.MeshpointNodeFavorites) {
                    window.MeshpointNodeFavorites.toggle(nodeId);
                }
            });
        });

        this._container.querySelectorAll('[data-traceroute]').forEach(btn => {
            btn.addEventListener('click', e => {
                e.stopPropagation();
                this._runTraceroute(btn.closest('.nc-card').dataset.nodeId);
            });
        });
        this._container.querySelectorAll('.nc-card').forEach((el, index) => {
            el.addEventListener('click', () => {
                const node = working[index];
                if (node && this._onCardClick) this._onCardClick(node);
            });
        });
    }

    updateTransmitState(mt) {
        const enabled = !window.meshpointReadOnly && mt?.enabled === true;
        const trace = enabled && mt.traceroute_enabled === true;
        const info = enabled && mt.nodeinfo_exchange_enabled === true;
        const local = this._device || !mt?.node_id ? this._localNodeId : this._normalizeId(mt.node_id);
        if (trace === this._tracerouteEnabled && info === this._nodeinfoEnabled && local === this._localNodeId) return;
        this._tracerouteEnabled = trace;
        this._nodeinfoEnabled = info;
        this._localNodeId = local;
        this._render();
    }

    async _runTraceroute(destination) {
        if (this._traceRunning || !this._tracerouteEnabled || this._isLocal({node_id: destination})) return;
        this._traceRunning = true;
        const dialog = document.createElement('dialog');
        dialog.className = 'nc-trace-dialog';
        dialog.setAttribute('aria-labelledby', 'nc-trace-title');
        const heading = document.createElement('h2');
        heading.id = 'nc-trace-title';
        heading.textContent = 'Traceroute';
        const target = document.createElement('p');
        target.className = 'nc-trace-target';
        const node = this._nodes.find(n => n.node_id === destination);
        target.textContent = node?.display_name || node?.long_name || node?.short_name || destination;
        const identity = document.createElement('span');
        identity.className = 'nc-trace-id';
        identity.textContent = destination;
        if (target.textContent !== destination) target.append(identity);
        const fields = document.createElement('div');
        fields.className = 'nc-trace-fields';
        const actions = document.createElement('div');
        actions.className = 'nc-trace-actions';
        const status = document.createElement('p');
        status.className = 'nc-trace-status';
        status.setAttribute('role', 'status');
        status.setAttribute('aria-live', 'polite');
        status.textContent = 'Loading available channels…';
        const close = document.createElement('button');
        close.textContent = 'Close';
        close.className = 'nc-trace-button';
        close.type = 'button';
        close.onclick = () => dialog.close();
        actions.append(close);
        dialog.append(heading, target, fields, status, actions);
        document.body.appendChild(dialog);
        dialog.showModal();
        const norm = v => String(v || '').replace(/^!/, '').toLowerCase();
        let started;
        try {
            const channelResponse = await fetch('/api/messages/channels');
            if (!channelResponse.ok) throw new Error('Channels unavailable');
            const channels = (await channelResponse.json()).filter(c => c.protocol === 'meshtastic');
            if (!dialog.open) return;
            const channel = document.createElement('select');
            channel.id = 'nc-trace-channel';
            for (const c of channels) {
                const option = document.createElement('option');
                option.value = c.channel;
                option.textContent = c.name;
                channel.appendChild(option);
            }
            const hops = document.createElement('select');
            hops.id = 'nc-trace-hops';
            for (let i = 0; i <= 7; i++) {
                const option = document.createElement('option');
                option.value = i;
                option.textContent = i === 0 ? 'Direct only (0 hops)' : i + (i === 1 ? ' hop' : ' hops');
                option.selected = i === 3;
                hops.appendChild(option);
            }
            const send = document.createElement('button');
            send.textContent = 'Start traceroute';
            send.type = 'button';
            send.className = 'nc-trace-button nc-trace-button--primary';
            send.disabled = !channels.length;
            for (const [text, control] of [['Channel', channel], ['Hop limit', hops]]) {
                const label = document.createElement('label');
                label.htmlFor = control.id;
                const caption = document.createElement('span');
                caption.textContent = text;
                label.append(caption, control);
                fields.append(label);
            }
            actions.append(send);
            status.textContent = channels.length ? 'Choose a channel and hop limit. Results may take up to 60 seconds.' : 'No Meshtastic channels available. Close this window and check your channel configuration.';
            if (channels.length) channel.focus();
            const confirmed = await new Promise(resolve => {
                send.onclick = () => resolve(true);
                dialog.addEventListener('close', () => resolve(false), {once: true});
            });
            if (!confirmed) return;
            if (!this._tracerouteEnabled) {
                dialog.close();
                return;
            }
            send.disabled = true;
            channel.disabled = true;
            hops.disabled = true;
            send.textContent = 'Traceroute in progress';
            status.textContent = 'Sending traceroute…';
            dialog.dataset.state = 'waiting';
            started = Date.now();
            const query = new URLSearchParams({channel: channel.value, hop_limit: hops.value});
            const tx = await fetch('/api/messages/traceroute/' + encodeURIComponent(destination) + '?' + query, {method:'POST'});
            const result = await tx.json();
            if (!tx.ok || !result.success) throw new Error(result.error || result.detail || 'TX failed');
            const requestId = parseInt(result.packet_id, 16);
            const traceSourceId = norm(result.source_id);
            status.textContent = 'Request sent. Waiting for an RF response…';
            while (dialog.open && Date.now() - started < 60000) {
                const rx = await fetch('/api/packets/by-source/' + encodeURIComponent(norm(destination)) + '?limit=100');
                if (!rx.ok) throw new Error('Packet lookup failed');
                const packets = await rx.json();
                const match = packets.find(p => p.packet_type === 'traceroute' && p.decrypted &&
                    p.capture_source === 'concentrator' && !p.via_mqtt && p.channel_hash === result.channel_hash &&
                    norm(p.source_id) === norm(destination) && norm(p.destination_id) === traceSourceId &&
                    Number(p.decoded_payload?.request_id) === requestId && Date.parse(p.timestamp) >= started - 5000);
                if (match && dialog.open) {
                    dialog.close();
                    const names = new Map(this._nodes.map(n => [norm(n.node_id), n.display_name || n.long_name || n.short_name]));
                    new PacketDetailModal().show(match, {localNodeId:traceSourceId, elapsedMs:Date.now()-started,
                        formatNodeId:id => names.get(norm(id)) || '!' + norm(id),
                        shortNodeId:id => this._nodes.find(n => norm(n.node_id) === norm(id))?.short_name || norm(id).slice(-4)});
                    return;
                }
                await new Promise(resolve => setTimeout(resolve, 1000));
            }
            if (dialog.open) {
                dialog.dataset.state = 'warning';
                status.textContent = 'No RF response within 60 seconds. Close this window to try again.';
                send.textContent = 'No response';
            }
        } catch (e) {
            dialog.dataset.state = 'error';
            status.textContent = 'Traceroute could not complete: ' + String(e.message || e) + '. Close this window to try again.';
        } finally {
            this._traceRunning = false;
            if (!dialog.open) dialog.remove();
            else dialog.addEventListener('close', () => dialog.remove(), {once:true});
        }
    }

    async _runNodeInfo(destination) {
        if (this._nodeinfoRunning || !this._nodeinfoEnabled || this._isLocal({node_id: destination})) return;
        this._nodeinfoRunning = true;
        const dialog = document.createElement('dialog');
        dialog.className = 'nc-nodeinfo-dialog';
        const status = document.createElement('p');
        status.textContent = 'Request node info from ' + destination + '…';
        const close = document.createElement('button');
        close.textContent = 'Close';
        close.onclick = () => dialog.close();
        dialog.append(status, close);
        document.body.appendChild(dialog);
        dialog.showModal();
        let started;
        try {
            const channelResponse = await fetch('/api/messages/channels');
            if (!channelResponse.ok) throw new Error('Channels unavailable');
            const channels = (await channelResponse.json()).filter(c => c.protocol === 'meshtastic');
            if (!dialog.open) return;
            const channel = document.createElement('select');
            channel.setAttribute('aria-label', 'Channel');
            for (const c of channels) {
                const option = document.createElement('option');
                option.value = c.channel;
                option.textContent = c.name;
                channel.appendChild(option);
            }
            const hops = document.createElement('select');
            hops.setAttribute('aria-label', 'Hop limit');
            for (let i = 0; i <= 7; i++) {
                const option = document.createElement('option');
                option.value = i;
                option.textContent = i + ' hops';
                option.selected = i === 3;
                hops.appendChild(option);
            }
            const send = document.createElement('button');
            send.textContent = 'Request node info';
            send.disabled = !channels.length;
            dialog.insertBefore(channel, close);
            dialog.insertBefore(hops, close);
            dialog.insertBefore(send, close);
            status.textContent = 'Choose a channel and hop limit';
            const confirmed = await new Promise(resolve => {
                send.onclick = () => resolve(true);
                dialog.addEventListener('close', () => resolve(false), {once: true});
            });
            if (!confirmed) return;
            if (!this._nodeinfoEnabled) {
                dialog.close();
                return;
            }
            send.disabled = true;
            channel.disabled = true;
            hops.disabled = true;
            started = Date.now();
            const query = new URLSearchParams({channel: channel.value, hop_limit: hops.value});
            const tx = await fetch('/api/messages/nodeinfo/' + encodeURIComponent(destination) + '?' + query, {method:'POST'});
            const result = await tx.json();
            if (!tx.ok || !result.success) throw new Error(result.error || result.detail || 'TX failed');
            status.textContent = 'Request sent. Waiting for NodeInfo response...';
            while (dialog.open && Date.now() - started < 100000) {
                const rx = await fetch('/api/messages/nodeinfo/status/' + encodeURIComponent(result.request_id));
                if (!rx.ok) throw new Error('Request status unavailable or expired');
                const exchange = await rx.json();
                if (!dialog.open) return;
                if (exchange.status === 'response_received') {
                    status.textContent = 'NodeInfo response received';
                    return;
                }
                if (exchange.status === 'transmission_failed') throw new Error(exchange.error || 'TX failed');
                if (exchange.status === 'timeout') break;
                await new Promise(resolve => setTimeout(resolve, 1000));
            }
            status.textContent = 'No NodeInfo reply within 90 seconds. The node may be limiting replies; this does not mean it is offline.';
        } catch (e) {
            status.textContent = String(e.message || e);
        } finally {
            this._nodeinfoRunning = false;
            if (!dialog.open) dialog.remove();
            else dialog.addEventListener('close', () => dialog.remove(), {once:true});
        }
    }

    _normalizeId(value) {
        const id = String(value || '').replace(/^!/, '').toLowerCase();
        if (!/^[0-9a-f]{1,8}$/.test(id) || /^0+$/.test(id) || id === 'ffffffff') return '';
        return id.padStart(8, '0');
    }

    _isLocal(n) {
        return !!this._localNodeId && (n.protocol || 'meshtastic') === 'meshtastic' &&
            this._normalizeId(n.node_id) === this._localNodeId;
    }

    _applyFilter(nodes) {
        let filtered = window.MeshpointNodeCardsSort
            ? window.MeshpointNodeCardsSort.applyFilter(nodes, this._filter)
            : nodes;
        if (window.MeshpointRadioViewFilter) {
            const key = MeshpointRadioViewFilter.current();
            filtered = filtered.filter((n) => MeshpointRadioViewFilter.matchesNode(n, key));
        }
        if (this._favoritesOnly && window.MeshpointNodeFavorites) {
            const favs = new Set(window.MeshpointNodeFavorites.list());
            return filtered.filter((n) => favs.has(n.node_id));
        }
        return filtered;
    }

    _applySort(nodes) {
        const favs = window.MeshpointNodeFavorites
            ? new Set(window.MeshpointNodeFavorites.list())
            : new Set();
        if (window.MeshpointNodeCardsSort) {
            return window.MeshpointNodeCardsSort.applySort(nodes, this._sortBy, favs);
        }
        return nodes.slice();
    }

    _buildCard(n) {
        const name = this._esc(n.display_name || n.long_name || n.short_name || n.node_id || '--');
        const shortLabel = this._esc(n.short_name || (n.node_id || '').slice(-4)).toUpperCase();
        const avatarColor = this._hashColor(n.node_id || '');
        const proto = n.protocol || 'meshtastic';
        const protoBadge = proto === 'meshcore' ? 'MC' : 'MT';
        const local = this._isLocal(n);
        const heardAt = n.last_heard || n.last_seen;
        const online = this._isOnline(heardAt);
        const onlineDot = local ? '' : online
            ? '<span class="nc-online nc-online--on" title="Heard within 2 hours"></span>'
            : '<span class="nc-online nc-online--off" title="Not heard within 2 hours"></span>';
        const isFav = !local && !!(window.MeshpointNodeFavorites && window.MeshpointNodeFavorites.has(n.node_id));
        const favClass = isFav ? ' nc-card__favorite--on' : '';
        const favTitle = isFav ? 'Remove favorite' : 'Add favorite';
        const favGlyph = isFav ? '\u2605' : '\u2606';

        const signal = local ? '' : this._buildSignal(n);
        const telemetry = local ? '' : this._buildTelemetry(n);
        const meta = this._buildMeta(n);

        return `<div class="nc-card${isFav ? ' nc-card--fav' : ''}" data-node-id="${this._esc(n.node_id)}">
            <div class="nc-card__top">
                <div class="nc-avatar" style="background:${avatarColor}">${shortLabel}</div>
                <div class="nc-card__identity">
                    <div class="nc-card__name">${onlineDot} ${name}</div>
                    <div class="nc-card__heard">${local ? 'Local node' : this._timeAgo(heardAt)}</div>
                </div>
                ${local ? '' : `<button type="button"
                        class="nc-card__favorite${favClass}"
                        data-favorite-toggle
                        aria-label="${favTitle}"
                        aria-pressed="${isFav ? 'true' : 'false'}"
                        title="${favTitle}">${favGlyph}</button>`}
                <span class="nc-proto nc-proto--${proto}">${protoBadge}</span>
            </div>
            ${signal}
            ${telemetry}
            <div class="nc-card__footer">
            ${meta}
            ${this._tracerouteEnabled && proto === 'meshtastic' && !this._isLocal(n) && /^[!]?([0-9a-f]{8})$/i.test(n.node_id) ? '<button type="button" class="nc-trace-trigger" data-traceroute>Traceroute</button>' : ''}
            </div>
        </div>`;
    }

    _buildSignal(n) {
        const parts = [];
        const rssi = n.latest_rssi ?? n.rssi;
        const snr = n.latest_snr ?? n.snr;

        if (rssi != null) {
            const q = this._signalQuality(rssi);
            parts.push(`<span class="nc-chip nc-chip--signal nc-chip--${q.cls}">
                ${this._signalBars(rssi)} ${rssi.toFixed(0)} dBm</span>`);
            if (snr != null) {
                parts.push(`<span class="nc-chip">SNR ${snr.toFixed(1)} dB</span>`);
            }
            parts.push(`<span class="nc-chip nc-chip--quality nc-chip--${q.cls}">${q.label}</span>`);
        }

        if (n.latest_hops != null && n.latest_hops > 0) {
            parts.push(`<span class="nc-chip">${n.latest_hops} hop${n.latest_hops > 1 ? 's' : ''}</span>`);
        }

        return parts.length
            ? `<div class="nc-card__row">${parts.join('')}</div>`
            : '';
    }

    _buildTelemetry(n) {
        const parts = [];
        const voltage = n.latest_voltage;
        const battery = n.latest_battery;
        const temp = n.latest_temperature;
        const humidity = n.latest_humidity;
        const chUtil = n.latest_channel_util;
        const airUtil = n.latest_air_util;
        const alt = n.altitude;

        if (voltage != null) {
            parts.push(`<span class="nc-chip nc-chip--telem">&#9889; ${voltage.toFixed(2)}V</span>`);
        }
        // Credit: javastraat/meshpoint 29368c0 + 5118d16
        if (battery === 101) {
            parts.push(`<span class="nc-chip nc-chip--telem">&#128268; Powered</span>`);
        } else if (battery != null && battery > 0) {
            const bt = this._batteryTier(battery);
            parts.push(`<span class="nc-chip nc-chip--${bt.cls}">${bt.icon} ${battery}%</span>`);
        }
        if (alt != null) {
            const altLabel = window.MeshpointDisplayUnits
                ? window.MeshpointDisplayUnits.formatAltitude(alt)
                : `${Math.round(alt)} ft`;
            if (altLabel) {
                parts.push(`<span class="nc-chip nc-chip--telem">&#9650; ${altLabel}</span>`);
            }
        }
        if (temp != null) {
            const tempLabel = window.MeshpointDisplayUnits
                ? window.MeshpointDisplayUnits.formatTemperature(temp)
                : `${temp.toFixed(1)}\u00B0F`;
            if (tempLabel) {
                parts.push(`<span class="nc-chip nc-chip--telem">&#127777; ${tempLabel}</span>`);
            }
        }
        if (humidity != null) {
            parts.push(`<span class="nc-chip nc-chip--telem">&#128167; ${humidity.toFixed(0)}%</span>`);
        }
        if (chUtil != null) {
            parts.push(`<span class="nc-chip nc-chip--telem">ChUtil ${chUtil.toFixed(1)}%</span>`);
        }
        if (airUtil != null) {
            parts.push(`<span class="nc-chip nc-chip--telem">AirUtil ${airUtil.toFixed(1)}%</span>`);
        }

        return parts.length
            ? `<div class="nc-card__row">${parts.join('')}</div>`
            : '';
    }

    _buildMeta(n) {
        const parts = [];
        if (n.hardware_model) {
            parts.push(`<span class="nc-chip nc-chip--meta">${this._esc(this._hardwareName(n.hardware_model))}</span>`);
        }
        if (n.role != null) {
            parts.push(`<span class="nc-chip nc-chip--meta">${this._roleName(n.role)}</span>`);
        }
        const band = this._bandLabel(n.latest_capture_source);
        if (band) {
            parts.push(`<span class="nc-chip nc-chip--band">${band}</span>`);
        }
        parts.push(`<span class="nc-chip nc-chip--id">!${this._esc(n.node_id)}</span>`);

        return `<div class="nc-card__row nc-card__row--meta">${parts.join('')}</div>`;
    }

    /**
     * Band from a labelled capture_source (serial_433, meshcore_usb_868).
     * Not from frequency_mhz: serial stamps a placeholder frequency today.
     */
    _bandLabel(captureSource) {
        if (!captureSource) return null;
        if (captureSource.endsWith('_433')) return '433 MHz';
        if (captureSource.endsWith('_868')) return '868 MHz';
        return null;
    }

    _signalBars(rssi) {
        const level = rssi > -80 ? 5 : rssi > -95 ? 4 : rssi > -110 ? 3 : rssi > -125 ? 2 : 1;
        let bars = '';
        for (let i = 1; i <= 5; i++) {
            const active = i <= level ? 'active' : '';
            bars += `<span class="nc-bar nc-bar--h${i} ${active}"></span>`;
        }
        return `<span class="nc-bars">${bars}</span>`;
    }

    _signalQuality(rssi) {
        if (rssi > -80) return { label: 'Excellent', cls: 'excellent' };
        if (rssi > -95) return { label: 'Good', cls: 'good' };
        if (rssi > -110) return { label: 'Fair', cls: 'fair' };
        return { label: 'Poor', cls: 'poor' };
    }

    // Credit: javastraat/meshpoint 5118d16
    _batteryTier(pct) {
        if (pct > 50) return { icon: '\u{1F50B}', cls: 'excellent' };
        if (pct > 25) return { icon: '\u{1F50B}', cls: 'fair' };
        return { icon: '\u{1FAAB}', cls: 'poor' };
    }

    // Credit: javastraat/meshpoint 39910a0
    _hardwareName(model) {
        const num = Number(model);
        if (!isNaN(num) && typeof HW_NAMES !== 'undefined') {
            return HW_NAMES[num] || String(model);
        }
        return String(model);
    }

    _roleName(role) {
        const names = {
            0: 'CLIENT', 1: 'CLIENT_MUTE', 2: 'ROUTER',
            3: 'ROUTER_CLIENT', 4: 'REPEATER', 5: 'TRACKER',
            6: 'SENSOR', 7: 'TAK', 8: 'CLIENT_HIDDEN',
            9: 'LOST_AND_FOUND', 10: 'TAK_TRACKER',
        };
        if (typeof role === 'number') return names[role] || `ROLE_${role}`;
        return String(role).toUpperCase();
    }

    _heardMs(ts) {
        if (!ts) return NaN;
        const raw = String(ts).trim();
        const hasTz = /[zZ]$|[+-]\d{2}:\d{2}$/.test(raw);
        const iso = hasTz ? raw : raw.replace(' ', 'T') + 'Z';
        const ms = Date.parse(iso);
        return Number.isNaN(ms) ? NaN : ms;
    }

    _isOnline(lastHeard) {
        const ms = this._heardMs(lastHeard);
        if (Number.isNaN(ms)) return false;
        return (Date.now() - ms) < NodeCards.ONLINE_THRESHOLD_MS;
    }

    _timeAgo(ts) {
        if (!ts) return '--';
        const heardMs = this._heardMs(ts);
        if (Number.isNaN(heardMs)) return '--';
        const diff = Math.floor((Date.now() - heardMs) / 1000);
        if (diff < 60) return 'Now';
        if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
        if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
        return `${Math.floor(diff / 86400)}d ago`;
    }

    _hashColor(str) {
        let hash = 0;
        for (let i = 0; i < str.length; i++) {
            hash = str.charCodeAt(i) + ((hash << 5) - hash);
        }
        const hue = Math.abs(hash) % 360;
        return `hsl(${hue}, 55%, 45%)`;
    }

    _esc(str) {
        const el = document.createElement('span');
        el.textContent = str || '';
        return el.innerHTML;
    }
}
