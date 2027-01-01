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
      getElementById: element, addEventListener() {}, querySelector() {}, querySelectorAll() { return []; },
      documentElement: {setAttribute() {}},
    },
    Date: class extends Date {
      constructor(...args) { super(...(args.length ? args : [now])); }
    },
  });
  vm.runInContext(script + '\nthis.port = PORT; this.oltState = OLT_STATE; this.state = S;', context);
  return {context, element};
}

function updateView(id, tabId) {
  const {context:ui, element} = diagnostics();
  const storage = new Map();
  ui.sessionStorage = {
    getItem: key => storage.get(key),
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  };
  ui.performance = {getEntriesByType: () => [{type:'reload'}]};
  Object.assign(ui.state, {user:'operator', role:'user', settings:{password:'private'}});
  const tab = tabId && Object.assign(element(tabId), {id:tabId, matches:() => true});
  if (tab) tab.classList.contains = name => name === 'adm-only' && tabId === 'atab-log';
  const panel = Object.assign(element('p-' + id), {
    id:'p-' + id, contains:el => el === tab,
    querySelector:sel => sel === '.stab.act' ? tab : null,
  });
  ui.document.querySelector = sel => sel === '.panel.act' ? panel :
    sel === '.main' ? {scrollTop:0} : sel.startsWith('.ni') ? {} : null;
  const calls = [];
  ui.nav = name => calls.push(name);
  return {ui, element, storage, calls};
}

test('update snapshot is single-use, ignores other accounts and excludes commands and credentials', () => {
  const {ui, element, storage, calls} = updateView('reg');
  element('r-sn').value = 'ZTEG12345678';
  element('r-iface-cmds').value = 'private commands';
  element('c-op').value = 'private password';
  ui._saveUpdateContext();
  assert.doesNotMatch([...storage.values()][0], /private|cmds|password/);
  const ctx = ui._takeUpdateContext();
  assert.equal(ui._takeUpdateContext(), undefined);
  assert.equal(storage.size, 0);
  assert.equal(ui._restoreUpdateContext({...ctx, user:'other'}), false);
  assert.equal(ui._restoreUpdateContext({...ctx, role:'admin'}), false);
  assert.deepEqual(calls, []);
  element('r-sn').value = '';
  element('r-iface-cmds').value = '';
  ctx.fields['r-iface-cmds'] = 'unexpected';
  assert.equal(ui._restoreUpdateContext(ctx), true);
  assert.equal(element('r-sn').value, 'ZTEG12345678');
  assert.equal(element('r-iface-cmds').value, '');
  assert.deepEqual(calls, ['reg']);
});

test('expired, corrupt, non-reload and admin-only update contexts are discarded', () => {
  const {ui, storage, calls} = updateView('mig', 'atab-log');
  ui._saveUpdateContext();
  const [[key, raw]] = storage;
  assert.equal(ui._restoreUpdateContext(ui._takeUpdateContext()), false);
  assert.deepEqual(calls, []);
  for (const bad of ['{', JSON.stringify({...JSON.parse(raw), at:Date.now()-121000})]) {
    storage.set(key, bad);
    assert.equal(ui._takeUpdateContext(), undefined);
    assert.equal(storage.size, 0);
  }
  storage.set(key, raw);
  ui.performance.getEntriesByType = () => [{type:'navigate'}];
  assert.equal(ui._takeUpdateContext(), undefined);
  assert.equal(storage.size, 0);
});

test('update restores signal filters, tab, page and sorting before fetching the list once', () => {
  const {ui, element, calls} = updateView('signals', 'sig-tab-onus');
  element('sig-f-q').value = 'serial';
  Object.assign(element('sig-f-online'), {type:'checkbox', checked:false});
  vm.runInContext("_sigMonState.page = 4; _sigMonState.onuSort = {col:'sn',dir:1}", ui);
  ui._saveUpdateContext();
  element('sig-f-q').value = '';
  element('sig-f-online').checked = true;
  vm.runInContext("_sigMonState.page = 1; _sigMonState.onuSort = {col:'dn',dir:-1}", ui);
  ui.sigMonOnus = () => calls.push('extra request');
  ui.sigMonLoad = () => calls.push(vm.runInContext(
    "[_sigMonState.tab, _sigMonState.page, _sigMonState.onuSort.col, gv('sig-f-q'), document.getElementById('sig-f-online').checked].join('/')", ui));
  assert.equal(ui._restoreUpdateContext(ui._takeUpdateContext()), true);
  assert.deepEqual(calls, ['signals', 'onus/4/sn/serial/false']);
});

test('update repeats only completed diagnostics on the same supported target', () => {
  const {ui, element, calls} = updateView('diag', 'dtab-onu');
  element('p-diag').querySelector = sel => sel === '.stab.act' ? element('dtab-onu') : element('d-act-card');
  const olt = element('d-olt');
  Object.assign(olt, {value:'OLT-1', tagName:'SELECT', options:[{value:'OLT-1'}]});
  ui.state.onuResult = {olt:'OLT-1', onu:'gpon-onu_1/2/3:5'};
  element('d-onu').value = '2/3:5';
  ui._portSync = ui._syncOltTools = () => {};
  ui.diagTab = id => calls.push(id);
  ui.diagRun = () => calls.push('read');
  ui._saveUpdateContext();
  const ctx = ui._takeUpdateContext();
  ui._restoreUpdateContext(ctx);
  assert.deepEqual(calls, ['diag', 'onu', 'read']);
  calls.length = 0;
  element('d-onu').value = '2/3:6';
  ui._saveUpdateContext();
  ui._restoreUpdateContext(ui._takeUpdateContext());
  assert.deepEqual(calls, ['diag', 'onu']);
  calls.length = 0;
  Object.assign(olt, {value:'', options:[]});
  ui._restoreUpdateContext(ctx);
  assert.equal(olt.value, '');
  assert.deepEqual(calls, ['diag', 'onu']);
});

test('update restores the submitted BRAS session by identity and leaves edited queries unsubmitted', async () => {
  const {ui, element, calls} = updateView('bras');
  const selected = {bras:'A', interface:'if1', ip:'192.0.2.1', mac:'a'};
  ui.state.selSess = selected;
  ui.state.brasQuery = element('bq').value = 'login';
  ui.brasSearch = async () => { calls.push('search'); ui.window._sessions = [{...selected, interface:'if2'}, selected]; };
  ui.brasSelect = index => calls.push(index);
  ui._saveUpdateContext();
  await ui._resumeUpdateView(ui._takeUpdateContext());
  element('bq').value = 'draft';
  ui._saveUpdateContext();
  await ui._resumeUpdateView(ui._takeUpdateContext());
  assert.deepEqual(calls, ['search', 1]);
});

