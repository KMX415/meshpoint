/**
 * Main messaging panel controller for the local Meshpoint dashboard.
 * Manages the two-column layout (sidebar + chat), tab switching,
 * protocol filtering, monitor mode, WebSocket event routing, and
 * send orchestration.
 */
class MessagingPanel {
    constructor() {
        this._initialized = false;
        this._contacts = null;
        this._chat = null;
        this._activeConvo = null;
        this._monitorMode = false;
        this._txStatus = null;
        this._statusRevision = 0;
    }

    init() {
        if (this._initialized) return;
        this._initialized = true;

        const panel = document.getElementById('messaging-panel');
        if (!panel) return;

        panel.innerHTML = `
            <div id="msg-tx-banner" class="msg-tx-banner" style="display:none"></div>
            <div class="messaging">
                <aside class="msg-sidebar">
                    <header class="msg-sidebar__header">
                        <div class="msg-sidebar__title-row">
                            <span class="msg-sidebar__title">Messages</span>
                            <span class="msg-sidebar__subtitle">Channels &amp; direct conversations</span>
                        </div>
                        <div class="msg-sidebar__actions">
                            <button class="msg-icon-btn" id="msg-monitor-btn" type="button" title="Monitor: show overheard DMs" aria-label="Monitor mode">
                                <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                                    <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/>
                                    <circle cx="12" cy="12" r="2.5"/>
                                </svg>
                            </button>
                            <button class="msg-pill-btn msg-pill-btn--accent" id="msg-new-btn" hidden disabled type="button">
                                <span aria-hidden="true">＋</span> New
                            </button>
                        </div>
                    </header>
                    <div class="msg-protocol-toggle" role="tablist" aria-label="Filter conversations by protocol">
                        <button class="msg-protocol-toggle__btn msg-protocol-toggle__btn--active" data-filter="all"        role="tab" aria-selected="true">All</button>
                        <button class="msg-protocol-toggle__btn"                                  data-filter="meshtastic" role="tab" aria-selected="false">MT</button>
                        <button class="msg-protocol-toggle__btn"                                  data-filter="meshcore"   role="tab" aria-selected="false">MC</button>
                    </div>
                    <div class="msg-sidebar__list" id="msg-convo-list"></div>
                </aside>
                <div class="msg-chat msg-chat--empty" id="msg-chat-area"></div>
            </div>
        `;

        const listEl = document.getElementById('msg-convo-list');
        const chatEl = document.getElementById('msg-chat-area');

        this._contacts = new MessagingContacts(listEl, (convo) => this._onConversationSelected(convo));
        this._chat = new MessagingChat(chatEl, (text, convo) => this._onSendMessage(text, convo));

        document.getElementById('msg-new-btn').addEventListener('click', () => {
            if (this.canStartConversation()) this._contacts.openContactPicker();
        });

        document.getElementById('msg-monitor-btn').addEventListener('click', () => {
            this._monitorMode = !this._monitorMode;
            const btn = document.getElementById('msg-monitor-btn');
            btn.classList.toggle('msg-icon-btn--active', this._monitorMode);
            btn.setAttribute('aria-pressed', this._monitorMode ? 'true' : 'false');
            btn.title = this._monitorMode
                ? 'Monitor ON: showing overheard DMs'
                : 'Monitor: show overheard DMs';
            this._loadInitialConversations();
        });

        panel.querySelectorAll('.msg-protocol-toggle__btn').forEach(btn => {
            btn.addEventListener('click', () => {
                panel.querySelectorAll('.msg-protocol-toggle__btn').forEach(b => {
                    b.classList.remove('msg-protocol-toggle__btn--active');
                    b.setAttribute('aria-selected', 'false');
                });
                btn.classList.add('msg-protocol-toggle__btn--active');
                btn.setAttribute('aria-selected', 'true');
                this._contacts.setFilter(btn.dataset.filter);
            });
        });

        this._alerts = new MessageNotifications(convo => this._openInbox(convo));
        this._contacts.onDelete = () => this._syncSidebarBadge();
        this._chat.onDisplayed = () => this._scheduleRead();
        this._setupWebSocket();
        const refresh = () => {
            if (document.hidden || !document.hasFocus()) return;
            this._loadStatus();
            this._loadInitialConversations();
            this._scheduleRead();
        };
        window.addEventListener('focus', refresh);
        document.addEventListener('visibilitychange', refresh);
        window.addEventListener('storage', e => {
            if (e.key === 'meshpoint:messages:read') this._loadInitialConversations();
        });
        this._loadInitialConversations();
        this._loadStatus();
    }

    onActivated() {
        if (!this._initialized) this.init();
        this._loadStatus();
        this._loadInitialConversations();
        if (this._followOnReturn) {
            this._chat._scrollToBottom();
            this._followOnReturn = false;
        }
        this._scheduleRead();
    }

    async _loadInitialConversations() {
        await this._contacts.load(this._monitorMode);
        this._chat?.updateTransmitState();
        this._syncSidebarBadge();
    }

