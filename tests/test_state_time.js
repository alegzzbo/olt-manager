// Exercise the actual browser helpers with mocked requests and notifications.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/js/main.js'), 'utf8');
const start = source.indexOf('const STATE_TIME_BATCH');
const end = source.indexOf('async function diagPortStateTime', start);
assert.ok(start >= 0 && end > start);

let severity;
const ui = vm.createContext({toast: (_, level) => { severity = level; }});
vm.runInContext(source.slice(start, end), ui);
const stamp = '2026-01-02 03:04:05';
const indices = n => Array.from({length: n}, (_, i) => '1/1/1:' + (i + 1));

async function run() {
  for (const n of [0, 1, 128, 256, 257, 512, 513, 1000, 2048]) {
    let calls = 0, active = 0, peak = 0, done = 0;
    ui.POST = async (_, {idx_list}) => {
      calls++;
      peak = Math.max(peak, ++active);
      await Promise.resolve();
      active--;
      return {times: Object.fromEntries(idx_list.map(idx => [idx, stamp]))};
    };
    const r = await ui._fetchStateTimes('/diag/olt_state_time', {}, indices(n), k => { done = k; });
    assert.equal(calls, Math.ceil(n / 256));
    assert.ok(peak <= 2);
    assert.equal(done, n);
    assert.equal(r.got, n);
    ui._stateTimeToast(r);
    assert.equal(severity, 'ok');
  }

  for (const values of [[], ['N/A'], [{time: 'N/A'}], ['0000-00-00 00:00:00'], ['']]) {
    ui.POST = async () => ({times: {'1/1/1:1': values[0]}});
    const r = await ui._fetchStateTimes('/diag/port_state_time', {}, indices(1));
    ui._stateTimeToast(r);
    assert.equal(r.got, 0);
    assert.equal(severity, 'warn');
  }

  ui.POST = async (_, {idx_list}) => {
    if (idx_list[0] === '1/1/1:257') throw Error('timeout');
    return {times: {'1/1/1:1': {time: stamp}, '1/1/1:2': {time: 'N/A', cause: 'LOS'}}};
  };
  const partial = await ui._fetchStateTimes('/diag/port_state_time', {}, indices(257));
  ui._stateTimeToast(partial);
  assert.equal(partial.got, 1);
  assert.equal(partial.failed, 1);
  assert.equal(partial.times['1/1/1:2'].cause, 'LOS');
  assert.equal(severity, 'warn');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
