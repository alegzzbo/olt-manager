// Run with node --test tests/test_diag_ui.js
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const script = fs.readFileSync(require.resolve('../static/js/main.js'), 'utf8');
const template = fs.readFileSync(require.resolve('../templates/index.html'), 'utf8');

function diagnostics(html = template) {
  const ids = new Set(Array.from(html.matchAll(/\sid="([^"]+)"/g), m => m[1]));
  const elements = new Map();
  function element(id) {
    if(!ids.has(id)) return null;
    if(!elements.has(id)) elements.set(id, {
      value: '', textContent: '', classList: {add() {}, remove() {}, toggle() {}},
    });
    return elements.get(id);
  }
  const now = new Date(2026, 11, 1, 12, 30).getTime();
  const context = vm.createContext({
    window: {addEventListener() {}}, setInterval() {},
    document: {
      getElementById: element, addEventListener() {}, querySelector() {},
      documentElement: {setAttribute() {}},
    },
    Date: class extends Date {
      constructor(...args) { super(...(args.length ? args : [now])); }
    },
  });
  vm.runInContext(script + '\nthis.port = PORT; this.oltState = OLT_STATE; this.state = S;', context);
  return {context, element};
}

test('PORT starts with the latest hour and keeps day and hour boundaries disjoint', () => {
  const {context: ui, element} = diagnostics();
  element('d-port-filter').value = 'all';
  ui.port.states = [
    '2026-10-25 16:00:00', '2026-11-30 23:59:59', '2026-12-01 00:00:00',
    '2026-12-01 10:59:59', '2026-12-01 11:00:00', '2026-12-01 11:35:10',
    'N/A', '', '2026-11-31 12:00:00',
  ].map((_time, idx) => ({_time, idx, phase: _time ? 'LOS' : 'working'}));
  const ids = () => Array.from(ui.port.filtered, s => s.idx);
  ui.diagPortStateFilter();
  ui.portTimeFilterStep(-1);
  assert.deepEqual(ids(), [4, 5]);
  assert.match(element('d-time-filter-label').textContent, /01\.12\.2026.*11:00–12:00/);
  ui.portTimeFilterStep(-1);
  assert.deepEqual(ids(), [3]);
  ui.portTimeFilterStep(0);
  assert.deepEqual(ids(), [2, 3, 4, 5]);
  assert.equal(element('btn-time-filter-next').disabled, true);
  ui.portTimeFilterStep(-1);
  assert.deepEqual(ids(), [1]);
  ui.portTimeFilterStep(1);
  assert.deepEqual(ids(), [2, 3, 4, 5]);
  ui.portTimeFilterClear();
  assert.equal(ids().length, ui.port.states.length);
});

test('PORT skips empty hours and days in both directions and stops at the ends', () => {
  const {context: ui, element} = diagnostics();
  element('d-port-filter').value = 'LOS';
  ui.port.states = [
    {phase:'LOS', _time:'2026-09-10 01:10:00'},
    {phase:'DyingGasp', _time:'2026-11-30 12:00:00'},
    {phase:'LOS', _time:'2026-12-01 10:45:00'},
    {phase:'LOS', _time:'2026-12-01 10:59:59'},
    {phase:'LOS', _time:'N/A'},
    {phase:'LOS', _time:'2026-12-02 00:00:00'},
  ];
  ui.diagPortStateFilter();
  for(const start of [-1, 0]) {
    ui.portTimeFilterStep(start);
    assert.equal(ui.port.filtered.length, 2);
    assert.equal(element('btn-time-filter-next').disabled, true);
    ui.portTimeFilterStep(-1);
    assert.deepEqual(Array.from(ui.port.filtered), [ui.port.states[0]]);
    assert.equal(element('btn-time-filter-prev').disabled, true);
    assert.equal(element('btn-time-filter-next').disabled, false);
    ui.portTimeFilterStep(-1);
    assert.deepEqual(Array.from(ui.port.filtered), [ui.port.states[0]]);
    ui.portTimeFilterStep(1);
    assert.deepEqual(Array.from(ui.port.filtered), ui.port.states.slice(2, 4));
    ui.portTimeFilterClear();
  }
});

test('PORT offers the latest populated day when today is empty and adjusts to phase changes', () => {
  const {context: ui, element} = diagnostics();
  element('d-port-filter').value = 'all';
  ui.port.states = [
    {phase:'LOS', _time:'2026-10-10 11:00:00'},
    {phase:'DyingGasp', _time:'2026-11-18 00:00:00'},
    {phase:'OffLine', _time:'N/A'},
  ];
  ui.diagPortStateFilter();
  assert.equal(element('btn-time-filter-day').textContent, 'По дням');
  ui.portTimeFilterStep(0);
  assert.equal(element('d-time-filter-label').textContent, '18.11.2026');
  element('d-port-filter').value = 'LOS';
  ui.diagPortStateFilter();
  assert.equal(element('d-time-filter-label').textContent, '10.10.2026');
  assert.deepEqual(Array.from(ui.port.filtered), [ui.port.states[0]]);
  assert.equal(element('btn-time-filter-prev').disabled, true);
  assert.equal(element('btn-time-filter-next').disabled, true);
  element('d-port-filter').value = 'OffLine';
  ui.diagPortStateFilter();
  assert.equal(ui.port.timeFilter, null);
  assert.deepEqual(Array.from(ui.port.filtered), [ui.port.states[2]]);
});

test('PORT renders the time response with older or incomplete filter markup', async () => {
  for(const html of [
    template.replace('id="btn-time-filter-day"', ''),
    template.replace(/id="(?:btn-time-filter-[^"]+|d-time-filter-label)"/g, ''),
  ]) {
    const {context: ui, element} = diagnostics(html);
    assert.equal(element('btn-time-filter-day'), null);
    element('d-port-filter').value = 'all';
    element('d-olt').value = 'OLT';
    element('d-onu').value = '1/1/1';
    ui.port.states = [{idx:'1/1/1:1', phase:'LOS'}, {idx:'1/1/1:2', phase:'working'}];
    const requests = [], errors = [];
    ui.toast = (msg, type) => { if(type === 'err') errors.push(msg); };
    ui.fetch = async (path, opts) => {
      requests.push([opts.method, path, JSON.parse(opts.body)]);
      return {
        ok:true, headers:{get: () => 'application/json'},
        json: async () => ({times:{'1/1/1:1':{time:'2026-12-01 09:12:34', cause:'LOS'}}}),
      };
    };
    ui.diagPortStateFilter();
    await ui.diagPortStateTime();
    assert.deepEqual(requests, [['POST', '/api/diag/port_state_time', {
      olt:'OLT', onu_addr:'gpon-onu_1/1/1:1', idx_list:['1/1/1:1'],
    }]]);
    assert.deepEqual(errors, []);
    assert.match(element('d-port-state-tbody').innerHTML, /2026-12-01 09:12:34/);
    assert.equal(element('btn-port-time').disabled, false);
    if(element('btn-time-filter-prev')) {
      ui.portTimeFilterStep(-1);
      assert.match(element('d-time-filter-label').textContent, /09:00–10:00/);
    }
  }
});

