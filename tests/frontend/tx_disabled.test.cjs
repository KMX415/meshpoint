const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const mt = {protocol: 'meshtastic', node_id: '11112222', has_position: true};
const mc = {...mt, protocol: 'meshcore'};
function status(a, b) {
    return {
        meshtastic: {enabled: a, node_id: '!11111111', traceroute_enabled: true, nodeinfo_exchange_enabled: true},
        meshcore: {enabled: b, connected: true},
    };
}

function fixture() {
    const button = {};
    const document = {
        getElementById: id => id === 'msg-new-btn' ? button : null,
        createElement: () => ({
            children: [], appendChild(child) { this.children.push(child); }, addEventListener() {},
        }),
    };
    const context = vm.createContext({window: {}, document});
    for (const name of ['messaging', 'messaging_chat', 'node_drawer', 'node_cards', 'radio_nodeinfo_card']) {
        vm.runInContext(fs.readFileSync(path.join(__dirname, '../../frontend/js/' + name + '.js'), 'utf8'), context);
    }
    const panel = context.window.messagingPanel;
    const chat = panel._chat = vm.runInContext('Object.create(MessagingChat.prototype)', context);
    const drawer = vm.runInContext('Object.create(NodeDrawer.prototype)', context);
    const cards = vm.runInContext('Object.create(NodeCards.prototype)', context);
    cards._render = () => {};
    panel.onTransmitChange = s => cards.updateTransmitState(s?.meshtastic);
    drawer._canSendMessage = target => panel.canSend(target);
    chat._input = {value: 'draft'};
    chat._sendBtn = {};
    return {panel, context, chat, drawer, cards, button};
}

test('drawer, new conversation, native actions and composer follow each radio independently', () => {
    const {panel, drawer, cards, chat, button} = fixture();
    for (const [a,b] of [[false,false], [true,false], [false,true], [true,true]]) {
        for (const [node, enabled] of [[mt,a], [mc,b]]) {
            chat._conversation = node;
            panel._applyStatus(status(a,b));
            const actions = drawer._buildActions(node).children.map(x => x.textContent);
            assert.equal(actions.includes('Send Message'), enabled);
            assert.ok(actions.includes('View on Map'));
            assert.equal(button.disabled, !(a || b));
            assert.equal(button.hidden, !(a || b));
            assert.equal(chat._input.disabled, !enabled);
            assert.equal(chat._sendBtn.disabled, !enabled);
            assert.equal(cards._nodeinfoEnabled, a);
            assert.equal(cards._tracerouteEnabled, a);
        }
    }
});

test('unavailable TX blocks keyboard and direct sends without losing a draft', async () => {
    const {panel, chat, context} = fixture();
    chat._conversation = mt;
    panel._applyStatus(status(true,true));
    context.window.meshpointReadOnly = true;
    assert.equal(panel.canSend(mc), false);
    chat._handleSend();
    await panel._onSendMessage('draft', mt);
    context.window.meshpointReadOnly = false;
    const s = status(false,true);
    s.meshcore.connected = false;
    panel._applyStatus(s);
    assert.equal(panel.canSend(mc), false);
    chat._handleSend();
    await panel._onSendMessage('draft', mt);
    assert.equal(chat._input.value, 'draft');
    panel._applyStatus(status(true,false));
    chat._onSend = text => assert.equal(text, 'draft');
    chat._handleSend();
    assert.equal(chat._input.value, '');
});

test('serial DM support does not enable broadcasts, unknown protocols or unmapped replies', () => {
    const {panel} = fixture();
    const s = status(false,false);
    s.meshtastic.serial_dm = true;
    panel._applyStatus(s);
    assert.ok(panel.canSend(mt));
    assert.equal(panel.canSend({...mt, node_id: 'broadcast:meshtastic:0'}), false);
    panel._applyStatus(status(true,true));
    assert.equal(panel.canSend({...mt, protocol: 'other'}), false);
    assert.equal(panel.canSend({...mt, node_id: 'broadcast:meshtastic:unmapped:0xab'}), false);
    panel._contacts = { _channels: [{ protocol: 'meshtastic', channel: 1, node_id: 'broadcast:meshtastic:1' }] };
    assert.ok(panel.canSend({...mt, node_id: 'broadcast:meshtastic:keyed:1:0xab'}));
});

test('receive-only hints follow status changes and the selected protocol without erasing drafts', () => {
    const {panel, chat, button, context} = fixture();
    const area = chat._messagesEl = {
        innerHTML: '',
        querySelector() { return this.innerHTML.includes('msg-chat__placeholder'); },
    };
    chat._renderEmptyState();
    assert.doesNotMatch(area.innerHTML, /New|start a DM/);
    panel._applyStatus(status(true, false));
    assert.match(area.innerHTML, /start a DM/);
    panel._applyStatus(null);
    assert.ok(button.hidden);
    assert.match(area.innerHTML, /to read it/);
    chat._conversation = mc;
    chat._renderConversationEmptyState();
    panel._applyStatus(status(true, false));
    assert.doesNotMatch(area.innerHTML, /Type below/);
    panel._applyStatus(status(false, true));
    assert.match(area.innerHTML, /Type below/);
    context.window.meshpointReadOnly = true;
    panel._applyStatus(status(true, true));
    assert.ok(button.hidden);
    assert.doesNotMatch(area.innerHTML, /Type below/);
    assert.equal(chat._input.value, 'draft');
    area.innerHTML = 'Existing history';
    panel._applyStatus(null);
    assert.equal(area.innerHTML, 'Existing history');
});

test('failure clears permission and late status cannot re-enable sends', async () => {
    const {context, panel, button} = fixture();
    panel._applyStatus(status(true,true));
    let resolve;
    context.fetch = () => new Promise(r => { resolve = r; });
    const old = panel._loadStatus();
    context.fetch = async () => ({ok: false});
    await panel._loadStatus();
    resolve({ok: true, json: async () => status(true,true)});
    await old;
    assert.ok(button.disabled);
    assert.equal(panel.canSend(mt), false);
    assert.equal(panel.canSend(mc), false);
});

test('NodeInfo broadcast requires running broadcaster and write access', async () => {
    const {context} = fixture();
    const card = vm.runInContext('new RadioNodeInfoCard({})', context);
    const btn = {};
    card._root = {querySelector: () => btn};
    card._updateSendButton();
    assert.ok(btn.disabled);
    await card._sendNow();
    card._saved.running = true;
    card._txEnabled = false;
    card._updateSendButton();
    assert.ok(btn.disabled);
    card._txEnabled = true;
    card._updateSendButton();
    assert.equal(btn.disabled, false);
    context.window.meshpointReadOnly = true;
    card._updateSendButton();
    assert.ok(btn.disabled);
    await card._sendNow();
});
