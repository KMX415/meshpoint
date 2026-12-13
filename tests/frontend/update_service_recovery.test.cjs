const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function simulate(replies) {
    const requests = [];
    const context = {
        window: {}, AbortSignal, setTimeout,
        fetch: async (url, options) => {
            requests.push({ url, options });
            const boot = replies.shift();
            if (boot === 'offline') throw new Error('offline');
            return { ok: boot !== 'busy', headers: { get: name =>
                name === 'X-Meshpoint-Boot' ? boot : null } };
        },
    };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,
        '../../frontend/js/settings/update_progress_view.js'), 'utf8'), context);
    const view = new context.window.UpdateProgressView({ dataset: {}, querySelector: () => null });
    view._appendTerminalLine = () => {};
    return { view, requests };
}

test('old service answering during upgrade cannot trigger early reload', async () => {
    const { view, requests } = simulate(['a', 'a', 'a', 'offline', 'busy', 'b']);
    await view.rememberServiceBoot();
    assert.equal(await view.waitForServiceRecovery({ intervalMs: 1, timeoutMs: 2000 }), true);
    assert.equal(requests.length, 6);
    assert.ok(requests.every(r => r.url === '/api/identity' && r.options.cache === 'no-store'));
});

test('a fast restart can finish between polls, including rollback to a legacy release', async () => {
    for (const next of ['b', null]) {
        const { view, requests } = simulate(['a', next]);
        await view.rememberServiceBoot();
        assert.equal(await view.waitForServiceRecovery({ intervalMs: 1, timeoutMs: 2000 }), true);
        assert.equal(requests.length, 2);
    }
});

test('unchanged service times out without claiming recovery', async () => {
    const { view } = simulate(Array(100).fill('a'));
    await view.rememberServiceBoot();
    assert.equal(await view.waitForServiceRecovery({ intervalMs: 5, timeoutMs: 20 }), false);
    assert.notEqual(view.root.dataset.state, 'online');
});
