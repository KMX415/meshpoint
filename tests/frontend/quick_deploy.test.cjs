const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const window = {};
for (const file of ['quick_deploy_card', 'radio_card']) {
    const filename = path.join(__dirname, '../../frontend/js/configuration', file + '.js');
    vm.runInNewContext(fs.readFileSync(filename, 'utf8'), { window });
}

function setup(get) {
    const card = new window.QuickDeployCard({ get, escape: String });
    const nodes = new Map();
    card.mount({
        querySelector(key) {
            if (!nodes.has(key)) nodes.set(key, { dataset: {}, addEventListener() {} });
            return nodes.get(key);
        },
    });
    return card;
}

const sample = {
    channel_name: 'Test', region: 'MY_919', use_preset: false,
    modem_preset_display: 'Custom', spreading_factor: 9, bandwidth_khz: 250,
    coding_rate: '4/6', slot: 9, frequency_mhz: 921.125, tx_enabled: false,
    hop_limit: 0, meshtastic_url: 'https://meshtastic.org/e/#synthetic',
};

test('preview identifies custom RF settings, slot and native TX state', async () => {
    const card = setup(async () => sample);
    await card.render();
    for (const value of ['MY_919', '921.125 MHz', 'SF9', '250 kHz', '4/6', 'Slot 9', 'Disabled']) {
        assert.ok(card._metaEl.innerHTML.includes(value), value);
    }
    assert.ok(card._qrHost.innerHTML.includes(sample.meshtastic_url));
    assert.equal(card._copyBtn.disabled, false);
    assert.equal(card._downloadBtn.disabled, false);
});

test('receiver warning precedes the QR and stays visible with either TX state or URL fallback', async t => {
    let result = sample;
    const card = setup(async () => result);
    window.QRCode = { toCanvas() {} };
    t.after(() => { delete window.QRCode; });
    card._qrHost.querySelector = () => ({});
    await card.render();
    assert.match(card._qrHost.innerHTML, /canvas/);
    assert.match(card._metaEl.innerHTML, /Export TX[\s\S]*Disabled/);
    const beforeQr = card._root.innerHTML.split('data-qr-host')[0];
    assert.match(beforeQr, /no region set[\s\S]*may enable TX/);
    assert.match(beforeQr, /default MQTT topic root/);

    delete window.QRCode;
    result = { ...sample, tx_enabled: true };
    await card.render();
    assert.match(card._metaEl.innerHTML, /Export TX[\s\S]*Enabled/);
    assert.ok(card._qrHost.innerHTML.includes(sample.meshtastic_url));
    assert.ok(card._root.innerHTML.startsWith(beforeQr));
    assert.equal(card._copyBtn.disabled, false);
});

test('a failed refresh clears the last export and disables both actions', async () => {
    let result = sample;
    const card = setup(async () => result);
    await card.render();
    result = null;
    const pending = card.render();
    assert.equal(card._copyBtn.disabled, true);
    assert.equal(card._downloadBtn.disabled, true);
    await pending;
    assert.equal(card._exportData, null);
    assert.equal(card._qrHost.innerHTML, '');
    assert.equal(card._metaEl.innerHTML, '');
    assert.equal(card._statusEl.dataset.kind, 'error');
});

test('late export cannot replace newer tuning or transmit settings', async () => {
    let finish;
    const old = new Promise(resolve => { finish = resolve; });
    const updated = { ...sample, tx_enabled: true, slot: null, frequency_mhz: 921.128,
        use_preset: true, modem_preset_display: 'LongFast', meshtastic_url: 'new-url' };
    let first = true;
    const card = setup(() => first ? old : Promise.resolve(updated));
    const pending = card.render();
    first = false;
    await card.render();
    finish(sample);
    await pending;
    assert.equal(card._exportData, updated);
    assert.ok(card._qrHost.innerHTML.includes(updated.meshtastic_url));
    assert.match(card._metaEl.innerHTML, /Enabled/);
    assert.match(card._metaEl.innerHTML, /Frequency override/);
    assert.doesNotMatch(card._metaEl.innerHTML, /SF9/);
});

test('a stale QR render cannot re-enable sharing after a failed refresh', async t => {
    let begin, finish;
    const started = new Promise(resolve => { begin = resolve; });
    const painting = new Promise(resolve => { finish = resolve; });
    window.QRCode = { toCanvas() { begin(); return painting; } };
    t.after(() => { delete window.QRCode; });
    let next = sample;
    const card = setup(async () => next);
    card._qrHost.querySelector = () => ({});
    const pending = card.render();
    await started;
    assert.match(card._qrHost.innerHTML, /canvas/);
    next = null;
    await card.render();
    finish();
    await pending;
    assert.equal(card._exportData, null);
    assert.equal(card._qrHost.innerHTML, '');
    assert.equal(card._downloadBtn.disabled, true);
    assert.equal(card._copyBtn.disabled, true);
});

test('radio editor uses the newly selected preset bandwidth for explicit slots', () => {
    const card = new window.RadioConfigEditCard({});
    card._regionEl = { value: 'US' };
    card._initial = { bandwidth_khz: 250 };
    card._presets = [{ name: 'LONG_SLOW', bw_khz: 125 }];
    card._currentMode = () => 'slot';
    let selected = 'LONG_FAST';
    card._setSelectedPreset = name => { selected = name; };
    card._selectedPreset = () => selected;
    card._slotEl = { value: '27' };
    card._freqEl = { value: '908.625' };
    card._onPresetChip('LONG_SLOW');
    assert.equal(card._slotEl.value, '27');
    assert.equal(card._freqEl.value, '905.3125');
    assert.equal(card._freqToSlot(905.3125), 27);
});

test('changing regions preserves the selected slot even if MHz is unchanged', async () => {
    let saved;
    const card = new window.RadioConfigEditCard({
        async put(url, body) {
            assert.equal(url, '/api/config/radio');
            saved = body;
            return { saved: true };
        },
        toast() {}, async refresh() {},
    });
    card._initial = { region: 'US', frequency_mhz: 921.125, bandwidth_khz: 250,
        preset: 'LONG_FAST', hop_limit: 3 };
    card._selectedPreset = () => 'LONG_FAST';
    card._regionEl = { value: 'MY_919' };
    card._slotEl = { value: '9' };
    card._freqEl = { value: '' };
    card._hopEl = { value: '3' };
    card._onSlotChange();
    await card._onSubmit({ preventDefault() {} });
    assert.equal(saved.region, 'MY_919');
    assert.equal(saved.frequency_mhz, 921.125);
});
