const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('saving unrelated edits cannot make a numeric YAML key usable', async () => {
    const window = {};
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,
        '../../frontend/js/configuration/meshcore_card.js'), 'utf8'), { window });
    let saved, refreshed = false, onInput, repair = true;
    const card = new window.MeshcoreConfigCard({
        async put(url, body) { saved = body.channels; return { saved: true }; },
        async refresh() { refreshed = true; }, toast() {},
    });
    card._esc = String;
    card._setStatus = () => {};
    const digits = '1'.repeat(32);
    const html = card._buildChannelRows([
        {name: 'A', key_hex: digits, key_unavailable: true},
        {name: 'B', key_hex: '0'.repeat(32), slot_unverified: true},
    ]);
    assert.equal(html.match(/data-needs-repair/g).length, 1);
    assert.match(html, /Companion slot unverified/);
    const input = {
        value: digits,
        addEventListener(event, fn) { if (event === 'input') onInput = fn; },
        removeAttribute() { repair = false; },
    };
    const row = {querySelector: key => key.includes('key_hex') ? input : {value: 'A'}};
    card._body = {
        querySelector: () => repair ? input : null,
        querySelectorAll: key => key.includes('tbody') || key.includes('data-mc-channels-body')
            ? [row] : key.includes('needs-repair') ? [input] : [],
    };
    card._wireChannelHandlers(card._body);
    await card._saveChannels();
    assert.equal(saved, undefined);
    input.value = 'ab'.repeat(16);
    onInput();
    await card._saveChannels();
    assert.equal(saved[0].key_hex, input.value);
    assert.equal(refreshed, true);
});
