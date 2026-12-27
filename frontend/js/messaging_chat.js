/**
 * Chat view renderer for interleaved sent/received messages.
 * Handles the message display area, compose bar, auto-scroll,
 * and lazy-loading of older messages.
 */
class MessagingChat {
    constructor(containerEl, onSend) {
        this._container = containerEl;
        this._onSend = onSend;
        this._conversation = null;
        this._messages = [];
        this._generation = 0;
        this._loading = false;
        this._allLoaded = false;
        this._lastDayKey = null;
        this._feedback = new Map();
        this._build();
    }

    clearChat() {
        this._closePaths?.();
        this._generation++;
        this._loading = false;
        this._conversation = null;
        this._messages = [];
        this._allLoaded = false;
        this._renderEmptyState();
        this._headerName.textContent = '';
        this._headerName.classList.remove('msg-chat__name--clickable');
        this._headerSubtitle.textContent = '';
        this._headerBadge.textContent = '';
        this._headerAvatar.textContent = '';
        this._headerAvatar.className = 'msg-chat__avatar';
        this._container.classList.add('msg-chat--empty');
        this._input.disabled = true;
        this._sendBtn.disabled = true;
    }

    setConversation(convo) {
        this._closePaths?.();
        this._generation++;
        this._loading = false;
        this._conversation = convo;
        this._messages = [];
        this._allLoaded = false;

        const keyedTitle = MessagingContacts.keyedChannelTitle(convo.node_id);
        const name = keyedTitle || convo.node_name || convo.node_id || '';
        const isChannel = (convo.node_id || '').startsWith('broadcast:');
        const isUnmapped = (convo.node_id || '').includes(':unmapped:');
        const proto = convo.protocol === 'meshcore' ? 'MC' : 'MT';

        this._headerName.textContent = name;
        this._headerName.classList.toggle('msg-chat__name--clickable', !isChannel);
        this._headerSubtitle.textContent = isUnmapped
            ? "Unmapped channel hash: no local channel matches, can't reply"
            : keyedTitle
                ? 'Matching encryption key · Original channel name unknown'
                : isChannel
                    ? 'Public channel · all listeners on this PSK'
                    : 'Direct message';
        this._headerBadge.textContent = proto;
        this._headerBadge.className = 'msg-chat__protocol-badge ' +
            (convo.protocol === 'meshcore' ? 'msg-chat__protocol-badge--mc' : 'msg-chat__protocol-badge--mt');

        this._headerAvatar.textContent = isChannel ? '#' : this._initials(name);
        this._headerAvatar.className = 'msg-chat__avatar' + (
            isChannel ? ' msg-chat__avatar--channel'
            : convo.protocol === 'meshcore' ? ' msg-chat__avatar--mc'
            : ' msg-chat__avatar--mt'
        );

        this._messagesEl.innerHTML = '';
        this._lastDayKey = null;
        this._container.classList.remove('msg-chat--empty');
        this.updateTransmitState();
        if (!this._input.disabled) this._input.focus();
        this._loadMessages();
    }

    refreshHistory() {
        // A reconnect must not focus the composer or discard an unsent draft.
        this._generation++;
        this._loading = false;
        this._allLoaded = false;
        this._loadMessages(true);
    }

    atBottom() {
        const el = this._messagesEl;
        return el.clientHeight > 0 && el.scrollHeight - el.scrollTop - el.clientHeight < 8;
    }

    latestReceived() {
        return this._messages.reduce((id, m) =>
            m.direction === 'received' && Number.isSafeInteger(m.id) ? Math.max(id, m.id) : id, 0);
    }

    addMessage(msg, follow = true) {
        this._messages.push(msg);
        this._appendBubble(msg);
        if (follow) this._scrollToBottom();
    }