    _openInbox(convo) {
        const unread = this._contacts.unreadDMs();
        const target = convo || (unread.length === 1 ? unread[0] : null);
        window.sidebar._router.navigate('messages');
        document.querySelector('#messaging-panel [data-filter="all"]')?.click();
        this._contacts.setActive(target?.node_id || null);
        this._onConversationSelected(target);
    }

    _viewing(nodeId) {
        return !!nodeId && this._activeConvo?.node_id === nodeId &&
            window.sidebar._router.currentRoute() === 'messages' &&
            !document.hidden && document.hasFocus() && this._chat.atBottom();
    }

    _scheduleRead() {
        if (this._frame || window.meshpointReadOnly) return;
        this._frame = requestAnimationFrame(async () => {
            this._frame = null;
            const id = this._activeConvo?.node_id;
            if (!this._viewing(id) || this._chat._loading) return;
            const through = this._chat.latestReceived();
            if (!through || this._readThrough === through) return;
            this._readThrough = through;
            try {
                if (!await this._contacts.markConversationRead(id, through)) {
                    this._readThrough = null;
                    return;
                }
                this._alerts.dismiss(id, through);
                try { localStorage.setItem('meshpoint:messages:read', String(Date.now())); } catch {}
                await this._loadInitialConversations();
            } catch {
                this._readThrough = null;
            }
        });
    }

    openConversation(convo) {
        if (!this._initialized) this.init();
        this._onConversationSelected(convo);
    }

    _onConversationSelected(convo) {
        this._followOnReturn = false;
        if (!convo) {
            this._activeConvo = null;
            this._chat.clearChat();
            return;
        }
        this._activeConvo = convo;
        this._chat.setConversation(convo);
        this._contacts.setActive(convo.node_id);
    }

