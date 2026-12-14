const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function fixture(packets) {
    let now = 100000;
    const elements = [];
    const requests = [];
    let shown = null;
    function element(tag) {
        const e = {tag, style: {}, dataset: {}, focus() {}, children: [], open: false, value: '',
            append(...items) {this.children.push(...items);},
            appendChild(item) {this.children.push(item); if (tag === 'select' && (this.children.length === 1 || item.selected)) this.value = String(item.value);},
            insertBefore(item) {this.children.push(item);},
            setAttribute() {}, addEventListener() {}, remove() {},
            showModal() {this.open = true;}, close() {this.open = false;}
        };
        Object.defineProperty(e, 'onclick', {set(fn) {
            if (e.textContent === 'Start traceroute') queueMicrotask(fn);
        }});
        elements.push(e);
        return e;
    }
    const context = vm.createContext({
        document: {createElement: element, body: {appendChild() {}}},
        URLSearchParams, Date: {now: () => now, parse: Date.parse},
        setTimeout(fn) {now += 31000; queueMicrotask(fn);},
        PacketDetailModal: class {show(p) {shown = p;}},
        fetch: async url => {
            requests.push(url);
            let data = packets;
            if (url === '/api/messages/channels') data = [{protocol: 'meshtastic', channel: 2, name: 'Private'}];
            if (url.startsWith('/api/messages/traceroute/')) data = {success: true, packet_id: '000000ab', source_id: '12345678', channel_hash: 55};
            return {ok: true, json: async () => data};
        }
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../frontend/js/node_cards.js'), 'utf8') + '\nthis.Cards = NodeCards;', context);
    const cards = Object.create(context.Cards.prototype);
    Object.assign(cards, {_nodes: [], _tracerouteEnabled: true, _localNodeId: '12345678'});
    return {cards, requests, elements, shown: () => shown};
}
const reply = {packet_type: 'traceroute', decrypted: true, capture_source: 'concentrator',
    channel_hash: 55, source_id: 'abcdef01', destination_id: '12345678',
    decoded_payload: {request_id: 171}, timestamp: new Date(100000).toISOString()};

test('selected channel sends and only correlated RF response completes', async () => {
    const f = fixture([{...reply, via_mqtt: true}, {...reply, channel_hash: 4},
        {...reply, decoded_payload: {request_id: 170}}, reply]);
    await f.cards._runTraceroute('abcdef01');
    assert.equal(f.shown(), reply);
    assert.ok(f.requests.some(url => url.endsWith('?channel=2&hop_limit=3')));
});
test('MQTT or stale replies time out', async () => {
    const f = fixture([{...reply, via_mqtt: true}, {...reply, timestamp: new Date(0).toISOString()}]);
    await f.cards._runTraceroute('abcdef01');
    assert.equal(f.shown(), null);
    assert.ok(f.elements.some(e => e.textContent?.includes('No RF response within 60 seconds')));
    assert.equal(f.cards._traceRunning, false);
});
test('unsupported native TX does not send', async () => {
    const f = fixture([]);
    f.cards._tracerouteEnabled = false;
    await f.cards._runTraceroute('abcdef01');
    assert.equal(f.requests.length, 0);
});


test('route rendering preserves return order and marks unknown SNR', () => {
    const context = vm.createContext({window: {}});
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../frontend/js/packet_detail_modal.js'), 'utf8') + '\nthis.Modal = PacketDetailModal;', context);
    const modal = Object.create(context.Modal.prototype);
    modal._esc = value => String(value);
    const rows = modal._traceRows({...reply, decoded_payload: {
        request_id: 171, route: ['11111111'], route_back: ['22222222'],
        snr_towards: [4, -128], snr_back: [8]
    }}, {});
    assert.ok(rows[0].html.includes('1.0 dB'));
    assert.ok(rows[0].html.includes('? dB'));
    assert.ok(rows[1].html.includes('2.0 dB'));
    assert.ok(rows[1].html.includes('? dB'));
});
