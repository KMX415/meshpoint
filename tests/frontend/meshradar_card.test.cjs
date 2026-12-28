const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const context = vm.createContext({ window: {} });
vm.runInContext(fs.readFileSync(path.resolve(__dirname,
    '../../frontend/js/configuration/meshradar_card.js'), 'utf8'), context);

function setup(upstream) {
    const calls = [];
    const fields = {};
    const card = new context.window.MeshradarConfigCard({
        async put(route, payload) {
            calls.push({ route, ...payload });
            return { upstream };
        },
        signalRestart() {},
    });
    card.mount({
        querySelector(selector) {
            return fields[selector] = {
                dataset: {},
                addEventListener(type, callback) { this[type] = callback; },
            };
        },
    });
    card.render({ upstream });
    return {
        card, calls,
        url: fields['[data-mr-url]'],
        key: fields['[data-mr-token]'],
        save: () => fields['[data-mr-form]'].submit({ preventDefault() {} }),
    };
}

test('an undisclosed server and blank key stay out of a settings save', async () => {
    const { save, url, key, calls } = setup({
        url_redacted: true, auth_token_set: true,
        reconnect_interval_seconds: 42, buffer_max_size: 300,
    });
    assert.equal(url.value, '');
    assert.equal(url.placeholder, 'Leave blank to keep current server');
    url.value = '  ';
    key.value = '  ';
    key.input();
    await save();
    assert.deepEqual(calls, [{
        route: '/api/config/upstream', auth_token_unchanged: true,
        reconnect_interval_seconds: 42, buffer_max_size: 300,
    }]);
});

test('explicit replacement is submitted once and hidden again on a redacted response', async () => {
    const { save, url, key, calls } = setup({ url_redacted: true, auth_token_set: true });
    url.value = 'wss://lab.invalid/receiver';
    key.value = 'fixture';
    key.input();
    await save();
    assert.equal(calls[0].url, 'wss://lab.invalid/receiver');
    assert.equal(calls[0].auth_token, 'fixture');
    assert.equal(calls[0].auth_token_unchanged, false);
    assert.equal(url.value, '');
    assert.equal(key.value, '');
    await save();
    assert.equal('url' in calls[1], false);
    assert.equal('auth_token' in calls[1], false);
});

test('older server responses without a redaction flag retain the configured URL', async () => {
    const { card, save, url, calls } = setup({ url_redacted: true });
    card.render({ upstream: { url: 'wss://custom.invalid/uplink' } });
    assert.equal(url.value, 'wss://custom.invalid/uplink');
    await save();
    assert.equal(calls[0].url, 'wss://custom.invalid/uplink');
});