    async _onSendMessage(text, convo) {
        const route = this._sendRoute(convo);
        if (!route) return;

        const tempMsg = this._chat.addOptimisticMessage(text, convo.protocol);

        try {
            const body = {
                text: text,
                protocol: convo.protocol,
                ...route,
            };

            const res = await fetch('/api/messages/send', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });

            if (!res.ok) {
                const errBody = await res.json().catch(() => ({}));
                const reason = errBody.detail || errBody.error || `HTTP ${res.status}`;
                this._chat.updateMessageStatus(tempMsg.id, `failed: ${reason}`, '');
                return;
            }

            const result = await res.json();
            if (result.success) {
                this._chat.updateMessageStatus(tempMsg.id, result.status || 'sent', result.packet_id, result);
                this._contacts.addOrUpdateConversation({
                    node_id: convo.node_id,
                    node_name: convo.node_name,
                    protocol: convo.protocol,
                    text: text,
                    direction: 'sent',
                    timestamp: new Date().toISOString(),
                });
            } else {
                const reason = result.error || 'unknown error';
                this._chat.updateMessageStatus(tempMsg.id, `failed: ${reason}`, '');
            }
        } catch (e) {
            console.error('Send failed:', e);
            this._chat.updateMessageStatus(tempMsg.id, 'network error', '');
        }
    }

    _setupWebSocket() {
        window.concentratorWS.on('message_repeats', (data) => {
            this._chat.updateMeshcoreFeedback(data);
        });
        window.concentratorWS.on('disconnected', () => {
            this._statusRevision++;
            this._applyStatus(null);
        });
        window.concentratorWS.on('connected', () => {
            this._loadStatus();
            this._loadInitialConversations();
            if (this._activeConvo) {
                this._chat.refreshHistory();
                this._followOnReturn = window.sidebar._router.currentRoute() !== 'messages';
            }
        });
        window.concentratorWS.on('message_received', (data) => {
            if (!data.node_id || !this._alerts.accept(data)) return;
            const isOverheard = data.direction === 'overheard';

            if (isOverheard && !this._monitorMode) {
                return;
            }

            const viewing = this._viewing(data.node_id);
            if (data.node_id === this._activeConvo?.node_id) {
                const chParts = (data.node_id || '').split(':');
                const chIdx = chParts.length >= 3 ? parseInt(chParts[2], 10) || 0 : 0;
                const msg = {
                    id: data.id,
                    direction: data.direction || 'received',
                    text: data.text,
                    node_id: data.node_id,
                    node_name: data.node_name || '',
                    protocol: data.protocol || 'meshtastic',
                    channel: chIdx,
                    timestamp: new Date().toISOString(),
                    status: 'delivered',
                    packet_id: data.packet_id || '',
                    source_id: data.source_id || '',
                    destination_id: data.destination_id || '',
                };
                if (data.rssi != null) msg.rssi = data.rssi;
                if (data.snr != null) msg.snr = data.snr;
                const away = window.sidebar._router.currentRoute() !== 'messages';
                this._chat.addMessage(msg, away || this._chat.atBottom());
                if (away) this._followOnReturn = true;
                this._scheduleRead();
            }
            this._contacts.addOrUpdateConversation(data);
            this._syncSidebarBadge();
            if (!viewing && data.direction === 'received') this._alerts.notify(data);
        });

        window.concentratorWS.on('message_updated', (data) => {
            if (this._activeConvo && data.node_id === this._activeConvo.node_id) {
                this._chat.updateBubbleSignal(
                    data.packet_id, data.rssi, data.snr, data.rx_count
                );
            }
        });

        window.concentratorWS.on('message_sent', (data) => {
            this._contacts.addOrUpdateConversation({
                ...data,
                direction: 'sent',
            });
        });
    }

    canSend(target) {
        return this._sendRoute(target) !== null;
    }

    meshtasticChannel(slot) {
        return this._contacts?._channels.find(ch =>
            ch.protocol === 'meshtastic' && ch.channel === slot);
    }

    _sendRoute(target) {
        if (window.meshpointReadOnly || !target || target.node_id?.includes(':unmapped:')) return null;
        const id = target.node_id || '';
        const broadcast = target.is_broadcast || id.startsWith('broadcast:');
        const destination = broadcast ? 'broadcast' : target.node_id;
        if (target.protocol === 'meshcore') {
            const mc = this._txStatus?.meshcore;
            return mc?.enabled === true && mc.connected === true
                ? { destination, channel: target.channel ?? 0 } : null;
        }
        if (target.protocol !== 'meshtastic') return null;
        const mt = this._txStatus?.meshtastic;
        // Serial sticks can still serve direct messages without a concentrator.
        const serialDM = id && !broadcast && mt?.serial_dm === true;
        if (!serialDM && !(mt?.enabled === true && mt.node_id)) return null;
        if (!broadcast) return { destination, channel: target.channel ?? 0 };

        // History rows may have no channel field. Never substitute the public
        // channel for a missing slot, even when replying from a notification.
        const keyed = /^broadcast:meshtastic:keyed:(\d+):0x([0-9a-f]{2})$/i.exec(id);
        const match = keyed || /^broadcast:meshtastic:(\d+)$/.exec(id);
        if (!match) return null;
        const channel = Number(match[1]);
        if (!this.meshtasticChannel(channel)) return null;
        return keyed ? { destination, channel, echo_hash: parseInt(keyed[2], 16) } : { destination, channel };
    }

    canStartConversation() {
        return this.canSend({protocol: 'meshtastic'}) || this.canSend({protocol: 'meshcore'}) ||
            (!window.meshpointReadOnly && this._txStatus?.meshtastic?.serial_dm === true);
    }

    async _loadStatus() {
        const revision = ++this._statusRevision;
        let status = null;
        try {
            const res = await fetch('/api/messages/status?include_name=false', {cache: 'no-store'});
            if (res.ok) status = await res.json();
        } catch { /* Keep history available while TX status is unknown. */ }
        if (revision === this._statusRevision) this._applyStatus(status);
    }

    _applyStatus(status) {
        this._txStatus = status;
        const button = document.getElementById('msg-new-btn');
        if (button) {
            button.disabled = !this.canStartConversation();
            button.hidden = button.disabled;
        }
        this._chat?.updateTransmitState?.();
        this._renderTxBanner(status);
        this.onTransmitChange?.(status);
    }

    _renderTxBanner(status) {
        const banner = document.getElementById('msg-tx-banner');
        if (!banner) return;

        if (!status) {
            banner.style.display = 'block';
            banner.className = 'msg-tx-banner msg-tx-banner--error';
            banner.innerHTML = 'TX status unavailable';
            return;
        }

        const mt = status.meshtastic || {};
        const mc = status.meshcore || {};

        if (!mt.enabled && !mt.serial_dm && !(mc.enabled && mc.connected)) {
            banner.style.display = 'block';
            banner.className = 'msg-tx-banner msg-tx-banner--warn';
            banner.textContent = 'Receive only. No transmitter is currently available.';
            return;
        }

        if (mt.enabled && !mt.node_id) {
            banner.style.display = 'block';
            banner.className = 'msg-tx-banner msg-tx-banner--warn';
            // Credit: javastraat/meshpoint a9b89eb
            banner.innerHTML = 'Node ID not set. <a href="#/configuration/transmit">Set in Transmit settings</a>.';
            return;
        }

        banner.style.display = 'none';
    }

    /**
     * Single source of truth for the sidebar Messages badge.
     * Recomputes from MessagingContacts._conversations[].unread_count
     * (DM-only, see getDmUnreadTotal). Call after any state change
     * that could have moved the total: initial load, live message
     * received, conversation marked read.
     */
    _syncSidebarBadge() {
        this._alerts?.setCount(this._contacts.getDmUnreadTotal());
        const badge = document.getElementById('msg-unread-badge');
        if (!badge) return;
        const total = this._contacts ? this._contacts.getDmUnreadTotal() : 0;
        if (total > 0) {
            badge.textContent = String(total);
            badge.style.display = 'inline-block';
        } else {
            badge.textContent = '';
            badge.style.display = 'none';
        }
    }

    /**
     * Backwards-compat shim for the sidebar controller, which calls
     * this when the user navigates to the Messages route. With the
     * server-driven unread model the badge no longer needs to be
     * force-cleared on tab activation: clearing only happens when a
     * specific conversation is opened. Just resync from current
     * state so a stale badge from before the user clicked away gets
     * recomputed.
     */
    resetUnreadBadge() {
        this._syncSidebarBadge();
    }
}

window.messagingPanel = new MessagingPanel();
