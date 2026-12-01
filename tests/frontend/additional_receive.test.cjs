const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('frontend/js/configuration/additional_receive_card.js', 'utf8');

function fixture(api) {
    const controls = new Map();
    const element = () => ({disabled: false, textContent: '', dataset: {}, children: [],
        replaceChildren(...items) { this.children = items; }, appendChild(item) { this.children.push(item); }});
    const context = vm.createContext({window: {}, document: {createElement: element}, console});
    vm.runInContext(source, context);
    const card = new context.window.AdditionalReceiveCard(api);
    card.root = {querySelector(selector) { if (!controls.has(selector)) controls.set(selector, element()); return controls.get(selector); }};
    let draft = {version: 1, mode: 'explicit', networks: []};
    card.body = () => draft;
    return {card, controls, change(value) { draft = value; }};
}

test('failed validation never enables saving or writes configuration', async () => {
    let writes = 0;
    const {card, controls} = fixture({post: async () => null, put: async () => { writes++; }, lastError: () => 'Cannot fit RF1'});
    await card.validate(); await card.save();
    assert.equal(controls.get('[data-save]').disabled, true);
    assert.equal(controls.get('[data-status]').textContent, 'Cannot fit RF1');
    assert.equal(writes, 0);
});

test('an old validation response cannot authorize a changed draft', async () => {
    let resolve;
    const {card, controls, change} = fixture({post: () => new Promise(r => { resolve = r; })});
    const pending = card.validate();
    change({version: 1, mode: 'legacy', networks: []});
    resolve({listeners: []}); await pending;
    assert.equal(card.validated, null);
    assert.equal(controls.get('[data-save]').disabled, true);
});

test('validated plan enables save, but subsequent edits invalidate it', async () => {
    const {card, controls} = fixture({post: async () => ({listeners: []})});
    await card.validate();
    assert.equal(controls.get('[data-save]').disabled, false);
    card.invalidate();
    assert.equal(controls.get('[data-save]').disabled, true);
    assert.equal(card.validated, null);
});

test('save failure does not claim success or request a restart', async () => {
    let restarts = 0;
    const {card, controls} = fixture({post: async () => ({listeners: []}), put: async () => null,
        lastError: () => 'Could not save', signalRestart: () => { restarts++; }});
    await card.validate(); await card.save();
    assert.equal(controls.get('[data-status]').dataset.kind, 'error');
    assert.equal(restarts, 0);
});
