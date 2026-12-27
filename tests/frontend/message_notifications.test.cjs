const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function fixture(storage = new Map()) {
    const elements = new Map();
    function element(id) {
        if (!elements.has(id)) elements.set(id, {
            hidden: true, textContent: '', style: {}, setAttribute() {},
            elements: { namedItem: name => element(name) },
            querySelector: selector => element(id + selector),
        });
        return elements.get(id);
    }
    const events = {}, sounds = [], reads = [], frames = [];
    const window = {
        addEventListener() {},
        sidebar: { _router: { currentRoute: () => window.route } },
        concentratorWS: { on: (name, fn) => { events[name] = fn; } },
        soundEngine: { playMessage: (...args) => sounds.push(args) },
    };
    const document = {
        hidden: false, hasFocus: () => !window.blurred,
        getElementById: element, addEventListener() {},
    };
    const ctx = vm.createContext({
        window, document, console, navigator: {}, clearTimeout,
        requestAnimationFrame: fn => frames.push(fn),
        setTimeout: (fn, ms) => ms < 100 ? setTimeout(fn, 0) : null,
        localStorage: {
            getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v),
        },
        fetch: async (url, opts) => {
            if (opts?.method === 'POST') reads.push(url);
            return { ok: true, json: async () => [] };
        },
    });
    for (const name of ['message_notifications', 'messaging_contacts', 'messaging_chat', 'messaging']) {
        vm.runInContext(fs.readFileSync(path.resolve(__dirname, '../../frontend/js', name + '.js'), 'utf8'), ctx);
    }
    const panel = window.messagingPanel;
    panel._alerts = new window.MessageNotifications(() => {});
    panel._contacts = vm.runInContext('new MessagingContacts({ querySelectorAll: () => [] }, null)', ctx);
    panel._contacts.render = () => {};
    panel._chat = vm.runInContext('Object.create(MessagingChat.prototype)', ctx);
    Object.assign(panel._chat, {
        _messages: [], _messagesEl: { clientHeight: 80, scrollHeight: 80, scrollTop: 0 },
        _appendBubble() {}, _scrollToBottom() {},
    });
    panel._setupWebSocket();
    const dm = { id: 10, direction: 'received', node_id: 'one', node_name: 'Demo',
        protocol: 'meshtastic', text: 'private text' };
    return { panel, window, document, element, events, dm, reads, sounds, frames, ctx,
        send: overrides => events.message_received({ ...dm, ...overrides }) };
}

test('fresh dashboard counts DMs, groups repeats and keeps content private', () => {
    const { panel, element, send, sounds } = fixture();
    send();
    send();
    send({ id: 11 });
    assert.equal(element('message-inboxspan').textContent, '2');
    assert.equal(element('msg-unread-badge').textContent, '2');
    assert.equal(element('message-popupstrong').textContent, '2 new direct messages');
    assert.doesNotMatch(element('message-popupspan').textContent, /private text/);
    element('message-popup[data-dismiss]').onclick();
    assert.equal(panel._contacts.getDmUnreadTotal(), 2);
    assert.equal(element('message-popup').hidden, true);
    assert.deepEqual(sounds, []);
});

test('sent, overheard, updates and channel traffic do not notify by default', () => {
    const { events, send, element, panel } = fixture();
    send({ direction: 'overheard' });
    send({ id: 11, direction: 'sent' });
    events.message_updated({ node_id: 'one' });
    events.message_sent({ node_id: 'two' });
    send({ id: 12, node_id: 'broadcast:meshtastic:0' });
    assert.equal(panel._contacts.getDmUnreadTotal(), 0);
    assert.equal(element('message-popup').hidden, true);
});

test('a selected DM stays unread away from Messages, hidden, blurred or scrolled up', async () => {
    const { panel, send, window, document, frames, reads } = fixture();
    panel._activeConvo = { node_id: 'one' };
    panel._contacts._activeNodeId = 'one';
    send();
    await frames.shift()();
    window.route = 'messages';
    document.hidden = true;
    send({ id: 11 });
    await frames.shift()();
    document.hidden = false;
    window.blurred = true;
    send({ id: 12 });
    await frames.shift()();
    window.blurred = false;
    panel._chat._messagesEl.scrollHeight = 200;
    send({ id: 13 });
    await frames.shift()();
    assert.equal(panel._contacts.getDmUnreadTotal(), 4);
    assert.deepEqual(reads, []);
    panel._chat._messagesEl.scrollTop = 120;
    panel._scheduleRead();
    await frames.shift()();
    assert.deepEqual(reads, ['/api/messages/conversation/one/read?through_id=13']);
    assert.equal(panel._contacts.getDmUnreadTotal(), 0);
});

