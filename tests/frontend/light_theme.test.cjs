const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../../frontend');
const controller = fs.readFileSync(path.join(root, 'js/theme_controller.js'), 'utf8');
const light = JSON.parse(fs.readFileSync(path.join(root, 'themes/light/theme.json'), 'utf8'));

function load(storage, fetch) {
    const attrs = new Map();
    const window = { dispatchEvent() {} };
    vm.runInNewContext(controller, {
        window, fetch, CustomEvent: class {},
        document: { documentElement: {
            getAttribute: key => attrs.get(key),
            setAttribute: (key, value) => attrs.set(key, value),
        } },
        localStorage: { getItem: key => storage.get(key), setItem: (k, v) => storage.set(k, v) },
    });
    window.themeController.init();
    return { theme: window.themeController, attrs };
}

test('Light survives reload before discovery and when the manifest is unavailable', async () => {
    const storage = new Map();
    const offline = async () => { throw new Error('offline'); };
    const first = load(storage, offline);
    await first.theme.ready;
    assert.equal(first.theme.current(), 'dark');
    assert.equal(first.theme.apply(light.id), 'light');
    const next = load(storage, offline);
    assert.equal(next.attrs.get('data-theme'), 'light');
    await next.theme.ready;
    assert.equal(next.theme.current(), 'light');
    assert.equal(next.theme.cycle(), 'dark');
});

test('a server manifest without Light still overrides the fallback list', async () => {
    const storage = new Map([['meshpoint:theme:v1', 'light']]);
    const { theme, attrs } = load(storage, async () => ({
        ok: true, json: async () => ({ themes: [{ id: 'dark' }], default: 'dark' }),
    }));
    await theme.ready;
    assert.equal(attrs.get('data-theme'), 'dark');
});
