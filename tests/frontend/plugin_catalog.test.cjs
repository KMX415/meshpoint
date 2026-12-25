const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const url = 'https://github.com/example/plugins';
const commit = '0123456789'.repeat(4);
const ref = 'abcdef1234'.repeat(4);
const plugin = {id: 'hello-service', version: '1.2.0', description: 'Demo', enabled: false};

function element(tag) {
    const selectors = new Map();
    return {
        tag, dataset: {}, classList: {add() {}}, children: [], textContent: '',
        setAttribute() {}, querySelectorAll() { return []; },
        querySelector(key) {
            if (!selectors.has(key)) selectors.set(key, element(key));
            return selectors.get(key);
        },
        addEventListener(type, action) { this[type] = action; },
        append(...items) { this.children.push(...items); },
        appendChild(item) { this.append(item); },
        prepend(item) { this.children.unshift(item); },
        replaceChildren(...items) { this.children = items; },
    };
}

async function load({installed = {url, commit}, sources = [], enabled = true} = {}) {
    const root = element('root');
    root.querySelector('#plugin-catalog').querySelector('form').elements = {url: {}, ref: {}, trusted: {}};
    const calls = [], prompts = [];
    const window = {confirm(message) { prompts.push(message); return window.accept; }};
    const context = vm.createContext({
        window, document: {createElement: element, createTextNode: element},
        async fetch(path, options) {
            calls.push({path, options});
            if (path === '/api/plugins') return Response.json({plugins: [{...plugin, source: installed}]});
            if (path === '/api/plugin-sources') return Response.json({sources, sources_enabled: enabled});
            if (path.startsWith('/api/plugin-sources/catalog?')) {
                return Response.json({plugins: [{...plugin, kind: 'app', version: '1.3.0', compatible: true}], themes: []});
            }
            if (path === '/api/plugin-sources/update') return Response.json({updated: true});
            throw Error('Unexpected request ' + path);
        },
    });
    for (const file of ['plugin_store_data', 'plugin_catalog', 'plugins_panel_controller']) {
        vm.runInContext(fs.readFileSync(path.join(__dirname, '../../frontend/js/settings', file + '.js'), 'utf8'), context);
    }
    const panel = new window.PluginsPanelController(root);
    await panel.refresh();
    assert.equal(panel.status.textContent, '');
    assert.equal(panel.list.children.length, 1);
    const catalog = panel.catalog;
    assert.equal(catalog.status.textContent, '');
    assert.equal(catalog.permission.disabled, false);
    assert.equal(catalog.permission.checked, enabled);
    const card = catalog.catalog.children.find(item => item.dataset.moduleId === plugin.id);
    const details = card.children.find(item => item.tag === 'details').children.map(item => item.textContent).join(' ');
    const buttons = card.children.find(item => item.className === 'store-card__actions').children;
    return {catalog, calls, prompts, window, details, buttons};
}

test('cold load renders a commit-only install outside the previews before checking permissions', async () => {
    const {catalog, calls, details, buttons} = await load();
    assert.deepEqual(calls.map(call => call.path), ['/api/plugins', '/api/plugin-sources']);
    assert.ok(catalog.catalog.children.some(item => item.dataset.moduleId === 'radio'));
    assert.ok(details.includes(url + ' · 01234567 · v1.2.0'));
    assert.deepEqual(buttons.map(button => button.textContent), ['Manage']);
});

test('missing or malformed installed revisions leave the panel usable with downloads off', async () => {
    for (const installed of [null, {url}, {url, commit: 42}, {url, ref: {}, commit: '  '}]) {
        const {details, buttons} = await load({installed, enabled: false});
        assert.doesNotMatch(details, /undefined|null|\[object Object\]|42/);
        assert.deepEqual(buttons.map(button => button.textContent), ['Manage']);
    }
});

test('updates distinguish the installed commit from the catalog pin and preserve the request', async () => {
    const {calls, catalog, prompts, window, details, buttons} = await load({sources: [{url, ref}]});
    assert.ok(details.includes(url + ' · abcdef12 · v1.3.0'));
    assert.match(catalog.list.children[0].children[0].textContent, /abcdef12$/);
    const update = buttons.find(button => button.textContent === 'Update');
    assert.equal(update.disabled, false);
    await update.click();
    assert.match(prompts[0], /from 01234567 to abcdef12\?/);
    assert.equal(calls.length, 3);
    window.accept = true;
    await update.click();
    const posts = calls.filter(call => call.options.method === 'POST');
    assert.equal(posts.length, 1);
    assert.equal(posts[0].path, '/api/plugin-sources/update');
    assert.deepEqual(JSON.parse(posts[0].options.body), {source: url, id: plugin.id});
});

test('the confirmation also handles a saved ref and a commit-only catalog revision', async () => {
    const {buttons, prompts, calls} = await load({installed: {url, ref: commit}, sources: [{url, commit: ref}]});
    await buttons.find(button => button.textContent === 'Update').click();
    assert.match(prompts[0], /from 01234567 to abcdef12\?/);
    assert.equal(calls.length, 3);
});

test('a missing installed revision is never inferred from the selected catalog', async () => {
    const {buttons, prompts} = await load({installed: {url}, sources: [{url, ref}]});
    await buttons.find(button => button.textContent === 'Update').click();
    assert.match(prompts[0], /Update hello-service to abcdef12\?/);
});

test('source rows tolerate alternate revision metadata without enabling cross-source updates', async () => {
    const other = 'https://github.com/example/other';
    const {catalog, details, buttons} = await load({sources: [{url: other, ref: null, commit: ref}]});
    assert.match(catalog.list.children[0].children[0].textContent, /abcdef12$/);
    assert.ok(details.includes(other + ' · abcdef12'));
    assert.equal(buttons.find(button => button.textContent === 'Update').disabled, true);
});