test('incident Stop offsets render defaults, preserve zero and reject invalid minutes', () => {
  const view = diagnostics();
  view.context._incCfgRender({});
  const html = view.element('cfg-inc-body').innerHTML;
  assert.match(html, /id="inc-c-stop_before_min" value="2"/);
  assert.match(html, /id="inc-c-stop_after_min" value="5"/);
  const {context: ui, element} = diagnostics(html);
  ui.toast = () => {};
  const settings = {};
  element('inc-c-stop_before_min').value = '0';
  for(const value of ['', '-1', '3.5', '1441']){
    element('inc-c-stop_after_min').value = value;
    assert.equal(ui._incCfgCollect(settings), false);
  }
  element('inc-c-stop_after_min').value = '7';
  assert.equal(ui._incCfgCollect(settings), true);
  assert.equal(settings.incidents.stop_before_min, 0);
  assert.equal(settings.incidents.stop_after_min, 7);
  view.context._incCfgRender(settings);
  assert.match(view.element('cfg-inc-body').innerHTML, /id="inc-c-stop_before_min" value="0"/);
});

test('incident timestamps use browser time, preserve UTC and measure elapsed time across offset changes', () => {
  const {context: ui} = diagnostics();
  const row = {stopped_at:'2026-12-28 00:00:00', stopped_at_utc:'2026-12-28T10:03:25Z', recovered:0};
  const d = new Date(row.stopped_at_utc);
  const pad = n => String(n).padStart(2, '0');
  const local = `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:25`;
  assert.equal(ui._incTime(row,'stopped_at'), local);
  assert.match(ui._incTimeHtml(row,'stopped_at'), /UTC · 2026-12-28T10:03:25Z/);
  ui.incident = {sessions:[row]};
  vm.runInContext('_incCurr = incident', ui);
  let copied;
  ui.cpText = text => { copied = text; };
  ui.incCopySession(0);
  assert.ok(copied.includes('Отключение: '+local));
  assert.equal(ui._incOutageDuration({recovered:1, stopped_at:'2026-10-25 02:56:30', started_at:'2026-10-25 02:05:00',
    stopped_at_utc:'2026-10-25T00:56:30Z', started_at_utc:'2026-10-25T01:05:00Z'}), '00:08:30');
});

test('collapsed incidents show the subscriber outage before the overall archive dates', () => {
  const {context: ui, element} = diagnostics();
  const out = element('inc-out');
  const wrapper = {scrollLeft:0};
  out.querySelector = () => wrapper;
  const session = {login:'user<1>', recovered:1, stopped_at:'2026-12-20 10:00:00',
    started_at:'2026-12-20 10:06:18'};
  ui.row = {id:25, title:'Test OLT', status:'closed', started_at:'2026-12-20 09:58:00',
    closed_at:'2026-12-25 16:00:00', login_recovered:0,
    subscriber_summary:{count:3, pending:2, session}};
  vm.runInContext('_incArchive = 1; _incList = [row]; incRender()', ui);
  assert.match(out.innerHTML, /Абонент · RADIUS.*Объект.*Начало аварии.*Закрытие аварии/s);
  assert.match(out.innerHTML, /user&lt;1&gt;.*Перерыв 00:06:18.*Stop.*2026-12-20 10:00:00.*Start.*2026-12-20 10:06:18.*Ещё совпадений 2.*2026-12-25 16:00:00/s);
  Object.assign(session, {recovered:0, onu_up:1, onu_up_at:'2026-12-20 10:03:00'});
  const pending = ui._incSubscriberHtml(ui.row);
  assert.match(pending, /Нет подтверждения.*Подъём ONU.*10:03:00/s);
  assert.doesNotMatch(pending, /Перерыв|10:06:18/);
  delete ui.row.subscriber_summary.session;
  assert.match(ui._incSubscriberHtml(ui.row), /Совпадений 3.*Со Start 1 · Без Start 2/s);
  delete ui.row.login_recovered;
  ui.incRender();
  assert.doesNotMatch(out.innerHTML, /Абонент · RADIUS|Совпадений/);
});

test('incident recovery shows separate ratios and filters for ONU and RADIUS', async () => {
  const {context: ui, element} = diagnostics('<div id="inc-sess-tables"></div><input id="inc-sess-filter"><select id="inc-sess-port"></select>');
  ui.incident = {
    id:819, sessions_total:194, sessions_restored:193, onu_recovered:192, sessions_recovered:191,
    session_counts:{all:194, none:1, onu_only:2, start_only:1, both:190, pending:3, mixed:0},
    session_state:'start_only', session_page:1, session_login:'user', session_per_page:10,
    session_ports:['gpon-olt_1/1/1', 'gpon-olt_1/1/2'], affected_ports:[],
    sessions:[{login:'user2', recovered:1, onu_up:0}],
  };
  const summary = ui._incRecovery(ui.incident);
  assert.match(summary, /193\/194 \(99%\)/);
  assert.match(summary, /Подъём ONU: 192\/194 \(98%\)/);
  assert.match(summary, /RADIUS Start: 191\/194 \(98%\)/);
  const filters = ui._incSessionFilters(ui.incident);
  assert.match(filters, /aria-pressed="true"\s+onclick="incSessionPage\(1,'start_only'\)">Только Start <b>1/);
  assert.match(filters, /Без Start <b>3/);
  assert.doesNotMatch(filters, /Разные подтверждения/);
  const card = ui._incCardHtml(ui.incident);
  for(const status of ['closed','recovered']){
    const archive = ui._incCardHtml({...ui.incident, status});
    assert.match(archive, /incRefresh\(819\)/);
    assert.doesNotMatch(archive, /incClose\(819\)/);
  }
  assert.doesNotMatch(card, /193\/194|Подъём ONU: 192/);
  assert.ok(card.indexOf('inc-sess-groups') < card.indexOf('inc-sess-tables'));
  assert.match(card, /Все порты/);
  assert.match(card, /1–1 из 1/);
  const empty = ui._incCardHtml({...ui.incident, session_counts:{all:0,start_only:0}, session_search:'abc', sessions:[]});
  assert.match(empty, /Нет совпадений/);
  assert.match(empty, /value="abc"/);
  assert.match(empty, /Сбросить/);
  vm.runInContext('_incCurr = incident', ui);
  element('inc-sess-filter').value = 'user2';
  element('inc-sess-port').value = 'gpon-olt_1/1/2';
  ui._incRenderSessions();
  const rows = element('inc-sess-tables').innerHTML;
  assert.match(rows, /Только Start/);
  assert.doesNotMatch(rows, /user1/);
  assert.match(rows, /incCopySession\(0\)/);
  ui.URLSearchParams = URLSearchParams;
  ui._incMountCard = () => {};
  let url;
  ui.api = async (method, path) => { url = path; return ui.incident; };
  await ui.incSessionPage(2);
  assert.equal(url, '/incidents/819?session_per_page=10&session_search=user2&session_port=gpon-olt_1%2F1%2F2&session_state=start_only&session_page=2&subscriber=user');
  await ui.incSessionPage(1, 'all', null, true);
  assert.equal(url, '/incidents/819?session_per_page=10&subscriber=user');
});

