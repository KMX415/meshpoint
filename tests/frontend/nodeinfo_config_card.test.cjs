const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.resolve(__dirname,
    '../../frontend/js/configuration/nodeinfo_config_card.js'), 'utf8');

function setup(nodeinfo, meshpointReadOnly = false) {
    const window = { meshpointReadOnly };
    vm.runInNewContext(source, { window });
    const calls = [], elements = new Map();
    const root = {
        querySelector(selector) {
            if (!this.innerHTML.includes(selector.slice(1, -1))) return null;
            if (!elements.has(selector)) elements.set(selector, {
                dataset: {}, classList: { toggle() {} },
                querySelectorAll() { return []; },
                addEventListener(type, listener) { this[type] = listener; },
                get valueAsNumber() { return this.value === '' ? NaN : Number(this.value); },
            });
            return elements.get(selector);
        },
    };
    const api = {
        async put(url, body) {
            calls.push([url, { ...body }]);
            Object.assign(nodeinfo, body);
            return { saved: true };
        },
        toast() {},
        async refresh() { card.render({ nodeinfo }); },
    };
    const card = new window.NodeInfoConfigCard(api);
    card.mount(root);
    card.render({ nodeinfo });
    const field = name => root.querySelector('[data-ni-' + name + ']');
    const checkbox = field('unmonitored');
    return {
        api, calls, checkbox, input: field('input'), save: field('save'), status: field('status'),
        availability: field('availability'),
        toggle() { checkbox.checked = !checkbox.checked; checkbox.change(); },
        submit() { return field('form').submit({ preventDefault() {} }); },
    };
}

for (const interval_minutes of [180, 0]) {
    test('unmonitored alone never submits the ' + interval_minutes + ' minute interval', async () => {
        const ui = setup({ interval_minutes, unmonitored_supported: true });
        assert.equal(ui.availability.hidden, false);
        assert.equal(ui.checkbox.checked, false);
        assert.equal(ui.save.disabled, true);
        ui.toggle();
        assert.equal(ui.save.disabled, false);
        await ui.submit();
        assert.equal(ui.checkbox.checked, true);
        assert.equal(ui.save.disabled, true);
        ui.toggle();
        await ui.submit();
        assert.equal(ui.checkbox.checked, false);
        assert.equal(ui.input.valueAsNumber, interval_minutes);
        await ui.submit();
        assert.deepEqual(ui.calls, [
            ['/api/config/nodeinfo', { unmonitored: true }],
            ['/api/config/nodeinfo', { unmonitored: false }],
        ]);
    });
}

test('interval and combined edits preserve the saved unmonitored state', async () => {
    const ui = setup({ interval_minutes: 180, unmonitored_supported: true, unmonitored: true });
    assert.equal(ui.checkbox.checked, true);
    ui.input.value = '60';
    ui.input.input();
    await ui.submit();
    assert.equal(ui.checkbox.checked, true);
    ui.input.value = '0';
    ui.input.input();
    ui.toggle();
    await ui.submit();
    assert.deepEqual(ui.calls, [
        ['/api/config/nodeinfo', { interval_minutes: 60 }],
        ['/api/config/nodeinfo', { interval_minutes: 0, unmonitored: false }],
    ]);
});

test('unsupported and older servers get only interval changes', async () => {
    for (const unmonitored_supported of [false, undefined]) {
        const ui = setup({ interval_minutes: 180, unmonitored_supported, unmonitored: true });
        assert.equal(ui.availability.hidden, true);
        assert.equal(ui.checkbox.disabled, true);
        ui.input.value = '5';
        ui.input.input();
        await ui.submit();
        assert.deepEqual(ui.calls, [['/api/config/nodeinfo', { interval_minutes: 5 }]]);
    }
});

test('viewers can read the advertised status without saving changes', async () => {
    const ui = setup({ interval_minutes: 180, unmonitored_supported: true, unmonitored: true }, true);
    assert.equal(ui.availability.hidden, false);
    assert.equal(ui.checkbox.checked, true);
    assert.equal(ui.checkbox.disabled, true);
    ui.toggle();
    assert.equal(ui.save.disabled, true);
    await ui.submit();
    assert.deepEqual(ui.calls, []);
});

test('a failed save keeps the toggle pending for retry', async () => {
    const ui = setup({ interval_minutes: 180, unmonitored_supported: true });
    const put = ui.api.put;
    ui.api.put = async () => null;
    ui.toggle();
    await ui.submit();
    assert.equal(ui.status.dataset.kind, 'error');
    assert.equal(ui.checkbox.checked, true);
    assert.equal(ui.save.disabled, false);
    ui.api.put = put;
    await ui.submit();
    assert.deepEqual(ui.calls, [['/api/config/nodeinfo', { unmonitored: true }]]);
    assert.equal(ui.save.disabled, true);
});

test('invalid edits cannot submit an earlier valid interval with the toggle', async () => {
    const ui = setup({ interval_minutes: 180, unmonitored_supported: true });
    ui.toggle();
    ui.input.value = '60';
    ui.input.input();
    ui.input.value = '2';
    ui.input.input();
    await ui.submit();
    assert.equal(ui.status.dataset.kind, 'error');
    assert.deepEqual(ui.calls, []);
});