test('read-only sessions and navigation before paint never send read markers', async () => {
    const { panel, window, frames, reads, send } = fixture();
    window.route = 'messages';
    panel._activeConvo = { node_id: 'one' };
    send();
    window.route = 'dashboard';
    await frames.shift()();
    window.route = 'messages';
    window.meshpointReadOnly = true;
    send({ id: 11 });
    assert.equal(frames.length, 0);
    assert.deepEqual(reads, []);
});

test('channel opt-in and previews are separate from DM counts', () => {
    const { panel, element, send } = fixture();
    Object.assign(panel._alerts.prefs, { channelPopup: true, preview: true });
    send({ node_id: 'broadcast:meshcore:1', protocol: 'meshcore', text: '<b>test</b>' });
    assert.equal(element('message-popupspan').textContent, 'MeshCore · Demo · <b>test</b>');
    assert.equal(panel._contacts.getDmUnreadTotal(), 0);
});

test('message sounds default off, honor focus, cooldown, channel selection and tab coordination', async () => {
    const storage = new Map();
    const a = fixture(storage), b = fixture(storage);
    a.window.blurred = true;
    a.send();
    assert.equal(storage.size, 0);
    for (const f of [a,b]) Object.assign(f.panel._alerts.prefs, { sound: true, volume: 32, tone: 'ping' });
    b.send();
    assert.equal(storage.size, 0);
    b.document.hidden = true;
    b.send({ id: 11, node_id: 'broadcast:meshcore:0' });
    assert.equal(storage.size, 0);
    a.send({ id: 12 });
    b.send({ id: 12 });
    a.send({ id: 13 });
    await new Promise(resolve => setTimeout(resolve, 10));
    assert.deepEqual([...a.sounds, ...b.sounds], [['ping', 32]]);
    assert.doesNotMatch(JSON.stringify([...storage]), /private text|Demo/);
});

test('corrupt stored settings cannot turn on sound or previews', () => {
    const f = fixture(new Map([['meshpoint:message-alerts:v1', '{"sound":"yes","preview":1,"volume":999}']]));
    assert.equal(f.panel._alerts.prefs.sound, false);
    assert.equal(f.panel._alerts.prefs.preview, false);
    assert.equal(f.panel._alerts.prefs.volume, 50);
});

test('reconnect seeds the badge silently from history and ignores broadcasts', async () => {
    const { ctx, panel, element, sounds, events } = fixture();
    ctx.fetch = async url => ({ ok: true, json: async () => url.endsWith('channels') ? [] :
        [{ node_id: 'peer', unread_count: 2 }, { node_id: 'broadcast:meshcore', unread_count: 40 }] });
    events.connected();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(panel._contacts.getDmUnreadTotal(), 2);
    assert.equal(element('message-popup').hidden, true);
    assert.deepEqual(sounds, []);
});

test('a delayed history response cannot replace a different conversation', async () => {
    const { ctx, panel } = fixture();
    const chat = panel._chat;
    chat._conversation = { node_id: 'old' };
    chat._generation = 1;
    let complete;
    ctx.fetch = () => new Promise(resolve => { complete = resolve; });
    const loaded = chat._loadMessages();
    chat._generation++;
    chat._conversation = { node_id: 'current' };
    chat._messages = [{ id: 3 }];
    complete({ ok: true, json: async () => [{ id: 1 }] });
    await loaded;
    assert.equal(chat._messages[0].id, 3);
});

test('a failed read request keeps the unread badge and allows retry', async () => {
    const { panel, window, frames, send, ctx } = fixture();
    window.route = 'messages';
    panel._activeConvo = { node_id: 'one' };
    ctx.fetch = async () => ({ ok: false });
    send();
    await frames.shift()();
    assert.equal(panel._contacts.getDmUnreadTotal(), 1);
    assert.equal(panel._readThrough, null);
    assert.equal(panel._alerts.popup.hidden, true);
});

