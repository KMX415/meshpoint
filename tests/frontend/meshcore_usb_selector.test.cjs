const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const byId = '/dev/serial/by-id/test';
const socket = '/dev/serial/by-path/socket-3';
const radio = { device: '/dev/ttyACM0', by_id: byId, by_path: socket, stable_path: socket,
    description: 'USB <bridge>' };
const usb = { serial_port: null, auto_detect: true, baud_rate: 57600, companion_boot_time: 9,
    serial_compatibility: 'library_default', connection_type: 'serial' };

async function setup({ ports = [radio], settings = {}, capture = {}, extra = {}, viewer = false } = {}) {
    const fields = new Map(), calls = [], saves = [], restarts = [];
    const window = { meshpointReadOnly: viewer };
    const element = () => ({
        value: '', dataset: {}, children: [], closest() { return {}; },
        addEventListener(name, handler) { this[name] = handler; },
        replaceChildren(...children) { this.children = children; },
        focus() { this.focused = true; }, select() {},
    });
    const document = { createElement: element };
    const root = { querySelector(key) {
        if (!fields.has(key)) fields.set(key, element());
        return fields.get(key);
    } };
    const context = vm.createContext({ window, document });
    for (const file of ['platform/platform_context', 'configuration/meshcore_usb_selector', 'configuration/meshcore_card']) {
        vm.runInContext(fs.readFileSync(path.resolve(__dirname, '../../frontend/js', file + '.js'), 'utf8'), context);
    }
    const config = { capture: { sources: [], meshcore_usb: {...usb, ...settings}, ...capture }, ...extra };
    const api = {
        async get(url) { calls.push(url); return { ports }; },
        async put(url, body) { saves.push({url, body}); return { restart_required: true }; },
        async refresh() {}, signalRestart(note) { restarts.push(note); },
    };
    const card = new window.MeshcoreConfigCard(api);
    card.mount(root);
    card.render(config);
    await Promise.resolve();
    await Promise.resolve();
    const field = name => root.querySelector('[data-mc-usb-' + name + ']');
    const choose = value => {
        field('device').value = value;
        field('form').input();
        field('device').change();
    };
    const save = () => field('form').submit({preventDefault() {}});
    return {card, config, api, calls, saves, restarts, field, choose, save};
}

test('pick either stable path or a temporary name without auto-selecting, probing or saving', async () => {
    const {card, config, field, choose, save, calls, saves, restarts} = await setup();
    assert.equal(field('device').value, 'auto');
    assert.equal(field('port').value, '');
    const options = field('device').children;
    assert.deepEqual(options.map(o => o.value), ['auto', 'manual', byId, socket, radio.device]);
    assert.match(options[2].textContent, /USB <bridge>/);
    choose(radio.device);
    assert.match(field('hint').textContent, /Temporary/);
    choose(socket);
    assert.equal(field('port').value, socket);
    assert.match(field('hint').textContent, /USB socket/);
    choose(byId);
    card.render(config);
    assert.match(field('hint').textContent, /ttyACM0/);
    assert.equal(field('port').value, byId);
    assert.deepEqual(calls, ['/api/config/serial-ports']);
    assert.equal(saves.length, 0);
    await save();
    assert.equal(saves[0].url, '/api/config/capture/meshcore-usb');
    assert.deepEqual({...saves[0].body}, {serial_port: byId, enable_source: false, auto_detect: true,
        baud_rate: 57600, serial_compatibility: 'library_default', companion_boot_time: 9});
    assert.equal(restarts.length, 1);
});

test('renumber, unplug, failed rescan and retry preserve the exact pin and edits', async () => {
    const {api, field, choose, saves} = await setup({ settings: {serial_port: byId} });
    const rescan = () => field('rescan').click();
    assert.equal(field('device').value, byId);
    api.get = async () => ({ports: [{...radio, device: '/dev/ttyACM9'}]});
    await rescan();
    assert.match(field('hint').textContent, /ttyACM9/);
    assert.equal(field('port').value, byId);
    api.get = async () => ({ports: []});
    await rescan();
    assert.match(field('hint').textContent, /offline/);
    assert.equal(field('port').value, byId);
    choose('manual');
    assert.ok(field('port').focused);
    field('port').value = '/custom/manual';
    field('port').input();
    api.get = async () => null;
    await rescan();
    assert.equal(field('rescan').disabled, false);
    assert.match(field('hint').textContent, /unavailable/);
    api.get = async () => ({ports: [radio]});
    await rescan();
    assert.equal(field('port').value, '/custom/manual');
    assert.equal(saves.length, 0);
});

test('automatic explicitly clears the pin, Node still needs capture enabled', async () => {
    const {field, choose, save, saves} = await setup({settings: {serial_port: socket, auto_detect: false},
        capture: {meshcore_usb_auto_detect_suppressed: true}, extra: {device: {platform: 'node'}}});
    assert.equal(field('device').value, socket);
    choose('auto');
    assert.match(field('hint').textContent, /Enable/);
    assert.equal(field('enable').checked, false);
    field('enable').checked = true;
    field('enable').change();
    await save();
    assert.equal(saves[0].body.serial_port, '');
    assert.equal(saves[0].body.auto_detect, true);
    assert.equal(saves[0].body.enable_source, true);
});

test('shared identifiers, GPS and reserved aliases are unavailable, unused sockets stay selectable', async () => {
    const {field} = await setup({
        ports: [{...radio, by_id_ambiguous: true}, {device: '/dev/ttyUSB1', port_class: 'gps_known'},
            {device: '/dev/ttyACM3', by_path: '/serial/mt'}, {device: '/dev/ttyACM4', by_id: '/serial/relay'},
            {device: '/dev/ttyAMA0'}],
        capture: {sources: ['serial'], serial: [{serial_port: '/serial/mt'}]},
        extra: {relay: {enabled: true, serial_port: '/serial/relay'}, transmit: {enabled: false}},
    });
    const opts = field('device').children;
    for (const label of ['Shared ID', 'GPS', 'Meshtastic', 'relay']) {
        assert.equal(opts.find(o => o.textContent.includes(label)).disabled, true);
    }
    assert.equal(opts.find(o => o.value === socket).disabled, false);
    assert.equal(opts.some(o => o.value === '/dev/ttyAMA0'), false);
});

test('failed save keeps the edit and shows the server reason', async () => {
    const {api, card, choose, config, field, save, restarts} = await setup();
    choose(socket);
    api.put = async () => null;
    api.lastError = () => 'This port is assigned to Meshtastic serial capture.';
    await save();
    card.render(config);
    assert.equal(field('status').textContent, api.lastError());
    assert.equal(field('port').value, socket);
    assert.equal(restarts.length, 0);
});

test('TCP, PiMesh and viewers never list USB devices, even after a late scan', async () => {
    for (const args of [{settings: {connection_type: 'tcp'}}, {viewer: true},
        {extra: {platform_ui: {variant: 'pimesh', protocol_switch: true}, device: {radio_protocol: 'meshcore'}}}]) {
        const {field, calls} = await setup(args);
        assert.equal(field('picker').hidden, true);
        assert.deepEqual(calls, []);
    }
    const {api, card, field, config} = await setup();
    let release;
    api.get = () => new Promise(resolve => { release = resolve; });
    const pending = field('rescan').click();
    config.capture.meshcore_usb.connection_type = 'tcp';
    card.render(config);
    release({ports: [{device:'/dev/ttyUSB8'}]});
    await pending;
    assert.equal(field('picker').hidden, true);
    assert.ok(!field('device').children.some(o => o.value === '/dev/ttyUSB8'));
});
