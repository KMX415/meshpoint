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