test('BRAS places outer VLAN after Interface and leaves a dash when unavailable', () => {
  const {context: ui, element} = diagnostics();
  const header = template.match(/<table id="bras-tbl">([\s\S]*?)<\/thead>/)[1];
  const columns = Array.from(header.matchAll(/<th\b[^>]*>(.*?)<\/th>/g), m => m[1]);
  const index = columns.indexOf('VLAN');
  assert.equal(columns[index - 1], 'Interface');
  ui.renderBrasSessions([{interface:'Bundle-Ether1.2280.pppoe19661', vlan:'2280'}, {interface:'ppp0.2'}]);
  const rows = element('bras-tbody').innerHTML.split('</tr>').filter(Boolean);
  const cells = rows.map(row => Array.from(row.matchAll(/<td\b[^>]*>([\s\S]*?)<\/td>/g), m => m[1]));
  assert.deepEqual(cells.map(row => row[index]), ['2280', '—']);
  assert.ok(cells.every(row => row.length === columns.length));
  ui.renderBrasSessions([]);
  assert.ok(element('bras-tbody').innerHTML.includes(`colspan="${columns.length}"`));
});

function registration(vendor = 'zte') {
  const {context: ui, element} = diagnostics();
  const warnings = [];
  ui.toast = (message, kind) => { if(kind === 'warn') warnings.push(message); };
  ui.state.settings = {olts: [{name:'OLT-A', vendor}]};
  element('r-olt').value = 'OLT-A';
  element('r-sn').value = 'GPON12345678';
  element('r-port').value = 'gpon-olt_1/2/3';
  element('r-lead').value = '4';
  element('r-profile').options = [{value:''}, {value:'bridge'}];
  for(const id of ['r-iface-cmds', 'r-ponmng-cmds']) element(id).dataset = {};
  ui._regApplyProfilesAndVlan({service_profile:'bridge', vlan:'100'});
  return {ui, element, warnings};
}

test('manual VLAN drops remote, refreshes the preview and warns once per profile', () => {
  const {ui, element, warnings} = registration();
  for(const field of ['r-vlan','r-eth1','r-eth2','r-eth3','r-eth4']) {
    assert.match(template, new RegExp('id="' + field + '"[^>]*oninput="regVlanEdited\\(\\)"'));
  }
  assert.match(script, /id="gem-v-\$\{i\}"[^>]*oninput="regVlanEdited\(\)"/);
  assert.match(element('r-iface-cmds').value, /remote-id/);
  assert.equal(element('r-ponmng-cmds').value, '');
  ui._regMarkEdited(element('r-iface-cmds'));
  for(const vlan of ['2', '20', '201']) {
    element('r-vlan').value = vlan;
    ui.regVlanEdited();
  }
  assert.equal(element('r-profile').value, '');
  assert.equal(warnings.length, 1);
  assert.match(element('r-profile-warning').textContent, /bridge.*simple.*без remote/);
  assert.doesNotMatch(element('r-iface-cmds').value, /remote-id/);
  assert.match(element('r-ponmng-cmds').value, /service INET gemport 1 vlan 201/);
  ui._regApplyProfilesAndVlan({service_profile:'bridge', vlan:'100'});
  assert.equal(element('r-profile').value, '');
  assert.equal(element('r-vlan').value, '201');
  ui._regResetProfileChoice();
  ui._regApplyProfilesAndVlan({service_profile:'bridge', vlan:'100'});
  assert.equal(element('r-profile').value, 'bridge');
  assert.equal(element('r-profile-warning').textContent, '');
});

test('changing VLAN during replacement requires renewed confirmation before submitting simple', async () => {
  const {ui, element, warnings} = registration();
  const replacement = vm.runInContext('REP', ui);
  Object.assign(replacement, {onu:'gpon-onu_1/2/3:4', lead:4, confirmed:true});
  element('r-vlan').value = '201';
  ui.regVlanEdited();
  assert.equal(replacement.confirmed, false);
  await ui.regDo();
  assert.match(warnings.at(-1), /Подтвердите замену/);
  replacement.confirmed = true;
  ui._diagLink = ui._cpTextFallback = ui.termClear = ui.setBtnLoad = ui.termPrint = () => {};
  let payload;
  ui.fetch = async (_, options) => {
    payload = JSON.parse(options.body);
    return {ok:false, headers:{get:()=>'application/json'}, json:async()=>({error:'test'})};
  };
  await ui.regDo();
  assert.equal(payload.replace, true);
  assert.equal(payload.simple_profile, true);
  assert.equal(payload.service_profile, '');
  assert.equal(payload.vlan, '201');
  assert.match(payload.pon_mng_cmds, /def-vlan 201/);
});

test('C620 keeps manual VLAN on a late profile response and allows explicit reselection', async () => {
  const {ui, element, warnings} = registration('zte_c620');
  ui.fetch = async () => ({ok:true, headers:{get:()=>'application/json'}, json:async()=>({vlan:'100'})});
  const loading = ui.regVlanFromProfile();
  element('r-vlan').value = '201';
  ui.regVlanEdited();
  await loading;
  assert.equal(element('r-profile').value, '');
  assert.match(element('r-iface-cmds').value, /user-vlan untagged vlan 201/);
  element('r-profile').value = 'bridge';
  await ui.regVlanFromProfile();
  assert.equal(element('r-profile').value, 'bridge');
  assert.equal(element('r-profile-warning').textContent, '');
  assert.equal(warnings.length, 1);
  assert.match(element('r-iface-cmds').value, /user-vlan untagged vlan 100/);
});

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