test('message tones use independent volume, skip locked audio and never alter UI sound settings', async () => {
    const { ctx, window } = fixture();
    vm.runInContext(fs.readFileSync(path.resolve(__dirname, '../../frontend/js/sound_engine.js'), 'utf8'), ctx);
    const engine = window.soundEngine;
    assert.equal(await engine.playMessage('ping', 50), false);
    const gains = [];
    engine._ctx = {
        state: 'running', currentTime: 0,
        createOscillator: () => ({ frequency: {}, start() {}, stop() {}, connect: () => ({ connect() {} }) }),
        createGain: () => ({ gain: {
            setValueAtTime() {}, exponentialRampToValueAtTime() {},
            linearRampToValueAtTime: gain => gains.push(gain),
        } }),
    };
    assert.equal(await engine.playMessage('ping', 0), false);
    assert.equal(await engine.playMessage('ping', 50), true);
    assert.deepEqual(gains, [0.025]);
    assert.equal(await engine.playMessage('double', 100), true);
    assert.equal(await engine.playMessage('chime', 100), true);
    assert.equal(gains.length, 5);
    assert.equal(engine.isEnabled(), false);
});

test('a late read acknowledgment never dismisses a newer popup', () => {
    const { panel, send, element } = fixture();
    send({ id: 12 });
    panel._alerts.dismiss('one', 11);
    assert.equal(element('message-popup').hidden, false);
    panel._alerts.dismiss('one', 12);
    assert.equal(element('message-popup').hidden, true);
});

test('keyed broadcasts keep a stable sidebar title across senders and history reloads', async () => {
    const { panel, document, send, ctx } = fixture();
    const contacts = panel._contacts;
    const node_id = 'broadcast:meshtastic:keyed:2:0x0a';
    send({ node_id, node_name: 'Alice' });
    send({ node_id, node_name: 'Bob', id: 11 });
    assert.equal(contacts._conversations.length, 1);
    const rows = [];
    document.createElement = () => ({
        classList: { add() {} }, dataset: {}, addEventListener() {},
        querySelector() { return this; },
    });
    contacts._listEl = { appendChild: row => rows.push(row) };
    contacts._esc = text => text;
    delete contacts.render;
    contacts.render();
    assert.equal(rows[0].textContent, 'Unknown Channels');
    assert.match(rows[1].innerHTML, /Unknown channel · 0x0A/);
    assert.equal(rows[1].dataset.nodeId, node_id);

    rows.length = 0;
    const saved = { node_id, is_broadcast: true, protocol: 'meshtastic', node_name: 'Bob' };
    ctx.fetch = async url => ({ ok: true, json: async () => url.endsWith('/channels') ? [] : [saved] });
    await contacts.load();
    assert.match(rows[1].innerHTML, /Unknown channel · 0x0A/);
    assert.doesNotMatch(rows[1].innerHTML, /Alice|Bob/);
    assert.equal(saved.node_name, 'Bob');
    for (const name of ['Alice', 'Bob']) {
        assert.equal(panel._chat._receivedSenderLabel({ node_id, node_name: name }), name);
    }
});