test('PORT combines the phase filter with SNMP and Telnet timestamps', async () => {
  const {context: ui, element} = diagnostics();
  element('d-port-filter').value = 'offline_any';
  element('d-olt').value = 'OLT';
  element('d-onu').value = '1/1/1';
  ui.port.states = [
    {idx:'1/1/1:1', phase:'LOS'}, {idx:'1/1/1:2', phase:'DyingGasp'},
    {idx:'1/1/1:3', phase:'working'},
  ];
  ui.toast = () => {};
  ui.fetch = async () => ({
    ok:true, headers:{get: () => 'application/json'},
    json: async () => ({times:{
      '1/1/1:1': {time:'2026-12-01 09:00:00', cause:'LOS'},
      '1/1/1:2': '2026-12-01 12:00:00',
    }}),
  });
  ui.diagPortStateFilter();
  await ui.diagPortStateTime();
  element('d-port-filter').value = 'LOS';
  ui.diagPortStateFilter();
  ui.portTimeFilterStep(-1);
  assert.match(element('d-time-filter-label').textContent, /09:00–10:00/);
  assert.equal(ui.port.filtered[0]._cause, 'LOS');
  element('d-port-filter').value = 'all';
  ui.portTimeFilterStep(0);
  assert.equal(ui.port.filtered.length, 2);
});

