const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

// Use the actual panel mounting code. Each card must scope every lookup to
// its own root, and a missing control (e.g. secondary map) must return null.
function element() {
    const children = new Map(), events = new Map();
    return {
        innerHTML: '', value: '', checked: false, style: {}, dataset: {},
        classList: { add() {}, remove() {} },
        focus() {},
        addEventListener(type, fn) { events.set(type, fn); },
        emit(type) { return events.get(type)({ preventDefault() {} }); },
        querySelector(selector) {
            if (!this.innerHTML.includes(selector.slice(1, -1))) return null;
            if (!children.has(selector)) children.set(selector, element());
            return children.get(selector);
        },
    };
}

function setup(secondary) {
    const root = element(), calls = [], restarts = [], polls = [];
    const window = {};
    const context = vm.createContext({
        window, document: { getElementById: () => root }, setInterval: () => 1,
        fetch(url) {
            return new Promise(resolve => polls.push({
                url, reply: data => resolve({ ok: true, json: async () => data }),
            }));
        },
    });
    for (const file of ['configuration_panel', 'mqtt_card']) {
        vm.runInContext(fs.readFileSync(path.resolve(__dirname,
            '../../frontend/js/configuration', file + '.js'), 'utf8'), context);
    }
    const panel = new window.ConfigurationPanel();
    panel._config = {
        mqtt: {
            enabled: true, broker_host: 'one.example', broker_port: 1883,
            username: 'primary-user', password_set: true, tls_ca_cert: '/one.pem',
            gateway_id: '!aabbccdd', gateway_override: '', publish_channels: ['LongFast'],
        },
        mqtt_secondary: secondary,
    };
    const api = {
        async put(url, payload) {
            calls.push({ url, payload: JSON.parse(JSON.stringify(payload)) });
            const key = url.endsWith('/secondary') ? 'mqtt_secondary' : 'mqtt';
            const { password, password_unchanged, ...settings } = payload;
            const saved = { ...panel._config[key], ...settings };
            if (!password_unchanged) saved.password_set = !!password;
            return { saved: true, restart_required: true, [key]: saved };
        },
        signalRestart(message) { restarts.push(message); },
    };
    panel._buildApi = () => api;
    panel._mountSection('mqtt');
    panel._renderAll();
    const primary = panel._cards.get('mqtt'), second = panel._cards.get('mqtt_secondary');
    return { primary, second, calls, restarts, polls, api };
}

test('secondary defaults never inherit primary credentials, channels, location or map', async () => {
    const { primary, second, calls } = setup();
    assert.equal(primary._packets.checked, true);
    assert.equal(primary._pass.value, '');
    assert.equal(primary._gateway.value, '');
    assert.equal(primary._previewMt.textContent, 'msh/US/2/e/LongFast/!aabbccdd');
    assert.equal(second._enabled.checked, false);
    for (const field of ['_user', '_host', '_pass', '_channels']) {
        assert.equal(second[field].value, '');
    }
    assert.equal(second._clearRow.hidden, true);
    assert.equal(second._locPrecision.value, 'none');
    assert.equal(second._packets.checked, false);
    assert.equal(second._ha.checked, false);
    assert.equal(second._mapReport, null);
    await second._form.emit('submit');
    assert.equal(calls[0].url, '/api/config/mqtt/secondary');
    assert.deepEqual(calls[0].payload.publish_channels, []);
    assert.equal('map_reporting_enabled' in calls[0].payload, false);
    assert.equal('password' in calls[0].payload, false);
});

test('HA-only secondary save preserves a primary draft and uses its own saved policy', async () => {
    const { primary, second, calls, restarts } = setup({
        enabled: true, broker_host: 'two.example', broker_port: 8883, tls_enabled: true,
        tls_ca_cert: '/two.pem', username: 'home', password_set: true,
        publish_channels: ['MeshCore'], homeassistant_discovery: true, region_segment: '',
    });
    primary._pass.value = 'draft';
    primary._channels.value = 'LongTurbo';
    assert.equal(second._json.disabled, true);
    assert.equal(second._previews.hidden, true);
    await second._form.emit('submit');
    const { payload } = calls[0];
    assert.equal(payload.publish_packets, false);
    assert.equal(payload.homeassistant_discovery, true);
    assert.equal(payload.region_segment, '');
    assert.equal(payload.username, 'home');
    assert.equal(payload.password_unchanged, true);
    assert.equal('password' in payload, false);
    assert.equal('tls_ca_cert' in payload, false); // server retains the configured CA
    assert.equal(payload.tls_enabled, true);
    assert.deepEqual(payload.publish_channels, ['MeshCore']);
    assert.equal(primary._pass.value, 'draft');
    assert.equal(primary._channels.value, 'LongTurbo');
    assert.match(restarts[0], /Secondary/);
    await primary._form.emit('submit');
    assert.equal(calls[1].url, '/api/config/mqtt');
    assert.equal(calls[1].payload.password, 'draft');
    assert.equal(calls[1].payload.gateway_id, '');
    assert.deepEqual(calls[1].payload.publish_channels, ['LongTurbo']);
    assert.equal(primary._pass.value, '');
    assert.equal(primary._pass.placeholder.includes('draft'), false);
});

