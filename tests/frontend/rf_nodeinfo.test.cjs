const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function fixture(state = 'response_received', sendOk = true) {
    let now = 100000;
    const elements = [];
    const requests = [];
    let shown = null;
    function element(tag) {
        const e = {tag, style: {}, children: [], open: false, value: '', textContent: '',
            append(...items) {this.children.push(...items);},
            appendChild(item) {this.children.push(item); if (tag === 'select' && (this.children.length === 1 || item.selected)) this.value = String(item.value);},
            insertBefore(item) {this.children.push(item);},
            setAttribute() {}, addEventListener() {}, remove() {},
            showModal() {this.open = true;}, close() {this.open = false;}
        };
        Object.defineProperty(e, 'onclick', {set(fn) {
            if (e.textContent === 'Request node info') queueMicrotask(fn);
        }});
        elements.push(e);
        return e;
    }
    const context = vm.createContext({
        document: {createElement: element, body: {appendChild() {}}},
        URLSearchParams, Date: class extends Date { static now() { return now; } },
        setTimeout(fn) {now += 31000; queueMicrotask(fn);},
        PacketDetailModal: class {show(p) {shown = p;}},
        fetch: async url => {
            requests.push(url);
            let data = {status: state};
            if (url === '/api/messages/channels') data = [{protocol: 'meshtastic', channel: 2, name: 'Private'}];
            if (url.startsWith('/api/messages/nodeinfo/abcdef01')) data = {success: sendOk, request_id: '000000ab', error: sendOk ? '' : 'Channel unavailable'};
            return {ok: true, json: async () => data};
        }
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../frontend/js/node_cards.js'), 'utf8') + '\nthis.Cards = NodeCards;', context);
    const cards = Object.create(context.Cards.prototype);
    Object.assign(cards, {_nodes: [], _nodeinfoEnabled: true, _localNodeId: '12345678'});
    return {cards, requests, elements, shown: () => shown};
}

test('selected private channel uses server-confirmed response status', async () => {
    const f = fixture();
    await f.cards._runNodeInfo('abcdef01');
    assert.ok(f.requests.some(url => url.endsWith('?channel=2&hop_limit=3')));
    assert.ok(f.requests.includes('/api/messages/nodeinfo/status/000000ab'));
    assert.ok(f.elements.some(e => e.textContent === 'NodeInfo response received'));
});

test('pending or timeout is never displayed as success', async () => {
    for (const state of ['pending', 'timeout']) {
        const f = fixture(state);
        await f.cards._runNodeInfo('abcdef01');
        assert.ok(f.elements.some(e => e.textContent.includes('does not mean it is offline')));
        assert.equal(f.cards._nodeinfoRunning, false);
    }
});

test('TX rejection is shown without polling', async () => {
    const f = fixture('pending', false);
    await f.cards._runNodeInfo('abcdef01');
    assert.ok(f.elements.some(e => e.textContent === 'Channel unavailable'));
    assert.ok(!f.requests.some(url => url.includes('/status/')));
});

test('unsupported or local node never sends', async () => {
    const f = fixture();
    await f.cards._runNodeInfo('12345678');
    f.cards._nodeinfoEnabled = false;
    await f.cards._runNodeInfo('abcdef01');
    assert.equal(f.requests.length, 0);
});

test('rejected response cannot replace displayed node metadata', () => {
    const f = fixture();
    f.cards._nodes = [{node_id: 'abcdef01', long_name: 'Current'}];
    f.cards._render = () => {};
    f.cards.updateFromPacket({source_id: 'abcdef01', nodeinfo_metadata_accepted: false,
        decoded_payload: {long_name: 'Stale'}});
    assert.equal(f.cards._nodes[0].long_name, 'Current');
});

test('node drawer has one NodeInfo action and respects capability', () => {
    const element = () => ({children: [], classList: {add() {}}, appendChild(x) {this.children.push(x);}, addEventListener() {}});
    const context = vm.createContext({document: {createElement: element}, window: {}});
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../frontend/js/node_drawer.js'), 'utf8') + '\nthis.Drawer = NodeDrawer;', context);
    const drawer = Object.create(context.Drawer.prototype);
    Object.assign(drawer, {_onNodeInfo: () => {}, _canNodeInfo: () => true, _onTraceroute: null});
    const node = {node_id: 'abcdef01', protocol: 'meshtastic'};
    assert.equal(drawer._buildActions(node).children.filter(x => x.textContent === 'Request node info').length, 1);
    drawer._canNodeInfo = () => false;
    assert.equal(drawer._buildActions(node).children.filter(x => x.textContent === 'Request node info').length, 0);
});