test('OLT shows VLAN fields and raw output, escaping device text', async () => {
  const {context: ui, element} = diagnostics();
  ui.state.settings = {olts: [{name:'OLT', vendor:'zte_c620'}]};
  element('d-olt').value = 'OLT';
  element('d-olt-vlan').value = '1415';
  ui._syncOltTools();
  ui.fetch = async (path, opts) => {
    assert.equal(path, '/api/diag/olt_vlan');
    assert.deepEqual(JSON.parse(opts.body), {olt:'OLT', vlan:1415});
    return {
      ok:true, headers:{get: () => 'application/json'},
      json: async () => ({
        found:true, fields:{name:'PPPOE', description:'<test>'}, raw:'vlanid:1415',
        untagged:[], tagged:['vport-1/1/1.3-5,7-8:1', 'sg1'],
      }),
    };
  };
  await ui.diagOltVlan();
  assert.match(element('d-olt-vlan-title').textContent, /VLAN 1415 · PPPOE · OLT/);
  assert.match(element('d-olt-vlan-details').innerHTML, /&lt;test&gt;.*untagged.*tagged.*vport-1\/1\/1.3-5,7-8:1\nsg1/s);
  assert.match(element('d-term-olt').textContent, /show vlan 1415\nvlanid:1415/);
});

test('PORT never deletes a selection from another OLT or port', async () => {
  const {context: ui, element} = diagnostics();
  element('d-olt').value = 'lab';
  element('d-onu').value = '1/1/2';
  ui.port.key = 'lab|1/1/1';
  const sent = [];
  ui.toast = () => {};
  ui.fetch = async (_, options) => {
    sent.push(JSON.parse(options.body));
    return {ok:true, headers:{get:()=> 'application/json'}, json:async()=>({ok:true})};
  };
  ui.setTimeout = () => {};
  await ui._portDeleteRun(['1/1/1:5'], false);
  ui.port.key = 'lab|1/1/2';
  await ui._portDeleteRun(['1/1/1:5'], false);
  element('d-olt').value = 'other';
  await ui._portDeleteRun(['1/1/2:5'], false);
  assert.deepEqual(sent, []);
  element('d-olt').value = 'lab';
  await ui._portDeleteRun(['1/1/2:5'], false);
  assert.deepEqual(sent, [{olt:'lab', olt_port:'gpon-olt_1/1/2', onu_nums:['5'], clear_all:false}]);
});

test('PORT ignores a response received after the operator changed ports', async () => {
  const {context: ui, element} = diagnostics();
  element('d-olt').value = 'lab';
  element('d-onu').value = '1/1/1';
  ui.diagTab = () => {};
  ui.fetch = async () => {
    element('d-onu').value = '1/1/2';
    return {ok:true, headers:{get:()=> 'application/json'},
            json:async()=>({states:[{idx:'1/1/1:5'}]})};
  };
  await ui.diagPortState();
  assert.equal(ui.port.states.length, 0);
  assert.equal(ui.port.key, '');
});

test('OLT time batches retain partial results and respect an empty filter', async () => {
  const {context: ui, element} = diagnostics();
  element('d-olt').value = ui.oltState.olt = 'lab';
  element('d-olt-filter').value = 'all';
  const rows = Array.from({length:257}, (_,i) => ({idx:'1/1/1:'+(i+1), phase:'LOS'}));
  ui.oltState.states = rows;
  const sizes = [];
  let severity;
  ui.toast = (_,level) => { severity = level; };
  ui.fetch = async (_, options) => {
    const {idx_list} = JSON.parse(options.body);
    sizes.push(idx_list.length);
    if(idx_list.length === 1) throw Error('timeout');
    return {ok:true, headers:{get:()=> 'application/json'},
            json:async()=>({times:{'1/1/1:1':'2026-03-01 10:00:00'}})};
  };
  await ui.diagOltStateTime();
  assert.deepEqual(sizes, []);
  ui.oltState.filtered = rows;
  await ui.diagOltStateTime();
  assert.deepEqual(sizes, [256, 1]);
  assert.equal(rows[0].time, '2026-03-01 10:00:00');
  assert.equal(severity, 'warn');
  assert.equal(element('btn-olt-state-time').disabled, false);
});

test('OLT selection clears rows of the previous station', () => {
  const {context: ui, element} = diagnostics();
  element('d-olt').value = 'new';
  ui.oltState.olt = 'previous';
  ui.oltState.states = [{idx:'1/1/1:1', phase:'LOS'}];
  element('d-olt-state-tbody').innerHTML = '<tr><td>previous</td></tr>';
  ui._syncOltTools();
  assert.equal(element('d-olt-state-tbody').innerHTML, '');
  assert.equal(ui.oltState.states.length, 0);
});