    addOptimisticMessage(text, protocol) {
        const msg = {
            id: Date.now(),
            direction: 'sent',
            text: text,
            node_id: this._conversation?.node_id || '',
            node_name: '',
            protocol: protocol || this._conversation?.protocol || 'meshtastic',
            channel: 0,
            timestamp: new Date().toISOString(),
            status: 'sending...',
            packet_id: '',
        };
        this.addMessage(msg);
        return msg;
    }

    updateMessageStatus(tempId, status, packetId, feedback = {}) {
        const msg = this._messages.find(item => item.id === tempId);
        if (!msg) return;
        msg.status = status;
        if (packetId) msg.packet_id = packetId;
        this._mergeFeedback(msg, feedback);
        this._mergeFeedback(msg, this._feedback.get(packetId) || {});
        const bubble = this._messagesEl.querySelector(`[data-msg-id="${tempId}"]`);
        if (feedback.id != null) msg.id = feedback.id;
        if (bubble) {
            bubble.dataset.msgId = msg.id;
            if (packetId) bubble.dataset.pktId = packetId;
            const meta = bubble.querySelector('.msg-bubble__meta');
            if (meta) {
                if (this._pathAnchor && meta.contains(this._pathAnchor)) this._closePaths();
                meta.innerHTML = this._buildMetaHtml(msg);
            }
        }
    }

    updateMeshcoreFeedback(data) {
        if (data.protocol !== 'meshcore' || !data.packet_id) return;
        const cached = this._feedback.get(data.packet_id) || {};
        this._mergeFeedback(cached, data);
        this._feedback.set(data.packet_id, cached);
        if (this._feedback.size > 128) this._feedback.delete(this._feedback.keys().next().value);
        const msg = this._messages.find(item => item.direction === 'sent'
            && item.protocol === 'meshcore' && item.packet_id === data.packet_id);
        if (msg) this.updateMessageStatus(msg.id, msg.status, msg.packet_id, cached);
    }

    _mergeFeedback(msg, data) {
        if (Number.isInteger(data.heard_repeats) && data.heard_repeats >= 0) {
            msg.heard_repeats = Math.max(msg.heard_repeats || 0, data.heard_repeats);
        }
        if (data.status === 'delivered') msg.status = 'delivered';
    }

