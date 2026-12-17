const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function fixture() {
    const window = {};
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,
        '../../frontend/js/configuration/mqtt_card.js'), 'utf8'), {window});
    const card = new window.MqttConfigCard({
        async put(url, data) {
            assert.equal(url, '/api/config/mqtt');
            card.saved = data;
            return {mqtt: data};
        },
        signalRestart() {},
    });
    for (const field of ['enabled', 'host', 'port', 'user', 'topicRoot', 'region',
        'gateway', 'channels', 'json', 'locPrecision', 'ha', 'previewMt', 'previewMc', 'previewJson']) {
        card['_' + field] = {style: {}};
    }
    card._refreshRuntime = card._startRuntimePolling = () => {};
    return card;
}

test('MQTT region can be cleared, saved and rendered again without a US fallback', async () => {
    const card = fixture();
    card.render({mqtt: {region_segment: 'EU_868', publish_json: true, gateway_id: '!12345678'}});
    assert.equal(card._region.value, 'EU_868');
    card._region.value = '   ';
    card._renderPreviews();
    assert.equal(card._previewMt.textContent, 'msh/2/e/LongFast/!12345678');
    assert.equal(card._previewMc.textContent, 'msh/2/c/MeshCore/!12345678');
    assert.equal(card._previewJson.textContent, 'msh/2/json/LongFast/!12345678');
    await card._onSubmit({preventDefault() {}});
    assert.equal(card.saved.region_segment, '');
    card.render({mqtt: card.saved});
    assert.equal(card._region.value, '');
    assert.equal(card._previewMt.textContent, 'msh/2/e/LongFast/!12345678');
});

test('MQTT previews preserve defaults, nested regions and existing root suffixes', () => {
    const card = fixture();
    card.render({});
    assert.equal(card._region.value, 'US');
    assert.match(card._previewMt.textContent, /^msh\/US\/2\//);
    card.render({mqtt: {topic_root: '/custom/', region_segment: '/US/FL/'}});
    assert.match(card._previewMt.textContent, /^custom\/US\/FL\/2\//);
    card.render({mqtt: {topic_root: 'msh/EU', region_segment: 'eu'}});
    assert.match(card._previewMt.textContent, /^msh\/EU\/2\//);
});
