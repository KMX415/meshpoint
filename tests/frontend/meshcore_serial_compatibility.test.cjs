const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('offline USB companion can switch modes, reload and revert without changing TCP', async () => {
    const window = {};
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,
        '../../frontend/js/configuration/meshcore_card.js'), 'utf8'), { window });
    const fields = new Map();
    const root = { querySelector(key) {
        if (!fields.has(key)) fields.set(key, {
            dataset: {}, addEventListener() {}, closest() { return {}; },
        });
        return fields.get(key);
    } };
    let saved, restarts = 0;
    const card = new window.MeshcoreConfigCard({
        async put(url, data) {
            assert.equal(url, '/api/config/capture/meshcore-usb');
            saved = data;
            return { restart_required: true };
        },
        signalRestart() { restarts++; },
        async refresh() {},
    });
    card.mount(root);
    assert.match(root.innerHTML, /value="library_default">Library default/);
    const usb = { serial_port: 'dummy', baud_rate: 57600, auto_detect: false, companion_boot_time: 10 };
    const render = () => card.render({ capture: { meshcore_usb: usb, sources: ['meshcore_usb'] } });
    render();
    const mode = root.querySelector('[data-mc-usb-compatibility]');
    assert.equal(mode.value, 'automatic');
    for (const choice of ['library_default', 'automatic']) {
        mode.value = choice;
        await card._saveUsbSource({ preventDefault() {} });
        assert.equal(saved.serial_compatibility, choice);
        assert.equal(saved.auto_detect, false);
        assert.equal(saved.serial_port, 'dummy');
        usb.serial_compatibility = saved.serial_compatibility;
        mode.value = '';
        render();
        assert.equal(mode.value, choice);
    }
    assert.equal(restarts, 2);
    usb.connection_type = 'tcp';
    render();
    assert.equal(mode.disabled, true);
    await card._saveUsbSource({ preventDefault() {} });
    assert.ok(!('serial_compatibility' in saved));
});


test('USB controls stay available after restart with an auto-detected online companion', () => {
    const window = {};
    const document = { createElement: () => ({ get innerHTML() { return this.textContent; } }) };
    const context = vm.createContext({ window, document });
    for (const file of ['platform/platform_context.js', 'configuration/meshcore_card.js']) {
        vm.runInContext(fs.readFileSync(path.join(__dirname, '../../frontend/js', file), 'utf8'), context);
    }

    const article = {};
    const form = { closest: () => article, addEventListener() {} };
    const mode = {}, boot = {}, auto = {};
    const body = { querySelector: () => null, querySelectorAll: () => [] };
    const fields = {
        '[data-mc-usb-form]': form,
        '[data-mc-usb-compatibility]': mode,
        '[data-mc-usb-companion-boot-time]': boot,
        '[data-mc-usb-autodetect]': auto,
        '[data-mc-body]': body,
        '[data-mc-status]': { dataset: {} },
    };
    const root = { querySelector: key => fields[key] || null };
    const card = new window.MeshcoreConfigCard({});
    card.mount(root);
    const usbForm = root.innerHTML.match(/<form[^>]*data-mc-usb-form[^>]*>([\s\S]*?)<\/form>/)[1];
    assert.match(usbForm, /<select[^>]*data-mc-usb-compatibility/);
    assert.match(usbForm, /<input[^>]*data-mc-usb-companion-boot-time/);

    for (const connected of [true, false, true]) {
        card.render({
            device: { platform: 'gateway' },
            capture: { sources: ['meshcore_usb'], meshcore_usb: {
                auto_detect: true, serial_port: null, connection_type: 'serial',
                serial_compatibility: 'library_default', companion_boot_time: 17.5,
            } },
            meshcore: { connected, channel_keys: [] },
        });
        assert.equal(article.hidden, false);
        assert.equal(auto.checked, true);
        assert.equal(mode.disabled, false);
        assert.equal(mode.value, 'library_default');
        assert.equal(boot.value, 17.5);
        assert.equal(body.innerHTML.includes('data-mc-identity'), connected);
    }
});