test('history and popups cannot reply on unavailable slots or fall back to the primary', async () => {
    const { panel, ctx, send, element } = fixture();
    const chat = panel._chat;
    const saved = { protocol: 'meshtastic', is_broadcast: true, node_id: 'broadcast:meshtastic:1' };
    const row = (channel, protocol = 'meshtastic') =>
        ({ channel, protocol, node_id: 'broadcast:' + protocol + ':' + channel });
    const channels = [row(0), row(2), row(1, 'meshcore')];
    const sent = [];
    ctx.fetch = async (url, opts) => {
        if (opts?.method === 'POST') sent.push(JSON.parse(opts.body));
        return { ok: true, json: async () => url.endsWith('/channels') ? channels.slice()
            : url.endsWith('/send') ? { success: true } : [saved] };
    };
    panel._txStatus = { meshtastic: { enabled: true, node_id: 'local' } };
    Object.assign(chat, {
        _conversation: saved, _input: { value: 'draft' }, _sendBtn: {},
        _headerName: {}, _headerSubtitle: {}, addOptimisticMessage: () => ({ id: 1 }), updateMessageStatus() {},
    });
    await panel._loadInitialConversations();
    assert.equal(chat._input.disabled, true);
    assert.equal(chat._sendBtn.disabled, true);
    assert.match(chat._headerSubtitle.textContent, /History only/);
    assert.equal(panel._contacts._conversations[0].node_id, saved.node_id);
    chat._handleSend();
    assert.equal(chat._input.value, 'draft');
    await panel._onSendMessage('blocked', saved);
    await panel._onSendMessage('blocked', { ...saved, node_id: 'broadcast:meshtastic:keyed:1:0x6e' });
    panel._alerts.prefs.channelPopup = true;
    panel._alerts.open = convo => { panel._activeConvo = convo; };
    send({ node_id: saved.node_id });
    element('message-popup[data-view]').onclick();
    assert.equal(panel._activeConvo.node_id, saved.node_id);
    await panel._onSendMessage('blocked', panel._activeConvo);
    assert.equal(sent.length, 0);

    // Stored summaries have no channel field. Resolve the actual slot from the ID.
    await panel._onSendMessage('second', { ...saved, node_id: 'broadcast:meshtastic:2' });
    channels.push({ ...row(1), name: 'Repaired' });
    await panel._loadInitialConversations();
    assert.equal(chat._input.disabled, false);
    assert.equal(chat._input.value, 'draft');
    assert.equal(chat._headerName.textContent, 'Repaired');
    await panel._onSendMessage('repaired', saved);
    assert.deepEqual(sent.map(req => req.channel), [2, 1]);
    channels.pop();
    await panel._loadInitialConversations();
    assert.equal(chat._sendBtn.disabled, true);
});

test('keyed popup opens the same conversation and manual reply retains key slot and RF hash', async () => {
    const { panel, send, element, ctx } = fixture();
    const node_id = 'broadcast:meshtastic:keyed:2:0x6e';
    panel._contacts._channels = [{ protocol: 'meshtastic', channel: 2, node_id: 'broadcast:meshtastic:2' }];
    const chat = panel._chat;
    panel._alerts.prefs.channelPopup = true;
    send({ node_id, node_name: 'Alice' });
    send({ node_id, node_name: 'Bob', id: 11 });
    assert.equal(element('message-popupstrong').textContent, '2 new channel messages');
    assert.equal(element('message-popupspan').textContent, 'Meshtastic · Unknown channel · 0x6E');
    panel._alerts.prefs.preview = true;
    send({ node_id, id: 12, text: 'test preview' });
    assert.equal(element('message-popupspan').textContent, 'Meshtastic · Unknown channel · 0x6E · test preview');

    panel._txStatus = { meshtastic: { enabled: true, node_id: 'local' } };
    Object.assign(chat, {
        _headerName: { classList: { toggle() {} } }, _headerSubtitle: {}, _headerBadge: {},
        _headerAvatar: {}, _container: { classList: { remove() {} } },
        _input: { focus() {} }, _sendBtn: {}, _loadMessages() {},
        addOptimisticMessage: () => ({ id: 1 }), updateMessageStatus() {},
    });
    panel._alerts.open = convo => panel._onConversationSelected(convo);
    element('message-popup[data-view]').onclick();
    assert.equal(panel._activeConvo.node_id, node_id);
    assert.equal(chat._headerName.textContent, 'Unknown channel · 0x6E');
    assert.equal(chat._headerSubtitle.textContent, 'Matching encryption key · Original channel name unknown');

    let request;
    ctx.fetch = async (url, opts) => {
        request = { url, body: JSON.parse(opts.body) };
        return { ok: true, json: async () => ({ success: true }) };
    };
    await panel._onSendMessage('reply', panel._activeConvo);
    assert.deepEqual(request, { url: '/api/messages/send', body: {
        text: 'reply', destination: 'broadcast', protocol: 'meshtastic', channel: 2, echo_hash: 0x6e,
    } });
    assert.equal(panel._contacts._conversations.length, 1);
});

test('only keyed Meshtastic broadcasts receive a hash title', () => {
    const { ctx } = fixture();
    const title = vm.runInContext('MessagingContacts.keyedChannelTitle', ctx);
    assert.equal(title('broadcast:meshtastic:keyed:0:0x00'), 'Unknown channel · 0x00');
    for (const id of ['broadcast:meshtastic:1', 'broadcast:meshtastic:unmapped:0x50',
        'broadcast:meshtastic:named:demo', 'broadcast:meshcore:keyed:1:0x50',
        'broadcast:meshtastic:keyed:1:0x123', 'one']) {
        assert.equal(title(id), '');
    }
});
