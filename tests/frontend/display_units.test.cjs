const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const metric = {temperature: 'celsius', distance: 'metric'};
const imperial = {temperature: 'fahrenheit', distance: 'imperial'};

async function browser(device, legacy, blocked = false) {
    const input = value => ({value, addEventListener(type, callback) { this[type] = callback; }});
    const temp = ['fahrenheit', 'celsius'].map(input);
    const dist = ['imperial', 'metric'].map(input);
    const button = input('');
    const status = {dataset: {}};
    const form = {
        querySelector: selector => selector === '[data-display-save]' ? button : status,
        querySelectorAll: selector => selector === '[data-display-temp]' ? temp : dist,
    };
    let stored = JSON.stringify(legacy);
    const events = [];
    const window = {
        dispatchEvent(event) { events.push(event.type); },
        DangerousPanelController: class { bind() {} },
        async fetch(url, options) {
            assert.equal(url, '/api/config/dashboard/display-units');
            if (options.method === 'PUT') {
                device.writes++;
                if (device.failSave) return {ok: false};
                device.units = JSON.parse(options.body);
                return {ok: true, json: async () => ({saved: true})};
            }
            if (device.failLoad) throw Error('offline');
            return {ok: true, json: async () => device.units};
        },
    };
    const context = vm.createContext({
        window, AbortSignal,
        fetch: (...args) => window.fetch(...args),
        localStorage: {
            getItem(key) { return key === 'meshpoint.displayUnits' ? stored : null; },
            setItem(key, value) {
                if (blocked) throw Error('quota');
                stored = value;
            },
        },
        CustomEvent: class { constructor(type) { this.type = type; } },
        document: {
            addEventListener() {},
            getElementById: id => ({
                'settings-dangerous-panel': {}, 'meshpoint-display-prefs': form,
            })[id],
        },
    });
    for (const script of ['meshpoint_display_units', 'settings/meshpoint_display_form', 'app']) {
        vm.runInContext(fs.readFileSync(path.resolve(__dirname, '../../frontend/js', script + '.js'), 'utf8'), context);
    }
    const units = window.MeshpointDisplayUnits;
    const state = await units.loadDevicePrefs();
    context._bootDangerousPanel({onRouteChange() {}}, state);
    return {units, button, status, events, temp, dist, stored: () => stored};
}

test('legacy preferences remain local until explicit save, then shared units win on reload', async () => {
    const device = {units: null, writes: 0};
    const first = await browser(device, metric);
    const second = await browser(device, imperial);
    assert.equal(first.units.formatTemperature(0), '0.0\u00b0C');
    assert.equal(second.units.formatTemperature(0), '32.0\u00b0F');
    assert.ok(first.temp[1].checked && first.dist[1].checked);
    assert.equal(device.writes, 0);
    assert.equal(first.stored(), JSON.stringify(metric));
    await first.button.click();
    assert.equal(first.status.dataset.kind, 'success');
    assert.deepEqual(device.units, metric);
    for (const local of [imperial, undefined]) {
        const next = await browser(device, local);
        assert.equal(next.units.formatDistanceKm(1), '1.0 km');
        assert.equal(next.units.formatAltitude(10), '10 m');
        assert.equal(next.units.formatTemperature(0), '0.0\u00b0C');
    }
    assert.equal(device.writes, 1);
});

test('blocked storage still allows a confirmed device save and live update', async () => {
    const device = {units: null, writes: 0};
    const f = await browser(device, undefined, true);
    f.temp[0].checked = false;
    f.temp[1].checked = true;
    f.temp[1].change();
    assert.equal(device.writes, 0);
    await Promise.all([f.button.click(), f.button.click()]);
    assert.equal(device.writes, 1);
    assert.deepEqual(device.units, {...imperial, temperature: 'celsius'});
    assert.deepEqual(f.events, ['meshpoint:display-units']);
    assert.equal(f.units.formatTemperature(0), '0.0\u00b0C');
    assert.equal(f.status.dataset.kind, 'success');
});

test('failed saves revert controls and preserve effective units', async () => {
    const device = {units: metric, writes: 0, failSave: true};
    const f = await browser(device);
    f.dist[0].checked = true;
    f.dist[1].checked = false;
    await f.button.click();
    assert.equal(f.status.dataset.kind, 'error');
    assert.equal(f.button.disabled, false);
    assert.ok(f.dist[1].checked && !f.dist[0].checked);
    assert.equal(f.units.getPrefs().distance, 'metric');
    assert.equal(f.stored(), JSON.stringify(metric));
});

test('unavailable device retains legacy choices without overwriting unknown shared settings', async () => {
    const device = {failLoad: true, writes: 0};
    const f = await browser(device, metric);
    assert.equal(f.units.getPrefs().distance, 'metric');
    assert.equal(f.status.dataset.kind, 'error');
    assert.ok(f.button.disabled);
    await f.button.click();
    assert.equal(device.writes, 0);
});