function themeHarness(initial = 'dark') {
  const attrs = {};
  const listeners = new Map();
  const store = new Map(initial ? [['theme', initial]] : []);
  const writes = [];
  const toasts = [];
  const meta = {content: 'light dark'};
  const sel = {tagName: 'SELECT', value: initial || 'dark'};
  const context = vm.createContext({
    window: {
      addEventListener(type, fn) {
        if(!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
    },
    setInterval() {},
    fetch: async () => ({ok: false, status: 500, headers: {get: () => 'application/json'}, json: async () => ({})}),
    localStorage: {
      getItem: k => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => { store.set(k, v); writes.push([k, v]); },
    },
    document: {
      getElementById: id => (id === 'btn-theme' ? sel : null),
      addEventListener() {},
      querySelector: s => (s.includes('color-scheme') ? meta : null),
      documentElement: {setAttribute: (k, v) => { attrs[k] = v; }},
    },
  });
  vm.runInContext(script + '\nthis.state = S;', context);
  context.toast = (msg, kind) => toasts.push({msg, kind});
  const emitStorage = event => {
    for(const fn of listeners.get('storage') || []) fn(event);
  };
  return {ui: context, attrs, store, writes, toasts, meta, sel, emitStorage};
}

test('paper theme ignores immediate stale-tab dark bounce-back storage event', () => {
  const h = themeHarness('dark');
  h.ui.fetch = async () => ({ok: true, headers: {get: () => 'application/json'}, json: async () => ({ok: true})});
  h.ui.themeSelect('paper');
  assert.equal(h.attrs['data-theme'], 'paper');
  assert.equal(h.sel.value, 'paper');
  assert.equal(h.meta.content, 'light');
  assert.deepEqual(h.writes, [['theme', 'paper']]);

  h.emitStorage({key: 'theme', oldValue: 'paper', newValue: 'dark'});
  assert.equal(h.attrs['data-theme'], 'paper');
  assert.equal(h.sel.value, 'paper');
  assert.equal(h.meta.content, 'light');
  assert.equal(h.ui.state.theme, 'paper');
  assert.deepEqual(h.writes, [['theme', 'paper']]);
});

test('storage listener ignores unknown themes and applies valid themes without writing back', () => {
  const h = themeHarness('paper');
  assert.equal(h.attrs['data-theme'], 'paper');
  assert.deepEqual(h.writes, []);

  h.emitStorage({key: 'theme', oldValue: 'paper', newValue: 'future-theme'});
  assert.equal(h.attrs['data-theme'], 'paper');
  assert.equal(h.sel.value, 'paper');
  assert.deepEqual(h.writes, []);

  h.emitStorage({key: 'theme', oldValue: 'paper', newValue: 'marine'});
  assert.equal(h.attrs['data-theme'], 'marine');
  assert.equal(h.sel.value, 'marine');
  assert.equal(h.meta.content, 'dark');
  assert.deepEqual(h.writes, []);
});

test('slow themeLoad does not overwrite theme selected while /auth/prefs is in flight', async () => {
  const h = themeHarness('dark');
  let resolvePrefs;
  h.ui.fetch = (url, opts = {}) => {
    if(url === '/api/auth/prefs' && (!opts.method || opts.method === 'GET')) {
      return new Promise(resolve => { resolvePrefs = resolve; });
    }
    return Promise.resolve({ok: true, headers: {get: () => 'application/json'}, json: async () => ({ok: true})});
  };
  const loadPromise = h.ui.themeLoad();
  h.ui.themeSelect('paper');
  resolvePrefs({ok: true, headers: {get: () => 'application/json'}, json: async () => ({theme: 'dark'})});
  await loadPromise;
  assert.equal(h.attrs['data-theme'], 'paper');
  assert.equal(h.sel.value, 'paper');
  assert.equal(h.meta.content, 'light');
  assert.equal(h.ui.state.theme, 'paper');
});

test('no_cache controls follow diag_cache_ttl and send no_cache only when checked', async () => {
  const {context: ui, element} = diagnostics();
  const hidden = new Map();
  for (const id of [
    'bras-nocache-wrap', 'd-onu-nocache-wrap', 'd-port-nocache-wrap',
    'd-olt-nocache-wrap', 'd-snmp-nocache-wrap',
  ]) {
    hidden.set(id, true);
    element(id).classList = {
      add(cls) { if (cls === 'h') hidden.set(id, true); },
      remove(cls) { if (cls === 'h') hidden.set(id, false); },
      toggle(cls, force) {
        if (cls === 'h') hidden.set(id, force === undefined ? !hidden.get(id) : !!force);
      },
      contains(cls) { return cls === 'h' && !!hidden.get(id); },
    };
  }
  ui.state.settings = {olts: [{name: 'OLT', vendor: 'zte'}], diag_cache_ttl: {olt: 15, port: 10, onu: 5, bras: 0}};
  element('bras-nocache').checked = true;
  ui._syncDiagCacheControls();
  assert.equal(hidden.get('bras-nocache-wrap'), true);
  assert.equal(element('bras-nocache').checked, false);
  assert.equal(hidden.get('d-onu-nocache-wrap'), false);
  assert.equal(hidden.get('d-port-nocache-wrap'), false);
  assert.equal(hidden.get('d-olt-nocache-wrap'), false);
  assert.equal(hidden.get('d-snmp-nocache-wrap'), false);

  ui.state.settings.diag_cache_ttl.bras = 12;
  ui._syncDiagCacheControls();
  assert.equal(hidden.get('bras-nocache-wrap'), false);

  const requests = [];
  ui.toast = () => {};
  ui.fetch = async (path, opts) => {
    requests.push([path, JSON.parse(opts.body)]);
    return {ok: true, headers: {get: () => 'application/json'}, json: async () => ({sessions: [], states: [], found: false, fields: {}, raw: '', untagged: [], tagged: []})};
  };

  element('bq').value = 'alice';
  await ui.brasSearch();
  element('bras-nocache').checked = true;
  await ui.brasSearch();

  element('d-olt').value = 'OLT';
  element('d-olt-vlan').value = '100';
  await ui.diagOltVlan();
  element('d-olt-nocache').checked = true;
  await ui.diagOltVlan();

  assert.deepEqual(requests, [
    ['/api/bras/search', {query: 'alice'}],
    ['/api/bras/search', {query: 'alice', no_cache: true}],
    ['/api/diag/olt_vlan', {olt: 'OLT', vlan: 100}],
    ['/api/diag/olt_vlan', {olt: 'OLT', vlan: 100, no_cache: true}],
  ]);
});

test('smart diagnostics colors OLT RX with status icon across ok, warn, err and fallback', () => {
  const {context: ui, element} = diagnostics();
  ui.state.diagOlt = 'OLT-1';
  ui.state.diagOnu = 'gpon-onu_1/1/1:1';
  const render = signals => {
    ui._renderSmartDiag({info: {'Phase state': 'working'}, signals});
    return element('d-smart-body').innerHTML;
  };

  assert.match(
    render({onu_tx: 2.5, olt_rx: -21.5}),
    /color:var\(--ok\)">✔ OLT RX: -21\.5 дБм<\/span>/,
  );
  assert.match(
    render({onu_tx: 2.5, olt_rx: -27}),
    /color:var\(--warn\)">⚠ OLT RX: -27 дБм — слабый сигнал<\/span>/,
  );
  assert.match(
    render({onu_tx: 4.0, olt_rx: -27.5}),
    /color:var\(--err\)">✘ OLT RX: -27\.5 дБм — плохой сигнал<\/span>/,
  );
  assert.match(
    render({onu_tx: 0.5, olt_rx: -28.5}),
    /color:var\(--err\)">✘ OLT RX: -28\.5 дБм — плохой сигнал<\/span>/,
  );
  assert.match(
    render({olt_rx: -26}),
    /color:var\(--warn\)">⚠ OLT RX: -26 дБм — слабый сигнал<\/span>/,
  );
  assert.match(
    render({olt_rx: -29}),
    /color:var\(--err\)">✘ OLT RX: -29 дБм — плохой сигнал<\/span>/,
  );
  assert.match(
    render({olt_rx: -21}),
    /color:var\(--ok\)">✔ OLT RX: -21 дБм<\/span>/,
  );
});

test('renderPag shows first and last pages with ellipsis and handles anonymous callbacks', () => {
  const {context: ui, element} = diagnostics();
  const labels = html => Array.from(
    html.matchAll(/<(?:button|span)[^>]*>(.*?)<\/(?:button|span)>/g),
    m => m[1],
  );

  ui.renderPag('sig-onus-pag', 1, 218, ui.sigMonOnus);
  let html = element('sig-onus-pag').innerHTML;
  assert.deepEqual(labels(html), ['1', '2', '3', '…', '218', '›']);
  assert.match(html, /onclick="sigMonOnus\(2\)"/);
  assert.match(html, /onclick="sigMonOnus\(218\)"/);
  assert.doesNotMatch(html, /onclick="\(/);

  ui.renderPag('sig-onus-pag', 10, 218, ui.sigMonOnus);
  html = element('sig-onus-pag').innerHTML;
  assert.deepEqual(labels(html), ['‹', '1', '…', '8', '9', '10', '11', '12', '…', '218', '›']);

  ui.renderPag('sig-onus-pag', 218, 218, ui.sigMonOnus);
  html = element('sig-onus-pag').innerHTML;
  assert.deepEqual(labels(html), ['‹', '1', '…', '216', '217', '218']);

  ui.renderPag('sig-onus-pag', 1, 5, ui.sigMonOnus);
  html = element('sig-onus-pag').innerHTML;
  assert.deepEqual(labels(html), ['1', '2', '3', '4', '5', '›']);

  const picked = [];
  ui.renderPag('sig-onus-pag', 1, 10, p => picked.push(p));
  html = element('sig-onus-pag').innerHTML;
  assert.match(html, /onclick="_pagInvoke\('sig-onus-pag',10\)"/);
  ui._pagInvoke('sig-onus-pag', 10);
  assert.deepEqual(picked, [10]);
});

test('sigMonOnus requests the selected page and renders navigation from the response', async () => {
  const {context: ui, element} = diagnostics();
  ui.URLSearchParams = URLSearchParams;
  element('sig-f-bad').querySelector = () => null;
  const requests = [];
  ui.api = async (method, path) => {
    const url = new URL(path, 'http://localhost');
    const page = Number(url.searchParams.get('page'));
    requests.push([method, url.pathname, page]);
    return {items: [], total: 500, page, per_page: 50, thresholds: {atten_onu: 28, atten_olt: 28}};
  };
  await ui.sigMonOnus(1);
  const html = element('sig-onus-pag').innerHTML;
  assert.match(html, /onclick="sigMonOnus\(2\)"/);
  assert.match(html, /onclick="sigMonOnus\(10\)"/);

  await ui.sigMonOnus(10);
  assert.deepEqual(requests, [['GET', '/signals/onus', 1], ['GET', '/signals/onus', 10]]);
  assert.match(element('sig-onus-pag').innerHTML, /onclick="sigMonOnus\(9\)"/);
});

test('signal OLT suggestions match names, hosts and aliases and prioritize exact matches', () => {
  const {context: ui} = diagnostics();
  ui.state.settings = {olts: [
    {name:'East-OLT-11',host:'192.0.2.11'},
    {name:'East-OLT-1',host:'192.0.2.1',aliases:['North_Town']},
    {name:'West',host:'node.example'},
  ]};
  const names = query => Array.from(ui._sigOltMatches(query), o => o.name);
  assert.deepEqual(names(''), ['', 'East-OLT-11', 'East-OLT-1', 'West']);
  assert.deepEqual(names(' east_OLT-1 '), ['East-OLT-1', 'East-OLT-11']);
  assert.deepEqual(names('192.0.2.1'), ['East-OLT-1', 'East-OLT-11']);
  assert.deepEqual(names('NORTH town'), ['East-OLT-1']);
  assert.deepEqual(names('ODE.EX'), ['West']);
  assert.deepEqual(names('unknown'), []);
});

test('signals problem ports support sorting by both count and percent', () => {
  const {context: ui, element} = diagnostics();
  vm.runInContext('_sigMonState.ports = ' + JSON.stringify([
    {olt: 'OLT-1', port: 'gpon-olt_1/1/1', online_count: 50, total_count: 60, bad_onu_count: 15, bad_onu_pct: 30, bad_olt_count: 2, bad_olt_pct: 80, onu_problem: 1, olt_problem: 1},
    {olt: 'OLT-2', port: 'gpon-olt_1/1/2', online_count: 10, total_count: 12, bad_onu_count: 5, bad_onu_pct: 80, bad_olt_count: 12, bad_olt_pct: 25, onu_problem: 1, olt_problem: 0},
  ]), ui);
  const order = () => Array.from(
    element('sig-ports-tbody').innerHTML.matchAll(/<td>(OLT-\d)<\/td>/g),
    m => m[1],
  );

  ui.sigSortPorts('bad_onu_cnt');
  assert.deepEqual(order(), ['OLT-1', 'OLT-2']);
  ui.sigSortPorts('bad_onu_cnt');
  assert.deepEqual(order(), ['OLT-2', 'OLT-1']);

  ui.sigSortPorts('bad_onu');
  assert.deepEqual(order(), ['OLT-2', 'OLT-1']);

  ui.sigSortPorts('bad_olt_cnt');
  assert.deepEqual(order(), ['OLT-2', 'OLT-1']);

  ui.sigSortPorts('bad_olt');
  assert.deepEqual(order(), ['OLT-1', 'OLT-2']);
});

test('BRAS Hardware and selected session each run one ONU check for their own target', async () => {
  const {context: ui, element} = diagnostics();
  ui.state.settings = {olts:[{name:'OLT-1', aliases:['north_1']}, {name:'OLT-2'}]};
  ui.renderBrasSessions([
    {parsed_olt:'OLT-2', parsed_onu:'gpon-onu_1/1/1:2', hardware:'OLT-2'},
    {parsed_olt:'NORTH-1', parsed_onu:'gpon-onu_1/2/3:17', hardware:'north_1'},
  ]);
  ui.brasSelect(0);
  const posts = [];
  ui.termPrint = ui.renderDiag = ui.diagLoadSignalHistory = ui._portSync = () => {};
  ui.toast = msg => assert.fail(msg);
  ui.api = async (method, path, body) => {
    posts.push([method, path, body.olt, body.onu_addr, body.no_cache]);
    return {};
  };
  assert.match(element('bras-tbody').innerHTML, /brasOpenDiagFromHw\(1\)/);
  await ui.brasOpenDiagFromHw(1);
  assert.equal(element('d-olt-search').value, 'OLT-1');
  assert.equal(ui.state.diagOnu, 'gpon-onu_1/2/3:17');
  element('d-onu-nocache').checked = true;
  await ui.openDiagFromBras();
  assert.deepEqual(posts, [
    ['POST', '/diag/onu', 'OLT-1', 'gpon-onu_1/2/3:17', undefined],
    ['POST', '/diag/onu', 'OLT-2', 'gpon-onu_1/1/1:2', true],
  ]);
});

test('BRAS ignores stale rows and rejects unknown OLT or incomplete ONU before navigation', () => {
  const {context: ui} = diagnostics();
  ui.state.settings = {olts:[{name:'OLT-1'}]};
  ui.state.selSess = {parsed_olt:'OLT-1', parsed_onu:'gpon-onu_1/1/1:2'};
  ui.window._sessions = [
    {parsed_olt:'unknown', parsed_onu:'gpon-onu_1/1/1:2'},
    {parsed_olt:'OLT-1', parsed_onu:'gpon-onu_1/1/1'},
  ];
  ui.nav = ui.diagRun = () => assert.fail('Unexpected diagnostics');
  const messages = [];
  ui.toast = msg => messages.push(msg);
  for (const i of [0, 1, 2]) ui.brasOpenDiagFromHw(i);
  assert.equal(messages.length, 2);
  assert.match(messages[0], /не в настройках/);
  assert.match(messages[1], /Circuit ID/);
});

test('port signals open the displayed ONU and preserve the port table and filters', async () => {
  const {context: ui, element} = diagnostics();
  element('d-port-sigs-thr').dataset = {};
  element('d-olt').value = 'OLT-1';
  element('d-onu').value = '1/2/3';
  const posts = [];
  ui.diagPortAdmin = ui.termPrint = ui.renderDiag = ui.diagLoadSignalHistory = ui._portSync = () => {};
  ui.toast = msg => assert.fail(msg);
  ui.api = async (method, path, body) => {
    assert.equal(method, 'POST');
    posts.push([path, body.olt, body.onu_addr]);
    return {entries:[
      {onu_iface:'gpon-onu_1/2/3:17', onu:'17', onu_rx:'-31', olt_tx:'4', atten_dn:'35'},
      {onu:'gpon-onu_1/2/3:18', rx:'-24'},
      {onu_iface:'gpon-onu_1/2/3:19', onu_rx:'n/a', atten_dn:'n/a'},
      {onu_iface:'gpon-onu_1/2/3:2', onu:'2', onu_rx:'-22', olt_tx:'4', atten_dn:'26'},
    ]};
  };
  await ui.diagPortSignals();
  const table = element('d-port-sigs-tbody');
  assert.match(table.innerHTML, /-24 dBm/);
  assert.equal((table.innerHTML.match(/sigMonOpenHistory/g) || []).length, 4);
  assert.ok(table.innerHTML.indexOf('1/2/3:2') < table.innerHTML.indexOf('1/2/3:17'));
  element('d-port-sigs-filter').checked = true;
  ui.renderPortSigsTable();
  assert.doesNotMatch(table.innerHTML, /:18|:19/);
  const click = table.innerHTML.match(/onclick="(sigOpenDiag[^"]+)"/)[1];
  vm.runInContext(click, ui);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(posts[1], ['/diag/onu','OLT-1','gpon-onu_1/2/3:17']);
  assert.equal(ui.state.portKey, 'OLT-1|1/2/3');
  assert.equal(element('d-port-sigs-filter').checked, true);
});

test('port signal history uses the saved OLT even for n/a, independently of monitoring', async () => {
  const {context: ui, element} = diagnostics();
  ui.URLSearchParams = URLSearchParams;
  ui.state.portSigsOlt = 'OLT A';
  ui.state.portSigsData = [{onu_iface:'gpon-onu_1/2/3:9', onu_rx:'n/a', atten_dn:'n/a'}];
  element('d-olt').value = 'OLT B';
  element('d-port-hist').showModal = () => { element('d-port-hist').open = true; };
  const calls = [];
  ui.api = (method, path) => new Promise(resolve => calls.push({method, url:new URL(path, 'http://localhost'), resolve}));
  ui.renderSignalHistoryChart = (id, d) => { element(id).innerHTML = d.sn; };
  ui.renderPortSigsTable();
  const click = element('d-port-sigs-tbody').innerHTML.match(/onclick="(sigMonOpenHistory[^"]+)"/)[1];
  const old = vm.runInContext(click, ui);
  assert.equal(element('d-port-hist').open, true);
  assert.equal(element('d-port-hist-title').textContent, 'OLT A / gpon-onu_1/2/3:9');
  assert.equal(calls[0].method, 'GET');
  assert.equal(calls[0].url.pathname, '/signals/history');
  assert.deepEqual(Object.fromEntries(calls[0].url.searchParams), {olt:'OLT A',onu_iface:'gpon-onu_1/2/3:9',days:'30',period:'measured'});
  const recent = ui.sigMonSetHistDays(7, 'd-port-hist');
  const monitoring = ui.sigMonOpenHistory('OLT B', 'gpon-onu_1/1/1:1');
  assert.equal(calls[1].url.searchParams.get('days'), '7');
  assert.equal(calls[2].url.searchParams.get('days'), '30');
  calls[1].resolve({sn:'current'});
  calls[2].resolve({sn:'other'});
  calls[0].resolve({sn:'old'});
  await Promise.all([old, recent, monitoring]);
  assert.equal(element('d-port-hist-body').innerHTML, 'current');
  assert.equal(element('sig-mon-hist-body').innerHTML, 'other');
});

test('late ONU pages and history responses cannot replace a newer selection', async () => {
  const {context: ui, element} = diagnostics();
  ui.URLSearchParams = URLSearchParams;
  element('sig-f-bad').querySelector = () => null;
  const calls = [];
  ui.api = () => new Promise((resolve, reject) => calls.push({resolve, reject}));
  const first = ui.sigMonOnus(1);
  const next = ui.sigMonOnus(2);
  calls[1].resolve({page: 2, total: 100, items: [{olt: 'second', is_online: 0,
    dn_atten: 32, dn_at: 1700000000, updated_at: 1700000100}]});
  await next;
  calls[0].resolve({page: 1, total: 100, items: []});
  await first;
  const html = element('sig-onus-tbody').innerHTML;
  assert.match(html, /second/);
  assert.match(html, /Последний замер: .*32\.00 dB 🕘/);
  assert.match(element('sig-onus-pag').innerHTML, /class="pb act" onclick="sigMonOnus\(2\)"/);
  ui.renderSignalHistoryChart = (id, d) => { element(id).innerHTML = d.sn; };
  const old = ui.sigMonOpenHistory('A', 'gpon-onu_1/1/1:1');
  const current = ui.sigMonOpenHistory('B', 'gpon-onu_1/1/1:2');
  calls[3].resolve({sn: 'B'});
  await current;
  calls[2].reject(new Error('late error'));
  await old;
  assert.equal(element('sig-mon-hist-body').innerHTML, 'B');
});

test('signal chart leaves a gap for days without measurements', () => {
  const {context:ui, element} = diagnostics();
  const el = element('sig-mon-hist-body');
  el.querySelector = () => ({querySelector() {}, addEventListener() {}});
  const points = [1, 2, 43, 44].map(day => ({ts:day * 86400, dn_atten:21, up_atten:22}));
  ui.renderSignalHistoryChart('sig-mon-hist-body', {days:30, points});
  const paths = Array.from(el.innerHTML.matchAll(/<path d="([^"]+)"/g), m => m[1].replace(/[^ML]/g, ''));
  assert.deepEqual(paths, ['MLML', 'MLML']);
  assert.match(el.innerHTML, /30 дней с замерами/);
});

test('signal chart reduces dense samples and loads the original table in pages', () => {
  const {context: ui, element} = diagnostics();
  const points = Array.from({length:8760}, (_, i) => ({
    ts:1700000000 + i * 3600, dn_atten:20, up_atten:23, sn:i < 413 ? 'A' : 'B',
  }));
  points[140].dn_atten = 37;
  points[144].up_atten = 2;
  const small = ui._sigChartPoints(points, 28, 28);
  assert.ok(small.length < 800);
  for (const i of [0,139,140,141,144,412,413,8759]) assert.ok(small.includes(points[i]));
  const el = element('sig-mon-hist-body');
  let toggle, click, copy, copied, table = '';
  ui.cpText = text => { copied = text; };
  const more = {addEventListener(_, cb) { click = cb; }};
  const body = {insertAdjacentHTML(_, html) { table += html; }};
  el.querySelector = () => ({open:true, addEventListener(type, cb) {
    if(type === 'toggle') toggle = cb;
    if(type === 'click') copy = cb;
  }, querySelector(tag) { return tag === '[data-more]' ? more : body; }});
  ui.renderSignalHistoryChart('sig-mon-hist-body', {points});
  assert.equal(table, '');
  toggle();
  assert.equal(table.match(/<tr/g).length, 100);
  assert.match(table, /data-copy-point="8759"/);
  const copyPoint = key => copy({target:{closest: () => ({dataset:{copyPoint:key}})}});
  copyPoint('all');
  assert.equal(copied.match(/^OLT Rx: /gm).length, points.length);
  assert.equal(copied.match(/^ONU Rx: /gm).length, points.length);
  assert.match(copied, /OLT Rx: —  ONU Tx: —  ↑ Затухание: 23\.00 dB\nONU Rx: —  OLT Tx: —  ↓ Затухание: 37\.00 dB/);
  assert.ok(copied.indexOf('SN B') < copied.indexOf('SN A'));
  click();
  assert.equal(table.match(/<tr/g).length, 200);
  assert.match(table, /data-copy-point="8659"/);
  copyPoint('8659');
  assert.equal(copied.split('\n').length, 3);
  assert.ok(copied.includes(ui._sigFmtTs(points[8659].ts)));
  assert.equal(points.length, 8760);
});

test('signal history offers more rows only while measurements remain', () => {
  const {context: ui, element} = diagnostics();
  const el = element('sig-mon-hist-body');
  for (const count of [2, 100, 101, 200, 201]) {
    let toggle, click, removed = false, rows = 0;
    const more = {addEventListener(_, cb) { click = cb; }, remove() { removed = true; }};
    const body = {insertAdjacentHTML(_, html) { rows += html.match(/<tr/g).length; }};
    el.querySelector = () => ({
      open:true,
      addEventListener(type, cb) { if (type === 'toggle') toggle = cb; },
      querySelector(tag) { return tag === '[data-more]' ? (el.innerHTML.includes('data-more') ? more : null) : body; },
    });
    const points = Array.from({length:count}, (_, i) => ({ts:1700000000 + i, dn_atten:20}));
    ui.renderSignalHistoryChart('sig-mon-hist-body', {points});
    assert.equal(el.innerHTML.includes('data-more'), count > 100);
    toggle();
    assert.equal(rows, Math.min(100, count));
    for (let shown = 100; shown < count; shown += 100) {
      assert.equal(removed, false);
      click();
      assert.equal(rows, Math.min(shown + 100, count));
    }
    assert.equal(removed, count > 100);
    toggle();
    assert.equal(rows, count);
  }
});

test('copied measurements pair each receiver with its attenuation and keep the original interface', () => {
  const {context: ui} = diagnostics();
  const current = {olt:'NEW',onu_iface:'gpon-onu_1/1/1:10'};
  const p = {ts:1700000000, sn:'ZTEG1', dn_atten:31.2, up_atten:0, onu_rx:-26.2, olt_rx:null};
  const text = ui._sigMeasurementsText([p], current);
  assert.match(text, /OLT NEW · gpon-onu_1\/1\/1:10 · SN ZTEG1/);
  assert.match(text, /OLT Rx: —  ONU Tx: —  ↑ Затухание: 0\.00 dB\nONU Rx: -26\.20 dBm  OLT Tx: ≈5\.00 dBm  ↓ Затухание: 31\.20 dB$/);
  const prev = {...p,olt:'OLD',onu_iface:'gpon-onu_1/1/2:5'};
  assert.doesNotMatch(ui._sigMeasurementsText([prev], current), /NEW/);
  const latest = {...p,...current,ts:new Date(2027,0,1,2,0,5).getTime()/1000,
    onu_rx:-21.74, dn_atten:28.27, olt_rx:-26.34, up_atten:28.34};
  assert.equal(ui._sigMeasurementsText([latest], current), [
    'OLT NEW · gpon-onu_1/1/1:10 · SN ZTEG1 · 2027-01-01 02:00:05',
    'OLT Rx: -26.34 dBm  ONU Tx: ≈2.00 dBm  ↑ Затухание: 28.34 dB',
    'ONU Rx: -21.74 dBm  OLT Tx: ≈6.53 dBm  ↓ Затухание: 28.27 dB',
  ].join('\n'));
  const all = ui._sigMeasurementsText([prev,p,latest], current);
  assert.ok(all.startsWith('Замеры GPON · 3\n\nOLT NEW · gpon-onu_1/1/1:10 · SN ZTEG1\n2027-01-01 02:00:05\n'));
  assert.equal(all.match(/^OLT NEW/gm).length, 1);
  assert.match(all, /\n\nOLT OLD · gpon-onu_1\/1\/2:5 · SN ZTEG1\n/);
  assert.match(all, /OLT Rx: -26\.34 dBm  ONU Tx: ≈2\.00 dBm  ↑ Затухание: 28\.34 dB\nONU Rx: -21\.74 dBm  OLT Tx: ≈6\.53 dBm  ↓ Затухание: 28\.27 dB/);
  assert.doesNotMatch(all, /нет замера/);
});

test('historical Tx uses only the selected measurement, never current power', () => {
  const {context: ui} = diagnostics();
  const current = {onu_tx:1.882, olt_tx:6.529, dn_atten:28.27};
  const point = {ts:1700000000, olt_rx:-26.34, up_atten:28.22, onu_rx:-21.74, dn_atten:null};
  const text = ui._sigMeasurementsText([point], current);
  assert.match(text, /OLT Rx: -26\.34 dBm  ONU Tx: ≈1\.88 dBm  ↑ Затухание: 28\.22 dB/);
  assert.match(text, /ONU Rx: -21\.74 dBm  OLT Tx: —  ↓ Затухание: —/);
  assert.doesNotMatch(text, /1\.882|6\.529|NaN/);
});

test('signal updates coalesce and OLT progress stops when hidden', async () => {
  const {context: ui, element} = diagnostics();
  element('p-signals').classList.contains = () => true;
  element('sig-f-bad').querySelector = () => null;
  vm.runInContext("_sigMonState.tab = 'olts'", ui);
  const timers = new Map(), paths = [];
  ui.setTimeout = cb => { timers.set(cb, cb); return cb; };
  ui.clearTimeout = cb => timers.delete(cb);
  ui.api = async (_, path) => { paths.push(path); return {olts:[], counts:{}}; };
  for (let i=0; i<50; i++) ui._sigScheduleLoad();
  ui._sigScheduleLoad(true);
  assert.equal(timers.size, 1);
  [...timers.values()][0]();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(paths, ['/signals/summary', '/signals/status']);
  ui.document.hidden = true;
  await ui.sigRefreshProgress();
  assert.equal(paths.length, 2);
  ui.document.hidden = false;
  ui.api = async () => ({progress:{OLT1:{state:'running', stage:'OMCI Rx/Tx', processed:16, total:1000, elapsed_sec:123}}});
  await ui.sigRefreshProgress();
  assert.match(element('sig-olts-tbody').innerHTML, /OMCI Rx\/Tx · 16\/1000 ONU · 2 мин 3 с/);
});

test('signal notification links to one expanded event, with both port actions', async () => {
  const {context: ui, element} = diagnostics();
  ui.URLSearchParams = URLSearchParams;
  ui._sigNotifyPrefs = () => ({onu_recovered:true});
  ui._bnOk = () => true;
  element('sig-e-form').reset = () => {};
  element('sig-events-tbody').querySelectorAll = () => [];
  let click, browser, path;
  ui.toast = (...args) => { click = args[4].onClick; };
  ui._bn = (_, __, opts) => { browser = opts.onclick; };
  ui.api = async (_, p) => {
    path = p;
    return {total:1,per_page:50,items:[{id:17,olt:'A',port:'gpon-olt_1/1/1',direction:'onu',status:'recovered',
      start_pct:33,peak_pct:50,last_pct:0,started_at:100,recovered_at:160,duration_sec:60}]};
  };
  ui._sigNotifyEvent({event_id:17,direction:'onu',event:'recovered'});
  assert.equal(browser, click);
  click();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(path, /event_id=17/);
  const html = element('sig-events-tbody').innerHTML;
  assert.match(html, /Восстановлено/);
  assert.match(html, /data-event="17" class=""/);
  assert.match(html, /sigOpenDiag/);
  assert.match(html, /sigOpenPortOnus/);
  element('sig-f-q').value = 'other modem';
  element('sig-f-online').checked = true;
  ui.sigMonOnus = () => {};
  ui.sigOpenPortOnus('A', 'gpon-olt_1/1/1');
  assert.equal(element('sig-f-olt').value, 'A');
  assert.equal(element('sig-f-port').value, 'gpon-olt_1/1/1');
  assert.equal(element('sig-f-q').value, '');
  assert.equal(element('sig-f-online').checked, false);
});

test('insufficient fresh measurements keep a yellow unresolved direction', () => {
  const {context: ui, element} = diagnostics();
  vm.runInContext("_sigMonState.ports = [{olt:'A',port:'gpon-olt_1/1/1',onu_problem:1,onu_insufficient:1,online_count:8,onu_measured:4,bad_onu_count:1,bad_onu_pct:12.5}]", ui);
  ui.sigMonRenderPorts();
  const html = element('sig-ports-tbody').innerHTML;
  assert.match(html, /ONU Rx · Недостаточно данных/);
  assert.match(html, /Замеры 4\/8 · выше порога 25.0%/);
  assert.match(html, /12.5% Online/);
  assert.doesNotMatch(html, /berr2|bok2/);
});
