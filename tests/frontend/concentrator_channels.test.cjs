const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function fixture() {
    const requests = [];
    const context = vm.createContext({
        AbortController,
        window: {PlatformContext: {isNodePlatform: config => config.node}},
        fetch(url, options) {
            return new Promise(resolve => requests.push({url, options, resolve}));
        },
    });
    const source = fs.readFileSync(path.join(__dirname, '../../frontend/js/concentrator_channels.js'), 'utf8');
    const card = vm.runInContext(source + '\nnew ConcentratorChannels()', context);
    const rendered = [];
    Object.assign(card, {
        root: {}, status: {}, summary: {},
        report: {replaceChildren() { rendered.length = 0; }},
        draw(data) { rendered.push(data); },
    });
    return {card, requests, rendered};
}

const live = {available: true, started: true, plan_state: 'current', syncword: 43,
    channels: [{enabled: true}, {enabled: false}]};

test('node platforms skip diagnostics and only the newest authenticated GET renders', async () => {
    const {card, requests, rendered} = fixture();
    card.render({node: true});
    assert.equal(card.root.hidden, true);
    assert.equal(requests.length, 0);
    const old = card.render({});
    const current = card.refresh();
    assert.equal(requests[0].options.signal.aborted, true);
    for (const {url, options} of requests) {
        assert.equal(url, '/api/concentrator/channels');
        assert.equal(options.method || 'GET', 'GET');
        assert.equal(options.cache, 'no-store');
        assert.equal(options.credentials, 'same-origin');
    }
    requests[1].resolve({ok: true, json: () => live});
    await current;
    requests[0].resolve({ok: true, json: () => ({started: false})});
    await old;
    assert.deepEqual(rendered, [live]);
    assert.match(card.status.textContent, /matches/);
    assert.equal(card.root.hidden, false);
});

test('failure, stopped receiver and missing hardware clear previously active data', async () => {
    const {card, requests, rendered} = fixture();
    async function respond(data) {
        const load = card.refresh();
        requests.at(-1).resolve({ok: !!data, json: () => data});
        await load;
    }
    await respond(live);
    await respond(null);
    assert.equal(rendered.length, 0);
    assert.equal(card.summary.textContent, 'Unavailable');
    await respond(live);
    await respond({available: true, started: false});
    assert.equal(rendered.length, 0);
    assert.equal(card.summary.textContent, 'Stopped');
    await respond({available: false, started: false});
    assert.equal(card.root.hidden, true);
});

test('fallback and unknown sync word are explicit even when a plan was saved', () => {
    const {card} = fixture();
    const warning = card.planStatus({fallback: true, syncword: null, plan_state: 'pending'});
    assert.match(warning, /main channel only/);
    assert.match(warning, /differs/);
    assert.match(warning, /unconfirmed/);
    assert.match(card.planStatus({...live, plan_state: 'invalid'}), /invalid/);
});