for (const [field, value] of [['_host', 'new.example'], ['_port', 8883], ['_tls', true]]) {
    test(`changing ${field} requires a new password or an explicit clear`, async () => {
        const { primary, calls } = setup();
        primary._pass.value = 'old draft';
        if (field === '_tls') primary._tls.checked = value;
        else primary[field].value = value;
        primary[field].emit('input');
        assert.equal(primary._pass.value, '');
        assert.equal(primary._passwordWarning.hidden, false);
        await primary._form.emit('submit');
        assert.equal(calls.length, 0);
        assert.equal(primary._statusEl.dataset.kind, 'error');
        primary._pass.value = 'replacement';
        await primary._form.emit('submit');
        assert.equal(calls[0].payload.password_unchanged, false);
        assert.equal(calls[0].payload.password, 'replacement');
        assert.equal(primary._passwordWarning.hidden, true);
        primary._host.value = 'another.example';
        primary._host.emit('input');
        primary._clearPassword.checked = true;
        primary._clearPassword.emit('change');
        primary._user.value = '';
        await primary._form.emit('submit');
        assert.equal(calls[1].payload.password_unchanged, false);
        assert.equal(calls[1].payload.password, '');
        assert.equal(calls[1].payload.username, '');
        assert.equal(primary._clearRow.hidden, true);
    });
}

test('only enabled streams need channels and only primary can run map alone', async () => {
    const { primary, second, calls } = setup();
    second._enabled.checked = true;
    await second._form.emit('submit');
    assert.match(second._statusEl.textContent, /hostname/);
    second._host.value = 'two.example';
    await second._form.emit('submit');
    assert.match(second._statusEl.textContent, /output/);
    second._packets.checked = true;
    await second._form.emit('submit');
    assert.match(second._statusEl.textContent, /channel/);
    second._packets.checked = false;
    second._ha.checked = true;
    await second._form.emit('submit');
    assert.match(second._statusEl.textContent, /channel/);
    assert.equal(calls.length, 0);
    primary._packets.checked = false;
    primary._channels.value = '';
    primary._mapReport.checked = true;
    await primary._form.emit('submit');
    assert.equal(calls[0].payload.map_reporting_enabled, true);
    primary._enabled.checked = false;
    await primary._form.emit('submit');
    assert.equal(calls[1].payload.map_reporting_enabled, false);
});

test('HA conflict checks saved broker and port only, ignoring drafts, TLS and topic roots', async () => {
    const { primary, second, calls } = setup({
        broker_host: 'ONE.example.', broker_port: 1883, tls_enabled: true,
        topic_root: 'other', publish_channels: ['MeshCore'],
    });
    primary._ha.checked = true;
    await primary._form.emit('submit');
    primary._ha.checked = false; // unsaved change
    second._enabled.checked = true;
    second._ha.checked = true;
    await second._form.emit('submit');
    assert.equal(calls.length, 1);
    assert.match(second._statusEl.textContent, /already uses Home Assistant/);
    second._port.value = 8883;
    await second._form.emit('submit');
    assert.equal(calls.length, 2);
});

test('runtime polling stays independent and a late response cannot undo a pause', async () => {
    const { primary, second, polls } = setup({
        enabled: true, publish_packets: false, homeassistant_discovery: true,
    });
    assert.deepEqual(polls.map(p => p.url), [
        '/api/config/mqtt/runtime', '/api/config/mqtt/secondary/runtime',
    ]);
    primary._channels.value = 'LongTurbo';
    await primary._form.emit('submit');
    const active = { config_enabled: true, publisher_active: true, connected: true };
    polls[1].reply({ ...active, broker_host: 'two.example' });
    polls[2].reply({ ...active, restart_required: true });
    await new Promise(setImmediate);
    polls[0].reply({ ...active, broker_host: 'old.example' });
    await new Promise(setImmediate);
    assert.match(primary._runtimeText.textContent, /Paused/);
    assert.match(second._runtimeText.textContent, /two\.example/);
    assert.match(second._runtimeText.textContent, /Home Assistant/);
    assert.doesNotMatch(second._runtimeText.textContent, /msh/);
});

test('a failed save retains the draft and a no-op save never signals restart', async () => {
    const { primary, restarts, api } = setup();
    primary._pass.value = 'draft';
    api.put = async () => null;
    await primary._form.emit('submit');
    assert.equal(primary._pass.value, 'draft');
    assert.equal(primary._form.inert, false);
    assert.equal(primary._statusEl.dataset.kind, 'error');
    primary._pass.value = '';
    api.put = async () => ({ saved: true, restart_required: false, mqtt: primary._config.mqtt });
    await primary._form.emit('submit');
    assert.match(primary._statusEl.textContent, /No restart/);
    assert.deepEqual(restarts, []);
});
