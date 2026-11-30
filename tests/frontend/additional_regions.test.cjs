const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
function load(file, name) {
    const context = vm.createContext({window: {}});
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../frontend/js', file), 'utf8') + `;this.Result = ${name};`, context);
    return context.Result;
}
const Edit = load('configuration/radio_card.js', 'RadioConfigEditCard');
const View = load('radio_config_card.js', 'RadioConfigCard');
for (const [region, low, high] of [['MY_919',919,924],['JP',920.5,923.5],['TW',920,925],['TH',920,925],['US',902,928],['EU_868',863,870]]) {
    test(`${region}: editor and display agree across bandwidths`, () => {
        const edit = new Edit({});
        const view = new View({});
        edit._regionEl = {value: region};
        for (const bw of [125,250,500]) {
            edit._slotBandwidth = () => bw;
            const count = Math.floor((high-low)*1000/bw);
            for (const slot of [1,count]) {
                const freq = low + bw/2000 + (slot-1)*bw/1000;
                assert.equal(edit._slotToFreq(slot),freq);
                assert.equal(edit._freqToSlot(freq),slot);
                assert.equal(view._slotFor({region,bandwidth_khz:bw,frequency_mhz:freq}),String(slot));
            }
        }
    });
}