    _buildMetaHtml(msg) {
        this._mergeFeedback(msg, this._feedback.get(msg.packet_id) || {});
        const time = msg.timestamp
            ? new Date(msg.timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
        let status = msg.status && !['delivered', 'read'].includes(msg.status) ? msg.status : '';
        if (msg.direction === 'sent' && msg.protocol === 'meshcore') {
            const direct = !(msg.node_id || '').startsWith('broadcast:');
            if (msg.status === 'delivered') status = 'Delivered';
            else if (direct && msg.status === 'sent') status = 'Sent · Delivery unconfirmed';
        }
        let repeat = '';
        if (msg.direction === 'sent' && msg.protocol === 'meshcore'
            && Number.isInteger(msg.heard_repeats) && msg.heard_repeats >= 0) {
            repeat = ` · <button type="button" class="msg-heard" aria-haspopup="dialog" aria-expanded="false" aria-label="Heard ${msg.heard_repeats} repeat${msg.heard_repeats === 1 ? '' : 's'}. Show heard paths">Heard ${msg.heard_repeats} repeat${msg.heard_repeats === 1 ? '' : 's'}</button>`;
        }
        return `${time}${status ? ' · ' + this._esc(status) : ''}${repeat}${this._buildSignalHtml(msg)}`;
    }

    clear() {
        this.clearChat();
    }

    async _loadMessages(refresh = false) {
        if (!this._conversation || this._loading) return;
        const generation = this._generation;
        const existing = refresh ? this._messages.length : 0;
        this._loading = true;

        try {
            const nodeId = encodeURIComponent(this._conversation.node_id);
            const res = await fetch(`/api/messages/conversation/${nodeId}?limit=50`);
            if (!res.ok) return;
            const messages = await res.json();
            if (generation !== this._generation) return;
            // Retain arrivals while history was in flight, without duplicating rows.
            const ids = new Set(messages.map(m => m.id));
            messages.push(...this._messages.slice(existing).filter(m => !ids.has(m.id)));
            this._messages = messages;

            this._messagesEl.innerHTML = '';
            if (messages.length === 0) {
                this._renderConversationEmptyState();
            } else {
                messages.forEach(msg => this._appendBubble(msg));
                this._scrollToBottom();
            }

            if (messages.length < 50) this._allLoaded = true;

            this.onDisplayed?.();
        } catch (e) {
            console.error('Failed to load messages:', e);
        } finally {
            if (generation === this._generation) this._loading = false;
        }
    }

    _renderEmptyState() {
        this._messagesEl.innerHTML = `
            <div class="msg-chat__placeholder">
                <div class="msg-chat__placeholder-icon" aria-hidden="true">
                    <svg viewBox="0 0 64 64" fill="none" xmlns="http://www.w3.org/2000/svg">
                        <path d="M14 18a6 6 0 016-6h24a6 6 0 016 6v18a6 6 0 01-6 6H28l-9 8v-8h-1a6 6 0 01-4-2"
                              stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" />
                        <circle cx="26" cy="27" r="1.8" fill="currentColor" />
                        <circle cx="32" cy="27" r="1.8" fill="currentColor" />
                        <circle cx="38" cy="27" r="1.8" fill="currentColor" />
                    </svg>
                </div>
                <h3 class="msg-chat__placeholder-title">No conversation selected</h3>
                <p class="msg-chat__placeholder-body">
                    ${!window.messagingPanel.canStartConversation()
                        ? 'Choose a channel or direct message in the list to read it.'
                        : 'Choose a conversation in the list, or tap <span class="msg-chat__placeholder-cta">+ New</span> to start a DM.'}
                </p>
                <p class="msg-chat__placeholder-hint">
                    Filter the list with
                    <span class="msg-chat__placeholder-tag msg-chat__placeholder-tag--all">All</span>,
                    <span class="msg-chat__placeholder-tag msg-chat__placeholder-tag--mt">MT</span>
                    (Meshtastic), or
                    <span class="msg-chat__placeholder-tag msg-chat__placeholder-tag--mc">MC</span>
                    (MeshCore). Open a thread to read messages; highlight text
                    to copy like any web page.
                </p>
            </div>
        `;
    }

    _renderConversationEmptyState() {
        this._messagesEl.innerHTML = `
            <div class="msg-chat__placeholder msg-chat__placeholder--inset">
                <div class="msg-chat__placeholder-icon msg-chat__placeholder-icon--small" aria-hidden="true">
                    <svg viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg">
                        <path d="M10 14a4 4 0 014-4h20a4 4 0 014 4v14a4 4 0 01-4 4H22l-7 6v-6h-1a4 4 0 01-4-4V14z"
                              stroke="currentColor" stroke-width="2" stroke-linejoin="round" />
                    </svg>
                </div>
                <p class="msg-chat__placeholder-body">
                    ${!window.messagingPanel.canSend(this._conversation) ? 'No messages in this thread yet.'
                        : 'No messages in this thread yet. Type below and send when you are ready.'}
                </p>
            </div>
        `;
    }

    _initials(name) {
        if (!name) return '?';
        const trimmed = name.trim();
        const parts = trimmed.split(/[\s_\-.]+/).filter(Boolean);
        if (parts.length === 0) return trimmed[0].toUpperCase();
        if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
        return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
    }

    _appendBubble(msg) {
        const empty = this._messagesEl.querySelector('.msg-chat__placeholder');
        if (empty) empty.remove();

        this._insertDaySeparator(msg.timestamp);

        const bubble = document.createElement('div');
        bubble.className = `msg-bubble msg-bubble--${msg.direction}`;
        bubble.dataset.msgId = msg.id;
        if (msg.packet_id) bubble.dataset.pktId = msg.packet_id;

        const senderHtml = this._buildSenderHtml(msg);

        bubble.innerHTML = `
            ${senderHtml}
            <div class="msg-bubble__text">${this._esc(msg.text)}</div>
            <div class="msg-bubble__meta">${this._buildMetaHtml(msg)}</div>
        `;

        this._messagesEl.appendChild(bubble);
    }

    _buildSenderHtml(msg) {
        if (msg.direction !== 'received') return '';
        const name = this._receivedSenderLabel(msg);
        if (!name) return '';
        const nid = this._senderNodeId(msg);
        const attr = nid ? ` data-node-id="${this._esc(nid)}"` : '';
        const cls = nid ? ' msg-bubble__sender--clickable' : '';
        return `<div class="msg-bubble__sender${cls}"${attr}>${this._esc(name)}</div>`;
    }

    /** Real node id for click-through. Channel rows use source_id. */
    _senderNodeId(msg) {
        const nid = msg.node_id || '';
        if (nid.startsWith('broadcast:')) return msg.source_id || null;
        return nid || null;
    }

    _scrollToBottom() {
        requestAnimationFrame(() => {
            this._messagesEl.scrollTop = this._messagesEl.scrollHeight;
        });
    }

    updateTransmitState() {
        const convo = this._conversation;
        // Only refresh an existing placeholder. Keep history, scroll and drafts intact.
        if (this._messagesEl?.querySelector?.('.msg-chat__placeholder')) {
            if (convo) this._renderConversationEmptyState();
            else this._renderEmptyState();
        }
        if (!convo) return;
        const slot = /^broadcast:meshtastic:(\d+)$/.exec(convo.node_id);
        const channel = slot && window.messagingPanel.meshtasticChannel(Number(slot[1]));
        if (slot) {
            this._headerName.textContent = channel?.name || 'Channel ' + slot[1];
            this._headerSubtitle.textContent = channel
                ? 'Meshtastic channel'
                : 'History only. Check this channel in Settings.';
        }
        const disabled = !window.messagingPanel.canSend(convo);
        this._input.disabled = disabled;
        this._sendBtn.disabled = disabled;
        this._input.placeholder = !disabled ? 'Type a message…'
            : convo.node_id?.includes(':unmapped:') ? "Can't reply: no matching local channel"
            : window.meshpointReadOnly ? 'Read-only access'
            : slot && !channel ? 'Channel unavailable'
            : convo.protocol === 'meshcore' ? 'MeshCore TX unavailable' : 'Meshtastic TX unavailable';
    }

    _handleSend() {
        const text = this._input.value.trim();
        if (!text || !window.messagingPanel.canSend(this._conversation)) return;

        this._input.value = '';
        this._onSend(text, this._conversation);
    }

    _build() {
        this._container.classList.add('msg-chat', 'msg-chat--empty');
        this._container.innerHTML = `
            <div class="msg-chat__header">
                <span class="msg-chat__avatar" aria-hidden="true"></span>
                <div class="msg-chat__header-text">
                    <span class="msg-chat__name"></span>
                    <span class="msg-chat__subtitle"></span>
                </div>
                <span class="msg-chat__protocol-badge"></span>
            </div>
            <div class="msg-chat__messages"></div>
            <div class="msg-compose">
                <input class="msg-compose__input" placeholder="Type a message…" disabled maxlength="228" />
                <button class="msg-compose__send" type="button" disabled>
                    <span class="msg-compose__send-label">Send</span>
                    <span class="msg-compose__send-arrow" aria-hidden="true">→</span>
                </button>
            </div>
        `;

        this._headerName = this._container.querySelector('.msg-chat__name');
        this._headerSubtitle = this._container.querySelector('.msg-chat__subtitle');
        this._headerBadge = this._container.querySelector('.msg-chat__protocol-badge');
        this._headerAvatar = this._container.querySelector('.msg-chat__avatar');
        this._messagesEl = this._container.querySelector('.msg-chat__messages');
        this._input = this._container.querySelector('.msg-compose__input');
        this._sendBtn = this._container.querySelector('.msg-compose__send');

        this._renderEmptyState();
        this._setupPaths();

        this._sendBtn.addEventListener('click', () => this._handleSend());
        this._input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                this._handleSend();
            }
        });

        this._messagesEl.addEventListener('scroll', () => {
            if (this.atBottom()) this.onDisplayed?.();
            if (this._messagesEl.scrollTop === 0 && !this._allLoaded) {
                this._loadOlderMessages();
            }
        });

        this._headerName.addEventListener('click', () => {
            if (!this._conversation || !window.nodeDrawer) return;
            const isChannel = (this._conversation.node_id || '').startsWith('broadcast:');
            if (isChannel) return;
            window.nodeDrawer.open({ node_id: this._conversation.node_id });
        });

        this._messagesEl.addEventListener('click', (e) => {
            const el = e.target.closest('.msg-bubble__sender[data-node-id]');
            if (!el || !window.nodeDrawer) return;
            window.nodeDrawer.open({ node_id: el.dataset.nodeId });
        });
    }

    _setupPaths() {
        this._pathRequest = 0;
        const trigger = e => e.target.closest?.('.msg-heard');
        this._messagesEl.addEventListener('pointerover', e => {
            const button = trigger(e);
            if (e.pointerType === 'mouse' && button && button !== this._pathDismissed) {
                clearTimeout(this._pathCloseTimer);
                if (this._pathAnchor !== button) this._openPaths(button);
            }
        });
        this._messagesEl.addEventListener('pointerout', e => {
            const button = trigger(e);
            if (button && !button.contains(e.relatedTarget)) {
                if (this._pathDismissed === button) this._pathDismissed = null;
                this._schedulePathClose();
            }
        });
        this._messagesEl.addEventListener('focusin', e => {
            const button = trigger(e);
            if (button) this._openPaths(button);
        });
        this._messagesEl.addEventListener('focusout', e => {
            if (trigger(e) && !this._pathPanel?.contains(e.relatedTarget)) this._schedulePathClose();
        });
        this._messagesEl.addEventListener('keydown', e => {
            if (trigger(e) && this._pathPanel && e.key === 'Tab' && !e.shiftKey) {
                e.preventDefault();
                this._pathPanel.querySelector('button').focus();
            }
        });
        this._messagesEl.addEventListener('click', e => {
            const button = trigger(e);
            if (!button) return;
            if (this._pathAnchor === button && this._pathPinned) this._closePaths();
            else { this._pathPinned = true; this._openPaths(button); }
        });
        document.addEventListener('pointerdown', e => {
            if (!e.target.closest?.('.msg-heard, .msg-paths')) this._closePaths();
        });
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape' && this._pathPanel) {
                const anchor = this._pathAnchor;
                this._closePaths();
                // Avoid reopening through focusin when restoring focus.
                if (anchor && document.activeElement !== anchor) {
                    this._suppressPathFocus = true;
                    anchor.focus();
                    this._suppressPathFocus = false;
                }
            }
        });
        this._messagesEl.addEventListener('scroll', () => this._closePaths());
        window.addEventListener('resize', () => this._closePaths());
    }

    _schedulePathClose() {
        clearTimeout(this._pathCloseTimer);
        this._pathCloseTimer = setTimeout(() => {
            if (!this._pathPinned && !this._pathPanel?.matches(':hover')
                && !this._pathPanel?.contains(document.activeElement)) this._closePaths();
        }, 220);
    }

    _closePaths() {
        clearTimeout(this._pathCloseTimer);
        this._pathRequest = (this._pathRequest || 0) + 1;
        if (this._pathAnchor) this._pathDismissed = this._pathAnchor;
        this._pathAnchor?.setAttribute('aria-expanded', 'false');
        this._pathAnchor?.removeAttribute('aria-controls');
        this._pathPanel?.remove();
        this._pathPanel = null;
        this._pathAnchor = null;
        this._pathPinned = false;
    }

    async _openPaths(button) {
        if (this._suppressPathFocus) return;
        clearTimeout(this._pathCloseTimer);
        if (this._pathAnchor === button) return;
        const pinned = this._pathPinned;
        this._closePaths();
        this._pathPinned = pinned;
        const row = button.closest('[data-msg-id]');
        if (!row) return;
        const id = row.dataset.msgId;
        const msg = this._messages.find(item => String(item.id) === id);
        this._pathAnchor = button;
        button.setAttribute('aria-expanded', 'true');
        button.setAttribute('aria-controls', 'msg-heard-paths');
        const panel = document.createElement('section');
        panel.className = 'msg-paths';
        panel.id = 'msg-heard-paths';
        panel.setAttribute('role', 'dialog');
        panel.setAttribute('aria-label', 'Heard paths');
        panel.innerHTML = '<header class="msg-paths__header"><strong>Heard paths</strong><button type="button" class="msg-paths__close" aria-label="Close heard paths"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 4 8 8M12 4l-8 8"/></svg></button></header><div class="msg-paths__body" aria-live="polite"><p class="msg-paths__empty">Loading saved paths…</p></div><footer>Signal received here · names matched locally.</footer>';
        this._pathPanel = panel;
        document.body.appendChild(panel);
        panel.querySelector('.msg-paths__close').addEventListener('click', () => {
            this._closePaths();
            this._suppressPathFocus = true;
            button.focus();
            this._suppressPathFocus = false;
        });
        panel.addEventListener('pointerenter', () => clearTimeout(this._pathCloseTimer));
        panel.addEventListener('pointerleave', () => this._schedulePathClose());
        panel.addEventListener('focusout', e => {
            if (!panel.contains(e.relatedTarget) && e.relatedTarget !== button) this._closePaths();
        });
        this._positionPaths();
        const request = this._pathRequest;
        try {
            if (!msg?.packet_id) throw new Error('Message still saving');
            const response = await fetch(`/api/messages/${encodeURIComponent(id)}/heard-paths`);
            if (!response.ok) throw new Error('Unavailable');
            const data = await response.json();
            if (this._pathRequest !== request || !button.isConnected) return;
            panel.querySelector('.msg-paths__body').innerHTML = this._pathsHtml(data);
        } catch (_) {
            if (this._pathRequest !== request) return;
            panel.querySelector('.msg-paths__body').innerHTML = '<p class="msg-paths__empty">Paths unavailable. Close and reopen to retry.</p>';
        }
        if (this._pathRequest === request) this._positionPaths();
    }

    _positionPaths() {
        if (!this._pathPanel || !this._pathAnchor) return;
        const a = this._pathAnchor.getBoundingClientRect();
        const panel = this._pathPanel;
        const width = panel.offsetWidth;
        const height = panel.offsetHeight;
        panel.style.left = Math.max(12, Math.min(a.right - width, window.innerWidth - width - 12)) + 'px';
        const above = a.top - height - 8;
        panel.style.top = Math.max(12, Math.min(above >= 12 ? above : a.bottom + 8,
            window.innerHeight - height - 12)) + 'px';
    }

    _pathsHtml(data) {
        const observations = Array.isArray(data.observations) ? data.observations : [];
        if (!observations.length) return `<p class="msg-paths__empty">${data.recorded
            ? 'No repeated paths heard yet.' : 'Path details weren’t recorded for this message.'}</p>`;
        const metric = (value, unit) => Number.isFinite(value) ? `${this._esc(String(value))} <small>${unit}</small>` : 'Unavailable';
        const rows = observations.map(observation => {
            const hops = (observation.hops || []).map(hop => {
                const label = hop.name || (hop.ambiguous ? 'Ambiguous repeater' : 'Unknown repeater');
                return `<li><span class="msg-paths__node">${this._esc(label)}</span><code>${this._esc(hop.id)}</code></li>`;
            }).join('');
            return `<li class="msg-paths__copy"><ol class="msg-paths__route" aria-label="Reported repeater path">${hops}<li class="msg-paths__here"><span class="msg-paths__node">Your radio</span></li></ol><dl class="msg-paths__signal"><div><dt>RSSI</dt><dd>${metric(observation.rssi, 'dBm')}</dd></div><div><dt>SNR</dt><dd>${metric(observation.snr, 'dB')}</dd></div></dl></li>`;
        }).join('');
        const count = Number.isInteger(data.count) ? data.count : observations.length;
        return `<p class="msg-paths__summary">${count} heard ${count === 1 ? 'copy' : 'copies'}${observations.length < count ? ' · first ' + observations.length + ' saved' : ''}</p><ul class="msg-paths__copies">${rows}</ul>`;
    }

    async _loadOlderMessages() {
        if (!this._conversation || this._loading || this._allLoaded) return;
        if (this._messages.length === 0) return;
        const generation = this._generation;
        this._loading = true;

        try {
            const oldest = this._messages[0];
            const nodeId = encodeURIComponent(this._conversation.node_id);
            const res = await fetch(
                `/api/messages/conversation/${nodeId}?limit=50&before=${oldest.timestamp}`
            );
            const older = await res.json();
            if (generation !== this._generation) return;
            if (older.length === 0) {
                this._allLoaded = true;
                return;
            }

            const scrollBefore = this._messagesEl.scrollHeight;
            const frag = document.createDocumentFragment();
            let prevKey = null;
            older.forEach(msg => {
                const key = msg.timestamp ? this._dayKey(msg.timestamp) : null;
                if (key && key !== prevKey) {
                    const sep = this._buildDaySeparatorEl(msg.timestamp);
                    frag.appendChild(sep);
                    prevKey = key;
                }
                frag.appendChild(this._buildBubbleEl(msg));
            });

            const firstExistingKey = this._messages[0]?.timestamp
                ? this._dayKey(this._messages[0].timestamp) : null;
            if (prevKey && prevKey === firstExistingKey) {
                const existingSep = this._messagesEl.querySelector('.msg-day-separator');
                if (existingSep) existingSep.remove();
            }

            this._messagesEl.prepend(frag);
            this._messages = [...older, ...this._messages];

            const scrollAfter = this._messagesEl.scrollHeight;
            this._messagesEl.scrollTop = scrollAfter - scrollBefore;
        } catch (e) {
            console.error('Failed to load older messages:', e);
        } finally {
            if (generation === this._generation) this._loading = false;
        }
    }

    _buildBubbleEl(msg) {
        const bubble = document.createElement('div');
        bubble.className = `msg-bubble msg-bubble--${msg.direction}`;
        bubble.dataset.msgId = msg.id;
        if (msg.packet_id) bubble.dataset.pktId = msg.packet_id;
        const senderHtml = this._buildSenderHtml(msg);

        bubble.innerHTML = `
            ${senderHtml}
            <div class="msg-bubble__text">${this._esc(msg.text)}</div>
            <div class="msg-bubble__meta">${this._buildMetaHtml(msg)}</div>
        `;
        return bubble;
    }

    updateBubbleSignal(packetId, rssi, snr, rxCount) {
        const bubble = this._messagesEl.querySelector(`[data-pkt-id="${packetId}"]`);
        if (!bubble) return;

        const meta = bubble.querySelector('.msg-bubble__meta');
        if (!meta) return;

        const sig = meta.querySelector('.msg-signal');
        if (sig) sig.remove();
        const rx = meta.querySelector('.msg-rx-count');
        if (rx) rx.remove();

        const fakeMsg = { direction: 'received', rssi, snr, rx_count: rxCount };
        meta.insertAdjacentHTML('beforeend', this._buildSignalHtml(fakeMsg));
    }

    _buildSignalHtml(msg) {
        if (msg.direction === 'sent' || msg.rssi == null) return '';

        const rssi = msg.rssi;
        const snr = msg.snr;
        const level = rssi > -80 ? 5 : rssi > -95 ? 4 : rssi > -110 ? 3 : rssi > -125 ? 2 : 1;
        const cls = level >= 4 ? 'excellent' : level === 3 ? 'good' : level === 2 ? 'fair' : 'poor';

        let bars = '';
        for (let i = 1; i <= 5; i++) {
            const active = i <= level ? 'active' : '';
            bars += `<span class="sig-bar sig-bar--h${i} ${active}"></span>`;
        }

        const snrStr = snr != null ? ` · ${snr.toFixed(1)} dB` : '';
        const rxStr = (msg.rx_count || 1) > 1
            ? `<span class="msg-rx-count" title="Received via ${msg.rx_count} RF paths">×${msg.rx_count}</span>`
            : '';
        return `<span class="msg-signal msg-signal--${cls}">${bars}<span class="msg-signal__val">${rssi.toFixed(1)}${snrStr}</span></span>${rxStr}`;
    }

    _insertDaySeparator(ts) {
        if (!ts) return;
        const key = this._dayKey(ts);
        if (key === this._lastDayKey) return;
        this._lastDayKey = key;

        const d = new Date(ts);
        const now = new Date();
        const sameDay = d.getFullYear() === now.getFullYear()
            && d.getMonth() === now.getMonth()
            && d.getDate() === now.getDate();

        let label;
        if (sameDay) {
            label = 'Today';
        } else {
            const yesterday = new Date(now);
            yesterday.setDate(yesterday.getDate() - 1);
            const sameYesterday = d.getFullYear() === yesterday.getFullYear()
                && d.getMonth() === yesterday.getMonth()
                && d.getDate() === yesterday.getDate();
            if (sameYesterday) {
                label = 'Yesterday';
            } else {
                label = d.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
            }
        }

        const div = document.createElement('div');
        div.className = 'msg-day-separator';
        div.textContent = label;
        this._messagesEl.appendChild(div);
    }

    _buildDaySeparatorEl(ts) {
        const d = new Date(ts);
        const now = new Date();
        const sameDay = d.getFullYear() === now.getFullYear()
            && d.getMonth() === now.getMonth()
            && d.getDate() === now.getDate();

        let label;
        if (sameDay) {
            label = 'Today';
        } else {
            const yesterday = new Date(now);
            yesterday.setDate(yesterday.getDate() - 1);
            const sameYesterday = d.getFullYear() === yesterday.getFullYear()
                && d.getMonth() === yesterday.getMonth()
                && d.getDate() === yesterday.getDate();
            label = sameYesterday
                ? 'Yesterday'
                : d.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
        }

        const div = document.createElement('div');
        div.className = 'msg-day-separator';
        div.textContent = label;
        return div;
    }

    _dayKey(ts) {
        const d = new Date(ts);
        return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
    }

    _receivedSenderLabel(msg) {
        let name = (msg.node_name || '').trim();
        if (name.startsWith('broadcast:')) name = '';
        if (name.toLowerCase() === 'broadcast') name = '';
        if (!name && msg.source_id) {
            const sid = String(msg.source_id);
            if (sid && sid !== 'ffffffff' && !sid.startsWith('broadcast')) {
                name = sid.length > 6 ? `!${sid.slice(-4)}` : sid;
            }
        }
        if (!name) {
            const nid = msg.node_id || '';
            if (!nid.startsWith('broadcast:')) name = nid;
        }
        return name;
    }

    _esc(str) {
        const el = document.createElement('span');
        el.textContent = str || '';
        return el.innerHTML;
    }
}
