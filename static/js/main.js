// ════════════════════════════════════
// THEME
// ════════════════════════════════════

const THEMES = ['dark', 'marine', 'light', 'amber', 'paper', 'graphite'];
const LIGHT_THEMES = ['light', 'paper'];

// ════════════════════════════════════
// STATE
// ════════════════════════════════════
const S = {
  settings: null, role: 'user', user: '',
  selSess: null,
  diagOlt: null, diagOnu: null, diagMacs: [], diagInfoData: {}, diagSigData: {},
  copyOnus: [], editIdx: null,
  migPage: 1,
  regPollTimer: null, regOnuIface: null, regOlt: null,
  theme: 'dark',
  pwTarget: null,
  gemRowCount: 0,
};

let _themeSelectSeq = 0;
let _lastLocalThemeWrite = { theme: null, at: 0 };

function themeApply(t, opts = {}) {
  const theme = THEMES.includes(t) ? t : 'dark';
  const persist = opts.persist !== false;
  document.documentElement.setAttribute('data-theme', theme);
  const meta = document.querySelector('meta[name="color-scheme"]');
  if(meta) meta.content = LIGHT_THEMES.includes(theme) ? 'light' : 'dark';
  if(persist) {
    try {
      localStorage.setItem('theme', theme);
      _lastLocalThemeWrite = { theme, at: Date.now() };
    } catch(e) {}
  }
  if(typeof S !== 'undefined') S.theme = theme;
  const el = document.getElementById('btn-theme');
  if(el) {
    if(el.tagName === 'SELECT') el.value = theme;
    else el.textContent = theme === 'light' ? '☀️' : theme === 'marine' ? '🌊' : theme === 'amber' ? '🍂' : theme === 'paper' ? '📜' : theme === 'graphite' ? '🌑' : '🌙';
  }
}

// Apply theme immediately from localStorage — before any network request
// This prevents flash of wrong theme on page load
(function(){
  let t = 'dark';
  try { t = localStorage.getItem('theme') || 'dark'; } catch(e) {}
  themeApply(t, { persist: false });
})();

function themeSelect(next) {
  const theme = THEMES.includes(next) ? next : 'dark';
  _themeSelectSeq += 1;
  themeApply(theme);
  POST('/auth/prefs', {key: 'theme', value: theme}).catch(err => {
    if(typeof toast === 'function') {
      toast('Не удалось сохранить тему: ' + (err && err.message ? err.message : err), 'warn');
    }
  });
}

async function themeToggle() {
  let cur = 'dark';
  try { cur = localStorage.getItem('theme') || 'dark'; } catch(e) {}
  const idx = THEMES.indexOf(cur);
  const next = THEMES[(idx + 1) % THEMES.length];
  themeSelect(next);
}

window.addEventListener('storage', e => {
  if(e.key !== 'theme' || !e.newValue || !THEMES.includes(e.newValue)) return;
  if(e.newValue === 'dark'
     && _lastLocalThemeWrite.theme
     && _lastLocalThemeWrite.theme !== 'dark'
     && e.oldValue === _lastLocalThemeWrite.theme
     && Date.now() - _lastLocalThemeWrite.at < 1500) {
    return;
  }
  themeApply(e.newValue, { persist: false });
});

async function themeLoad() {
  // Already applied from localStorage — just sync from server in background
  const seq = _themeSelectSeq;
  try {
    const d = await GET('/auth/prefs');
    const serverTheme = THEMES.includes(d.theme) ? d.theme : 'dark';
    let cur = 'dark';
    try { cur = localStorage.getItem('theme') || 'dark'; } catch(e) {}
    if(seq === _themeSelectSeq && (serverTheme !== cur || S.theme !== serverTheme)) {
      themeApply(serverTheme);
    }
    // Merge all prefs into S.settings.user_prefs
    if(typeof S !== 'undefined') {
      if(!S.settings) S.settings = {};
      S.settings.user_prefs = d;
      if(typeof _syncNotifyChecks === 'function') _syncNotifyChecks();
    }
  } catch(e) {
    // 401 or network error — keep localStorage value, already applied
  }
}

// ════════════════════════════════════
// Одноразовый снимок только для обновления по плашке. Не сериализуем S,
// конфигурацию, ответы оборудования, команды и подтверждения операций.
const UPDATE_KEY = 'olt-manager.update.v1';
const UPDATE_FIELDS = {
  bras: ['bq'],
  diag: ['d-olt', 'd-onu', 'd-sn', 'd-mac', 'd-sig-hist-mode', 'd-port-filter',
    'd-port-sigs-filter', 'd-port-sigs-thr', 'd-port-sigs-hide-na', 'd-olt-vlan',
    'd-olt-admin-only', 'd-olt-filter', 'd-olt-state-search', 'snmp-interval', 'snmp-debug-oid'],
  reg: ['r-olt', 'r-port', 'r-sn'],
  copy: ['cp-s-olt', 'cp-s-sns-area', 'cp-s-port', 'cp-d-olt', 'cp-d-port'],
  mon: ['mon-q', 'mon-bad', 'mon-auto'],
  inc: ['inc-filter', 'inc-login', 'inc-date-field', 'inc-date-from', 'inc-date-to', 'inc-per-page'],
  signals: ['sig-p-olt', 'sig-p-q', 'sig-p-dir', 'sig-p-only-prob', 'sig-f-olt', 'sig-f-port',
    'sig-f-q', 'sig-f-dn-min', 'sig-f-dn-max', 'sig-f-up-min', 'sig-f-up-max', 'sig-f-bad',
    'sig-f-sort', 'sig-f-online', 'sig-f-prob', 'sig-e-olt', 'sig-e-port', 'sig-e-direction',
    'sig-e-status', 'sig-e-sort', 'sig-e-id', 'sig-e-from', 'sig-e-to'],
  mig: ['audit-sn-search', 'audit-rev-port', 'rf-sn', 'rf-olt', 'rf-df', 'rf-dt', 'rf-signal',
    'mf-s', 'mf-src', 'mf-dst', 'mf-df', 'mf-dt', 'al-s', 'al-u'],
  oxd: ['oxd-sn-q', 'oxd-olt-filter'],
  esb: ['esb-q'],
  addr: ['addr-search'],
};

function _saveUpdateContext() {
  const panel = document.querySelector('.panel.act');
  if (!S.user || !panel) return;
  const id = panel.id.slice(2);
  const tab = panel.querySelector('.stab.act')?.id;
  const ctx = {user:S.user, role:S.role, at:Date.now(), id, tab, fields:{},
    scroll:document.querySelector('.main').scrollTop};
  for (const key of UPDATE_FIELDS[id] || []) {
    const el = document.getElementById(key);
    if (el) ctx.fields[key] = el.type === 'checkbox' ? el.checked : el.value;
  }
  if (id === 'bras' && S.brasQuery === gv('bq').trim()) {
    ctx.searched = true;
    if (S.selSess) ctx.session = _sessKey(S.selSess);
  } else if (id === 'diag') {
    const visible = key => panel.querySelector('#' + key + ':not(.h)') !== null;
    ctx.days = _sigMonState.diagHistDays;
    ctx.onu = S.onuResult?.olt === gv('d-olt') && S.onuResult.onu === _normOnu(gv('d-onu')) && visible('d-act-card');
    if (S.portKey && S.portKey === _portKeyNow()) {
      ctx.portState = PORT.key === S.portKey && visible('d-port-state-card');
      ctx.portSignals = visible('d-port-sigs-card');
      ctx.portStats = visible('d-port-stats-card');
    }
    ctx.oltState = OLT_STATE.olt === gv('d-olt') && OLT_STATE.states.length > 0;
    ctx.oltSignals = S.oltSignalsName === gv('d-olt') && visible('d-olt-sigs-card');
    ctx.oltAdmin = _oltAdmin.olt === gv('d-olt') && visible('d-olt-admin-card');
  } else if (id === 'signals') {
    const {page, eventPage, portSort, onuSort, oltSort} = _sigMonState;
    ctx.signals = {page, eventPage, portSort, onuSort, oltSort};
  } else if (id === 'inc') {
    ctx.archive = _incArchive;
    ctx.page = _incPage;
    ctx.sort = _incSort[_incArchive];
    ctx.exact = _incExactLogin;
    const i = _incCurr;
    if (i) ctx.incident = {id:i.id, login:i.session_login || '', sessionPage:i.session_page, sessionState:i.session_state,
      sessionSearch:gv('inc-sess-filter'), sessionPort:gv('inc-sess-port'), sessionSize:i.session_per_page};
  } else if (id === 'mig') {
    ctx.page = tab === 'atab-mig' ? S.migPage : tab === 'atab-log' ? S.logPage : S.regHistPage;
  } else if (id === 'copy') {
    ctx.radios = Array.from(panel.querySelectorAll('input[type=radio]:checked'), el => [el.name, el.value]);
  } else if (id === 'oxd' || id === 'esb') {
    ctx.searched = id === 'oxd' ? S.oxdQuery === gv('oxd-sn-q').trim() : S.esbQuery === gv('esb-q').trim();
  }
  sessionStorage.setItem(UPDATE_KEY, JSON.stringify(ctx));
}

function _takeUpdateContext() {
  try {
    const raw = sessionStorage.getItem(UPDATE_KEY);
    if (!raw) return;
    sessionStorage.removeItem(UPDATE_KEY);
    const ctx = JSON.parse(raw);
    const age = Date.now() - ctx.at;
    if (age >= 0 && age < 120000 && performance.getEntriesByType('navigation')[0]?.type === 'reload') return ctx;
  } catch {} // Хранилище может быть отключено.
}

function _restoreUpdateContext(ctx) {
  if (!ctx || ctx.user !== S.user || ctx.role !== S.role || !/^[a-z]+$/.test(ctx.id)) return false;
  const panel = document.getElementById('p-' + ctx.id);
  const item = document.querySelector(`.ni[onclick^="nav('${ctx.id}',"]:not(.h)`);
  if (!panel || !item) return false;
  const tab = ctx.tab && document.getElementById(ctx.tab);
  if (tab && (!panel.contains(tab) || !tab.matches('.stab:not(.h)') ||
      (tab.classList.contains('adm-only') && S.role !== 'admin'))) return false;

  nav(ctx.id, item);
  for (const key of UPDATE_FIELDS[ctx.id] || []) {
    const el = document.getElementById(key);
    const value = ctx.fields?.[key];
    if (!el) continue;
    if (el.type === 'checkbox' && typeof value === 'boolean') el.checked = value;
    else if (typeof value === 'string') {
      if (el.tagName === 'SELECT' && !Array.from(el.options).some(o => o.value === value)) continue;
      el.value = value;
      if (key.endsWith('-olt')) gv2(key + '-search', value);
    }
  }
  _resumeUpdateView(ctx, panel, tab).catch(() => toast('Не удалось восстановить все данные раздела', 'warn'));
  if (ctx.scroll > 0 && typeof ResizeObserver !== 'undefined') _restoreUpdateScroll(panel, ctx.scroll);
  return true;
}

// Таблицы и история сигналов могут появиться после первого рендера.
function _restoreUpdateScroll(panel, top) {
  const main = document.querySelector('.main');
  const stop = () => {
    observer.disconnect();
    clearTimeout(timer);
    for (const event of events) document.removeEventListener(event, stop, true);
  };
  const observer = new ResizeObserver(() => {
    if (!panel.classList.contains('act')) return stop();
    main.scrollTop = top;
    if (main.scrollTop >= top - 1) stop();
  });
  const timer = setTimeout(stop, 10000);
  const events = ['pointerdown', 'keydown', 'wheel'];
  for (const event of events) document.addEventListener(event, stop, true);
  observer.observe(panel);
}

async function _resumeUpdateView(ctx, panel, tab) {
  const page = Number.isSafeInteger(ctx.page) && ctx.page > 0 ? ctx.page : 1;
  switch (ctx.id) {
    case 'bras':
      if (ctx.searched && gv('bq').trim()) {
        await brasSearch();
        const index = window._sessions?.findIndex(s => _sessKey(s) === ctx.session);
        if (index >= 0 && gv('bq') === ctx.fields.bq) brasSelect(index);
      }
      break;
    case 'diag': {
      const olt = gv('d-olt');
      S.diagOlt = olt;
      _portSync();
      _syncOltTools();
      if ([0, 7, 30].includes(ctx.days)) _setDiagHistoryRange(ctx.days);
      if (!tab) break;
      // Загрузчики карточек сами запрашивают статус порта. При незавершённом вводе опрос не нужен.
      diagTab(tab.id.slice('dtab-'.length), tab, {skipAdmin:true});
      if (!olt) break;
      if (tab.id === 'dtab-onu' && ctx.onu && gv('d-onu')) return diagRun();
      if (tab.id === 'dtab-port' && _portKeyNow()) {
        return Promise.all([ctx.portState && diagPortState({keepFilters:true}),
          ctx.portSignals && diagPortSignals({keepFilters:true}), ctx.portStats && diagPortInterface()]);
      }
      if (tab.id === 'dtab-olt') {
        return Promise.all([ctx.oltState && diagOltStateAll(), ctx.oltSignals && diagOltSignals(),
          ctx.oltAdmin && diagOltAdmin()]);
      }
      break;
    }
    case 'copy':
      for (const el of panel.querySelectorAll('input[type=radio]')) {
        if (ctx.radios?.some(([name, value]) => name === el.name && value === el.value)) el.checked = true;
      }
      cpModeChange(panel.querySelector('[name=cp-mode]:checked').value);
      cpSrcChange(panel.querySelector('[name=cp-src]:checked').value);
      cpPortSrcChange(panel.querySelector('[name=cp-port-src]:checked').value);
      break;
    case 'mon': return monLoad();
    case 'addr': return addrBookLoad();
    case 'cfg': tab?.click(); break;
    case 'mig': return auditInit(tab, page);
    case 'signals':
      for (const key of ['page', 'eventPage', 'portSort', 'onuSort', 'oltSort']) {
        if (ctx.signals?.[key]) _sigMonState[key] = ctx.signals[key];
      }
      if (tab) sigSubTab(tab.id.slice('sig-tab-'.length), tab, false);
      return sigMonLoad();
    case 'inc': {
      const archive = ctx.archive === 1 ? 1 : 0;
      if (_incColumns.some(([key]) => key === ctx.sort?.key)) _incSort[archive] = ctx.sort;
      _incExactLogin = ctx.exact === true;
      await incTab(archive, false, page);
      const i = ctx.incident;
      if (i && !_incCurr && _incList.some(row => row.id === i.id)) return incOpen(i.id, i);
      break;
    }
    case 'oxd':
      tab?.click();
      await oxdInit();
      oxdFilterOlts();
      if (ctx.searched && tab?.id === 'otab-search' && gv('oxd-sn-q') === ctx.fields['oxd-sn-q']) return oxdSearch(false);
      break;
    case 'esb': if (ctx.searched) return esbSearch(); break;
  }
}

// Hot-reload: poll /api/version every 30s
// CSS reloads silently, JS/HTML shows update notification
(function() {
  // Эталон: версии, с которыми загружена эта страница, а не первый ответ сервера
  // (иначе обновление до первой проверки, например в фоновой вкладке, терялось).
  const _loaded = sel => {
    const el = document.querySelector(sel);
    return el ? new URL(el.src || el.href, location.href).searchParams.get('v') : null;
  };
  const _ver = {js: _loaded('script[src*="main.js"]'), css: _loaded('link[href*="style.css"]'), html: null};
  async function _checkVersion() {
    if (document.hidden) return;
    try {
      const r = await fetch('/api/version');
      if (!r.ok) return;
      const v = await r.json();
      _ver.js ??= v.js; _ver.css ??= v.css; _ver.html ??= v.html;
      // CSS changed — reload silently
      if(v.css !== _ver.css) {
        const link = document.querySelector('link[href*="style.css"]');
        if(link) {
          const url = new URL(link.href);
          url.searchParams.set('v', v.css);
          link.href = url.toString();
          _ver.css = v.css;
        }
      }
      // JS or HTML changed — show notification
      if(v.js !== _ver.js || v.html !== _ver.html) {
        _showUpdateToast();
      }
    } catch(e) {}
  }
  function _showUpdateToast() {
    const id = 'hot-reload-toast';
    if(document.getElementById(id)) return;
    const el = document.createElement('div');
    el.id = id;
    el.style.cssText = 'position:fixed;bottom:70px;right:16px;z-index:9999;background:var(--acc);color:var(--acc-txt, #fff);padding:10px 16px;border-radius:8px;font-size:13px;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.4)';
    el.innerHTML = '🔄 Доступно обновление — нажмите для применения';
    el.title = 'Раздел и фильтры сохранятся. Завершите редактирование и запись перед обновлением.';
    el.onclick = () => {
      try { _saveUpdateContext(); } catch {} // Обновление доступно и без sessionStorage.
      location.reload();
    };
    document.body.appendChild(el);
  }
  setInterval(_checkVersion, 30000);
  _checkVersion();
  document.addEventListener('visibilitychange', _checkVersion);
})();
document.addEventListener('visibilitychange', () => {
  S.tabVisible = !document.hidden;
});
S.tabVisible = !document.hidden;

document.addEventListener('DOMContentLoaded', async () => {
  const updateContext = _takeUpdateContext();
  themeLoad();
  try {
    const me = await GET('/auth/me');
    S.user = me.user; S.role = me.role;
    document.getElementById('cur-user').textContent = `${me.user} (${me.role})`;
    if (me.role === 'admin') {
      document.getElementById('ni-users').classList.remove('h');
      document.getElementById('ni-cfg').classList.remove('h');
    } else {
      // Non-admins: hide settings entirely
      document.getElementById('ni-cfg')?.classList.add('h');
    }
  } catch(e) { window.location.href = '/login'; return; }

  await loadSettings();
  fillDropdowns();
  rogueLoad();
  sigBadgeLoad();
  if(S.settings?.rogue_enabled) _startUncfgPoll();
  document.getElementById('srv-dot').className = 'dot ok';
  document.getElementById('srv-txt').textContent = 'Online';

  try {
    const sock = io({
      reconnection:        true,
      reconnectionAttempts: Infinity,
      reconnectionDelay:   1000,
      reconnectionDelayMax: 10000,
    });

    let _sockConnectedOnce = false;
    sock.on('connect', () => {
      document.getElementById('srv-dot').style.background = 'var(--ok)';
      document.getElementById('srv-txt').textContent = 'Online';
      // Skip duplicate initial fetch right after DOMContentLoaded; reload on reconnect
      if (_sockConnectedOnce) {
        loadSettingsAndRender();
        rogueLoad();
      }
      _sockConnectedOnce = true;
    });

    sock.on('disconnect', (reason) => {
      document.getElementById('srv-dot').style.background = 'var(--warn)';
      document.getElementById('srv-txt').textContent = 'Reconnecting...';
      if (reason === 'io server disconnect') window.location.reload();
    });

    sock.on('connect_error', () => {
      document.getElementById('srv-dot').style.background = 'var(--err)';
      document.getElementById('srv-txt').textContent = 'Offline';
    });

    sock.on('rogue_update', (data) => {
      // Use data from socket directly — avoids extra round-trip
      if(data && data.results !== undefined) {
        _notifyNewUncfg(data.results);
        renderRogue(data.results, data.total);
      } else {
        rogueLoad();
      }
    });

    sock.on('bad_signal', d => _notifyBadSignal(d));
    sock.on('incident_new', d => _incNotify(d));
    sock.on('incident_update', d => {
      // Another Stop may change the times without changing any totals.
      if(_incCurr && d.id === _incCurr.id) _incCurr.needsReload = true;
      _incScheduleLoad();
      _incStatusNotify(d);
    });
    sock.on('incident_closed', () => _incScheduleLoad());
    sock.on('signal_monitor_update', d => {
      if (d && d.problem_ports !== undefined) _sigUpdateBadge(d.problem_ports);
      _sigScheduleLoad(d?.cycle_done);
    });
    sock.on('signal_port_event', d => _sigNotifyEvent(d));

    // Make sock accessible for manual reconnect if needed
    window._sock = sock;
  } catch(e) {
    console.warn('SocketIO init failed:', e);
  }

  // Add default gem row
  addGemRow(); addGemRow(); addGemRow();

  // ── URL deep-link: ?module=bras&q=user OR ?module=diag&olt=X&q=gpon-onu_... ──
  if (!_restoreUpdateContext(updateContext)) _handleUrlParams();
  monInit();

  // Delegated dblclick for MAC cells in diagnostics (data-dblclick="mac")
  document.addEventListener('dblclick', function(ev) {
    const td = ev.target.closest('[data-dblclick="mac"]');
    if(!td) return;
    ev.stopPropagation(); ev.preventDefault();
    macCellDblClick(td);
  });
});

function _handleUrlParams() {
  const p = new URLSearchParams(location.search);
  const mod = p.get('module');
  if(!mod) return;

  const navEl = document.querySelector(`.ni[onclick*="${CSS.escape(mod)}"]`);
  if(!navEl) return;
  nav(mod, navEl);

  setTimeout(async () => {
    if(mod === 'bras') {
      const q = p.get('q');
      if(q) { document.getElementById('bq').value = q; await brasSearch(); }
    }
    else if(mod === 'diag') {
      // ?module=diag&ip=10.0.0.5&onu=1/2/3:5   (or olt=<name>, onu=gpon-onu_1/2/3:5)
      let olt = (p.get('olt') || '').trim(), q = (p.get('q') || p.get('onu') || '').trim();
      const ip = (p.get('ip') || '').trim();
      // olt= may be a name, an alias or an IP; ip= is an explicit IP
      const ref = olt || ip;
      if(ref) {
        if(!S.settings?.olts) { try { await loadSettings(); } catch(e) {} }
        const L = ref.toLowerCase();
        const list = S.settings?.olts || [];
        const o = list.find(x => x.name === ref)
               || list.find(x => (x.host || '').trim() === ref)
               || list.find(x => (x.name || '').toLowerCase() === L)
               || list.find(x => (Array.isArray(x.aliases) ? x.aliases
                      : String(x.aliases || '').split(',')).some(a => String(a).trim().toLowerCase() === L));
        if(o) olt = o.name;
        else { olt = ''; toast(`OLT «${ref}» не найден в настройках`, 'warn'); }
      }
      q = _normOnu(q);
      const portQ = _parsePort(p.get('port') || '');
      if(olt) diagOltSelect(olt, olt);
      const view = p.get('view') || '';                                  // state | signals | stats
      if(olt && portQ)                 await diagQuickPort(portQ, view);   // ?port=1/1/1&view=signals
      else if(olt && q)                { gv2('d-onu', q); S.diagOnu = q; diagRun(); }
      else if(olt && ['olt','state','signals'].includes(p.get('check')))
        await diagQuickOlt(p.get('check') === 'signals' || view === 'signals' ? 'signals' : 'state');   // ?check=olt | signals
    }
    else if(mod === 'reg') {
      const olt = p.get('olt'), sn = p.get('q') || p.get('sn') || '';
      if(olt) {
        const sel = document.getElementById('r-olt');
        if(sel) { sel.value = olt; S.regOlt = olt; }
      }
      if(sn) await regSelect('', sn, 0);
    }
    else if(mod === 'audit') {
      const q = p.get('q') || p.get('sn') || '';
      if(q) { gv2('rf-sn', q); regHistLoad(1); }
    }
    else if(mod === 'mon') {
      await monLoad();
    }
  }, 400);
}

// ════════════════════════════════════
// NAV
// ════════════════════════════════════
function nav(id, el) {
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('act'));
  document.querySelectorAll('.ni').forEach(n => n.classList.remove('act'));
  document.getElementById('p-'+id)?.classList.add('act');
  el?.classList.add('act');
  if(id === 'users') usersLoad();
  if(id === 'rogue' || id === 'inc' || id === 'mon' || id === 'reg') _syncNotifyChecks();
}


// ════════════════════════════════════
// API
// ════════════════════════════════════
const _pendingGets = new Map();  // dedup identical in-flight GET requests

async function api(method, path, body, opts = {}) {
  const signal = opts?.signal;
  // Dedup identical GET requests — skip when caller supplies its own AbortSignal
  if(method === 'GET' && !signal && _pendingGets.has(path)) {
    return _pendingGets.get(path);
  }
  const promise = (async () => {
    const r = await fetch('/api'+path, {
      method, headers: {'Content-Type':'application/json', 'X-Requested-With':'XMLHttpRequest'},
      body: body ? JSON.stringify(body) : undefined,
      signal,
    });
    if (r.status === 401) { window.location.href = '/login'; throw new Error('Unauthorized'); }
  // Parse JSON safely — server may return HTML on unexpected errors
  let d;
  const ct = r.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    d = await r.json();
  } else {
    const text = await r.text();
    try { d = JSON.parse(text); }
    catch {
      const msg = r.status === 504 ? 'OLT не отвечает — превышен таймаут соединения (504)'
                : r.status === 502 ? 'Сервер недоступен (502)'
                : r.status === 503 ? 'Сервис временно недоступен (503)'
                : `Сервер вернул ошибку ${r.status}`;
      d = { error: msg };
    }
  }
  if (!r.ok) throw new Error(d.error || r.statusText);
    return d;
  })();
  if(method === 'GET' && !signal) {
    _pendingGets.set(path, promise);
    const _clearPending = () => { _pendingGets.delete(path); };
    promise.then(_clearPending, _clearPending);
  }
  return promise;
}
const GET  = (p, opts) => api('GET', p, undefined, opts);
const POST = (p,b) => api('POST', p, b);
const DEL  = p => api('DELETE', p);

// ════════════════════════════════════
// SETTINGS
// ════════════════════════════════════
async function loadSettingsAndRender() {
  try {
    await loadSettings();
    fillDropdowns();
    if(S.settings?.rogue_enabled) _startUncfgPoll();
  } catch(e) {}
}

async function loadSettings() {
  try {
    const prevPrefs = S.settings?.user_prefs;
    const loaded = await GET('/settings');
    if (prevPrefs && !loaded.user_prefs) loaded.user_prefs = prevPrefs;
    S.settings = loaded;
    renderCfg();
  } catch(e) { toast('Ошибка загрузки настроек: '+e.message, 'err'); }
}

function renderCfg() {
  const s = S.settings;
  if (!s) return;
  gv2('c-ou', s.olt_credentials?.username||'');
  gv2('c-op', s.olt_credentials?.password||'');
  gv2('c-oc', s.olt_credentials?.community||'public');
  gv2('c-atten-warn', s.atten_warn ?? 28);
  gv2('c-atten-err',  s.atten_err  ?? 31);
  gv2('c-rx-warn',    s.rx_warn    ?? -25);
  gv2('c-rx-err',     s.rx_err     ?? -28);
  _applySignalThresholds();
  _esbRenderCfg(s);
  gv2('c-ri', s.rogue_check_interval||300);
  gv2('c-rcd', s.reg_auto_cooldown_min ?? 5);
  gv2('c-session-mode', s.session_timeout_mode ?? 'idle');
  gv2('c-session-min', s.session_timeout_min ?? 1440);
  _incCfgRender(s);
  document.getElementById('c-ren').checked = !!s.rogue_enabled;
  gv2('c-bras-pool', s.bras_pool_size||1);
  gv2('c-olt-pool',  s.olt_pool_size||1);
  gv2('c-cache-olt',  s.diag_cache_ttl?.olt ?? 15);
  gv2('c-cache-port', s.diag_cache_ttl?.port ?? 10);
  gv2('c-cache-onu',  s.diag_cache_ttl?.onu ?? 5);
  gv2('c-cache-bras', s.diag_cache_ttl?.bras ?? 0);
  _syncDiagCacheControls();
  const sm = s.signal_monitor || {};
  const _smChk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = !!v; };
  _smChk('c-sig-enabled', sm.enabled);
  gv2('c-sig-interval',   sm.interval_min ?? 120);
  gv2('c-sig-retention',  sm.retention_days ?? 30);
  gv2('c-sig-deadband',   sm.deadband_db ?? 0.5);
  gv2('c-sig-heartbeat',  sm.heartbeat_hours ?? 24);
  gv2('c-sig-atten-onu',  sm.atten_onu_threshold ?? 28);
  gv2('c-sig-atten-olt',  sm.atten_olt_threshold ?? 28);
  gv2('c-sig-port-pct',   sm.port_bad_pct ?? 30);
  gv2('c-sig-port-min-on',sm.port_min_online ?? 5);
  gv2('c-sig-port-hyst',  sm.port_recover_hysteresis ?? 5);
  gv2('c-sig-event-days', sm.event_retention_days ?? 90);
  gv2('c-sig-online-pct', sm.recover_online_pct ?? 70);
  _smChk('c-sig-guard', sm.recover_online_guard);
  _sigSyncThresholdHints(sm.atten_onu_threshold ?? 28, sm.atten_olt_threshold ?? 28);
  const _kaEl = document.getElementById('c-ka-reconnect');
  if(_kaEl) _kaEl.checked = !!s.olt_keepalive_reconnect;
  // Oxidized
  const oxd = s.oxidized||{};
  gv2('c-oxd-url',      oxd.url   || '');
  gv2('c-oxd-model',    oxd.model || 'ZTEOLT, ZTEOLT620');
  const oxdAuto = document.getElementById('c-oxd-auto');
  if(oxdAuto) oxdAuto.checked = !!oxd.auto_sync;
  gv2('c-oxd-interval', oxd.auto_sync_interval || 3600);
  const _oxdIpEl  = document.getElementById('c-oxd-auto-ip');
  const _oxdAddEl = document.getElementById('c-oxd-auto-add');
  if(_oxdIpEl)  _oxdIpEl.checked  = !!oxd.auto_update_ip;
  if(_oxdAddEl) _oxdAddEl.checked = !!oxd.auto_add_olts;
  // Monitor URL (NAGTECH / NMS)
  gv2('c-monitor-url', s.monitor_url||'');
  renderModelMap(s.onu_model_map||[]);
  // Zabbix
  const zbx = s.zabbix||{};
  gv2('c-zbx-url', zbx.url||'');
  // Token: show placeholder if saved, blank if not
  const tokenEl = document.getElementById('c-zbx-token');
  if(tokenEl) {
    tokenEl.value = '';  // never pre-fill password fields
    tokenEl.placeholder = zbx.token ? '••••••••  (сохранён)' : 'API Token';
  }
  gv2('c-zbx-models', (zbx.models||['C320']).join(', '));
  renderBrasCfg(); renderOltCfg();
  _fillRegHistOlts();
  document.getElementById('rogue-auto-lbl').textContent =
    s.rogue_enabled ? `Авто каждые ${s.rogue_check_interval}с` : 'Авто откл.';
}

function renderBrasCfg() {
  const el = document.getElementById('bras-cfg');
  el.innerHTML = (S.settings.bras||[]).map((b,i)=>`
    <div style="background:var(--s2);border-radius:6px;padding:9px;margin-bottom:7px">
      <div class="fr">
        <div class="fg"><label class="fl">Имя</label><input class="fc" value="${E(b.name)}" oninput="S.settings.bras[${i}].name=this.value"></div>
        <div class="fg"><label class="fl">Host</label><input class="fc" value="${E(b.host)}" oninput="S.settings.bras[${i}].host=this.value"></div>
        <div class="fg"><label class="fl">Логин</label><input class="fc" value="${E(b.username)}" oninput="S.settings.bras[${i}].username=this.value"></div>
        <div class="fg"><label class="fl">Пароль</label><input class="fc" type="password" value="${E(b.password)}" oninput="S.settings.bras[${i}].password=this.value"></div>
        <button class="btn be bic bsm" style="margin-top:14px" onclick="S.settings.bras.splice(${i},1);renderBrasCfg()">✕</button>
      </div>
    </div>`).join('');
}

// OLT config sort/filter state
const _oltCfgState = { sort: 'name', dir: 1, filter: '' };

function renderOltCfg(onlyList = false) {
  const el  = document.getElementById('olt-cfg');
  const cnt = document.getElementById('olt-cfg-count');
  const olts = S.settings.olts || [];
  if(cnt) cnt.textContent = `(${olts.length})`;

  // Build filtered + sorted index list
  const q = _oltCfgState.filter.trim().toLowerCase();
  let indices = olts.map((o,i) => i);
  if(q) {
    indices = indices.filter(i => {
      const o = olts[i];
      return (o.name||'').toLowerCase().includes(q)
          || (o.host||'').toLowerCase().includes(q)
          || (o.aliases||[]).some(a => a.toLowerCase().includes(q));
    });
  }
  indices.sort((a,b) => {
    const oa = olts[a], ob = olts[b];
    const va = (_oltCfgState.sort === 'host' ? oa.host : oa.name) || '';
    const vb = (_oltCfgState.sort === 'host' ? ob.host : ob.name) || '';
    return va.localeCompare(vb, undefined, {numeric:true}) * _oltCfgState.dir;
  });

  const vendors = ['zte','zte_c620','huawei','bdcom','custom'];

  // Render controls bar only once (not on filter input — to avoid focus loss)
  if(!onlyList) {
    const sortArrow = (key) => _oltCfgState.sort === key
      ? (_oltCfgState.dir === 1 ? ' ↑' : ' ↓') : '';
    const controls = `<div id="olt-cfg-controls" style="display:flex;gap:8px;align-items:center;margin-bottom:8px;flex-wrap:wrap">
      <input class="fc" id="olt-cfg-filter" placeholder="🔍 Фильтр по имени / IP / алиасу"
        style="flex:1;min-width:160px"
        oninput="_oltCfgState.filter=this.value;renderOltCfg(true)">
      <div style="display:flex;gap:4px">
        <button class="btn bg bsm" id="olt-sort-name" onclick="_oltSortBy('name')">A–Z${sortArrow('name')}</button>
        <button class="btn bg bsm" id="olt-sort-host" onclick="_oltSortBy('host')">IP${sortArrow('host')}</button>
      </div>
      <span id="olt-cfg-countbar" style="font-size:10px;color:var(--txt3)"></span>
    </div>
    <div id="olt-cfg-list"></div>`;
    el.innerHTML = controls;
  }

  // Update sort button styles without re-rendering them
  const sortKeys = ['name','host'];
  sortKeys.forEach(key => {
    const btn = document.getElementById(`olt-sort-${key}`);
    if(!btn) return;
    const arrow = _oltCfgState.sort === key ? (_oltCfgState.dir === 1 ? ' ↑' : ' ↓') : '';
    btn.textContent = (key === 'name' ? 'A–Z' : 'IP') + arrow;
    btn.style.borderColor = _oltCfgState.sort === key ? 'var(--acc)' : '';
    btn.style.color       = _oltCfgState.sort === key ? 'var(--acc)' : '';
  });

  // Update counter
  const countBar = document.getElementById('olt-cfg-countbar');
  if(countBar) countBar.textContent = q ? `${indices.length} из ${olts.length}` : `всего: ${olts.length}`;

  // Render only the list (separate container — does not affect filter input)
  const listEl = document.getElementById('olt-cfg-list');
  if(!listEl) return;

  listEl.innerHTML = indices.map(i => {
    const o = olts[i];
    const isCustom = (o.vendor||'zte') === 'custom';
    return `
    <div style="background:var(--s2);border-radius:6px;padding:10px;margin-bottom:8px">
      <div class="fr" style="margin-bottom:7px">
        <div class="fg"><label class="fl">Имя</label>
          <input class="fc" value="${E(o.name)}" oninput="S.settings.olts[${i}].name=this.value"></div>
        <div class="fg"><label class="fl">Host/IP</label>
          <input class="fc" value="${E(o.host)}" oninput="S.settings.olts[${i}].host=this.value"></div>
        <div class="fg" style="max-width:140px"><label class="fl">Марка</label>
          <select class="fc" onchange="S.settings.olts[${i}].vendor=this.value;renderOltCfg(true)">
            ${vendors.map(v=>`<option value="${v}" ${(o.vendor||'zte')===v?'selected':''}>${v==='zte'?'ZTE C320/C300':v==='zte_c620'?'ZTE C620':v.toUpperCase()}</option>`).join('')}
          </select></div>
        <button class="btn be bic bsm" style="margin-top:14px" title="Удалить OLT"
          onclick="if(confirm('Удалить OLT ${EA(o.name||'?')}?')){S.settings.olts.splice(${i},1);renderOltCfg();fillDropdowns()}">✕</button>
      </div>
      <div class="fr" style="margin-bottom:7px">
        <div class="fg"><label class="fl">Логин (пусто = глобальный)</label>
          <input class="fc" value="${E(o.username||'')}" placeholder="(глобальный)"
            autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false"
            oninput="S.settings.olts[${i}].username=this.value"></div>
        <div class="fg"><label class="fl">Пароль</label>
          <input class="fc" type="password" value="${E(o.password||'')}" placeholder="(глобальный)"
            autocomplete="new-password" autocorrect="off" autocapitalize="none" spellcheck="false"
            oninput="S.settings.olts[${i}].password=this.value"></div>
        <div class="fg" style="max-width:120px"><label class="fl">SNMP Community</label>
          <input class="fc" value="${E(o.community||'')}" placeholder="(глобальный)"
            oninput="S.settings.olts[${i}].community=this.value"></div>
        <div class="fg" style="max-width:80px"><label class="fl">Сессий</label>
          <input class="fc" type="number" min="1" max="4" value="${o.pool_size||''}" placeholder="глоб."
            oninput="S.settings.olts[${i}].pool_size=parseInt(this.value)||null"
            title="Кол-во сессий для этого OLT (пусто = глобальное)"></div>
      </div>
      <div class="fg" style="margin-bottom:${isCustom?'7px':'0'}">
        <label class="fl">Алиасы из Circuit ID (через запятую)</label>
        <input class="fc" value="${E((o.aliases||[]).join(', '))}"
          oninput="S.settings.olts[${i}].aliases=this.value.split(',').map(a=>a.trim()).filter(Boolean)">
      </div>
      ${isCustom ? `
      <div style="margin-top:7px;padding:8px;background:var(--s3);border-radius:5px;border:1px solid var(--b1)">
        <div style="font-size:10px;color:var(--txt3);margin-bottom:6px">⚙️ Custom vendor — переопределение подсказок входа</div>
        <div class="fr" style="margin-bottom:5px">
          <div class="fg"><label class="fl">Username prompt</label>
            <input class="fc" value="${E(o.username_prompt||'Username:')}"
              oninput="S.settings.olts[${i}].username_prompt=this.value"></div>
          <div class="fg"><label class="fl">Password prompt</label>
            <input class="fc" value="${E(o.password_prompt||'Password:')}"
              oninput="S.settings.olts[${i}].password_prompt=this.value"></div>
          <div class="fg" style="max-width:80px"><label class="fl">Shell prompt</label>
            <input class="fc" value="${E(o.prompt||'#')}"
              oninput="S.settings.olts[${i}].prompt=this.value"></div>
        </div>
        <div class="fg">
          <label class="fl">Переопределение команд (JSON)</label>
          <textarea class="fc" rows="2" style="font-size:10px"
            oninput="try{S.settings.olts[${i}].cmd_overrides=JSON.parse(this.value)}catch(e){}"
          >${E(JSON.stringify(o.cmd_overrides||{}, null, 2))}</textarea>
        </div>
      </div>` : ''}
    </div>`;
  }).join('') || `<div style="color:var(--txt3);font-size:11px;padding:8px">Нет OLT по фильтру</div>`;
}

function _oltSortBy(key) {
  if(_oltCfgState.sort === key) _oltCfgState.dir *= -1;
  else { _oltCfgState.sort = key; _oltCfgState.dir = 1; }
  renderOltCfg(true);
}

function addBrasCfg() { S.settings.bras.push({name:'',host:'',username:'',password:''}); renderBrasCfg(); }
function addOltCfg() {
  S.settings.olts.unshift({name:'',host:'',vendor:'zte',aliases:[],username:'',password:'',community:''});
  _oltCfgState.filter = '';
  const filterEl = document.getElementById('olt-cfg-filter');
  if(filterEl) filterEl.value = '';
  renderOltCfg(true);
  // Scroll to top and focus first input
  const listEl = document.getElementById('olt-cfg-list');
  if(listEl) { listEl.scrollIntoView({behavior:'smooth'}); listEl.querySelector('input')?.focus(); }
  fillDropdowns();
}

async function cfgSave() {
  const s = S.settings;
  const minutes = document.getElementById('c-session-min');
  if(!minutes.checkValidity()){
    cfgTab('sessions', document.getElementById('cfg-tab-sessions'));
    minutes.reportValidity();
    return;
  }
  s.session_timeout_mode = gv('c-session-mode');
  s.session_timeout_min = minutes.valueAsNumber;
  // Warn if credentials contain non-ASCII (e.g. Russian keyboard layout)
  const checkAscii = (v, label) => {
    if(v && /[^\x00-\x7F]/.test(v)) {
      toast(`⚠️ ${label} содержит нелатинские символы — проверьте раскладку клавиатуры!`, 'err', 8000);
      return false;
    }
    return true;
  };
  const pw = gv('c-op');
  const ou = gv('c-ou');
  if(!checkAscii(pw, 'Глобальный пароль') || !checkAscii(ou, 'Глобальный логин')) return;
  // Check per-OLT passwords
  for(const olt of (s.olts||[])) {
    if(!checkAscii(olt.password, `Пароль OLT ${olt.name||olt.host}`)) return;
    if(!checkAscii(olt.username, `Логин OLT ${olt.name||olt.host}`)) return;
  }
  s.olt_credentials = {username: ou, password: pw, community: gv('c-oc')};
  s.atten_warn = parseFloat(gv('c-atten-warn')) || 28;
  s.atten_err  = parseFloat(gv('c-atten-err'))  || 31;
  s.rx_warn    = parseFloat(gv('c-rx-warn'))    || -25;
  s.rx_err     = parseFloat(gv('c-rx-err'))     || -28;
  _esbCollectCfg(s);
  s.rogue_check_interval = parseInt(gv('c-ri'))||300;
  { const v = parseInt(gv('c-rcd')); s.reg_auto_cooldown_min = isNaN(v) ? 5 : Math.min(60, Math.max(0, v)); }
  if(!_incCfgCollect(s)) return;
  s.rogue_enabled = document.getElementById('c-ren').checked;
  s.bras_pool_size = parseInt(gv('c-bras-pool'))||1;
  s.olt_pool_size  = parseInt(gv('c-olt-pool'))||2;
  {
    const cacheTtl = {};
    const fields = [
      ['olt', 'c-cache-olt', 'Весь OLT'],
      ['port', 'c-cache-port', 'Порт'],
      ['onu', 'c-cache-onu', 'ONU'],
      ['bras', 'c-cache-bras', 'BRAS'],
    ];
    for (const [k, id, label] of fields) {
      const el = document.getElementById(id);
      if (!el) continue;
      const raw = String(el.value ?? '').trim();
      const num = Number(raw);
      if (raw === '' || !Number.isInteger(num) || num < 0 || num > 300) {
        toast(`TTL кэша «${label}»: укажите целое число от 0 до 300`, 'warn');
        return;
      }
      cacheTtl[k] = num;
    }
    if (Object.keys(cacheTtl).length) {
      s.diag_cache_ttl = { ...(s.diag_cache_ttl || {}), ...cacheTtl };
    }
  }
  {
    const sigEl = document.getElementById('c-sig-interval');
    if (sigEl) {
      const numInt = (id, lo, hi, label) => {
        const el = document.getElementById(id);
        const raw = String(el?.value ?? '').trim();
        const v = Number(raw);
        if (raw === '' || !Number.isInteger(v) || v < lo || v > hi) {
          toast(`${label}: укажите целое число от ${lo} до ${hi}`, 'warn');
          return null;
        }
        return v;
      };
      const numFlt = (id, lo, hi, label) => {
        const el = document.getElementById(id);
        const raw = String(el?.value ?? '').trim();
        const v = Number(raw);
        if (raw === '' || !Number.isFinite(v) || v < lo || v > hi) {
          toast(`${label}: укажите число от ${lo} до ${hi}`, 'warn');
          return null;
        }
        return v;
      };
      const iv = numInt('c-sig-interval', 60, 1440, 'Интервал опроса сигналов');
      const rt = numInt('c-sig-retention', 1, 365, 'Хранение истории сигналов');
      const db = numFlt('c-sig-deadband', 0, 5, 'Deadband записи');
      const hb = numInt('c-sig-heartbeat', 1, 168, 'Heartbeat сигналов');
      const ao = numFlt('c-sig-atten-onu', 10, 50, 'Порог затухания ONU');
      const al = numFlt('c-sig-atten-olt', 10, 50, 'Порог затухания OLT');
      const pp = numInt('c-sig-port-pct', 1, 100, '% Online ONU');
      const pm = numInt('c-sig-port-min-on', 1, 128, 'Мин. Online ONU на порту');
      const ph = numInt('c-sig-port-hyst', 0, 50, 'Гистерезис закрытия');
      const events = numInt('c-sig-event-days', 1, 3650, 'Хранение событий');
      const onlinePct = numInt('c-sig-online-pct', 1, 100, 'Минимум Online при восстановлении');
      if ([iv, rt, db, hb, ao, al, pp, pm, ph, events, onlinePct].some(x => x === null)) return;
      s.signal_monitor = {
        enabled: !!document.getElementById('c-sig-enabled')?.checked,
        interval_min: iv,
        retention_days: rt,
        deadband_db: db,
        heartbeat_hours: hb,
        atten_onu_threshold: ao,
        atten_olt_threshold: al,
        port_bad_pct: pp,
        port_min_online: pm,
        port_recover_hysteresis: ph,
        event_retention_days: events,
        recover_online_guard: !!document.getElementById('c-sig-guard')?.checked,
        recover_online_pct: onlinePct,
      };
    }
  }
  { const _ka = document.getElementById('c-ka-reconnect'); if (_ka) s.olt_keepalive_reconnect = _ka.checked; }
  // Save Zabbix config
  s.zabbix = {
    url:    gv('c-zbx-url'),
    token:  gv('c-zbx-token') || s.zabbix?.token || '',  // preserve if field empty
    models: gv('c-zbx-models').split(',').map(x=>x.trim()).filter(Boolean),
  };
  // Monitor URL
  s.monitor_url = gv('c-monitor-url').trim();
  s.onu_model_map = S.settings?.onu_model_map || [];
  // Oxidized
  s.oxidized = {
    url:                gv('c-oxd-url').trim(),
    model:              gv('c-oxd-model').trim() || 'ZTEOLT, ZTEOLT620',
    auto_sync:          document.getElementById('c-oxd-auto')?.checked || false,
    auto_sync_interval: parseInt(gv('c-oxd-interval')) || 3600,
    auto_update_ip:     document.getElementById('c-oxd-auto-ip')?.checked  || false,
    auto_add_olts:      document.getElementById('c-oxd-auto-add')?.checked || false,
  };
  setBtnLoad('btn-cfg-save', true, '💾 Сохранить');
  try {
    await POST('/settings', s);
    window.dispatchEvent(new Event('session-policy-changed'));
    toast('Настройки сохранены', 'ok');
    fillDropdowns(); renderCfg();
  } catch(e) { toast('Ошибка: '+e.message, 'err'); }
  finally { setBtnLoad('btn-cfg-save', false, '💾 Сохранить'); }
}

function fillDropdowns() {
  const olts = S.settings?.olts||[];
  ['d-olt','r-olt','cp-s-olt','cp-d-olt'].forEach(id => {
    const el = document.getElementById(id); if (!el) return;
    const cur = el.value;
    el.innerHTML = '<option value="">— OLT —</option>' +
      olts.map(o=>`<option value="${E(o.name)}" ${o.name===cur?'selected':''}>${E(o.name)} (${E(o.host)})</option>`).join('');
  });
  const opts = '<option value="">Все</option>'+olts.map(o=>`<option value="${E(o.name)}">${E(o.name)}</option>`).join('');
  ['mf-src','mf-dst'].forEach(id=>{const el=document.getElementById(id);if(el)el.innerHTML=opts;});
  for (const id of ['sig-p-olt','sig-f-olt','sig-e-olt']) {
    const select = document.getElementById(id);
    if (!select) continue;
    const prev = select.value;
    select.innerHTML = opts;
    select.value = prev;
    if (select.selectedIndex < 0) select.value = '';
    if (!document.getElementById(id + '-search')) _sigInitOltSearch(select);
    gv2(id + '-search', select.value);
  }
}

// ════════════════════════════════════
// AUTH
// ════════════════════════════════════
async function logout() {
  await POST('/auth/logout', {});
  window.location.href = '/login';
}

async function usersLoad() {
  try {
    const d = await GET('/auth/users');
    const tbody = document.getElementById('users-tbody');
    tbody.innerHTML = d.users.map(u=>`<tr>
      <td>${E(u.username)}</td>
      <td><span class="badge ${u.role==='admin'?'binfo2':'bok2'}">${u.role}</span></td>
      <td><button class="btn bg bsm" onclick="openPwModal('${EA(u.username)}')">🔑 Сменить</button></td>
      <td>${u.username!=='admin'?`<button class="btn be bsm" onclick="userDel('${EA(u.username)}')">✕</button>`:''}</td>
    </tr>`).join('');
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

async function userAdd() {
  const name=gv('u-name'),pw=gv('u-pass'),role=gv('u-role');
  if(!name||!pw){toast('Заполните логин и пароль','warn');return;}
  try{await POST('/auth/users',{action:'add',username:name,password:pw,role});toast('Добавлен','ok');usersLoad();}
  catch(e){toast('Ошибка: '+e.message,'err');}
}

function openPwModal(u){S.pwTarget=u;document.getElementById('pw-user-lbl').textContent=u;document.getElementById('pw-new').value='';openModal('pw-modal');}
async function userChangePw(){
  const pw=gv('pw-new');if(!pw){toast('Введите пароль','warn');return;}
  try{await POST('/auth/users',{action:'change_password',username:S.pwTarget,password:pw});toast('Пароль изменён','ok');closeModal('pw-modal');}
  catch(e){toast('Ошибка: '+e.message,'err');}
}

async function userDel(u){
  if(!confirm(`Удалить пользователя ${u}?`))return;
  try{await POST('/auth/users',{action:'delete',username:u});toast('Удалён','ok');usersLoad();}
  catch(e){toast('Ошибка: '+e.message,'err');}
}

// ════════════════════════════════════
// BRAS
// ════════════════════════════════════
async function brasConnect() {
  setBtnLoad('btn-bras-conn', true, '🔌 Переподключить');
  try{
    const d = await POST('/bras/connect',{});
    const ok=Object.values(d.status).filter(Boolean).length;
    toast(`BRAS: ${ok}/${Object.keys(d.status).length} подключено`,'ok');
    updateBrasStatus(d.status);
  }catch(e){toast('Ошибка: '+e.message,'err');}
  finally{setBtnLoad('btn-bras-conn',false,'🔌 Переподключить');}
}

function updateBrasStatus(st) {
  const total=Object.keys(st).length, ok=Object.values(st).filter(Boolean).length;
  document.getElementById('bras-st').textContent = total?`BRAS: ${ok}/${total}`:'' ;
}

const _DIAG_CACHE_CONTROLS = [
  ['bras', 'bras-nocache-wrap',   'bras-nocache',   0],
  ['onu',  'd-onu-nocache-wrap',  'd-onu-nocache',  5],
  ['port', 'd-port-nocache-wrap', 'd-port-nocache', 10],
  ['olt',  'd-olt-nocache-wrap',  'd-olt-nocache',  15],
  ['olt',  'd-snmp-nocache-wrap', 'd-snmp-nocache', 15],
];

function _diagCacheTtl(scope, fallback) {
  const raw = S.settings?.diag_cache_ttl?.[scope];
  return (typeof raw === 'number' && Number.isFinite(raw)) ? Math.max(0, raw) : fallback;
}

function _syncDiagCacheControls() {
  for (const [scope, wrapId, inputId, def] of _DIAG_CACHE_CONTROLS) {
    const ttl = _diagCacheTtl(scope, def);
    const wrap = document.getElementById(wrapId);
    const input = document.getElementById(inputId);
    const enabled = ttl > 0;
    if (wrap) {
      wrap.classList.toggle('h', !enabled);
      wrap.title = enabled ? `Не использовать кэш (текущий TTL: ${ttl} с)` : '';
    }
    if (input && !enabled) input.checked = false;
  }
}

function _isNoCache(inputId) {
  const el = document.getElementById(inputId);
  return !!(el && el.checked);
}

function _withNoCache(inputId, body, extraFlag = false) {
  return (extraFlag || _isNoCache(inputId)) ? { ...body, no_cache: true } : body;
}

async function brasSearch() {
  const q = gv('bq').trim();
  if (!q) {toast('Введите запрос','warn');return;}
  setBtnLoad('btn-bras-search', true, '🔍 Поиск');
  S.selSess = null; window._selSess = null;
  try {
    const d = await POST('/bras/search', _withNoCache('bras-nocache', {query: q}));
    S.brasQuery = q;
    renderBrasSessions(d.sessions);
    if (d.errors?.length) document.getElementById('bras-err-lbl').textContent = d.errors.join('; ');
    else document.getElementById('bras-err-lbl').textContent = '';
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-bras-search', false, '🔍 Поиск'); }
}

// Traffic measurement state
// Key identifies a unique BRAS session: bras+interface+ip+mac
// All four must match between polls to calculate speed.
// If session is re-established (reconnect), interface changes → new key → no false speed.
const TR = {
  prev: null,  // {key, bytes_in, bytes_out, pkts_in, pkts_out, ts}
  curr: null,
};

function _sessKey(sess) {
  // Unique identity of a live session — all four fields stable while session alive.
  // If any changes (reconnect = new interface), key won't match → TR resets naturally.
  return `${sess.bras}|${sess.interface}|${sess.ip}|${sess.mac}`;
}

function renderBrasSessions(sessions) {
  window._sessions = sessions;
  // reset traffic state on new search
  TR.prev = null; TR.curr = null;
  show('bras-out'); hide('bras-act'); hide('bras-tr-out'); hide('bras-speed-row'); hide('btn-bras-copy-tr');
  document.getElementById('bras-cnt').textContent = sessions.length;
  const tbody = document.getElementById('bras-tbody');
  if (!sessions.length) {
    const q = gv('bq').trim();
    tbody.innerHTML = `<tr><td colspan="14"><div class="empty"><div class="ei">🔎</div>Не найдено
      ${q ? `<div style="margin-top:8px;display:flex;gap:6px;justify-content:center;flex-wrap:wrap">
        <button class="btn bg bsm" onclick="addrSearchFromBras('${EA(q)}')">
          📒 Адресная книга
        </button>
        <button class="btn bg bsm" onclick="nav('esb',document.querySelector('.ni[onclick*=esb]'));
          gv2('esb-q','${EA(q)}');esbSearch()">
          🔎 Поиск абонента (ESB)
        </button>
        <button class="btn bg bsm" onclick="incFromBras('${EA(q)}')">🚨 Проверить по авариям</button>
      </div>` : ''}
    </div></td></tr>`;
    return;
  }
  tbody.innerHTML = sessions.map((s,i) => {
    // Duplicate detection tag (yellow bg)
    const isDup = sessions.filter(x=>x.bras===s.bras&&x.interface===s.interface).length > 1;
    const isBlocked = (s.in_policy||'').toLowerCase().includes('block');
    const rowStyle = isDup ? 'background:rgba(247,162,79,.08)' : isBlocked ? 'background:rgba(247,79,79,.08)' : '';

    // hardware cell: click = open diag, dblclick = copy
    const hw = E(s.hardware||'—');
    const hwClick = s.parsed_olt && s.parsed_onu
      ? `onclick="event.stopPropagation();brasOpenDiagFromHw(${i})" title="Клик — диагностика ONU"`
      : `title="${E(s.circuit_id||'')}"`;

    return `<tr onclick="brasSelect(${i})" id="br-${i}" style="${rowStyle}">
      <td><span class="badge binfo2">${E(s.bras||'')}</span></td>
      <td class="mono" style="font-size:10.5px"
          ondblclick="event.stopPropagation();cpText('${EA(s.interface||'')}');toast('Interface скопирован','ok')"
          title="Dbl — копировать">${E(s.interface||'—')}</td>
      <td class="mono" ondblclick="event.stopPropagation();if(this.textContent!=='—')cpText(this.textContent)"
          title="Outer VLAN ID — двойной клик для копирования">${E(s.vlan||'—')}</td>
      <td class="mono"
          ondblclick="event.stopPropagation();cpText('${EA(s.ip||'')}');toast('IP скопирован','ok')"
          title="Dbl — копировать">${E(s.ip||'—')}</td>
      <td class="mono mac-cell"
          data-mac="${E(s.mac||'')}"
          data-vendor="${E(s.vendor||'')}"
          onclick="event.stopPropagation()"
          ondblclick="event.stopPropagation();macCellDblClick(this);return false"
          title="Dbl — открыть в мониторинге / копировать"
          >${E(s.mac||'—')}</td>
      <td style="font-size:10px;color:var(--txt3)"
          ondblclick="event.stopPropagation();cpText('${EA(s.vendor||'')}');toast('Вендор скопирован','ok')">${E(s.vendor||'')}</td>
      <td ondblclick="event.stopPropagation();cpText('${EA(s.username||'')}');toast('Логин скопирован','ok')"
          title="Dbl — копировать">${E(s.username||'—')}</td>
      <td class="mono" style="font-size:10.5px;color:var(--acc);cursor:pointer" ${hwClick}
          ondblclick="event.stopPropagation();cpText('${EA(s.hardware||'')}');toast('Hardware скопирован','ok')">${hw}</td>
      <td style="font-size:10.5px"
          ondblclick="event.stopPropagation();cpText('${EA(s.cpe||'')}');toast('CPE скопирован','ok')">${E(s.cpe||'—')}</td>
      <td class="mono" style="font-size:10.5px"
          ondblclick="event.stopPropagation();cpText('${EA(s.port||'')}');toast('Port скопирован','ok')">${E(s.port||'—')}</td>
      <td style="font-size:10px;color:var(--txt3)"
          ondblclick="event.stopPropagation();cpText('${EA(s.created||'')}');toast('Дата скопирована','ok')">${E(s.created||'—')}</td>
      <td style="font-size:10px"
          ondblclick="event.stopPropagation();cpText('${EA(s.in_policy||'')}');toast('Policy In скопирован','ok')">${E(s.in_policy||'—')}</td>
      <td style="font-size:10px"
          ondblclick="event.stopPropagation();cpText('${EA(s.out_policy||'')}');toast('Policy Out скопирован','ok')">${E(s.out_policy||'—')}</td>
      <td onclick="event.stopPropagation()" style="white-space:nowrap">
        <button class="btn bg bsm bic" title="Адресный справочник" onclick="brasAddrBook(${i})">📒</button>
        ${s.username ? `<button class="btn bg bsm bic" title="Проверить по авариям" onclick="incFromBras(window._sessions[${i}].username)">🚨</button>` : ''}
      </td>
    </tr>`;
  }).join('');
}

function brasSelect(i) {
  document.querySelectorAll('#bras-tbody tr').forEach(r=>r.classList.remove('sel'));
  const row = document.getElementById('br-'+i); if(row)row.classList.add('sel');
  S.selSess = window._sessions[i]; window._selSess = S.selSess;
  // Reset traffic measurement when selecting different session
  TR.prev = null; TR.curr = null;
  show('bras-act'); hide('bras-tr-out'); hide('bras-speed-row'); hide('btn-bras-copy-tr');
}

// Click on Hardware column → open diag
function brasOpenDiagFromHw(i) {
  const session = window._sessions?.[i];
  if (session) return openDiagFromBras(session);
}

async function brasTraffic() {
  if (!S.selSess) return;
  setBtnLoad('btn-bras-traffic', true, '📊 Трафик');
  const sessKey = _sessKey(S.selSess);
  try {
    const now = Date.now();
    const d = await POST('/bras/traffic', {bras: S.selSess.bras, interface: S.selSess.interface});

    show('bras-tr-out');

    document.getElementById('tr-in').textContent  = fmtBytes(d.input_bytes);
    document.getElementById('tr-out').textContent = fmtBytes(d.output_bytes);
    document.getElementById('tr-in-pkt').textContent  = d.input_packets != null
      ? `${d.input_packets.toLocaleString()} пакетов` : '';
    document.getElementById('tr-out-pkt').textContent = d.output_packets != null
      ? `${d.output_packets.toLocaleString()} пакетов` : '';

    const curr = {
      key: sessKey,
      bytes_in:  d.input_bytes,   bytes_out: d.output_bytes,
      pkts_in:   d.input_packets, pkts_out:  d.output_packets,
      ts: now,
    };

    // Speed only if:
    //   1. previous measurement exists
    //   2. same session (bras+interface+ip+mac all match)
    //   3. counters didn't reset (bytes didn't go backwards — can happen on BRAS reload)
    //   4. interval is meaningful (>= 1s)
    if (TR.prev && TR.prev.key === sessKey) {
      const dt = (curr.ts - TR.prev.ts) / 1000;
      const dBytesIn  = curr.bytes_in  - TR.prev.bytes_in;
      const dBytesOut = curr.bytes_out - TR.prev.bytes_out;

      if (dt >= 1 && dBytesIn >= 0 && dBytesOut >= 0) {
        const dPktsIn  = Math.max(0, curr.pkts_in  - TR.prev.pkts_in);
        const dPktsOut = Math.max(0, curr.pkts_out - TR.prev.pkts_out);

        document.getElementById('tr-speed-in').textContent   = fmtBps(dBytesIn  / dt);
        document.getElementById('tr-speed-out').textContent  = fmtBps(dBytesOut / dt);
        document.getElementById('tr-speed-in-pkt').textContent  = `${(dPktsIn  / dt).toFixed(0)} pps`;
        document.getElementById('tr-speed-out-pkt').textContent = `${(dPktsOut / dt).toFixed(0)} pps`;
        document.getElementById('tr-speed-interval').textContent = `Интервал: ${dt.toFixed(1)}с`;
        show('bras-speed-row');
      } else if (dBytesIn < 0 || dBytesOut < 0) {
        // Counter reset on BRAS (reboot / counter wrap) — store curr but don't show speed
        hide('bras-speed-row');
        toast('Счётчики BRAS сброшены, скорость будет со следующего запроса', 'warn');
      }
    }

    TR.prev = curr;
    TR.curr = curr;
    show('btn-bras-copy-tr');

  } catch(e) { toast('Ошибка трафика: ' + e.message, 'err'); }
  finally { setBtnLoad('btn-bras-traffic', false, '📊 Трафик'); }
}

async function brasClear() {
  if (!S.selSess) return;
  if (!confirm(`Сбросить сессию ${S.selSess.interface} на ${S.selSess.bras}?`)) return;
  try {
    await POST('/bras/clear', {bras: S.selSess.bras, interface: S.selSess.interface});
    toast('Сессия сброшена', 'ok');
  } catch(e) { toast('Ошибка: '+e.message, 'err'); }
}

async function brasClearAll() {
  const sessions = window._sessions;
  if (!sessions?.length) { toast('Нет сессий', 'warn'); return; }
  if (!confirm(`Сбросить ВСЕ ${sessions.length} сессий?`)) return;
  let ok = 0, fail = 0;
  // Per-BRAS semaphore — one at a time per BRAS (like original)
  const byBras = {};
  sessions.forEach(s => {
    if (!byBras[s.bras]) byBras[s.bras] = [];
    byBras[s.bras].push(s);
  });
  const promises = Object.entries(byBras).map(async ([bras, list]) => {
    for (const s of list) {
      try {
        await POST('/bras/clear', {bras, interface: s.interface});
        ok++;
        await new Promise(r => setTimeout(r, 200)); // protect BRAS
      } catch(e) { fail++; }
    }
  });
  await Promise.all(promises);
  toast(`Сброшено: ${ok}, ошибок: ${fail}`, ok > 0 ? 'ok' : 'err');
}

function brasCopySession() {
  const s = S.selSess;
  if (!s) { toast('Выберите сессию', 'warn'); return; }
  // Same format as bras.py copy_selected_session
  const text = `CircuitID: ${s.circuit_id||''}
IP Address: ${s.ip||''}
MAC Address: ${s.mac||''}
Username: ${s.username||''}
Created: ${s.created||''}`;
  cpText(text);
}

function brasCopySessionTraffic() {
  const s = S.selSess;
  if (!s) { toast('Выберите сессию', 'warn'); return; }
  if (!TR.curr || TR.curr.key !== _sessKey(s)) { toast('Сначала запросите трафик', 'warn'); return; }
  const t = TR.curr;
  const txt = id => (document.getElementById(id)?.textContent || '').trim();
  const lines = [
    `CircuitID: ${s.circuit_id||''}`,
    `IP Address: ${s.ip||''}`,
    `MAC Address: ${s.mac||''}`,
    `Username: ${s.username||''}`,
    `Created: ${s.created||''}`,
    `Трафик (${new Date(t.ts).toLocaleTimeString()}):`,
    `  Input:  ${fmtBytes(t.bytes_in)}${t.pkts_in != null ? ` (${t.pkts_in.toLocaleString()} пакетов)` : ''}`,
    `  Output: ${fmtBytes(t.bytes_out)}${t.pkts_out != null ? ` (${t.pkts_out.toLocaleString()} пакетов)` : ''}`,
  ];
  const row = document.getElementById('bras-speed-row');
  if (row && !row.classList.contains('h')) {
    lines.push(`Скорость (${txt('tr-speed-interval').replace('Интервал: ','')}):`,
      `  Input:  ${txt('tr-speed-in')} (${txt('tr-speed-in-pkt')})`,
      `  Output: ${txt('tr-speed-out')} (${txt('tr-speed-out-pkt')})`);
  }
  cpText(lines.join('\n'));
}

// Copy deep link to the current diagnostics (?module=diag&olt=..&onu=.. | &port=..)
function diagShare() {
  const olt = (S.diagOlt || gv('d-olt') || '').trim();
  const raw = (gv('d-onu') || '').trim();
  if(!olt) { toast('Выберите OLT', 'warn'); return; }
  if(!raw) { toast('Укажите ONU или порт', 'warn'); return; }
  const link = _diagLink(olt, raw);
  if(!link) { toast('Не разобрать ONU/порт', 'warn'); return; }
  cpText(link);
}
function _diagLink(olt, onuOrPort) {
  const raw = (onuOrPort || '').trim(), onu = _normOnu(raw);
  const p = new URLSearchParams({module: 'diag', olt});
  if(/^gpon-onu_\d+\/\d+\/\d+:\d+$/.test(onu)) p.set('onu', onu.replace('gpon-onu_', ''));
  else if(_parsePort(raw)) p.set('port', _parsePort(raw));
  else return '';
  return `${location.origin}${location.pathname}?${p.toString()}`;
}

function openDiagFromBras(session = S.selSess) {
  if (!session) return;
  const olt = session.parsed_olt, onu = _normOnu(session.parsed_onu);
  if (!olt || !/^gpon-onu_\d+\/\d+\/\d+:\d+$/.test(onu)) {
    toast(`Не разобрать Circuit ID: ${session.circuit_id || 'пусто'}`, 'err');
    return;
  }
  const known = _findKnownOlt(olt);
  if(!known){ toast(`OLT "${olt}" не в настройках — добавьте алиас`,'err'); return; }
  nav('diag', document.querySelector('.ni[onclick*="diag"]'));
  // Set both the hidden select AND the visible search input
  document.getElementById('d-olt').value = known.name;   // canonical name from settings
  gv2('d-olt-search', known.name);
  gv2('d-onu', onu);
  return diagRun();
}

// ════════════════════════════════════
// DIAGNOSTICS
// ════════════════════════════════════

// ── input normalization: "1/1/1:1" → gpon-onu_1/1/1:1, "1/1/1" → port ──
function _normOnu(v) {
  v = (v || '').trim();
  if (/^\d+\/\d+:\d+$/.test(v)) v = '1/' + v;           // 1/1:1 → 1/1/1:1 (shelf is always 1)
  return /^\d+\/\d+\/\d+:\d+$/.test(v) ? 'gpon-onu_' + v : v;
}
function _parsePort(v) {            // "1/1" | "1/1/1" | "gpon-olt_1/1/1" | "gpon-onu_1/1/1:5" | "1/1:5" → "1/1/1" | null
  const m = (v || '').trim().match(/^(?:gpon-o(?:lt|nu)_)?(\d+\/\d+(?:\/\d+)?)(?::\d+)?$/);
  if (!m) return null;
  return m[1].split('/').length === 2 ? '1/' + m[1] : m[1];
}
// Поля порта в переносе: "1/1" → "gpon-olt_1/1/1"; нераспознанное не меняется.
function _normPortField(id) {
  const v = gv(id).trim(), p = _parsePort(v);
  if (p && p.split('/').length === 3) gv2(id, 'gpon-olt_' + p);
  return gv(id).trim();
}
document.addEventListener('change', e => {
  if (e.target.id === 'cp-s-port' || e.target.id === 'cp-d-port') _normPortField(e.target.id);
});
// ONU address used only to derive the PORT for port-level actions (works without ONU diag)
function _portAddr() {               // port is taken straight from the search-block field
  const v = _normOnu(gv('d-onu'));
  if (/^gpon-onu_\d+\/\d+\/\d+:\d+$/.test(v)) return v;       // ONU typed → its port
  const p = _parsePort(v);
  return p ? `gpon-onu_${p}:1` : (S.diagOnu || '');             // port typed → port
}
function _portOlt() { return gv('d-olt') || S.diagOlt || ''; }
// Port mode: wipe everything the ONU tab still shows from the previous ONU diagnostics
function _onuTabReset() {
  ['d-smart-card','d-sig-card','d-sig-hist-card','d-mac-card','d-eth-card','d-act-card','d-edit-cfg-card',
   'd-onu-stats-card','d-info-card','d-hist-card'].forEach(id => document.getElementById(id)?.classList.add('h'));
  ['d-info-grid','d-sigs','d-sig-hist-body','d-mac-tbody','d-eth-content','d-hist-tbody','d-smart-body',
   'd-onu-stats-content'].forEach(id => { const e = document.getElementById(id); if(e) e.innerHTML = ''; });
  termClear('d-term-onu');
  S.diagMacs = []; S.diagInfoData = {}; S.diagSigData = {};
}
// "olt|1/2/3" of the port shown in the PORT tab cards (for ONU ↔ PORT navigation)
function _portKeyNow() {
  const m = (_portAddr() || '').match(/gpon-onu_(\d+\/\d+\/\d+):\d+/);
  return m ? `${_portOlt()}|${m[1]}` : '';
}
function _isZteOlt(olt) {
  const known = olt && _findKnownOlt(olt);
  return !!known && ['zte','zte_c620'].includes(known.vendor || 'zte');
}

function _resetPortState() {
  PORT.request++;
  PORT.key = '';
  PORT.states = [];
  PORT.filtered = [];
  hide('d-port-state-card');
  document.getElementById('d-port-state-tbody').innerHTML = '';
}

function _portSync() {                           // keep PORT tab input/label in sync
  const m = _portAddr().match(/gpon-onu_(\d+\/\d+\/\d+):\d+/);
  const lbl = document.getElementById('d-port-label');
  if (lbl) lbl.textContent = m ? `gpon-olt_${m[1]}` : '';
  const btn = document.getElementById('d-port-admin');
  const olt = gv('d-olt');
  const port = _parsePort(gv('d-onu'));
  const key = port && _isZteOlt(olt) ? `${olt}|${port}` : '';
  if(PORT.key && PORT.key !== (port && olt ? olt + '|' + port : '')) {
    _resetPortState();
  }
  if(btn.dataset.key !== key) {
    btn.dataset.key = key;
    btn.disabled = false;
    btn.classList.toggle('h', !key);
    btn.style.color = '';
    btn.title = 'Обновить административное состояние порта по SNMP';
    btn.textContent = '↻ Проверить статус порта';
  }
}

function _adminLabel(status) {
  return status === 1 ? 'no shutdown' : status === 2 ? 'shutdown' : 'нет данных';
}

let _portAdminRequest = 0;
async function diagPortAdmin(opts) {
  _portSync();
  const btn = document.getElementById('d-port-admin');
  const key = btn.dataset.key;
  if(!key || btn.disabled) return;
  const seq = ++_portAdminRequest;
  const current = () => seq === _portAdminRequest && key === btn.dataset.key && key === _portKeyNow();
  btn.disabled = true;
  btn.style.color = '';
  btn.textContent = 'Статус порта…';
  btn.title = 'IF-MIB · ifAdminStatus';
  try {
    const d = await POST('/diag/snmp/port_admin',
      _withNoCache('d-port-nocache', {olt:gv('d-olt'), olt_port:'gpon-olt_' + _parsePort(gv('d-onu'))}, !!opts?.noCache));
    if(!current()) return;
    if(d.supported === false) { hide('d-port-admin'); return; }
    const status = d.if_admin_status;
    btn.textContent = '↻ Порт · ' + _adminLabel(status);
    btn.style.color = status === 1 ? 'var(--ok)' : status === 2 ? 'var(--err)' : 'var(--warn)';
    btn.title = d.ifindex ? `Обновить ifAdminStatus.${d.ifindex} · административное состояние порта`
                          : 'Не найден ifIndex порта. Нажмите для повторной проверки';
  } catch(e) {
    if(!current()) return;
    btn.textContent = '↻ Порт · нет данных';
    btn.style.color = 'var(--warn)';
    btn.title = e.message || 'Ошибка SNMP';
  } finally {
    if(seq === _portAdminRequest) btn.disabled = false;
  }
}

async function diagQuickPort(portArg, what) {   // deep-link: state | signals | stats
  const port = _parsePort(portArg);
  if (!port) { toast('Укажите порт: 1/1/1', 'warn'); return; }
  S.diagOlt = gv('d-olt'); S.diagOnu = null;
  _onuTabReset();
  gv2('d-onu', port);
  diagTab('port', document.getElementById('dtab-port'));
  if (what === 'signals')    await diagPortSignals();
  else if (what === 'stats') await diagPortInterface();
  else                       await diagPortState();
}

async function diagQuickOlt(what) {   // what: state | signals
  const olt = gv('d-olt');
  if (!olt) { toast('Выберите OLT', 'warn'); return; }
  S.diagOlt = olt;
  if (what === 'signals') await diagOltSignals();
  else                    await diagOltStateAll();
}

function diagTab(id, el, opts) {
  document.querySelectorAll('.diag-sub').forEach(s => s.classList.add('h'));
  document.querySelectorAll('#diag-tabs .stab').forEach(t => t.classList.remove('act'));
  document.getElementById('dsub-' + id).classList.remove('h');
  el.classList.add('act');
  // When switching to PORT tab, copy olt_port label
  if (id === 'port' && !opts?.skipAdmin) diagPortAdmin(opts);
  if (id === 'olt') _syncOltTools();
}

async function diagRun() {
  const olt=gv('d-olt'), onu=_normOnu(gv('d-onu'));
  if(!olt||!onu){toast('Укажите OLT и ONU или порт','warn');return;}
  // Port instead of ONU (1/5/3 or gpon-olt_1/5/3): PORT/OLT/SNMP tabs work, ONU tab does not
  if(/^(?:gpon-olt_)?\d+\/\d+(?:\/\d+)?$/.test(onu)) {
    const port = _parsePort(onu);
    S.diagOlt = olt; S.diagOnu = null;
    _onuTabReset();
    _portSync();
    termClear('d-term'); termPrint('d-term', `📡 Режим порта: ${olt} / gpon-olt_${port}\nВкладка ONU недоступна — укажите ONU для диагностики.`);
    ['d-port-sigs-card','d-port-state-card','d-port-stats-card'].forEach(id => document.getElementById(id)?.classList.add('h'));
    const noCache = _isNoCache('d-port-nocache') || _isNoCache('d-onu-nocache');
    diagTab('port', document.getElementById('dtab-port'), noCache ? {noCache: true} : undefined);
    await diagPortState(noCache ? {noCache: true} : undefined);
    return;
  }
  gv2('d-onu', onu);
  S.diagOlt=olt; S.diagOnu=onu; S.diagMacs=[]; S.diagInfoData={}; S.diagSigData={};
  ++_diagHistoryRequest;
  hide('d-sig-hist-card');
  hide('d-smart-card');
  // Same port as the one already loaded in the PORT tab (ONU opened from the port list):
  // keep its cards and filters, otherwise they would be empty when switching back
  const _samePort = !!S.portKey && S.portKey === _portKeyNow();
  if(!_samePort) {
    const _pf = document.getElementById('d-port-filter');
    if(_pf) _pf.value = 'all';
    const _sf = document.getElementById('d-port-sigs-filter');
    if(_sf) _sf.checked = false;
    ['d-port-sigs-card','d-port-state-card','d-port-stats-card'].forEach(id => {
      document.getElementById(id)?.classList.add('h');
    });
    S.portKey = '';
  }
  ['d-olt-sigs-card','d-olt-state-card'].forEach(id => {
    document.getElementById(id)?.classList.add('h');
  });
  setBtnLoad('btn-diag',true,'🔍 Диагностика');
  termClear('d-term'); termPrint('d-term',`🔍 ${olt} / ${onu}...`);
  // Switch to ONU tab
  diagTab('onu', document.getElementById('dtab-onu'));
  try {
    const d = await POST('/diag/onu', _withNoCache('d-onu-nocache', {olt,onu_addr:onu}));
    if(olt !== gv('d-olt') || onu !== _normOnu(gv('d-onu'))) return;
    renderDiag(d);
    S.onuResult = {olt, onu};
    diagLoadSignalHistory();
    // Update port tab label
    const m = onu.match(/gpon-onu_(\d+\/\d+\/\d+):\d+/);
    if (m) _portSync();
  } catch(e) {
    termPrint('d-term','❌ '+e.message,'te');
    toast('Ошибка: '+e.message,'err');
  } finally { setBtnLoad('btn-diag',false,'🔍 Диагностика'); }
}

function renderDiag(d) {
  // INFO — ordered fields first, rest after
  S.diagInfoData = d.info||{};
  const grid = document.getElementById('d-info-grid');
  const SHOW_FIELDS = [
    'Type', 'Serial number', 'State', 'Admin state', 'Phase state',
    'Config state', 'Description', 'ONU Status', 'Line Profile',
    'Service Profile', 'ONU Distance', 'Online Duration', 'Name', 'ONU interface'
  ];
  const info = d.info||{};
  const rows = [];
  for(const f of SHOW_FIELDS){
    if(info[f] !== undefined) rows.push([f, info[f]]);
  }
  grid.innerHTML = rows.map(([k,v])=>`<div class="dk">${E(k)}</div><div class="dv">${E(v)}</div>`).join('');
  show('d-info-card', rows.length > 0);
  _renderSmartDiag(d);
  // Show ONU status badge in Detail-info header
  if(d.onu_status) {
    const statusColor = d.onu_status === 'working' ? 'var(--ok)' : 'var(--err)';
    const extra = d.last_change ? ` <span style="font-size:9px;color:var(--txt3)">${E(d.last_change)}</span>` : '';
    const badge = `<span style="color:${statusColor};font-size:10px;margin-left:6px">● ${E(d.onu_status)}${extra}</span>`;
    const ct = document.querySelector('#d-info-card .ct');
    if(ct) {
      // Remove old badge if any
      ct.querySelectorAll('.onu-status-badge').forEach(el => el.remove());
      const span = document.createElement('span');
      span.className = 'onu-status-badge';
      span.innerHTML = badge;
      // Insert after title text, before buttons
      ct.insertBefore(span, ct.querySelector('button'));
    }
  }

  // HISTORY
  const hist = d.history||[];
  const htbody = document.getElementById('d-hist-tbody');
  if(hist.length){
    htbody.innerHTML=hist.map((h,i)=>`<tr>
      <td>${i+1}</td><td class="mono" style="font-size:10px">${E(h.AuthpassTime)}</td>
      <td class="mono" style="font-size:10px">${E(h.OfflineTime)}</td>
      <td>${E(h.Cause||'')}</td></tr>`).join('');
    show('d-hist-card');
  } else { hide('d-hist-card'); }

  // SIGNALS
  S.diagSigData = d.signals||{};
  renderSigs('d-sigs', d.signals||{});
  show('d-sig-card', Object.keys(d.signals||{}).length > 0);

  // MACs
  S.diagMacs = (d.macs||[]).map(m=>m.mac);
  S.diagLastStatus = d.onu_status || '';
  if(d.mass_dying_gasp){
    const pc = d.port_causes;
    toast(`⚡ Массовый DyingGasp на порту: ${pc.causes.DyingGasp} из ${pc.total} ONU — вероятно, нет питания`, 'err', 12000);
  }
  S.diagEthData = d.eth_ifaces || [];
  const mtbody = document.getElementById('d-mac-tbody');
  const isWorking = (d.onu_status||'').toLowerCase() === 'working';
  if(d.macs?.length){
    mtbody.innerHTML=d.macs.map(m=>{
      const isNag = (m.vendor||'').toUpperCase().includes('NAGTECH');
      return `<tr>
      <td class="mono">${E(m.mac)}</td>
      <td>${E(m.vlan)}</td>
      <td style="color:var(--txt3)">${E(m.vendor)}</td>
      <td style="display:flex;gap:3px">
        <button class="btn bg bic bsm" onclick="cpText('${EA(m.mac)}')" title="Копировать">📋</button>
        <button class="btn bg bic bsm" title="BRAS" onclick="
          nav('bras',document.querySelector('.ni[onclick*=bras]'));
          document.getElementById('bq').value='${E(m.mac)}';brasSearch()
        ">🌐</button>
        ${isNag ? `<button class="btn bg bic bsm" title="Открыть в мониторинге" onclick="openNagtechMac('${EA(m.mac)}')">🖥</button>` : ''}
      </td></tr>`;
    }).join('');
    show('d-mac-card');
  } else if(isWorking) {
    mtbody.innerHTML = `<tr><td colspan="4" style="color:var(--txt3);text-align:center;padding:10px;font-size:11px">
      Нет MAC-адресов — ONU онлайн, возможно ещё не получила адрес
      <button class="btn bg bsm" style="margin-left:8px" onclick="refreshCard('mac')">🔄 Обновить</button>
    </td></tr>`;
    show('d-mac-card');
  } else { hide('d-mac-card'); }

  // ETH — collapsible per-port
  const eth = d.eth_ifaces||[];
  if(eth.length){
    const ethEl = document.getElementById('d-eth-content');
    ethEl.innerHTML = eth.map((iface, i) => {
      // Summary line: Interface name + Operate status + Speed status
      const name = iface.Interface || `eth_0/${i+1}`;
      const opStatus = iface['Operate status'] || iface['operate status'] || '—';
      const speed    = iface['Speed status']   || iface['speed status']   || '';
      const isUp     = opStatus.toLowerCase() === 'enable' ||
                       opStatus.toLowerCase().includes('up');
      const opColor  = isUp ? 'var(--ok)' : 'var(--err)';
      const rowBg    = isUp ? 'var(--ok-dim, rgba(34,197,94,.08))' : 'var(--s2)';
      const details  = Object.entries(iface)
        .filter(([k]) => k !== 'Interface')
        .map(([k,v]) => `<div class="dg" style="margin-bottom:2px">
          <div class="dk" style="width:160px">${E(k)}</div>
          <div class="dv">${E(v)}</div></div>`)
        .join('');
      return `<div style="background:${rowBg};border-radius:6px;margin-bottom:5px;overflow:hidden">
        <!-- Summary row — click to expand -->
        <div style="display:flex;align-items:center;gap:10px;padding:7px 10px;cursor:pointer;font-size:11.5px"
          onclick="this.nextElementSibling.classList.toggle('h')">
          <span style="color:var(--acc);font-weight:500">${E(name)}</span>
          <span style="color:${opColor}">${E(opStatus)}</span>
          ${speed ? `<span style="color:var(--txt3);font-size:10.5px">${E(speed)}</span>` : ''}
          <span style="margin-left:auto;color:var(--txt3);font-size:10px">▼ подробнее</span>
        </div>
        <!-- Detail rows — hidden by default -->
        <div class="h" style="padding:0 10px 8px;font-size:11px">${details}</div>
      </div>`;
    }).join('');
    const isWorking1 = (d.onu_status||'').toLowerCase() === 'working';
    if(isWorking1) show('d-eth-card'); else hide('d-eth-card');
  } else { hide('d-eth-card'); }

  show('d-act-card');

  // Terminal
  termClear('d-term');
  if(d.raw_detail) termPrint('d-term', d.raw_detail);
  if(d.raw_signal) termPrint('d-term', '\n--- signal ---\n' + d.raw_signal);
}

// renderSigs — delegates to full implementation below (with attenuation)

// ─── Per-card refresh ─────────────────────────────────────────────────────────
// Each card can be refreshed independently without re-fetching everything.

const _CARD_BTN = {
  signal: 'btn-refresh-sig',
  mac:    'btn-refresh-mac',
  eth:    'btn-refresh-eth',
  info:   'btn-refresh-info',
  hist:   'btn-refresh-hist',
};

async function refreshCard(type) {
  if(!S.diagOlt || !S.diagOnu) { toast('Сначала выполните диагностику','warn'); return; }
  const btnId = _CARD_BTN[type];
  setBtnLoad(btnId, true, '🔄');
  try {
    const body = _withNoCache('d-onu-nocache', {olt: S.diagOlt, onu_addr: S.diagOnu});

    if (type === 'signal') {
      const d = await POST('/diag/card/signal', body);
      if(body.olt !== S.diagOlt || body.onu_addr !== S.diagOnu) return;
      S.diagSigData = d.signals || {};
      _renderSigsFull('d-sigs', S.diagSigData);
      show('d-sig-card', Object.keys(S.diagSigData).length > 0);
      termClear('d-term');
      if(d.raw_signal) termPrint('d-term', d.raw_signal);
    }

    else if (type === 'mac') {
      const d = await POST('/diag/card/mac', body);
      if(body.olt !== S.diagOlt || body.onu_addr !== S.diagOnu) return;
      S.diagMacs = (d.macs||[]).map(m=>m.mac);
      const tbody = document.getElementById('d-mac-tbody');
      if(d.macs?.length) {
        tbody.innerHTML = d.macs.map(m=>{
          const isNagtech = (m.vendor||'').toUpperCase().includes('NAGTECH');
          const mac = E(m.mac);
          return `<tr>
            <td class="mono mac-cell"
              data-mac="${mac}"
              data-vendor="${E(m.vendor)}"
              style="cursor:pointer;user-select:none"
              title="${isNagtech ? 'Dbl — открыть в мониторинге / копировать' : 'Dbl — копировать'}"
              data-dblclick="mac">${mac}</td>
            <td>${E(m.vlan)}</td>
            <td style="color:var(--txt3)">${E(m.vendor)}</td>
            <td style="display:flex;gap:3px">
              <button class="btn bg bic bsm" onclick="cpText('${EA(mac)}')">📋</button>
              <button class="btn bg bic bsm" title="BRAS" onclick="brasGoMac('${EA(mac)}')">🌐</button>
              ${isNagtech ? `<button class="btn bg bic bsm" title="Открыть в мониторинге" onclick="macNavBtn(this)">🖥</button>` : ''}
            </td>
          </tr>`;
        }).join('');
        show('d-mac-card');
      } else {
        tbody.innerHTML = `<tr><td colspan="4" style="text-align:center;color:var(--txt3)">Нет MAC-адресов</td></tr>`;
      }
    }

    else if (type === 'eth') {
      const d = await POST('/diag/card/eth', body);
      if(body.olt !== S.diagOlt || body.onu_addr !== S.diagOnu) return;
      const eth = d.eth_ifaces || [];
      const ethEl = document.getElementById('d-eth-content');
      if(eth.length) {
        ethEl.innerHTML = eth.map((iface, i) => {
          const name     = iface.Interface || `eth_0/${i+1}`;
          const opStatus = iface['Operate status'] || iface['operate status'] || '—';
          const speed    = iface['Speed status']   || iface['speed status']   || '';
          const isUp     = opStatus.toLowerCase() === 'enable' ||
                           opStatus.toLowerCase().includes('up');
          const opColor  = isUp ? 'var(--ok)' : 'var(--err)';
          const rowBg    = isUp ? 'var(--ok-dim, rgba(34,197,94,.08))' : 'var(--s2)';
          const details  = Object.entries(iface)
            .filter(([k]) => k !== 'Interface')
            .map(([k,v]) => `<div class="dg" style="margin-bottom:2px">
              <div class="dk" style="width:160px">${E(k)}</div>
              <div class="dv">${E(v)}</div></div>`)
            .join('');
          return `<div style="background:${rowBg};border-radius:6px;margin-bottom:5px;overflow:hidden">
            <div style="display:flex;align-items:center;gap:10px;padding:7px 10px;cursor:pointer;font-size:11.5px"
              onclick="this.nextElementSibling.classList.toggle('h')">
              <span style="color:var(--acc);font-weight:500">${E(name)}</span>
              <span style="color:${opColor}">${E(opStatus)}</span>
              ${speed ? `<span style="color:var(--txt3);font-size:10.5px">${E(speed)}</span>` : ''}
              <span style="margin-left:auto;color:var(--txt3);font-size:10px">▼ подробнее</span>
            </div>
            <div class="h" style="padding:0 10px 8px;font-size:11px">${details}</div>
          </div>`;
        }).join('');
        // onu_status only present on initial diag, not on card refresh — keep card visible if no status
        if(d.onu_status !== undefined) {
          if((d.onu_status||'').toLowerCase() === 'working') show('d-eth-card'); else hide('d-eth-card');
        } else {
          show('d-eth-card');
        }
      } else {
        ethEl.innerHTML = '<div style="color:var(--txt3);font-size:11px">Нет данных</div>';
      }
    }

    else if (type === 'info') {
      const d = await POST('/diag/card/info', body);
      if(body.olt !== S.diagOlt || body.onu_addr !== S.diagOnu) return;
      S.diagInfoData = d.info || {};
      const SHOW_FIELDS = [
        'Type', 'Serial number', 'State', 'Admin state', 'Phase state',
        'Config state', 'Description', 'ONU Status', 'Line Profile',
        'Service Profile', 'ONU Distance', 'Online Duration', 'Name', 'ONU interface'
      ];
      const info = S.diagInfoData;
      const rows = [];
      for(const f of SHOW_FIELDS){ if(info[f] !== undefined) rows.push([f, info[f]]); }
      document.getElementById('d-info-grid').innerHTML =
        rows.map(([k,v])=>`<div class="dk">${E(k)}</div><div class="dv">${E(v)}</div>`).join('');
      show('d-info-card', rows.length > 0);
  // Show ONU status badge in Detail-info header
  if(d.onu_status) {
    const statusColor = d.onu_status === 'working' ? 'var(--ok)' : 'var(--err)';
    const extra = d.last_change ? ` <span style="font-size:9px;color:var(--txt3)">${E(d.last_change)}</span>` : '';
    const badge = `<span style="color:${statusColor};font-size:10px;margin-left:6px">● ${E(d.onu_status)}${extra}</span>`;
    const ct = document.querySelector('#d-info-card .ct');
    if(ct) {
      // Remove old badge if any
      ct.querySelectorAll('.onu-status-badge').forEach(el => el.remove());
      const span = document.createElement('span');
      span.className = 'onu-status-badge';
      span.innerHTML = badge;
      // Insert after title text, before buttons
      ct.insertBefore(span, ct.querySelector('button'));
    }
  }

      // Render history
      const hist = d.history || [];
      const htbody = document.getElementById('d-hist-tbody');
      if(hist.length) {
        htbody.innerHTML = hist.map((h,i)=>`<tr>
          <td>${i+1}</td>
          <td class="mono" style="font-size:10px">${E(h.AuthpassTime)}</td>
          <td class="mono" style="font-size:10px">${E(h.OfflineTime)}</td>
          <td>${E(h.Cause||'')}</td>
        </tr>`).join('');
        show('d-hist-card');
      } else {
        htbody.innerHTML = '';
        hide('d-hist-card');
      }

      termClear('d-term');
      if(d.raw_detail) termPrint('d-term', d.raw_detail);
    }

    toast('Обновлено', 'ok');
  } catch(e) {
    toast('Ошибка: ' + e.message, 'err');
  } finally {
    setBtnLoad(btnId, false, '🔄');
  }
}

function renderSigs(containerId, sigs) {
  _renderSigsFull(containerId, sigs);
}


// Attenuation threshold for the port signals card (number box with ↑↓ arrows)
function _sigThr() {
  const el = document.getElementById('d-port-sigs-thr');
  if(el && !el.dataset.touched) el.value = (typeof ATTEN_ERR === 'number' ? ATTEN_ERR : 31);
  const v = parseFloat(el?.value);
  return isNaN(v) ? 31 : v;
}

async function cpPortSigsAddr() {
  const filterOn = document.getElementById('d-port-sigs-filter')?.checked;
  const entries = (S.portSigsData || []).filter(e => {
    if(!filterOn) return true;
    return !isNaN(parseFloat(e.atten_dn)) && parseFloat(e.atten_dn) > _sigThr();
  });
  if(!entries.length) { toast('Нет данных','warn'); return; }
  const sns = entries.map(e => e.sn).filter(Boolean);
  let addrMap = {};
  if(sns.length) {
    try { addrMap = await POST('/address/lookup', {sns}) || {}; } catch(e) {}
  }
  const lines = entries.map(e => {
    const info = addrMap[e.sn] || {};
    const login = info.login || '';
    const addr  = info.address || '';
    return [e.onu_iface||e.onu, login, e.onu_rx+' dBm', e.olt_tx+' dBm',
            e.atten_dn+' dB', addr].join('\t').replace(/\t+$/, '');
  });
  cpText(lines.join('\n'));
  toast('Скопировано с логинами ' + lines.length + ' строк', 'ok');
}

async function cpPortSigsIfaceRx() {
  const filterOn = document.getElementById('d-port-sigs-filter')?.checked;
  const hideNA   = document.getElementById('d-port-sigs-hide-na')?.checked;
  const entries  = (S.portSigsData || []).filter(e => {
    if(hideNA && e.onu_rx == null) return false;
    if(filterOn) return !isNaN(parseFloat(e.atten_dn)) && parseFloat(e.atten_dn) > _sigThr();
    return true;
  });
  if(!entries.length) { toast('Нет данных','warn'); return; }
  const sns = entries.map(e => e.sn).filter(Boolean);
  let addrMap = {};
  if(sns.length) {
    try { addrMap = await POST('/address/lookup', {sns}) || {}; } catch(e) {}
  }
  const lines = entries.map(e => {
    const rx   = e.onu_rx != null ? `${e.onu_rx} dBm` : 'n/a';
    const addr = (addrMap[e.sn] || {}).address || '';
    return `${e.onu_iface||e.onu} ${rx}${addr ? ' ' + addr : ''}`;
  });
  cpText(lines.join('\n'));
  toast('Скопировано ' + lines.length + ' строк', 'ok');
}

async function cpPortSigsLoginsOnly() {
  const filterOn = document.getElementById("d-port-sigs-filter")?.checked;
  const entries = (S.portSigsData || []).filter(e => {
    if(!filterOn) return true;
    return !isNaN(parseFloat(e.atten_dn)) && parseFloat(e.atten_dn) > _sigThr();
  });
  if(!entries.length) { toast("Нет данных","warn"); return; }
  const sns = entries.map(e => e.sn).filter(Boolean);
  let addrMap = {};
  if(sns.length) {
    try { addrMap = await POST("/address/lookup", {sns}) || {}; } catch(e) {}
  }
  const logins = entries
    .map(e => (addrMap[e.sn] || {}).login || "")
    .filter(Boolean);
  if(!logins.length) { toast("Логины не найдены","warn"); return; }
  cpText(logins.join("\n"));
  toast("Скопировано логинов: " + logins.length, "ok");
}

async function cpPortStateLogins() {
  const states = PORT.filtered || PORT.states || [];
  if(!states.length) { toast('Нет данных','warn'); return; }
  const sns = states.map(s => s.sn).filter(Boolean);
  let addrMap = {};
  if(sns.length) {
    try { addrMap = await POST('/address/lookup', {sns}) || {}; } catch(e) {}
  }
  const lines = states.map(s => {
    const info  = addrMap[s.sn] || {};
    const login = info.login || '';
    const addr  = info.address || '';
    return [s.idx, s.sn, s.phase, login, addr].join('\t').replace(/\t+$/, '');
  });
  cpText(lines.join('\n'));
  toast('Скопировано с логинами ' + lines.length + ' строк', 'ok');
}

async function cpPortStateLoginsOnly() {
  const states = PORT.filtered || PORT.states || [];
  if(!states.length) { toast('Нет данных','warn'); return; }
  const sns = states.map(s => s.sn).filter(Boolean);
  let addrMap = {};
  if(sns.length) {
    try { addrMap = await POST('/address/lookup', {sns}) || {}; } catch(e) {}
  }
  const logins = states
    .map(s => (addrMap[s.sn] || {}).login || '')
    .filter(Boolean);
  if(!logins.length) { toast('Логины не найдены','warn'); return; }
  cpText(logins.join('\n'));
  toast('Скопировано логинов: ' + logins.length, 'ok');
}

async function cpPortSigs() {
  const filterOn = document.getElementById('d-port-sigs-filter')?.checked;
  const entries = (S.portSigsData || []).filter(e => {
    if(!filterOn) return true;
    return !isNaN(parseFloat(e.atten_dn)) && parseFloat(e.atten_dn) > _sigThr();
  });
  if(!entries.length) { toast('Нет данных','warn'); return; }
  const lines = entries.map(e =>
    [e.onu_iface||e.onu, e.onu_rx+' dBm', e.olt_tx+' dBm', e.atten_dn+' dB'].join('\t')
  );
  cpText(lines.join('\n'));
  toast('Скопировано ' + lines.length + ' строк', 'ok');
}

function renderPortSigsTable() {
  const tbody = document.getElementById('d-port-sigs-tbody');
  if(!tbody) return;
  const filterEl  = document.getElementById('d-port-sigs-filter');
  const hideNaEl  = document.getElementById('d-port-sigs-hide-na');
  const filterOn  = filterEl?.checked;
  const hideNa    = hideNaEl?.checked;
  const entries   = (S.portSigsData || []).filter(e => {
    const att = parseFloat(e.atten_dn);
    const hasSignal = !isNaN(att);
    if(hideNa && !hasSignal) return false;
    if(filterOn && (!hasSignal || att <= _sigThr())) return false;
    return true;
  });

  if(!entries.length) {
    tbody.innerHTML = `<tr><td colspan="6" style="color:var(--txt3);text-align:center;padding:12px">
      ${filterOn ? `Нет ONU с затуханием > ${_sigThr()} dB` : hideNa ? 'Нет онлайн ONU' : 'Нет данных'}</td></tr>`;
    return;
  }

  const olt = S.portSigsOlt;
  tbody.innerHTML = entries.map(e => {
    const rx   = parseFloat(e.onu_rx ?? e.rx);
    const tx   = parseFloat(e.olt_tx);
    const att  = parseFloat(e.atten_dn);
    const rxCls  = !isNaN(rx) ? (rx >= -25 ? 'sg' : rx >= -28 ? 'sw' : 'sr') : '';
    const attCls = !isNaN(att) ? (att <= 25 ? 'sg' : att <= _sigThr() ? 'sw' : 'sr') : '';
    const bar = !isNaN(att)
      ? `<div class="sig-bar" style="width:60px"><div class="sig-fill" style="width:${Math.max(0,Math.min(100,(att/40)*100))}%;background:${att<=25?'var(--ok)':att<=31?'var(--warn)':'var(--err)'}"></div></div>`
      : '';
    const iface = _normOnu(e.onu_iface || String(e.onu || ''));
    const valid = olt && /^gpon-onu_\d+\/\d+\/\d+:\d+$/.test(iface);
    const label = valid
      ? `<button type="button" class="port-onu-link" onclick="sigOpenDiag('${EA(olt)}','${EA(iface)}',false)" title="Диагностика ONU">${E(iface)}</button>`
      : E(iface);
    const history = valid
      ? `<button type="button" class="btn bg bsm" onclick="sigMonOpenHistory('${EA(olt)}','${EA(iface)}','d-port-hist')" aria-label="История сигналов ${E(iface)}">📈 История</button>`
      : '';
    return `<tr>
      <td class="mono" style="font-size:10px">${label}</td>
      <td class="${rxCls}" style="font-weight:500">${E(e.onu_rx ?? e.rx ?? 'n/a')} dBm</td>
      <td style="color:var(--txt3)">${E(e.olt_tx ?? 'n/a')} dBm</td>
      <td class="${attCls}" style="font-weight:500">${E(e.atten_dn ?? 'n/a')} dB</td>
      <td>${bar}</td><td>${history}</td>
    </tr>`;
  }).join('');
}

function renderDbmTable(tbodyId, entries, dbmKey='rx') {
  const tbody = document.getElementById(tbodyId);
  if(!tbody) return;
  tbody.innerHTML = entries.map(e => {
    const val = e[dbmKey];
    const num = parseFloat(val);
    const cls = !isNaN(num) ? (num >= -25 ? 'sg' : num >= -28 ? 'sw' : 'sr') : '';
    const bar = !isNaN(num)
      ? `<div class="sig-bar" style="width:80px"><div class="sig-fill" style="width:${Math.max(0,Math.min(100,((num+40)/25)*100))}%;background:${num>=-25?'var(--ok)':num>=-28?'var(--warn)':'var(--err)'}"></div></div>`
      : '';
    return `<tr>
      <td class="mono" style="font-size:10.5px">${E(e.onu||e.iface||'')}</td>
      <td class="${cls}" style="font-weight:500">${E(val)} dBm</td>
      <td>${bar}</td>
    </tr>`;
  }).join('');
}

function diagInfoText() {
  return Object.entries(S.diagInfoData).map(([k,v]) => `${k}: ${v}`).join('\n');
}
function diagSigsText() {
  const s = S.diagSigData;
  const a = _calcAtten(s);
  // Format: upstream on line 1, downstream on line 2
  const up = [
    s.olt_rx !== undefined ? `OLT Rx: ${s.olt_rx} dBm` : '',
    s.onu_tx !== undefined ? `ONU Tx: ${s.onu_tx} dBm` : '',
    a.up_atten !== undefined ? `↑ Затухание: ${a.up_atten} dB` : '',
  ].filter(Boolean).join('  ');
  const dn = [
    s.onu_rx !== undefined ? `ONU Rx: ${s.onu_rx} dBm` : '',
    s.olt_tx !== undefined ? `OLT Tx: ${s.olt_tx} dBm` : '',
    a.dn_atten !== undefined ? `↓ Затухание: ${a.dn_atten} dB` : '',
  ].filter(Boolean).join('  ');
  return [up, dn].filter(Boolean).join('\n');
}

async function diagSearchBras() {
  if(!S.diagMacs.length){ toast('MAC не найден','warn'); return; }
  nav('bras', document.querySelector('.ni[onclick*="bras"]'));
  // If single MAC — search directly; multiple — show picker
  if(S.diagMacs.length === 1) {
    document.getElementById('bq').value = S.diagMacs[0];
    await brasSearch();
  } else {
    _showMacBrasPicker(S.diagMacs);
  }
}

function _showMacBrasPicker(macs) {
  let m = document.getElementById('mac-bras-modal');
  if(m) m.remove();
  m = document.createElement('div');
  m.id = 'mac-bras-modal';
  m.className = 'mbk';
  m.innerHTML = `<div class="modal" style="min-width:300px">
    <div class="mt">Выберите MAC для поиска BRAS</div>
    <div style="display:flex;flex-direction:column;gap:5px;margin-bottom:14px">
      ${macs.map(mac => `<button class="btn bg" onclick="
        nav('bras',document.querySelector('.ni[onclick*=bras]'));
        document.getElementById('bq').value='${EA(mac)}';
        brasSearch();
        document.getElementById('mac-bras-modal').remove()
      ">${E(mac)}</button>`).join('')}
    </div>
    <div class="mf"><button class="btn bg" onclick="document.getElementById('mac-bras-modal').remove()">Отмена</button></div>
  </div>`;
  document.body.appendChild(m);
}

// ── PORT TAB functions ─────────────────────────────────────────────────────

const PORT = { key: '', request: 0, states: [], filtered: [], summary: {}, timeFilter: null };
const OLT_STATE = { olt: '', request: 0, states: [], filtered: [], summary: {} };
const OFFLINE_PHASES = new Set(['LOS','DyingGasp','OffLine','SFi','LoFi','LOSi','RogueDyingGasp']);
// Phases that look "online" but ONU may never fully register
const UNSTABLE_PHASES = new Set(['Logging','SyncMib','ConfiguringME','BISinit','DownloadPhase']);
// All non-working phases combined
const PROBLEM_PHASES = new Set([...OFFLINE_PHASES, ...UNSTABLE_PHASES]);
function _phaseColor(p) {
  if(p === 'working') return 'var(--ok)';
  if(OFFLINE_PHASES.has(p)) return 'var(--err)';
  if(UNSTABLE_PHASES.has(p)) return 'var(--warn)';
  return 'var(--txt2)';
}

async function diagPortState(opts) {
  const key = _portKeyNow(), seq = ++PORT.request;
  const _pf = document.getElementById('d-port-filter');
  if(_pf && !opts?.keepFilters) _pf.value = 'all';
  PORT.timeFilter = null;
  document.getElementById('d-time-filter-wrap')?.classList.add('h');
  if(!_portOlt()||!_portAddr()){ toast('Сначала выполните диагностику','warn'); return; }
  diagTab('port', document.getElementById('dtab-port'), opts);
  const btn = document.querySelector('button[onclick="diagPortState()"]');
  if(btn) { btn._orig = btn.textContent; btn.textContent = '⏳'; btn.disabled = true; }
  try {
    const d = await POST('/diag/port_state',
      _withNoCache('d-port-nocache', {olt:_portOlt(), onu_addr:_portAddr()}, !!opts?.noCache));
    if(key !== _portKeyNow() || seq !== PORT.request) return;
    PORT.key = key;
    PORT.states  = d.states || [];
    PORT.summary = _stateSummary(PORT.states);
    diagPortStateFilter();
    show('d-port-state-card'); S.portKey = _portKeyNow();
    termClear('d-term-port');
    termPrint('d-term-port', _summaryText(PORT.summary));
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { if(btn) { btn.textContent = btn._orig; btn.disabled = false; } }
}

// OLT lookup tolerant to case and '_' vs '-' (OLT_Gubernsky_MKD == olt-gubernsky-mkd), name or alias
function _oltNorm(x) { return (x||'').trim().toLowerCase().replace(/[_\s]+/g,'-'); }
function _findKnownOlt(n) {
  const k = _oltNorm(n);
  return (S.settings?.olts||[]).find(o => _oltNorm(o.name) === k ||
          (o.aliases||[]).some(a => _oltNorm(a) === k));
}

function diagPortStateFilter() {
  const states = _applyFilter(PORT.states, gv('d-port-filter'));
  PORT.filtered = _filterPortTimes(states);
  _renderPortStateTable(PORT.filtered, PORT.states.some(s=>s._time));
  _renderPortStateSummary();
}

function _renderSmartDiag(d) {
  const card = document.getElementById('d-smart-card');
  const body = document.getElementById('d-smart-body');
  if(!card || !body) return;

  const olt    = S.diagOlt || '';
  const onu    = S.diagOnu || '';
  const status = (d.onu_status || '').toLowerCase();
  const info   = d.info || {};
  const macs   = d.macs || [];
  const eth    = d.eth_ifaces || [];

  // Signal — try d.signals first, then S.diagSigData (loaded separately)
  const sig   = d.signals || S.diagSigData || {};
  const rxRaw = sig.rx_dbm ?? sig['ONU Rx'] ?? sig['RX Power'] ?? sig['onu_rx'] ?? '';

  const ok  = v => `<span style="color:var(--ok)">✔ ${v}</span>`;
  const err = v => `<span style="color:var(--err)">✘ ${v}</span>`;
  const warn= v => `<span style="color:var(--warn)">⚠ ${v}</span>`;
  const inf = v => `<span style="color:var(--txt3)">${v}</span>`;

  const lines = [];
  lines.push(`<div style="margin-bottom:6px;font-size:11px;color:var(--txt3)">${E(olt)} / ${E(onu)}</div>`);

  // 1. ONU Status — prefer Phase state from detail-info over onu_status from history
  const phase = (info['Phase state'] || info['State'] || '').toLowerCase();
  const effectiveStatus = phase || status;
  if(!effectiveStatus || effectiveStatus === 'unknown') {
    lines.push(err('Статус ONU неизвестен'));
  } else if(effectiveStatus !== 'working') {
    const displayPhase = info['Phase state'] || info['State'] || d.onu_status || status;
    lines.push(err(`ONU не в сети — ${displayPhase}`));
    body.innerHTML = lines.join('<br>');
    show('d-smart-card');
    return;
  } else {
    lines.push(ok('ONU в сети (working)'));
  }

  // 2. Signal — ONU RX, OLT RX, attenuation
  const oltRxRaw  = sig.olt_rx  ?? sig['OLT Rx']  ?? '';
  const onuTxRaw  = sig.onu_tx  ?? sig['ONU Tx']  ?? '';
  const oltTxRaw  = sig.olt_tx  ?? sig['OLT Tx']  ?? '';
  const rxDbm     = parseFloat(String(rxRaw).replace(/[^0-9.\-]/g, ''));
  const oltRxDbm  = parseFloat(String(oltRxRaw).replace(/[^0-9.\-]/g, ''));
  const onuTxDbm  = parseFloat(String(onuTxRaw).replace(/[^0-9.\-]/g, ''));
  const oltTxDbm  = parseFloat(String(oltTxRaw).replace(/[^0-9.\-]/g, ''));

  const attenDn = (!isNaN(oltTxDbm) && !isNaN(rxDbm) && rxDbm !== 0)
    ? +(oltTxDbm - rxDbm).toFixed(2)
    : parseFloat(String(sig.dn_atten ?? '').replace(/[^0-9.\-]/g, ''));
  const attenUp = (!isNaN(onuTxDbm) && !isNaN(oltRxDbm) && oltRxDbm !== 0)
    ? +(onuTxDbm - oltRxDbm).toFixed(2)
    : parseFloat(String(sig.up_atten ?? '').replace(/[^0-9.\-]/g, ''));

  // ONU RX (downstream)
  if(!isNaN(rxDbm) && rxDbm !== 0) {
    if(rxDbm <= RX_ERR)       lines.push(err(`ONU RX: ${rxDbm} дБм — плохой сигнал`));
    else if(rxDbm <= RX_WARN) lines.push(warn(`ONU RX: ${rxDbm} дБм — слабый сигнал`));
    else                      lines.push(ok(`ONU RX: ${rxDbm} дБм`));
  } else {
    lines.push(inf('ONU RX: нет данных'));
  }

  // OLT RX (upstream) — classify by upstream attenuation (consistent with #d-sig-card)
  // plus critical absolute RX guard, or fallback to RX thresholds when attenuation is unavailable
  if(!isNaN(oltRxDbm) && oltRxDbm !== 0) {
    const oltBad  = (!isNaN(attenUp) && attenUp > ATTEN_ERR)  || oltRxDbm <= RX_ERR;
    const oltWarn = (!isNaN(attenUp) && attenUp > ATTEN_WARN) || (isNaN(attenUp) && oltRxDbm <= RX_WARN);
    if(oltBad)       lines.push(err(`OLT RX: ${oltRxDbm} дБм — плохой сигнал`));
    else if(oltWarn) lines.push(warn(`OLT RX: ${oltRxDbm} дБм — слабый сигнал`));
    else             lines.push(ok(`OLT RX: ${oltRxDbm} дБм`));
  }

  // Downstream attenuation: OLT TX - ONU RX
  if(!isNaN(attenDn)) {
    if(attenDn > ATTEN_ERR)       lines.push(err(`Затухание ↓: ${attenDn} dB — критично`));
    else if(attenDn > ATTEN_WARN) lines.push(warn(`Затухание ↓: ${attenDn} dB — предупреждение`));
    else if(attenDn > 0)          lines.push(ok(`Затухание ↓: ${attenDn} dB`));
  }

  // Upstream attenuation: ONU TX - OLT RX
  if(!isNaN(attenUp)) {
    if(attenUp > ATTEN_ERR)       lines.push(err(`Затухание ↑: ${attenUp} dB — критично`));
    else if(attenUp > ATTEN_WARN) lines.push(warn(`Затухание ↑: ${attenUp} dB — предупреждение`));
    else if(attenUp > 0)          lines.push(ok(`Затухание ↑: ${attenUp} dB`));
  }

  // 3. ETH link — ZTE returns OperStatus field
  const ethUp = eth.filter(e => {
    const operStatus = (e['Operate status'] || e['OperStatus'] || e.oper || e.state || '').toLowerCase();
    const speedStatus = (e['Speed status'] || '').toLowerCase();
    // "enable" + speed = link up; or explicit "up"
    return operStatus === 'enable' || operStatus === 'up' || operStatus.includes('up')
        || (speedStatus && !['auto','unknown','down','disable','--','n/a'].includes(speedStatus));
  });
  if(eth.length === 0) {
    lines.push(inf('ETH интерфейсы: нет данных'));
  } else if(ethUp.length === 0) {
    lines.push(err(`Нет линка ни на одном ETH (${eth.map(e=>e.Interface||e.name||e.iface||'').join(', ')})`));
  } else {
    const ethUpStr = ethUp.map(e => {
      const iface = e.Interface || e.name || e.iface || '';
      const speed = e['Speed status'] || e.Speed || '';
      const changes = parseInt(e['Status changes'] || e.status_changes || '0');
      // Parse speed in Mbps: full-1000 -> 1000, half-10 -> 10, full-100 -> 100
      const speedMbps = parseInt((speed.match(/[\d]+/) || ['0'])[0]);
      let s = speed && speed !== 'auto' ? `${iface} (${speed})` : iface;
      if(speedMbps > 0 && speedMbps < 100) {
        s = `<span style="color:var(--err)">${s} ⚠ низкая скорость!</span>`;
      } else if(speedMbps === 100) {
        s = `<span style="color:var(--warn)">${s}</span>`;
      }
      if(changes > 0) {
        // Parse Online Duration: "8h 38m 14s" or "0h 5m 10s"
        const durStr = info['Online Duration'] || '';
        const dd = parseInt((durStr.match(/(\d+)d/) || [])[1] || 0);
        const dh = parseInt((durStr.match(/(\d+)h/) || [])[1] || 0);
        const dm = parseInt((durStr.match(/(\d+)m/) || [])[1] || 0);
        const ds = parseInt((durStr.match(/(\d+)s/) || [])[1] || 0);
        const onlineMin = dd * 1440 + dh * 60 + dm + ds / 60;
        // First 15 min — startup noise (PPPoE negotiation, IP assignment etc.)
        // After that: > 10/h = problem, > 4/h = suspicious
        const ratePerHour = onlineMin > 15 ? (changes / (onlineMin / 60)) : 0;
        let changeStr = ` ⚡${changes}x`;
        if(onlineMin <= 15) {
          s += changeStr; // startup — no highlight
        } else if(ratePerHour > 10) {
          s += changeStr;
          s = `<span style="color:var(--err)">${s} (${ratePerHour.toFixed(1)}/ч — нестабильный линк)</span>`;
        } else if(ratePerHour > 4) {
          s += changeStr;
          s = `<span style="color:var(--warn)">${s} (${ratePerHour.toFixed(1)}/ч)</span>`;
        } else {
          s += changeStr;
        }
      }
      return s;
    }).join(', ');
    lines.push(ok(`ETH линк: ${ethUpStr}`));
  }

  // 4. MACs
  if(macs.length === 0) {
    lines.push(inf('MAC: нет данных'));
  } else {
    lines.push(ok(`MAC: ${macs.slice(0,3).map(m=>m.mac||m).join(', ')}${macs.length>3?'...':''}`));
  }

  // 5. BRAS — only show if explicitly known
  if(d.bras_sessions !== undefined) {
    if(d.bras_sessions?.length) {
      lines.push(ok('Сессия на BRAS есть'));
    } else if(macs.length > 0 && ethUp.length > 0) {
      lines.push(warn('Нет сессии на BRAS'));
      lines.push(inf('→ На стороне OLT: OK. Возможно проблема с настройками роутера'));
    }
  }

  body.innerHTML = lines.join('<br>');
  show('d-smart-card');
}

function _renderPortStateSummary() {
  const s = PORT.summary, f = PORT.filtered.length, t = s.total;
  const summaryText =
    `Всего:${t} Online:${s.working} LOS:${s.los} DyingGasp:${s.dying} Offline:${s.offline} Disabled:${s.disabled}` +
    (f !== t ? `  (показано: ${f})` : '');
  const summaryEl = document.getElementById('d-port-state-summary');
  if(summaryEl) summaryEl.textContent = summaryText;
  // Copy summary button

  // Update copy button
  const cpBtn = document.getElementById('btn-port-state-copy');
  if(cpBtn) cpBtn.onclick = () => {
    const rows = PORT.filtered.map(s =>
      [s.idx, s.admin, s.omcc, s.phase, s.sn, s._time||'', s._cause||'']
      .join('\t')
    ).join('\n');
    cpText(rows + '\n\n' + summaryText);
    toast('Скопировано','ok');
  };
  const cpAddrBtn = document.getElementById('btn-port-state-copy-addr');
  if(cpAddrBtn) cpAddrBtn.onclick = async () => {
    const sns = PORT.filtered.map(s => s.sn).filter(Boolean);
    let addrMap = {};
    if(sns.length) {
      try { addrMap = await POST('/address/lookup', {sns}) || {}; } catch(e) {}
    }
    const rows = PORT.filtered.map(s => {
      const addr = addrMap[s.sn]?.address || '';
      return [s.idx, s.admin, s.omcc, s.phase, s.sn,
              s._time||'', s._cause||'', addr].join('\t').replace(/\t+$/, '');
    }).join('\n');
    cpText(rows + '\n\n' + summaryText);
    toast('Скопировано с адресами','ok');
  };
  // Lead→address copy: "<onu_lead> <address>" per line
  // lead = last part of idx (1/2/14:1 → 1), address from address book
  const cpLeadBtn = document.getElementById('btn-port-state-copy-lead');
  if(cpLeadBtn) cpLeadBtn.onclick = async () => {
    const sns = PORT.filtered.map(s => s.sn).filter(Boolean);
    let addrMap = {};
    if(sns.length) {
      try { addrMap = await POST('/address/lookup', {sns}) || {}; } catch(e) {}
    }
    const rows = PORT.filtered.map(s => {
      const addr = addrMap[s.sn]?.address || '';
      if(!addr) return null;
      // Format: gpon-onu_1/1/13:6 <address>
      const onuIface = s.idx ? `gpon-onu_${s.idx}` : '';
      return `${onuIface} ${addr}`.trim();
    }).filter(Boolean);
    if(!rows.length) { toast('Нет адресов в справочнике','warn'); return; }
    cpText(rows.join('\n'));
    toast(`Скопировано ${rows.length} адресов`, 'ok');
  };
}

function _renderPortStateTable(states, showTime) {
  const hdr = document.getElementById('d-port-time-hdr');
  if(hdr) hdr.classList.toggle('h', !showTime);
  const _po = _portOlt();
  document.getElementById('d-port-state-tbody').innerHTML = states.map(s => `<tr style="cursor:pointer" title="Перейти в диагностику ONU"
    onclick="regHistOpenDiag('${EA(_po)}','gpon-onu_${EA(s.idx)}')">
    <td onclick="event.stopPropagation()"><input type="checkbox" class="port-onu-cb" data-idx="${E(s.idx)}"></td>
    <td class="mono" style="font-size:10.5px">${E(s.idx)}</td>
    <td>${E(s.admin)}</td><td>${E(s.omcc)}</td>
    <td style="color:${_phaseColor(s.phase)};font-weight:500">${E(s.phase)}</td>
    <td class="mono" style="font-size:10px">${E(s.sn)}</td>
    ${showTime ? `<td class="mono" style="font-size:10px;color:var(--txt3)">${E(s._time||'—')}${s._cause ? ` <span style="color:var(--txt3)">(${E(s._cause)})</span>` : ''}</td>` : ''}
  </tr>`).join('');
  const selAll = document.getElementById('d-port-select-all');
  if(selAll) selAll.checked = false;
}

function portSelectAll(cb) {
  document.querySelectorAll('.port-onu-cb').forEach(c => c.checked = cb.checked);
}

async function portDeleteSelected() {
  const idxList = [...document.querySelectorAll('.port-onu-cb:checked')]
    .map(c => c.dataset.idx).filter(Boolean);
  if(!idxList.length) { toast('Выберите ONU для удаления', 'warn'); return; }
  if(!confirm(`Удалить ${idxList.length} ONU с порта?\n${idxList.join(', ')}`)) return;
  await _portDeleteRun(idxList, false);
}

async function portDeleteAll() {
  if(!confirm(`Удалить ВСЕ ONU с порта ${_portAddr()}?\n⚠️ Команда: clear`)) return;
  await _portDeleteRun([], true);
}

async function _portDeleteRun(idxList, clearAll) {
  const olt = gv('d-olt'), port = _parsePort(gv('d-onu'));
  const key = olt + '|' + port;
  if(!olt || !port || key !== PORT.key ||
     idxList.some(idx => !idx.startsWith(port + ':') || !/^\d+\/\d+\/\d+:\d+$/.test(idx))) {
    toast('Порт изменился. Загрузите его состояние заново', 'warn');
    return;
  }
  const oltPort = 'gpon-olt_' + port;
  const onuNums = idxList.map(idx => idx.split(':')[1]);
  if(!clearAll && (!onuNums.length || onuNums.length > 64)) {
    toast('Выберите от 1 до 64 ONU', 'warn');
    return;
  }

  const btnId = clearAll ? 'btn-port-del-all' : 'btn-port-del-sel';
  setBtnLoad(btnId, true, '⏳');
  try {
    const d = await POST('/diag/port_delete_onu', {
      olt, olt_port: oltPort,
      onu_nums: onuNums, clear_all: clearAll
    });
    if(d.error) { toast('Ошибка: '+d.error, 'err'); return; }
    toast(d.result || 'Готово', 'ok');
    // Reload port state
    if(PORT.key === key) {
      _resetPortState();
      setTimeout(() => { if(key === _portKeyNow()) diagPortState(); }, 800);
    }
  } catch(e) { toast('Ошибка: '+e.message, 'err'); }
  finally { setBtnLoad(btnId, false, clearAll ? '⚠️ Удалить всех (clear)' : '🗑 Удалить выбранные'); }
}

const STATE_TIME_BATCH = 256;

// 'YYYY-MM-DD HH:MM:SS' → Date, null for '', 'N/A', garbage (Safari-safe)
function _parseOnuTime(v) {
  if(!v || typeof v !== 'string') return null;
  const m = v.trim().match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
  if(!m || m[1] === '0000') return null;
  const d = new Date(+m[1], +m[2]-1, +m[3], +m[4], +m[5], +(m[6]||0));
  if(d.getFullYear() !== +m[1] || d.getMonth() !== +m[2]-1 || d.getDate() !== +m[3] ||
     d.getHours() !== +m[4] || d.getMinutes() !== +m[5] || d.getSeconds() !== +(m[6]||0)) return null;
  return d;
}

async function _fetchStateTimes(path, body, indices, progress, current = () => true) {
  const times = {};
  let next = 0, done = 0, got = 0, failed = 0, error = '';
  async function worker() {
    while(next < indices.length && current()) {
      const idx_list = indices.slice(next, next + STATE_TIME_BATCH);
      next += STATE_TIME_BATCH;
      try {
        const data = await POST(path, {...body, idx_list});
        if(!data.times) throw new Error(data.error || 'Нет данных');
        for(const idx of idx_list) {
          const value = data.times[idx];
          if(value === undefined) continue;
          times[idx] = value;
          const stamp = typeof value === 'string' ? value : value?.time;
          if(_parseOnuTime(stamp)) got++;
        }
      } catch(e) {
        failed++;
        error = e.message;
      }
      done += idx_list.length;
      if(current()) progress?.(done);
    }
  }
  await Promise.all([worker(), worker()]);
  return {times, got, failed, error, total:indices.length};
}

function _stateTimeToast({got, total, failed, error}) {
  const detail = failed ? ' · Ошибок запросов: ' + failed + ' (' + error + ')' : '';
  toast('Время получено для ' + got + ' из ' + total + ' ONU' + detail,
        got === total && !failed ? 'ok' : 'warn');
}

async function diagPortStateTime() {
  if(!PORT.filtered.length){ toast('Нет данных — загрузите состояние порта','warn'); return; }
  const states = PORT.states;
  const offline = PORT.filtered.filter(s => OFFLINE_PHASES.has(s.phase));
  if(!offline.length){ toast('Нет offline ONU в текущем фильтре','warn'); return; }
  setBtnLoad('btn-port-time', true, '🕐');
  try {
    const key = _portKeyNow();
    if(PORT.key && PORT.key !== key) return;
    const current = () => states === PORT.states && key === _portKeyNow();
    const d = await _fetchStateTimes('/diag/port_state_time',
      _withNoCache('d-port-nocache', {olt:_portOlt(), onu_addr:_portAddr()}), offline.map(s => s.idx),
      n => setBtnLoad('btn-port-time', true, n + '/' + offline.length), current);
    if(!current()) return;
    offline.forEach(s => {
      const t = d.times?.[s.idx];
      if(t === undefined && d.failed) return;
      s._time = (typeof t === 'string' ? t : t?.time) || 'N/A';
      s._cause = t?.cause || '';
    });
    diagPortStateFilter();
    _stateTimeToast(d);
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-port-time', false, '🕐 Время'); }
}

function _filterPortTimes(states) {
  // Build navigation from the phase selection, before narrowing it to a single period.
  const filter = PORT.timeFilter;
  const now = new Date();
  const groups = new Map();
  for(const s of states) {
    const time = _parseOnuTime(s._time);
    if(!time || time > now) continue;
    const start = filter?.day ? time.setHours(0, 0, 0, 0) : time.setMinutes(0, 0, 0);
    if(!groups.has(start)) groups.set(start, []);
    groups.get(start).push(s);
  }

  const prev = document.getElementById('btn-time-filter-prev');
  const next = document.getElementById('btn-time-filter-next');
  const label = document.getElementById('d-time-filter-label');
  const canNavigate = groups.size > 0 && !!(prev && next && label);
  show('d-time-filter-wrap', canNavigate);
  if(!canNavigate) {
    PORT.timeFilter = null;
    return states;
  }
  const starts = [...groups.keys()].sort((a, b) => a - b);
  // A cached template may have the day button without its ID, or no day button yet.
  const dayBtn = document.getElementById('btn-time-filter-day') ||
    document.querySelector('#d-time-filter-wrap button[onclick="portTimeFilterStep(0)"]');
  if(dayBtn) {
    const today = starts[starts.length - 1] >= now.setHours(0, 0, 0, 0);
    dayBtn.textContent = today ? 'Сегодня' : 'По дням';
    dayBtn.title = today ? 'Отключения за сегодня' : 'Последний день с отключениями';
  }

  const index = filter ? starts.indexOf(filter.start) : -1;
  const selected = index < 0 ? starts.length - 1 : index;
  prev.disabled = !!filter && selected === 0;
  next.disabled = selected === starts.length - 1;
  show('btn-time-filter-clear', !!filter);
  if(!filter) {
    label.textContent = 'все';
    return states;
  }

  filter.start = starts[selected];
  filter.prev = starts[selected - 1];
  filter.next = starts[selected + 1];
  const from = new Date(filter.start);
  const date = from.toLocaleDateString('ru-RU');
  const hour = h => String(h).padStart(2, '0') + ':00';
  label.textContent = filter.day ? date : `${date} · ${hour(from.getHours())}–${hour((from.getHours()+1)%24)}`;
  return groups.get(filter.start);
}

function portTimeFilterStep(step) {
  const filter = PORT.timeFilter;
  if(step === 0 || !filter) {
    PORT.timeFilter = {day: step === 0};
  } else {
    const start = step < 0 ? filter.prev : filter.next;
    if(start === undefined) return;
    filter.start = start;
  }
  diagPortStateFilter();
}

function portTimeFilterClear() {
  PORT.timeFilter = null;
  diagPortStateFilter();
}


async function diagPortSignals(opts) {
  const _sf = document.getElementById('d-port-sigs-filter');
  if(_sf && !opts?.keepFilters) _sf.checked = false;
  if(!_portOlt()||!_portAddr()){ toast('Сначала выполните диагностику','warn'); return; }
  diagTab('port', document.getElementById('dtab-port'));
  const btn = document.querySelector('button[onclick="diagPortSignals()"]');
  if(btn) { btn._orig = btn.textContent; btn.textContent = '⏳'; btn.disabled = true; }
  try {
    const key = _portKeyNow();
    const d = await POST('/diag/port_signals',
      _withNoCache('d-port-nocache', {olt:_portOlt(), onu_addr:_portAddr()}));
    if(key !== _portKeyNow()) return;
    S.portSigsOlt = _portOlt();
    const order = new Intl.Collator(undefined, {numeric:true});
    S.portSigsData = (d.entries || []).slice().sort((a,b) =>
      order.compare(a.onu_iface || a.onu, b.onu_iface || b.onu));
    renderPortSigsTable();
    show('d-port-sigs-card'); S.portKey = _portKeyNow();
    termClear('d-term-port');
    termPrint('d-term-port', `Сигналов: ${d.entries.length}`);
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { if(btn) { btn.textContent = btn._orig; btn.disabled = false; } }
}

async function diagPortInterface() {
  if(!_portOlt()||!_portAddr()){ toast('Сначала выполните диагностику','warn'); return; }
  diagTab('port', document.getElementById('dtab-port'));
  try {
    const key = _portKeyNow();
    const d = await POST('/diag/port_interface',
      _withNoCache('d-port-nocache', {olt:_portOlt(), onu_addr:_portAddr()}));
    if(key !== _portKeyNow()) return;
    const st = d.stats||{};
    const fBps = v => v !== undefined && v !== null ? fmtBps(v) : '—';
    const fPps = v => v !== undefined && v !== null ? `${v} pps` : '—';
    const el = document.getElementById('d-port-stats-content');
    let html = `<div class="dg" style="margin-bottom:10px">`;
    if(d.source === 'snmp' && (st.in_octets !== undefined || st.out_octets !== undefined)) {
      // SNMP returns cumulative counters, not rates
      const fmtOct = v => v !== undefined ? `${(v/1024/1024).toFixed(2)} MB` : '—';
      html += `<div class="dk">Статус</div><div class="dv">${E(st.status||'—')}</div>`;
      html += `<div class="dk">Скорость</div><div class="dv">${st.speed_mbps ? st.speed_mbps+' Mbps' : '—'}</div>`;
      html += `<div class="dk">Принято</div><div class="dv">${fmtOct(st.in_octets)}</div>`;
      html += `<div class="dk">Передано</div><div class="dv">${fmtOct(st.out_octets)}</div>`;
    } else {
      [['Input rate', st.input_rate_bps, st.input_rate_pps],
       ['Output rate',st.output_rate_bps,st.output_rate_pps],
       ['Input peak', st.input_peak_bps, st.input_peak_pps],
       ['Output peak',st.output_peak_bps,st.output_peak_pps],
      ].forEach(([lbl,bps,pps]) => {
        html += `<div class="dk">${E(lbl)}</div><div class="dv">${fBps(bps)} <span style="color:var(--txt3)">${fPps(pps)}</span></div>`;
      });
      const bwLabels = {input_bw_inst:'Input BW inst',output_bw_inst:'Output BW inst',
                        input_bw_avg:'Input BW avg',output_bw_avg:'Output BW avg'};
      Object.entries(bwLabels).forEach(([k,lbl]) => {
        if(st[k]) html += `<div class="dk">${lbl}</div><div class="dv">${E(st[k])}</div>`;
      });
      const inD=st.input_drops||0, outD=st.output_drops||0;
      const dc=(inD>0||outD>0)?'var(--err)':'var(--ok)';
      html += `<div class="dk">DropPackets</div><div class="dv" style="color:${dc}">In:${inD} Out:${outD}${(inD>0||outD>0)?' ⚠️':''}</div>`;
      if(st.multicast_bps!==undefined)
        html += `<div class="dk">Multicast</div><div class="dv">${fmtBps(st.multicast_bps)} ${fPps(st.multicast_pps)}</div>`;
    }
    html += '</div>';
    el.innerHTML = html;
    if(!Object.keys(st).length && d.raw) {
      el.innerHTML += `<div style="font-size:10px;color:var(--txt3);margin-top:6px">
        Не распознан формат. Сырой ответ:
        <pre style="font-size:9px;margin:4px 0;overflow-x:auto">${E(d.raw)}</pre></div>`;
    }
    show('d-port-stats-card'); S.portKey = _portKeyNow();
    termClear('d-term-port'); termPrint('d-term-port', d.raw || JSON.stringify(st, null, 2));
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

// ── OLT tab — global state ─────────────────────────────────────────────────

const _oltAdmin = {olt:'', ports:[], request:0};
const _oltAdminLabel = '📡 Состояние GPON';
let _oltVlanRequest = 0;

function _resetOltState() {
  OLT_STATE.request++;
  OLT_STATE.olt = '';
  OLT_STATE.states = [];
  OLT_STATE.filtered = [];
  OLT_STATE.summary = {};
  document.getElementById('d-olt-state-tbody').innerHTML = '';
  document.getElementById('d-olt-state-summary').textContent = '';
  document.getElementById('d-olt-time-th')?.classList.add('h');
  setBtnLoad('btn-olt-state', false, '🔄 Загрузить');
}

function _syncOltTools(reset = false) {
  const olt = gv('d-olt');
  const supported = _isZteOlt(olt);
  const changed = _oltAdmin.olt !== olt || !supported;
  if(OLT_STATE.olt && OLT_STATE.olt !== olt) _resetOltState();
  show('d-olt-vlan-form', !olt || supported);
  if(changed) {
    _oltVlanRequest++;
    hide('d-olt-vlan-card');
    const term = document.getElementById('d-term-olt');
    if(term.textContent.startsWith(`${_oltAdmin.olt}#show vlan `)) termClear('d-term-olt');
    setBtnLoad('btn-olt-vlan', false, 'Найти VLAN');
  }
  show('btn-olt-admin', supported);
  if(reset || changed) {
    _oltAdmin.request++;
    _oltAdmin.olt = olt;
    _oltAdmin.ports = [];
    hide('d-olt-admin-card');
    setBtnLoad('btn-olt-admin', false, _oltAdminLabel);
  }
}

async function diagOltVlan() {
  const olt = gv('d-olt');
  if(!_isZteOlt(olt)) return toast('Выберите ZTE C320 или C620', 'warn');
  const value = gv('d-olt-vlan').trim();
  const vlan = Number(value);
  if(!/^\d{1,4}$/.test(value) || vlan < 1 || vlan > 4094)
    return toast('Введите VLAN ID от 1 до 4094', 'warn');
  const seq = ++_oltVlanRequest;
  hide('d-olt-vlan-card');
  termClear('d-term-olt');
  setBtnLoad('btn-olt-vlan', true, 'Поиск…');
  try {
    const data = await POST('/diag/olt_vlan', _withNoCache('d-olt-nocache', {olt, vlan}));
    if(seq !== _oltVlanRequest || gv('d-olt') !== olt) return;
    const term = document.getElementById('d-term-olt');
    term.textContent = `${olt}#show vlan ${vlan}\n${data.raw}`;
    term.scrollTop = 0;
    if(!data.found) return toast(`VLAN ${vlan} не найден на ${olt}`, 'warn');
    document.getElementById('d-olt-vlan-title').textContent =
      [`VLAN ${vlan}`, data.fields.name, olt].filter(Boolean).join(' · ');
    const fields = Object.entries(data.fields)
      .filter(([key]) => key !== 'vlanid' && key !== 'name')
      .map(([key, val]) => `<div class="dk">${E(key)}</div><div class="dv">${E(val)}</div>`).join('');
    const ports = ['untagged', 'tagged'].map(key =>
      `<div style="margin:8px 0 4px">${key}</div>
       <div class="mono" style="white-space:pre-wrap;overflow-wrap:anywhere;max-height:200px;overflow-y:auto;font-size:11px">${E(data[key].join('\n') || '—')}</div>`
    ).join('');
    document.getElementById('d-olt-vlan-details').innerHTML = `<div class="dg">${fields}</div>${ports}`;
    show('d-olt-vlan-card');
  } catch(e) {
    if(seq === _oltVlanRequest && gv('d-olt') === olt) toast('Ошибка поиска VLAN: ' + e.message, 'err');
  } finally {
    if(seq === _oltVlanRequest) setBtnLoad('btn-olt-vlan', false, 'Найти VLAN');
  }
}

async function diagOltAdmin() {
  const olt = gv('d-olt');
  if(!_isZteOlt(olt)) return;
  _syncOltTools(true);
  const seq = _oltAdmin.request;
  setBtnLoad('btn-olt-admin', true, _oltAdminLabel);
  try {
    const data = await POST('/diag/snmp/port_admin', _withNoCache('d-olt-nocache', {olt, all_ports:true}));
    if(seq !== _oltAdmin.request || olt !== gv('d-olt')) return;
    if(data.supported === false) return toast('Проверка GPON доступна для ZTE C320 и C620', 'warn');
    if(!data.ports?.length) return toast('SNMP не вернул GPON-порты для ' + olt, 'warn');
    _oltAdmin.ports = data.ports;
    document.getElementById('d-olt-admin-name').textContent = olt;
    renderOltAdmin();
    show('d-olt-admin-card');
  } catch(e) {
    if(seq === _oltAdmin.request && olt === gv('d-olt')) toast('Ошибка проверки GPON: ' + e.message, 'err');
  } finally {
    if(seq === _oltAdmin.request) setBtnLoad('btn-olt-admin', false, _oltAdminLabel);
  }
}

function renderOltAdmin() {
  const ports = _oltAdmin.ports;
  const off = ports.filter(p => p.if_admin_status === 2);
  const on = ports.filter(p => p.if_admin_status === 1);
  const unknown = ports.filter(p => ![1,2].includes(p.if_admin_status));
  document.getElementById('d-olt-admin-summary').textContent =
    `Всего: ${ports.length} · shutdown: ${off.length} · no shutdown: ${on.length} · нет данных: ${unknown.length}`;
  const rows = document.getElementById('d-olt-admin-only').checked ? off : [...off, ...unknown, ...on];
  document.getElementById('d-olt-admin-body').innerHTML = rows.map(p => {
    const cls = p.if_admin_status === 2 ? 'berr2' : p.if_admin_status === 1 ? 'bok2' : 'bwarn2';
    return `<tr><td><button class="btn bg bsm" title="Открыть диагностику порта"
      onclick="diagQuickPort('${EA(p.olt_port)}','state')">${E(p.olt_port)}</button></td>
      <td>${E(p.ifindex)}</td><td><span class="badge ${cls}">${_adminLabel(p.if_admin_status)}</span></td></tr>`;
  }).join('') || `<tr><td colspan="3">${unknown.length ? 'Портов с подтверждённым shutdown нет. По части портов нет данных.' : 'Портов в shutdown нет'}</td></tr>`;
}

async function diagOltStateAll() {
  const olt = gv('d-olt');
  if(!olt){ toast('Выберите OLT','warn'); return; }
  if(OLT_STATE.olt !== olt) _resetOltState();
  const seq = ++OLT_STATE.request;
  const current = () => seq === OLT_STATE.request && olt === gv('d-olt');
  OLT_STATE.olt = olt;
  setBtnLoad('btn-olt-state', true, '🔄 Загрузить');
  diagTab('olt', document.getElementById('dtab-olt'));
  termClear('d-term-olt');
  termPrint('d-term-olt', '⏳ Запрос...');
  try {
    const r = await POST('/diag/olt_state_all', _withNoCache('d-olt-nocache', {olt}));
    if(!current()) return;
    if(r.error) throw new Error(r.error);

    // Direct response (no SSE)
    if(r.states) {
      OLT_STATE.states  = r.states;
      OLT_STATE.summary = r.summary || _stateSummary(r.states);
      diagOltStateFilter();
      termPrint('d-term-olt', _summaryText(OLT_STATE.summary));
      return;
    }

    // SSE-based response (task_id)
    const task_id = r.task_id;
    if(!task_id) throw new Error('Нет данных от сервера');
    await new Promise((resolve, reject) => {
      const onProg = (ev) => {
        if(ev.task_id !== task_id) return;
        if(!current()) {
          window._sock?.off('olt_state_progress', onProg);
          return resolve();
        }
        if(ev.msg) termPrint('d-term-olt', ev.msg);
        if(ev.done) {
          window._sock?.off('olt_state_progress', onProg);
          if(ev.states) {
            OLT_STATE.states  = ev.states;
            OLT_STATE.summary = ev.summary || _stateSummary(ev.states);
            diagOltStateFilter();
            termPrint('d-term-olt', _summaryText(OLT_STATE.summary));
          }
          resolve();
        }
      };
      window._sock?.on('olt_state_progress', onProg);
      setTimeout(() => { window._sock?.off('olt_state_progress', onProg); resolve(); }, 120000);
    });
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { if(current()) setBtnLoad('btn-olt-state', false, '🔄 Загрузить'); }
}

function diagOltStateFilter() {
  const f  = gv('d-olt-filter');
  const q  = (gv('d-olt-state-search') || '').toLowerCase().trim();
  const hasTime = OLT_STATE.states.some(s => s.time);
  document.getElementById('d-olt-time-th')?.classList.toggle('h', !hasTime);

  let filtered = _applyFilter(OLT_STATE.states, f);
  if(q) {
    filtered = filtered.filter(s =>
      (s.idx||'').toLowerCase().includes(q) ||
      (s.phase||'').toLowerCase().includes(q) ||
      (s.admin||'').toLowerCase().includes(q) ||
      (s.sn||'').toLowerCase().includes(q)
    );
  }
  OLT_STATE.filtered = filtered;

  const olt = gv('d-olt');
  document.getElementById('d-olt-state-tbody').innerHTML = filtered.map(s => {
    const onu_iface = s.idx ? `gpon-onu_${s.idx}` : '';
    const clickable = olt && onu_iface;
    return `<tr style="${clickable ? 'cursor:pointer' : ''}"
      ${clickable ? `onclick="regHistOpenDiag('${EA(olt)}','${EA(onu_iface)}')"
        title="Перейти в диагностику"` : ''}>
      <td class="mono" style="font-size:10.5px;color:var(--acc)">${E(s.idx)}</td>
      <td>${E(s.admin)}</td>
      <td>${E(s.omcc)}</td>
      <td style="color:${_phaseColor(s.phase)};font-weight:500">${E(s.phase)}</td>
      <td class="mono" style="font-size:10px;color:var(--txt3)">${E(s.sn||'')}</td>
      <td class="${hasTime ? '' : 'h'}" style="font-size:10px;color:var(--txt3)">${E(s.time||'')}</td>
    </tr>`;
  }).join('');

  const s=OLT_STATE.summary, f2=filtered.length;
  if(!OLT_STATE.olt) return;
  document.getElementById('d-olt-state-summary').textContent =
    `Всего:${s.total} Online:${s.working} LOS:${s.los} DyingGasp:${s.dying} Offline:${s.offline} Disabled:${s.disabled}` +
    (f2!==s.total ? `  (показано: ${f2})` : '');
}

async function oltStateCopyLoginsOnly() {
  const states = OLT_STATE.filtered || [];
  if(!states.length){ toast('Нет данных', 'warn'); return; }
  const sns = states.map(s => s.sn).filter(Boolean);
  if(!sns.length){ toast('Нет серийных номеров — дождитесь загрузки SNMP', 'warn'); return; }
  let addrMap = {};
  try { addrMap = await POST('/address/lookup', {sns}) || {}; } catch(e){}
  const logins = sns.map(sn => addrMap[sn]?.login || '').filter(Boolean);
  if(!logins.length){ toast('Нет логинов в справочнике для этих ONU', 'warn'); return; }
  cpText(logins.join('\n'));
  toast(`Скопировано ${logins.length} логинов`, 'ok');
}

async function oltStateCopyWithAddr() {
  const states = OLT_STATE.filtered || [];
  if(!states.length){ toast('Нет данных', 'warn'); return; }
  const sns = states.map(s => s.sn).filter(Boolean);
  let addrMap = {};
  if(sns.length){
    try { addrMap = await POST('/address/lookup', {sns}) || {}; } catch(e){}
  }
  const rows = states.map(s => {
    const rec = s.sn ? (addrMap[s.sn] || {}) : {};
    return [
      s.idx ? `gpon-onu_${s.idx}` : '',
      s.phase, s.sn||'', rec.login||'', rec.address||''
    ].join('\t');
  });
  const sum = OLT_STATE.summary;
  cpText(rows.join('\n') + `\n\nTotal:${sum.total} Online:${sum.working} LOS:${sum.los}`);
  toast('Скопировано с адресами', 'ok');
}

async function diagOltStateTime() {
  const olt = gv('d-olt');
  if(!olt){ toast('Выберите OLT','warn'); return; }
  if(!OLT_STATE.states.length){ toast('Сначала загрузите список ONU','warn'); return; }
  const states = OLT_STATE.states;
  const current = () => states === OLT_STATE.states && olt === gv('d-olt') && olt === OLT_STATE.olt;
  if(!current()) { toast('Обновите список ONU', 'warn'); return; }
  const source = OLT_STATE.filtered;
  const offlineIdx = source
    .filter(s => OFFLINE_PHASES.has(s.phase))
    .map(s => s.idx)
    .filter(Boolean);
  if(!offlineIdx.length){ toast('Нет оффлайн ONU в текущем фильтре','ok'); return; }
  setBtnLoad('btn-olt-state-time', true, '⏱ Загрузка...');
  try {
    const d = await _fetchStateTimes('/diag/olt_state_time',
      _withNoCache('d-olt-nocache', {olt}), offlineIdx,
      n => setBtnLoad('btn-olt-state-time', true, n + '/' + offlineIdx.length), current);
    if(!current()) return;
    states.forEach(s => {
      if(d.times[s.idx] !== undefined) s.time = d.times[s.idx];
    });
    diagOltStateFilter();
    _stateTimeToast(d);
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-olt-state-time', false, '⏱ +Время'); }
}

// ── Edit interface / pon-onu-mng card ────────────────────────────────────────

let _editCfgKey = '';

function _onuToVport(onuAddr, idx = 1) {
  const m = String(onuAddr || '').match(/(\d+\/\d+\/\d+):(\d+)/);
  return m ? `vport-${m[1]}.${m[2]}:${idx}` : '';
}

function diagGetVportIdx() {
  const raw = parseInt(document.getElementById('d-edit-vport-idx')?.value || '1', 10);
  return Number.isFinite(raw) ? Math.max(1, Math.min(64, raw)) : 1;
}

function diagUpdateVportLabel() {
  const lblEl = document.getElementById('d-edit-vport-label');
  if (lblEl) lblEl.textContent = _onuToVport(S.diagOnu, diagGetVportIdx());
}

function diagOpenEditCfg() {
  if(!S.diagOlt || !S.diagOnu) { toast('Сначала выполните диагностику', 'warn'); return; }
  const lbl = S.diagOnu;
  const key = `${S.diagOlt}|${lbl}`;
  if(_editCfgKey !== key) {
    _editCfgKey = key;
    gv2('d-edit-iface-cmds', '');
    gv2('d-edit-vport-cmds', '');
    gv2('d-edit-pon-cmds',   '');
    const idxEl = document.getElementById('d-edit-vport-idx');
    if (idxEl) idxEl.value = '1';
  }
  const isC620 = (_findKnownOlt(S.diagOlt)?.vendor || '').toLowerCase() === 'zte_c620';
  document.getElementById('d-edit-cfg-onu').textContent     = lbl;
  document.getElementById('d-edit-iface-label').textContent = lbl;
  document.getElementById('d-edit-pon-label').textContent   = lbl;
  document.getElementById('d-edit-vport-wrap')?.classList.toggle('h', !isC620);
  diagUpdateVportLabel();
  show('d-edit-cfg-card');
  document.getElementById('d-edit-cfg-card').scrollIntoView({behavior:'smooth', block:'nearest'});
}

/**
 * Parse a section of OLT config output, stripping blocks marked
 * ==Configured by profile: ...== ... ==End==
 * These are read-only profile-managed lines that cannot be edited directly.
 */
function _extractCfgSection(raw, startRe) {
  const lines = raw.split('\n');
  let inside = false;
  let inProfile = false;
  const out = [];
  for(const line of lines) {
    const t = line.trim();
    // Detect section start
    if(!inside && startRe.test(t)) { inside = true; continue; }
    if(!inside) continue;
    // Detect section end ('$' is ZTE C620 section terminator)
    if(/^[!$#]\s*$/.test(t) || /^end\s*$/i.test(t) || /^interface\s+\S/.test(t) || /^pon-onu-mng\s+\S/.test(t) || /^exit\s*$/.test(t)) break;
    // Skip profile-managed blocks: ==Configured by profile:...== ... ==End==
    if(/^==\s*Configured by profile/i.test(t)) { inProfile = true; continue; }
    if(inProfile) {
      if(/^==\s*End\s*==/i.test(t)) inProfile = false;
      continue;
    }
    if(t) out.push(t);
  }
  return out.join('\n');
}

async function diagLoadCurrentCfg() {
  if(!S.diagOlt || !S.diagOnu) { toast('Сначала выполните диагностику', 'warn'); return; }
  const st = document.getElementById('d-edit-cfg-status');
  const vportIdx = diagGetVportIdx();
  st.style.color = 'var(--txt2)';
  st.textContent = '⏳ Загрузка...';
  try {
    const [ri, rc] = await Promise.allSettled([
      POST('/diag/iface_config', _withNoCache('d-onu-nocache', {olt: S.diagOlt, onu_addr: S.diagOnu})),
      POST('/diag/onu_config',   _withNoCache('d-onu-nocache', {olt: S.diagOlt, onu_addr: S.diagOnu, vport_idx: vportIdx})),
    ]);
    const ifaceRaw = ri.status === 'fulfilled' ? (ri.value.raw || '') : '';
    const ponRaw   = rc.status === 'fulfilled' ? (rc.value.raw || '') : '';
    const vportName = rc.status === 'fulfilled' && rc.value.vport ? rc.value.vport : _onuToVport(S.diagOnu, vportIdx);
    const vportRe   = vportName
      ? new RegExp('^interface\\s+' + vportName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(?:$|\\s)', 'i')
      : /^interface\s+vport-/i;

    const ifaceCmds = _extractCfgSection(ifaceRaw, /^interface\s+gpon-onu/i);
    const vportCmds = _extractCfgSection(ponRaw,   vportRe);
    const ponCmds   = _extractCfgSection(ponRaw,   /^pon-onu-mng\s+gpon-onu/i);

    const isC620 = (rc.status === 'fulfilled' && !!rc.value.is_c620)
      || (_findKnownOlt(S.diagOlt)?.vendor || '').toLowerCase() === 'zte_c620'
      || Boolean(vportCmds);
    document.getElementById('d-edit-vport-wrap')?.classList.toggle('h', !isC620);
    diagUpdateVportLabel();

    gv2('d-edit-iface-cmds', ifaceCmds);
    gv2('d-edit-vport-cmds', vportCmds);
    gv2('d-edit-pon-cmds',   ponCmds);
    st.textContent = '✅ Загружено (блоки профиля исключены)';
    setTimeout(() => { if(st.textContent.startsWith('✅')) st.textContent = ''; }, 4000);
  } catch(e) {
    st.style.color = 'var(--err)';
    st.textContent = '❌ ' + e.message;
  }
}

async function diagApplyEditCfg() {
  if(!S.diagOlt || !S.diagOnu) { toast('Сначала выполните диагностику', 'warn'); return; }
  const ifaceCmds  = (document.getElementById('d-edit-iface-cmds')?.value  || '').trim();
  const vportVisible = !document.getElementById('d-edit-vport-wrap')?.classList.contains('h');
  const vportCmds  = vportVisible ? (document.getElementById('d-edit-vport-cmds')?.value || '').trim() : '';
  const vportIdx   = diagGetVportIdx();
  const ponCmds    = (document.getElementById('d-edit-pon-cmds')?.value    || '').trim();
  const doWrite    = document.getElementById('d-edit-cfg-write')?.checked;
  const st         = document.getElementById('d-edit-cfg-status');

  if(!ifaceCmds && !vportCmds && !ponCmds) { toast('Нет команд для применения', 'warn'); return; }

  const msg = doWrite
    ? `Применить конфигурацию к ${S.diagOnu} и записать в память (write)?`
    : `Применить конфигурацию к ${S.diagOnu}?`;
  if(!confirm(msg)) return;

  st.style.color = 'var(--txt2)';
  st.textContent = '⏳ Применяем...';
  try {
    const d = await POST('/diag/apply_cfg', {
      olt:          S.diagOlt,
      onu_addr:     S.diagOnu,
      iface_cmds:   ifaceCmds,
      vport_cmds:   vportCmds,
      vport_idx:    vportIdx,
      pon_mng_cmds: ponCmds,
      do_write:     doWrite,
    });
    if(d.error) {
      st.style.color = 'var(--err)';
      st.textContent = '❌ ' + d.error;
      return;
    }
    st.style.color = 'var(--ok)';
    st.textContent = '✅ Применено' + (doWrite ? ' + записано в память' : '');
    termClear('d-term');
    termPrint('d-term',
      `--- apply_cfg ${S.diagOnu}${doWrite ? ' + write' : ''} ---\n` + (d.raw || ''));
    setTimeout(() => { if(st.textContent.startsWith('✅')) st.textContent = ''; }, 5000);
  } catch(e) {
    st.style.color = 'var(--err)';
    st.textContent = '❌ ' + e.message;
  }
}

function _applyFilter(states, f) {
  if(f==='all') return states;
  if(f==='offline_any') return states.filter(s => OFFLINE_PHASES.has(s.phase));
  if(f==='problem_any') return states.filter(s => PROBLEM_PHASES.has(s.phase));
  if(f==='disable') return states.filter(s => s.admin.toLowerCase()==='disable');
  return states.filter(s => s.phase===f);
}
function _stateSummary(states) {
  return {
    total:    states.length,
    working:  states.filter(s=>s.phase==='working').length,
    los:      states.filter(s=>s.phase==='LOS').length,
    dying:    states.filter(s=>s.phase==='DyingGasp').length,
    offline:  states.filter(s=>s.phase==='OffLine').length,
    disabled: states.filter(s=>s.admin.toLowerCase()==='disable').length,
  };
}
function _summaryText(s) {
  return `Total:${s.total} Online:${s.working} LOS:${s.los} DyingGasp:${s.dying} Offline:${s.offline} Disabled:${s.disabled}`;
}

// ── ONU tab extra functions ────────────────────────────────────────────────

async function diagONUInterface() {
  if(!S.diagOlt||!S.diagOnu){ toast('Сначала диагностика','warn'); return; }
  setBtnLoad('btn-onu-iface-stats', true, '📊 Int Stats');
  try {
    const d = await POST('/diag/onu_interface', _withNoCache('d-onu-nocache', {olt:S.diagOlt, onu_addr:S.diagOnu}));
    const st = d.stats || {};
    const fBps = v => v !== undefined ? fmtBps(v) : '—';
    const fPps = v => v !== undefined ? `${v} pps` : '—';

    const rows = [
      ['↓ Input rate',   st.input_rate_bps,   st.input_rate_pps],
      ['↑ Output rate',  st.output_rate_bps,  st.output_rate_pps],
      ['↓ Input peak',   st.input_peak_bps,   st.input_peak_pps],
      ['↑ Output peak',  st.output_peak_bps,  st.output_peak_pps],
    ];

    const hasStats = rows.some(([,bps]) => bps !== undefined);
    const el = document.getElementById('d-onu-stats-content');

    if(!hasStats) {
      el.innerHTML = `<div style="color:var(--txt3);font-size:11px;padding:4px 0">
        Нет данных — возможно ONU оффлайн или команда не поддерживается</div>`;
    } else {
      let html = '';
      rows.forEach(([lbl, bps, pps]) => {
        if(bps === undefined) return;
        const color = bps > 50_000_000 ? 'var(--warn)' : 'var(--txt)';
        html += `<div class="dk">${E(lbl)}</div>
                 <div class="dv" style="color:${color}">
                   ${fBps(bps)}
                   <span style="color:var(--txt3);margin-left:6px">${fPps(pps)}</span>
                 </div>`;
      });
      el.innerHTML = html;
    }

    show('d-onu-stats-card');
    termClear('d-term-onu');
    if(d.raw) termPrint('d-term-onu', d.raw);
  } catch(e) {
    toast('Ошибка: '+e.message,'err');
  } finally {
    setBtnLoad('btn-onu-iface-stats', false, '📊 Int Stats');
  }
}

async function diagOnuConfig() {
  if(!S.diagOlt||!S.diagOnu){ toast('Сначала диагностика','warn'); return; }
  try {
    const d = await POST('/diag/onu_config', _withNoCache('d-onu-nocache', {olt:S.diagOlt, onu_addr:S.diagOnu}));
    termClear('d-term');
    termPrint('d-term', '--- ONU Running Config ---\n' + d.raw);
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

async function diagIfaceConfig() {
  if(!S.diagOlt||!S.diagOnu){ toast('Сначала диагностика','warn'); return; }
  try {
    const d = await POST('/diag/iface_config', _withNoCache('d-onu-nocache', {olt:S.diagOlt, onu_addr:S.diagOnu}));
    termClear('d-term');
    termPrint('d-term', '--- Interface Config ---\n' + d.raw);
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

// ── OLT tab functions ─────────────────────────────────────────────────────

async function diagOltClock(action) {
  const olt = gv('d-olt');
  if(!olt){ toast('Выберите OLT','warn'); return; }
  try {
    const d = await POST('/diag/olt_clock',{olt, action});
    termClear('d-term-olt');
    termPrint('d-term-olt', d.raw);
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

async function diagOltUptime() {
  const olt = gv('d-olt');
  if(!olt){ toast('Выберите OLT','warn'); return; }
  try {
    const d = await POST('/diag/olt_uptime', _withNoCache('d-olt-nocache', {olt}));
    termClear('d-term-olt');
    termPrint('d-term-olt', `Uptime: ${d.uptime}\n\n${d.raw}`);
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

async function diagOltSignals() {
  const olt = gv('d-olt');
  if(!olt){ toast('Выберите OLT','warn'); return; }
  diagTab('olt', document.getElementById('dtab-olt'));
  setBtnLoad('btn-olt-signals', true, '📶 OLT TX Signals');
  try {
    const d = await POST('/diag/olt_signals', _withNoCache('d-olt-nocache', {olt}));
    if(d.error) throw new Error(d.error);
    renderDbmTable('d-olt-sigs-tbody', d.signals, 'power');
    S.oltSignalsName = olt;
    show('d-olt-sigs-card');
    termClear('d-term-olt');
    termPrint('d-term-olt', `OLT TX сигналы: ${d.signals.length} портов`);
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-olt-signals', false, '📶 OLT TX Signals'); }
}

async function diagAct(action) {
  const _portLvl = ['shutdown','enable','reset','save'].includes(action);
  const _addr = _portLvl ? _portAddr() : S.diagOnu;
  const _olt = _portLvl ? _portOlt() : S.diagOlt;
  if(!_olt || (!_addr && action !== 'save')){ toast('Сначала выполните диагностику','warn'); return; }
  const labels = {
    shutdown:'Shutdown OLT-порта', enable:'Enable OLT-порта', reset:'Reset порта',
    reboot:'Reboot ONU', delete:'Удаление ONU', save:'Write all',
    disable_onu:'Выключить ONU (disable)', enable_onu:'Включить ONU (enable)',
    shutdown_onu:'Shutdown ONU', no_shutdown_onu:'No shutdown ONU',
  };
  if(!confirm(`Выполнить: ${labels[action]||action}?\nOLT: ${_olt}\n${_portLvl ? 'Порт' : 'ONU'}: ${_addr || '—'}`)) return;
  const term = document.getElementById('dsub-port')?.classList.contains('h') ? 'd-term' : 'd-term-port';
  termPrint(term, `\n⏳ ${labels[action]||action}: отправка на OLT (до 30 с на команду)...`);
  try {
    const d = await POST('/diag/port_action',{olt:_olt, action, onu_addr:_addr || ''});
    if(d.result && d.result.trim()) termPrint(term, '\n' + d.result.trim());
    termPrint(term, `\n✅ ${labels[action]||action}: команды приняты OLT`);
    toast((labels[action]||action)+' OK','ok');
    if(['shutdown','enable','reset'].includes(action) && _olt === _portOlt() && _addr === _portAddr()){
      _syncOltTools(true);
      document.getElementById('d-port-admin').disabled = false;
      diagPortAdmin();
    }
    if(action==='delete'){ hide('d-act-card'); S.diagOnu=null; }
  } catch(e) {
    termPrint(term, `\n❌ ${labels[action]||action}: ${e.message}`);
    toast('Ошибка: '+e.message,'err', 10000);
  }
}

function _flapMode(){
  return document.querySelector('input[name="flap-mode"]:checked')?.value || 'flap';
}
function updateFlapModalUI(){
  const mode = _flapMode();
  const hint = document.getElementById('flap-mode-hint');
  if(hint){
    hint.textContent = mode === 'unlock' ? 'только state unlock'
      : mode === 'lock' ? 'только state lock'
      : 'lock → 1 сек → unlock';
  }
  const btn = document.getElementById('flap-submit-btn');
  if(btn){
    btn.textContent = mode === 'unlock' ? '🔓 Включить ETH'
      : mode === 'lock' ? '🔒 Отключить ETH'
      : '⚡ Flap';
    btn.classList.toggle('bok', mode === 'unlock');
    btn.classList.toggle('be', mode === 'lock');
    btn.classList.toggle('bw', mode === 'flap');
  }
}
function showFlapModal(){
  if(!S.diagOlt||!S.diagOnu){ toast('Сначала диагностика','warn'); return; }
  const def = document.querySelector('input[name="flap-mode"][value="flap"]');
  if(def) def.checked = true;
  updateFlapModalUI();
  openModal('flap-modal');
}
async function diagFlap(){
  const ports = [...document.querySelectorAll('#flap-ports input:checked')].map(c => c.value);
  if(!ports.length){ toast('Выберите порт','warn'); return; }
  const mode = _flapMode();
  if(mode === 'lock' && !confirm(`Отключить ETH порты ${ports.join(', ')} (state lock)?\nOLT: ${S.diagOlt}\nONU: ${S.diagOnu}`)) return;
  closeModal('flap-modal');
  const btn = document.querySelector('button[onclick="showFlapModal()"]');
  if(btn){ btn._orig = btn.textContent; btn.textContent = '⏳'; btn.disabled = true; }
  try {
    await POST('/diag/port_action',{olt:S.diagOlt, action:'flap', onu_addr:S.diagOnu, ports, mode});
    if(mode === 'unlock'){
      termPrint('d-term', `\n🔓 Включены ETH порты ${ports.join(',')} (state unlock)`);
      toast(`ETH ${ports.join(',')} включены (unlock)`,'ok');
    } else if(mode === 'lock'){
      termPrint('d-term', `\n🔒 Отключены ETH порты ${ports.join(',')} (state lock)`);
      toast(`ETH ${ports.join(',')} отключены (lock)`,'ok');
    } else {
      termPrint('d-term', `\n✅ Flap портов ${ports.join(',')} OK`);
      toast('Flap OK','ok');
    }
  } catch(e) {
    const label = mode === 'unlock' ? 'Включение ETH' : mode === 'lock' ? 'Отключение ETH' : 'Flap';
    termPrint('d-term', `\n❌ ${label}: ${e.message}`);
    toast('Ошибка: '+e.message,'err');
  }
  finally { if(btn){ btn.textContent = btn._orig; btn.disabled = false; } }
}

// ════════════════════════════════════
// REGISTRATION
// ════════════════════════════════════
function toggle4port(){
  const on=document.getElementById('r-4port').checked;
  document.getElementById('r-4port-div').classList.toggle('h',!on);
  _regClearEdited();
  regUpdatePreview();
}
function toggleGem(){
  const on=document.getElementById('r-gem').checked;
  document.getElementById('r-gem-div').classList.toggle('h',!on);
  _regClearEdited();
  regUpdatePreview();
}
function addGemRow(){
  S.gemRowCount++;
  const i=S.gemRowCount;
  const el=document.getElementById('r-gem-rows');
  const row=document.createElement('div');
  row.className='fr';row.style.marginBottom='5px';row.id=`gem-row-${i}`;
  row.innerHTML=`<div class="fg"><label class="fl">Имя (Inet/Cam/PVN)</label>
    <input class="fc bsm" id="gem-n-${i}" placeholder="Inet" oninput="_regClearEdited();regUpdatePreview()"></div>
    <div class="fg" style="max-width:90px"><label class="fl">VLAN</label>
    <input class="fc bsm" id="gem-v-${i}" placeholder="100" oninput="regVlanEdited()"></div>
    <button class="btn be bic bsm" onclick="document.getElementById('gem-row-${i}').remove();_regClearEdited();regUpdatePreview()" style="margin-top:14px">✕</button>`;
  el.appendChild(row);
  _regClearEdited();
  regUpdatePreview();
}

async function regUncfg(){
  const olt=gv('r-olt'); if(!olt){toast('Выберите OLT','warn');return;}
  setBtnLoad('btn-r-uncfg',true,'🔄 Незарег. ONU');
  try{
    const d=await POST('/reg/unconfigured',{olt});
    const tbody=document.getElementById('r-uncfg-tbody');
    if(!d.onus.length){
      tbody.innerHTML=`<tr><td colspan="5"><div class="empty" style="padding:14px">Нет ONU</div></td></tr>`;
    } else {
      tbody.innerHTML=d.onus.map(o=>{
        const stype = o.suggested_type || _resolveOnuType(o.model||'', S.settings?.onu_model_map||[], (_findKnownOlt(olt)||{}).vendor);
        const stypeAttr = E(stype);
        return `<tr onclick="regSelect('${EA(o.port)}','${EA(o.sn)}',${o.lead},'${stypeAttr}')">
          <td class="mono" style="font-size:10px">${E(o.port)}</td>
          <td class="mono">${E(o.sn)}</td>
          <td style="font-size:10px;color:var(--txt3)">${E(o.model||o.state||'')}</td>
          <td style="font-size:10px;color:var(--ok)">${E(stype)}</td>
          <td><button class="btn bg bsm" onclick="event.stopPropagation();regSelect('${EA(o.port)}','${EA(o.sn)}',${o.lead},'${stypeAttr}')">→</button></td>
        </tr>`;
      }).join('');
    }
    show('r-uncfg-card');
  }catch(e){toast('Ошибка: '+e.message,'err');}
  finally{setBtnLoad('btn-r-uncfg',false,'🔄 Незарег. ONU');}
}

async function regSelect(port, sn, lead_hint, suggested_type) {
  // port from uncfg list is gpon-onu_X/X/X:N — convert to gpon-olt_X/X/X
  const olt_port = port.startsWith('gpon-onu_')
    ? 'gpon-olt_' + port.replace('gpon-onu_','').split(':')[0]
    : port;
  const olt = document.getElementById('r-olt').value;

  _regResetProfileChoice();
  gv2('r-port', olt_port);
  gv2('r-sn',   sn);
  gv2('r-description', '');   // clear old description for new ONU

  // Pre-fill type from model map if provided
  if(suggested_type) {
    const typeEl = document.getElementById('r-type');
    if(typeEl) typeEl.value = suggested_type;
  }

  // Run detect immediately — applies profile/vlan without waiting for lead
  const applyDetect = (d) => {
    if(!d || gv('r-olt') !== olt || gv('r-sn').trim() !== sn) return;
    if(d.onu_type && !suggested_type) gv2('r-type', d.onu_type);
    _regApplyProfilesAndVlan(d);
  };

  // Detect — fast (DB cache) — apply immediately
  const detectPromise = sn
    ? POST('/reg/detect', {sn, olt}).then(applyDetect).catch(()=>{})
    : Promise.resolve();

  // Free lead — slow (telnet) — apply when ready
  const leadPromise = (olt && olt_port)
    ? POST('/reg/free_lead', {olt, olt_port}).then(ld => {
        if(ld.lead !== null && ld.lead !== undefined) {
          gv2('r-lead', ld.lead);
          document.getElementById('btn-r-reg').disabled = false;
        } else {
          gv2('r-lead', '');
          document.getElementById('btn-r-reg').disabled = true;
          toast('Все 128 мест заняты на этом порту!', 'err');
        }
        regUpdatePreview();
      }).catch(()=>{})
    : Promise.resolve(lead_hint !== undefined ? gv2('r-lead', lead_hint) : null);

  // Wait for both to finish before releasing button
  await Promise.allSettled([detectPromise, leadPromise]);
}

function _regFillProfiles(profiles) {
  const sel = document.getElementById('r-profile');
  if(!sel) return;
  const cur = sel.value;
  sel.innerHTML = '<option value="">simple (без remote профиля)</option>' +
    profiles.map(p => `<option value="${E(p)}">${E(p)}</option>`).join('');
  // Restore selection if still present
  if(cur) sel.value = cur;
}

function _regSetProfile(selectId, value) {
  const sel = document.getElementById(selectId);
  if(!sel) return;
  for(const opt of sel.options) {
    if(opt.value === value) { sel.value = value; return; }
  }
  // Option not found — add it temporarily
  if(value) {
    const opt = document.createElement('option');
    opt.value = opt.textContent = value;
    sel.appendChild(opt);
    sel.value = value;
  }
}



async function regDo(){
  const olt           = gv('r-olt');
  const port          = gv('r-port').trim();
  const sn            = gv('r-sn').trim();
  const type          = gv('r-type').trim() || (_regIsC620() ? '1ETH-bridge' : 'CDATA');
  const vlan          = gv('r-vlan').trim();
  const lead          = parseInt(gv('r-lead')) || 1;
  const line_profile    = type;  // type IS the line profile (ZTEG-F620G or CDATA)
  const service_profile = gv('r-profile').trim();
  const description     = gv('r-description').trim();
  const is4port         = line_profile === 'ZTEG-F620G' || (_regIsC620() && /^4ETH/i.test(line_profile));
  const useGem        = document.getElementById('r-gem')?.checked;

  if(!olt||!port||!sn||!vlan){ toast('Заполните OLT, порт, SN, VLAN','warn'); return; }
  if(REP.onu && REP.vlanChanged && !REP.confirmed) {
    toast('VLAN изменён. Подтвердите замену или очистите SN старой ONU для обычной регистрации.', 'warn');
    return;
  }
  if(!gv('r-lead').trim()) { toast('Нет свободных мест на порту — регистрация невозможна','err'); return; }

  // Pre-compute clip text from port/lead — copy NOW while page has focus
  const _portM = port.match(/(\d+)\/(\d+)$/);

  const eth_vlans = {};
  if(is4port) {
    [1,2,3,4].forEach(n => { const v=gv(`r-eth${n}`); if(v) eth_vlans[`eth${n}`]=v; });
  }
  const gem_services = [];
  if(useGem) {
    document.querySelectorAll('#r-gem-rows > div').forEach(row => {
      const id = row.id.replace('gem-row-','');
      const name = gv(`gem-n-${id}`), v = gv(`gem-v-${id}`);
      if(name && v) gem_services.push({name, vlan: v});
    });
  }

  // Replace mode: use lead from found ONU, send replace=true
  const is_replace = REP.confirmed && REP.onu && REP.lead !== null;
  const effective_lead = is_replace ? REP.lead : lead;

  // Copy NOW (still inside the click gesture): "плата X порт Y ону N" + diag link
  if(_portM) {
    const _pc = `плата ${_portM[1]} порт ${_portM[2]} ону ${effective_lead}`;
    const _lk = _diagLink(olt, `${port.replace(/^gpon[-_]olt[-_]/, '')}:${effective_lead}`);
    _cpTextFallback(_lk ? `${_pc}\n${_lk}` : _pc);
  }


  setBtnLoad('btn-r-reg', true, '✅ Зарегистрировать');
  termClear('r-term');
  document.getElementById('r-post-actions')?.classList.add('h');
  document.getElementById('r-sig-card')?.classList.add('h');
  // Remove stale options that got added to profile selects (e.g. 'OK' from reg output)
  ['r-profile'].forEach(id => {
    const sel = document.getElementById(id);
    if(!sel) return;
    [...sel.options].forEach(o => {
      // Valid profile names: alphanumeric, dash, underscore only
      if(o.value && !/^[\w\-]+$/.test(o.value)) o.remove();
    });
  });
  termPrint('r-term', is_replace
    ? `⏳ Замена: удаляем ${REP.onu}, регистрируем ${sn}...`
    : `⏳ Регистрация ${sn}...`);
  try{
    const d = await POST('/reg/register', {
      olt, olt_port:port, sn, type, vlan,
      lead: effective_lead,
      line_profile, service_profile, simple_profile: !service_profile && _regProfileManual,
      description,
      interface_cmds: (document.getElementById('r-iface-cmds')?.value||'').trim(),
      pon_mng_cmds: (document.getElementById('r-ponmng-cmds')?.value||'').trim(),
      pon_mng_extra: (document.getElementById('r-pon-mng-extra')?.value||'').trim(),
      eth_vlans, gem_services, is_4port:is4port,
      replace: is_replace,
    });
    const filtered = _filterRegOutput(d.result);
    const hasOltError = /^%Error\s+(?!20200)/m.test(d.result || '');
    if(hasOltError) {
      termPrint('r-term', `⚠️ Зарегистрирован с ошибками: ${d.onu_iface}\n${filtered}`);
      toast('ONU зарегистрирован с ошибками OLT — проверьте лог', 'warn');
    } else {
      termPrint('r-term', `✅ Зарегистрирован: ${d.onu_iface}\n${filtered}`);
      toast('ONU зарегистрирован: '+d.onu_iface, 'ok');
    }
    S.regOlt=olt; S.regOnuIface=d.onu_iface; S.regSn=sn;

    const _m = d.onu_iface.match(/gpon-onu_\d+\/(\d+)\/(\d+):(\d+)/);
    const clipText = _m ? `плата ${_m[1]} порт ${_m[2]} ону ${_m[3]}` : d.onu_iface;
    const _lkDone = _diagLink(olt, d.onu_iface);
    const clipFull = _lkDone ? `${clipText}\n${_lkDone}` : clipText;

    // Show copy button + diag link below terminal
    const actEl = document.getElementById('r-post-actions');
    if(actEl) {
      actEl.innerHTML = `
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px">
          <button class="btn bg bsm" onclick="cpText(this.dataset.clip)" data-clip="${E(clipFull)}">
            📋 ${E(clipText)}
          </button>
          <button class="btn bg bsm" onclick="regHistOpenDiag('${EA(olt)}','${EA(d.onu_iface)}')">
            🔍 Диагностика
          </button>
          <button class="btn bg bsm" onclick="cpText(_diagLink('${EA(olt)}','${EA(d.onu_iface)}'))">
            🔗 Ссылка
          </button>
        </div>`;
      actEl.classList.remove('h');
    }
    show('r-sig-card');
    document.getElementById('r-sig-st').textContent='ожидание online...';
    document.getElementById('r-sig-hint').textContent='ONU может появиться через 30–90с';
    // Reset all fields for next registration
    REP.onu = null; REP.lead = null; REP.confirmed = false;
    gv2('r-sn', '');
    gv2('r-lead', '');
    gv2('r-description', '');
    gv2('r-vlan', '');
    _regResetProfileChoice();
    // Reset type to default (keep port — user likely registers on same port)
    // gv2('r-type', '');  // keep type — usually same ONU type on same port
    // Reset checkboxes
    const _4pEl = document.getElementById('r-4port');
    if(_4pEl && _4pEl.checked) { _4pEl.checked = false; toggle4port(); }
    const _gemEl = document.getElementById('r-gem');
    if(_gemEl && _gemEl.checked) { _gemEl.checked = false; toggleGem(); }
    // Clear GEM rows
    const _gemRows = document.getElementById('r-gem-rows');
    if(_gemRows) { _gemRows.innerHTML = ''; S.gemRowCount = 0; }
    // Clear pon-mng-extra
    const _pmEl = document.getElementById('r-pon-mng-extra');
    if(_pmEl) _pmEl.value = '';
    document.getElementById('r-replace-block')?.classList.add('h');
    gv2('r-replace-sn', '');
    const _repCb = document.getElementById('r-replace-cb');
    if(_repCb) { _repCb.checked = false; }
    REP.onu = null; REP.lead = null; REP.confirmed = false;
    document.getElementById('r-replace-status')?.classList.add('h');
    _regClearEdited();
    regUpdatePreview();
    regPollStart();
  }catch(e){
    const msg = e.message || 'Неизвестная ошибка';
    termPrint('r-term', '❌ ' + msg);
    // Extract ONU iface from error message for quick diag link
    const onuMatch = msg.match(/gpon-onu_[\d/]+:\d+/);
    if(onuMatch) {
      toast(`❌ ${msg}`, 'err', 8000);
      const actEl = document.getElementById('r-post-actions');
      if(actEl) {
        actEl.innerHTML = `<div style="display:flex;gap:8px;align-items:center;margin-top:8px">
          <button class="btn be bsm" onclick="regHistOpenDiag('${EA(olt)}','${EA(onuMatch[0])}')">
            🔍 Диагностика ${E(onuMatch[0])}
          </button></div>`;
        actEl.classList.remove('h');
      }
    } else {
      toast('Ошибка: ' + msg, 'err');
    }
  }finally{setBtnLoad('btn-r-reg',false,'✅ Зарегистрировать');}
}

function regPollStart(){
  if(S.regPollTimer) clearInterval(S.regPollTimer);
  let att=0;
  S.regPollTimer=setInterval(async()=>{
    att++;
    if(!S.regOnuIface||att>24){clearInterval(S.regPollTimer);
      if(att>24)document.getElementById('r-sig-st').textContent='таймаут';return;}
    try{
      const d=await POST('/diag/signal_poll',{olt:S.regOlt,onu_addr:S.regOnuIface});
      if(d.online){
        clearInterval(S.regPollTimer);
        document.getElementById('r-sig-st').textContent='✅ Online';
        document.getElementById('r-sig-hint').textContent='';
        renderSigs('r-sigs',d.signals); toast('ONU вышел в онлайн!','ok');
        // Fast path: save signal immediately if client is still here
        // Server also polls independently — safe if client disconnects
        POST('/reg/save_signal',{
          olt: S.regOlt,
          onu_iface: S.regOnuIface,
          sn: S.regSn || '',
        }).catch(()=>{});
      } else {
        document.getElementById('r-sig-st').textContent=`ожидание... (${att*5}с)`;
        document.getElementById('r-sigs').innerHTML='<div style="color:var(--txt3);font-size:11px">Нет сигнала...</div>';
      }
    }catch(e){}
  },5000);
}

// ════════════════════════════════════
// COPY ONU
// ════════════════════════════════════

const _cpOriginalVlanConfigs = new WeakMap();

function _cpTrackOnu(onu) {
  const row = {...onu, checked: true};
  _cpOriginalVlanConfigs.set(row, {
    interface_lines: [...(onu.interface_lines || [])],
    pon_mng_lines: [...(onu.pon_mng_lines || [])],
    vport_lines: [...(onu.vport_lines || [])],
  });
  return row;
}

function cpSrcChange(val) {
  // SN mode source toggle
  const oxdDiv = document.getElementById('cp-src-oxidized');
  if(oxdDiv) oxdDiv.classList.toggle('h', val !== 'oxidized');
}

function cpPortSrcChange(val) {
  // Port mode source toggle
  const note = document.getElementById('cp-port-oxd-note');
  if(note) note.classList.toggle('h', val !== 'oxidized');
}

function cpModeChange(mode) {
  document.getElementById('cp-mode-sn').classList.toggle('h',   mode !== 'sn');
  document.getElementById('cp-mode-port').classList.toggle('h', mode !== 'port');
}

async function cpPasteSnFromClipboard() {
  try {
    const text = await navigator.clipboard.readText();
    const area = document.getElementById('cp-s-sns-area');
    const cur  = area.value.trim();
    area.value = cur ? cur + '\n' + text.trim() : text.trim();
  } catch(e) { toast('Нет доступа к буферу — вставьте вручную (Ctrl+V)', 'warn'); }
}

async function copyRead() {
  const olt  = document.getElementById('cp-s-olt').value;
  const mode = document.querySelector('input[name="cp-mode"]:checked')?.value || 'sn';
  if(!olt) { toast('Выберите OLT', 'warn'); return; }

  setBtnLoad('btn-cp-read', true, '📥 Прочитать');
  S.copyOnus = [];
  hide('cp-list-card');

  try {
    let d;
    if(mode === 'sn') {
      const raw  = document.getElementById('cp-s-sns-area').value;
      const sns  = raw.split('\n').map(s => s.trim()).filter(Boolean);
      if(!sns.length) { toast('Введите хотя бы один серийный номер', 'warn'); return; }
      const src = document.querySelector('input[name="cp-src"]:checked')?.value || 'telnet';
      if(src === 'oxidized') {
        // No OLT needed — Oxidized knows where each SN lives
        termPrint('cp-term', `⏳ Получение ${sns.length} ONU из Oxidized...`);
        d = await POST('/copy/read_by_sn_oxidized', {sns});
      } else {
        termPrint('cp-term', `⏳ Поиск ${sns.length} ONU по SN (telnet)...`);
        d = await POST('/copy/read_by_sn', {olt, sns});
      }
    } else {
      const port    = _normPortField('cp-s-port');
      const phase   = document.querySelector('input[name="cp-phase"]:checked')?.value || 'all';
      const portSrc = document.querySelector('input[name="cp-port-src"]:checked')?.value || 'telnet';
      if(!port) { toast('Укажите порт', 'warn'); return; }
      if(portSrc === 'oxidized') {
        termPrint('cp-term', `⏳ Список ONU с OLT, конфиги из Oxidized (${port}, фильтр: ${phase})...`);
        d = await POST('/copy/read_port_oxidized', {olt, olt_port: port, phase_filter: phase});
      } else {
        termClear('cp-term');
        termPrint('cp-term', `⏳ Чтение порта ${port} (фильтр: ${phase})...`);
        const r = await POST('/copy/read', {olt, olt_port: port, phase_filter: phase});
        if(r.error) throw new Error(r.error);
        // Wait for streaming result via Socket.IO
        d = await new Promise((resolve, reject) => {
          const tid = r.task_id;
          const onProg = (ev) => {
            if(ev.task_id !== tid) return;
            termPrint('cp-term', ev.msg);
            if(ev.done) {
              window._sock?.off('copy_read_progress', onProg);
              if(ev.error) reject(new Error(ev.error));
              else resolve({onus: ev.onus || [], errors: ev.errors || []});
            }
          };
          window._sock?.on('copy_read_progress', onProg);
          setTimeout(() => {
            window._sock?.off('copy_read_progress', onProg);
            reject(new Error('Таймаут чтения (5 мин)'));
          }, 300000);
        });
      }
    }

    if(d.errors?.length) {
      termPrint('cp-term', `⚠️ Ошибки:\n${d.errors.join('\n')}`);
    }
    // Show conflicts first — user must resolve them manually
    if(d.conflicts?.length) {
      _cpShowConflicts(d.conflicts, d.onus || []);
    }

    if(!d.onus?.length && !d.conflicts?.length) {
      toast('ONU не найдены', 'warn');
      termPrint('cp-term', (d.errors?.length ? '' : '❌ ONU не найдены'));
      return;
    }

    if(d.onus?.length) {
      S.copyOnus = d.onus.map(_cpTrackOnu);
      renderCopyTable();
      show('cp-list-card');
      const cntEl = document.getElementById('cp-cnt');
      if(cntEl) cntEl.textContent = d.onus.length;
    }

    const parts = [];
    if(d.onus?.length)      parts.push(`прочитано: ${d.onus.length}`);
    if(d.conflicts?.length) parts.push(`конфликтов: ${d.conflicts.length}`);
    if(d.errors?.length)    parts.push(`ошибок: ${d.errors.length}`);
    termPrint('cp-term', `✅ ${parts.join(', ')}`);
    toast(parts.join(', '), d.conflicts?.length ? 'warn' : 'ok');

  } catch(e) {
    toast('Ошибка: ' + e.message, 'err');
    termPrint('cp-term', '❌ ' + e.message, 'te');
  } finally {
    setBtnLoad('btn-cp-read', false, '📥 Прочитать');
  }
}

function renderCopyTable(){
  const tbody=document.getElementById('cp-tbody');
  tbody.innerHTML=S.copyOnus.map((o,i)=>{
    // Extract first VLAN from pon_mng_lines or interface_lines
    const vlan=extractVlan(o)||'';
    return `<tr>
      <td><input type="checkbox" ${o.checked?'checked':''} onchange="S.copyOnus[${i}].checked=this.checked"></td>
      <td class="mono" style="font-size:10px">${E(o.onu_port)}</td>
      <td class="mono">${E(o.sn)}</td>
      <td>${E(o.type)}</td>
      <td style="font-size:10px;color:var(--acc)">${E(vlan)}</td>
      <td><button class="btn bg bic bsm" onclick="openEdit(${i})">✏️</button></td>
    </tr>`;}).join('');
}

function extractVlan(o){
  const lines=[...(o.pon_mng_lines||[]),...(o.interface_lines||[]),...(o.vport_lines||[])];
  for(const l of lines){
    const m=l.match(/vlan\s+(\d+)/i)||l.match(/def-vlan\s+(\d+)/i)||l.match(/user-vlan\s+(\d+)/i);
    if(m)return m[1];
  }
  return '';
}

function cpCheckAll(cb){S.copyOnus.forEach(o=>o.checked=cb.checked);renderCopyTable();}

function cpAllGlobVlan(){openModal('gvlan-modal');}
function gvlanApply(){
  const nv=gv('gvlan-val').trim();
  if(!nv){toast('Введите VLAN','warn');return;}
  if(!/^\d{1,4}$/.test(nv)||+nv<1||+nv>4094){toast('VLAN должен быть от 1 до 4094','warn');return;}
  S.copyOnus.forEach((o,i)=>{
    if(!o.checked)return;
    const rep=line=>line
      .replace(/(vlan\s+)\d+/gi,`$1${nv}`)
      .replace(/(def-vlan\s+)\d+/gi,`$1${nv}`)
      .replace(/(user-vlan\s+)\d+/gi,`$1${nv}`)
      .replace(/(up-vlan\s+)\d+/gi,`$1${nv}`);
    S.copyOnus[i].interface_lines=(o.interface_lines||[]).map(rep);
    S.copyOnus[i].pon_mng_lines=(o.pon_mng_lines||[]).map(rep);
    S.copyOnus[i].vport_lines=(o.vport_lines||[]).map(rep);
  });
  closeModal('gvlan-modal');
  renderCopyTable();
  toast('VLAN обновлён у выбранных ONU','ok');
}

function openEdit(i){
  S.editIdx=i; const o=S.copyOnus[i];
  document.getElementById('edit-sn-lbl').textContent=o.sn;
  gv2('edit-sn',o.sn); gv2('edit-type',o.type); gv2('edit-prof',o.profile||'line simple');
  document.getElementById('edit-iface').value=(o.interface_lines||[]).join('\n');
  document.getElementById('edit-pon').value=(o.pon_mng_lines||[]).join('\n');
  openModal('edit-modal');
}

function editSave(){
  const i=S.editIdx; if(i===null)return;
  S.copyOnus[i].sn=gv('edit-sn'); S.copyOnus[i].type=gv('edit-type');
  S.copyOnus[i].profile=gv('edit-prof');
  S.copyOnus[i].interface_lines=document.getElementById('edit-iface').value.split('\n').map(l=>l.trim()).filter(Boolean);
  S.copyOnus[i].pon_mng_lines=document.getElementById('edit-pon').value.split('\n').map(l=>l.trim()).filter(Boolean);
  renderCopyTable(); closeModal('edit-modal'); toast('Сохранено','ok');
}


let _cpCurrentConflicts = [];

function _cpShowConflicts(conflicts, existingOnus) {
  _cpCurrentConflicts = conflicts;
  let modal = document.getElementById('cp-conflicts-modal');
  if(modal) modal.remove();
  modal = document.createElement('div');
  modal.id = 'cp-conflicts-modal';
  modal.className = 'mbk';

  const cards = conflicts.map((c, ci) => {
    const isOxd = c.matches?.length && typeof c.matches[0] === 'object' && c.matches[0].olt_name;
    const opts  = c.matches.map((m, mi) => {
      const label = isOxd ? `${E(m.olt_name)}  ${E(m.onu_iface)}` : E(m);
      return `<option value="${mi}">${label}</option>`;
    }).join('');
    const previewId = `cp-cfprev-${c.sn.replace(/[^A-Z0-9]/g,'')}`;
    return `<div style="background:var(--s2);border:1px solid var(--b1);border-radius:6px;padding:10px;margin-bottom:10px">
      <div class="fr" style="align-items:center;gap:8px;margin-bottom:8px">
        <span class="mono" style="font-size:12px;font-weight:bold">${E(c.sn)}</span>
        <span style="font-size:10px;color:var(--warn)">⚠️ ${E(c.reason)}</span>
      </div>
      <div class="fr" style="gap:8px;align-items:center;flex-wrap:wrap">
        <select class="fc cp-conflict-sel" id="cp-conflict-sel-${E(c.sn)}" data-ci="${ci}"
          style="font-size:11px;max-width:320px">
          <option value="">— пропустить —</option>
          ${opts}
        </select>
        ${isOxd ? `<button class="btn bg bsm" id="btn-cfprev-${E(c.sn)}" data-ci="${ci}" data-previd="${previewId}"
          onclick="_cpLoadConflictPreviewIdx(${ci}, '${EA(previewId)}')">👁 Показать конфиги</button>` : ''}
      </div>
      <div id="${previewId}" class="h" style="margin-top:10px"></div>
    </div>`;
  }).join('');

  modal.innerHTML = `<div class="modal" style="min-width:600px;max-width:96vw;max-height:90vh;overflow-y:auto">
    <div class="mt">⚠️ Конфликты — ONU найдена в нескольких местах</div>
    <div style="font-size:11px;color:var(--txt3);margin-bottom:12px">
      Выберите нужный экземпляр для каждой ONU.
    </div>
    ${cards}
    <div class="mf" style="gap:8px;margin-top:14px">
      <button class="btn bp bsm" id="btn-cp-conflicts-apply">✅ Применить выбор</button>
      <button class="btn bg bsm" onclick="document.getElementById('cp-conflicts-modal').remove()">Закрыть</button>
    </div>
  </div>`;
  document.body.appendChild(modal);
  document.getElementById('btn-cp-conflicts-apply')
    .addEventListener('click', () => _cpResolveConflicts(_cpCurrentConflicts));
}

function _cpLoadConflictPreviewIdx(ci, previewId) {
  const c = _cpCurrentConflicts[ci];
  if(!c) return;
  const sel = document.querySelector(`.cp-conflict-sel[data-ci="${ci}"]`);
  const mi = sel ? parseInt(sel.value) : 0;
  const matches = c.matches;
  _cpLoadConflictPreview(c.sn, matches, previewId);
}

// Highlight selected option in preview
function _cpConflictSelChange(sn, sel, matches, previewId) {
  const pv = document.getElementById(previewId);
  if(!pv || pv.classList.contains('h')) return;
  // Highlight selected card
  pv.querySelectorAll('.cfprev-card').forEach((card, i) => {
    const selected = sel && sel.value && JSON.stringify(matches[i]) === sel.value;
    card.style.border = selected
      ? '2px solid var(--acc)'
      : '1px solid var(--b1)';
  });
}

async function _cpLoadConflictPreview(sn, matches, previewId) {
  const btn = document.getElementById(`btn-cfprev-${sn}`);
  const pv  = document.getElementById(previewId);
  if(!pv) return;

  if(btn) btn.textContent = '⏳ Загрузка...';
  try {
    const d = await POST('/copy/preview_conflict', {sn, matches});
    if(!d.previews?.length) {
      pv.innerHTML = '<div style="color:var(--err);font-size:11px">Нет данных</div>';
      pv.classList.remove('h');
      return;
    }

    // Get current selection to highlight
    const sel = document.getElementById(`cp-conflict-sel-${sn}`);

    // Side-by-side cards
    const cols = d.previews.map((p, i) => {
      const isSelected = sel?.value && JSON.stringify(matches[i]) === sel.value;
      const border = isSelected ? '2px solid var(--acc)' : '1px solid var(--b1)';
      const vlanBadge = p.vlan
        ? `<span class="badge binfo2" style="margin-left:6px">VLAN ${E(p.vlan)}</span>`
        : '<span style="color:var(--txt3);font-size:10px;margin-left:6px">VLAN ?</span>';

      const iface = p.iface_lines.join('\n') || '—';
      const pon   = p.pon_lines.join('\n')   || '—';

      return `<div class="cfprev-card" style="flex:1;min-width:220px;border:${border};
          border-radius:6px;padding:8px;background:var(--s3);cursor:pointer"
        onclick="
          const sel=document.getElementById('cp-conflict-sel-${EA(sn)}');
          if(sel){sel.value=JSON.stringify(${E(JSON.stringify(matches[i]))});}
          _cpConflictSelChange('${EA(sn)}',sel,${E(JSON.stringify(matches))}, '${EA(previewId)}')
        ">
        <div style="font-size:11px;font-weight:bold;margin-bottom:4px;color:var(--acc)">
          ${E(p.olt_name)}
        </div>
        <div style="font-size:10px;color:var(--txt3);margin-bottom:4px">
          ${E(p.onu_iface)}${vlanBadge}
        </div>
        <div style="font-size:10px;color:var(--txt2);margin-bottom:2px">Профиль: ${E(p.profile)}</div>
        <details style="margin-top:6px">
          <summary style="font-size:10px;color:var(--txt3);cursor:pointer">
            interface (${p.iface_lines.length} строк)
          </summary>
          <pre style="font-size:9px;color:var(--txt2);margin:4px 0 0;
                       white-space:pre-wrap;max-height:100px;overflow-y:auto">${E(iface)}</pre>
        </details>
        <details style="margin-top:4px">
          <summary style="font-size:10px;color:var(--txt3);cursor:pointer">
            pon-onu-mng (${p.pon_lines.length} строк)
          </summary>
          <pre style="font-size:9px;color:var(--txt2);margin:4px 0 0;
                       white-space:pre-wrap;max-height:100px;overflow-y:auto">${E(pon)}</pre>
        </details>
        <div style="font-size:10px;color:var(--acc);margin-top:6px;text-align:center">
          ${isSelected ? '✅ Выбрана' : 'Нажмите чтобы выбрать'}
        </div>
      </div>`;
    }).join('');

    pv.innerHTML = `<div style="display:flex;gap:8px;flex-wrap:wrap">${cols}</div>`;
    pv.classList.remove('h');
    if(btn) btn.textContent = '👁 Обновить';
  } catch(e) {
    pv.innerHTML = `<div style="color:var(--err);font-size:11px">Ошибка: ${E(e.message)}</div>`;
    pv.classList.remove('h');
    if(btn) btn.textContent = '👁 Показать конфиги';
  }
}

async function _cpResolveConflicts(conflicts) {
  const toAdd = [];
  const sels = document.querySelectorAll('.cp-conflict-sel');
  for(const sel of sels) {
    const ci = parseInt(sel.dataset.ci);
    if(isNaN(ci) || sel.value === '') continue;
    const c = conflicts[ci];
    if(!c) continue;
    const mi = parseInt(sel.value);
    const choice = c.matches[mi];
    if(choice === undefined) continue;

    const isOxd = typeof choice === 'object' && choice.olt_name;
    try {
      let d;
      if(isOxd) {
        d = await POST('/copy/read_by_sn_oxidized', {sns: [c.sn], _force_olt: choice.olt_name});
      } else {
        const olt = document.getElementById('cp-s-olt').value;
        d = await POST('/copy/read_by_sn', {olt, sns: [c.sn], _force_iface: choice});
      }
      if(d.onus?.length) toAdd.push(...d.onus.map(_cpTrackOnu));
    } catch(e) {
      toast(`Ошибка загрузки ${c.sn}: ${e.message}`, 'err');
    }
  }

  if(toAdd.length) {
    S.copyOnus = [...(S.copyOnus||[]), ...toAdd];
    renderCopyTable();
    show('cp-list-card');
    const cntEl = document.getElementById('cp-cnt');
    if(cntEl) cntEl.textContent = S.copyOnus.length;
    toast(`Добавлено из конфликтов: ${toAdd.length}`, 'ok');
  }
  document.getElementById('cp-conflicts-modal')?.remove();
}
function _cpGetVlanRules() {
  const rules = [];
  document.querySelectorAll('#cp-vlan-rules .cp-vlan-row').forEach(row => {
    const fv = row.querySelector('.cp-vlan-from')?.value?.trim();
    const tv = row.querySelector('.cp-vlan-to')?.value?.trim();
    if(fv && tv && fv !== tv) rules.push({from_vlan: fv, to_vlan: tv});
  });
  return rules;
}

function cpAddVlanRule(from_v='', to_v='') {
  const container = document.getElementById('cp-vlan-rules');
  const row = document.createElement('div');
  row.className = 'cp-vlan-row fr';
  row.style.cssText = 'gap:6px;margin-bottom:5px;align-items:center';
  row.innerHTML = `
    <div style="font-size:11px;color:var(--txt3)">VLAN</div>
    <input class="fc cp-vlan-from" type="number" min="1" max="4094"
      placeholder="100 (старый)" value="${E(from_v)}" style="max-width:90px"
      oninput="copyGenCmds()">
    <div style="font-size:11px;color:var(--txt3)">→</div>
    <input class="fc cp-vlan-to" type="number" min="1" max="4094"
      placeholder="200 (новый)" value="${E(to_v)}" style="max-width:90px"
      oninput="copyGenCmds()">
    <button class="btn be bic bsm"
      onclick="this.closest('.cp-vlan-row').remove();copyGenCmds()" title="Удалить правило">✕</button>`;
  container.appendChild(row);
}

async function copyWrite(){
  const olt=gv('cp-d-olt'),op=gv('cp-op'),notes=gv('cp-notes');
  let port=_normPortField('cp-d-port');
  if(port && !port.startsWith('gpon-olt_')) port = 'gpon-olt_' + port;
  const selected=S.copyOnus.filter(o=>o.checked);
  const vlan_rules = _cpGetVlanRules();
  if(!olt||!port){toast('Укажите цель','warn');return;}
  if(!selected.length){toast('Нет выбранных','warn');return;}
  const sel=selected.map(o=>({...o}));
  const original_vlan_configs=selected.map(o=>_cpOriginalVlanConfigs.get(o) || o);
  const rDesc = vlan_rules.length
    ? `\nЗамены VLAN: ${vlan_rules.map(r=>r.from_vlan+'→'+r.to_vlan).join(', ')}`
    : '';
  setBtnLoad('btn-cp-write',true,'Проверка VLAN');
  let taskStarted = false;
  try{
    const preview=await POST('/copy/generate',{olt,target_port:port,onus:sel,vlan_rules,original_vlan_configs});
    const unchanged=preview.unchanged_vlan_onus;
    if(!Array.isArray(unchanged)) throw new Error('Не удалось проверить изменение VLAN');
    let warning = '';
    if(unchanged.length) {
      const sns = unchanged.slice(0, 6).join(', ');
      const more = unchanged.length > 6 ? ` и ещё ${unchanged.length - 6}` : '';
      warning = `\n\n⚠️ Изменение VLAN не обнаружено у ${unchanged.length} ONU (${sns}${more}).`;
    }
    if(!confirm(`Записать ${sel.length} ONU на ${olt} ${port}?${rDesc}${warning}`))return;

    setBtnLoad('btn-cp-write',true,'📤 Записать');
    termClear('cp-term');
    termPrint('cp-term',`⏳ Запуск переноса ${sel.length} ONU...`);
    const operation_id = window.crypto?.randomUUID
      ? window.crypto.randomUUID()
      : `copy-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const d=await POST('/copy/write',{olt,target_port:port,onus:sel,operator:op,notes,vlan_rules,operation_id});
    if(d.error){ termPrint('cp-term','❌ '+d.error,'te'); toast('Ошибка: '+d.error,'err'); return; }
    const task_id = d.task_id;
    // Listen for progress via Socket.IO
    const onProgress = (ev) => {
      if(ev.task_id !== task_id) return;
      // Highlight OLT errors in output
      const cls = (ev.msg||'').includes('%Error') ? 'te' : '';
      termPrint('cp-term', ev.msg, cls);
      if(ev.done) {
        window._sock?.off('copy_progress', onProgress);
        setBtnLoad('btn-cp-write', false, '📤 Записать');
        if(ev.error) toast('Ошибка переноса: '+ev.error,'err');
        else toast(`Перенос завершён: ${sel.length} ONU`,'ok');
      }
    };
    window._sock?.on('copy_progress', onProgress);
    // Fallback timeout — release button after 5 min
    setTimeout(() => {
      window._sock?.off('copy_progress', onProgress);
      setBtnLoad('btn-cp-write', false, '📤 Записать');
    }, 300000);
    taskStarted = true;
  }catch(e){
    termPrint('cp-term','❌ '+e.message,'te');
    toast('Ошибка: '+e.message,'err');
  }finally{
    if(!taskStarted) setBtnLoad('btn-cp-write',false,'📤 Записать');
  }
}

async function copyGenCmds(){
  const port=_normPortField('cp-d-port'),sel=S.copyOnus.filter(o=>o.checked);
  if(!sel.length||!port){toast('Нет ONU или порта','warn');return;}
  const vlan_rules = _cpGetVlanRules();
  const d=await POST('/copy/generate',{olt:gv('cp-d-olt'),target_port:port,onus:sel,vlan_rules});
  document.getElementById('cp-cmds-term').textContent=d.commands;
  show('cp-cmds-card');
}


// ════════════════════════════════════
// ROGUE
// ════════════════════════════════════
async function rogueNow(){
  setBtnLoad('btn-rogue-check',true,'🔍 Проверить');
  try{await POST('/rogue/check_now',{});toast('Проверка запущена','ok');setTimeout(rogueLoad,3000);}
  catch(e){toast('Ошибка: '+e.message,'err');}
  finally{setBtnLoad('btn-rogue-check',false,'🔍 Проверить');}
}

async function rogueLoad(){
  if(document.hidden && !_uncfgNotifyOn()) return;
  try{
    const d=await GET('/rogue/status');
    _notifyNewUncfg(d.results);
    renderRogue(d.results, d.total);
  }catch(e){ console.warn('Uncfg poll failed', e); }
}

// Poll uncfg status periodically as fallback if SocketIO not firing
let _uncfgPollTimer = null;
function _startUncfgPoll() {
  if(_uncfgPollTimer) return;
  const interval = (S.settings?.rogue_check_interval || 300) * 1000;
  _uncfgPollTimer = setInterval(rogueLoad, Math.max(interval, 30000));
}
function _stopUncfgPoll() {
  if(_uncfgPollTimer) { clearInterval(_uncfgPollTimer); _uncfgPollTimer = null; }
}

function renderRogue(results, total){
  const el = document.getElementById('rogue-out');
  const keys = Object.keys(results || {});

  if(!keys.length){
    el.innerHTML = `<div class="empty"><div class="ei">📡</div>Нет данных — нажмите «Проверить»</div>`;
    return;
  }

  // Deduplicate OLTs with same SN set — keep only the one with more data or latest check
  // Build IP→name map from settings to detect same-host OLTs
  const oltByIp = {};
  (S.settings?.olts || []).forEach(o => { if(o.host) oltByIp[o.host] = (oltByIp[o.host] || []).concat(o.name); });
  const dupNames = new Set();
  Object.values(oltByIp).forEach(names => {
    if(names.length > 1) {
      // Keep first name, mark rest as duplicates
      names.slice(1).forEach(n => { if(results[n]) dupNames.add(n); });
    }
  });

  // Also deduplicate by SN within shown results
  const seenSNs = new Set();

  // Split: OLTs with uncfg ONU / OLTs clean (exclude known duplicates)
  const withOnus  = keys.filter(k => (results[k].rogues||[]).length > 0 && !dupNames.has(k));
  const withError = keys.filter(k => results[k].error && !dupNames.has(k));
  const clean     = keys.filter(k => !(results[k].rogues||[]).length && !results[k].error && !dupNames.has(k));

  let html = '';

  // --- Summary strip ---
  const totalUncfg = withOnus.reduce((s, k) => s + results[k].rogues.length, 0);
  html += `<div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:10px;font-size:11px">`;
  if(totalUncfg)
    html += `<span class="badge berr2">⚠️ Незарег.: ${totalUncfg} ONU на ${withOnus.length} OLT</span>`;
  if(withError.length)
    html += `<span class="badge bwarn2">❌ Ошибок: ${withError.length}</span>`;
  if(clean.length)
    html += `<span class="badge bok2">✅ Чисто: ${clean.length} OLT</span>`;
  html += `</div>`;

  // --- OLTs with uncfg ONU (always shown) ---
  for(const olt of withOnus){
    const res = results[olt];
    const onus = res.rogues || [];
    const ts = res.checked_at ? new Date(res.checked_at).toLocaleTimeString('ru') : '';
    html += `<div class="card" style="border-color:var(--err)">
      <div class="ct">
        ${E(olt)}
        <span class="badge berr2">${onus.length} незарег.</span>
        ${res.source === 'snmp'
          ? '<span class="badge binfo2" style="font-size:9px">SNMP</span>'
          : res.source === 'cache'
          ? '<span class="badge" style="font-size:9px;background:var(--s3)">кэш</span>'
          : '<span style="font-size:9px;color:var(--txt3)">telnet</span>'}
        <span style="margin-left:auto;font-size:10px;color:var(--txt3)">${ts}</span>
      </div>
      <div class="tw"><table style="table-layout:fixed;width:100%"><thead><tr>
        <th style="width:160px">Порт</th>
        <th style="width:170px">SN</th>
        <th style="width:160px">Модель</th>
        <th style="width:120px">Версия ПО</th>
        <th style="width:130px">Тип</th>
        <th style="width:80px"></th>
      </tr></thead><tbody>`;
    for(const r of onus){
      const stype = r.suggested_type || _resolveOnuType(r.model||'', S.settings?.onu_model_map||[], (_findKnownOlt(olt)||{}).vendor);
      html += `<tr>
        <td class="mono" style="font-size:10px">${E(r.port||'')}</td>
        <td class="mono" style="font-size:10px;color:var(--err)">${E(r.sn||'')}</td>
        <td style="font-size:10px;color:var(--txt3)">${E(r.model||'')}</td>
        <td style="font-size:10px;color:var(--txt3)">${E(r.version||'')}</td>
        <td style="font-size:10px;color:var(--ok)">${E(stype)}</td>
        <td>
          <button class="btn bp bsm" style="font-size:10px;white-space:nowrap"
            onclick="regGoToOlt('${EA(olt)}','${EA(r.port||'')}','${EA(r.sn||'')}','${EA(stype)}')">
            📝 Зарег.
          </button>
        </td>
      </tr>`;
    }
    html += `</tbody></table></div></div>`;
  }

  // --- OLTs with errors ---
  for(const olt of withError){
    const res = results[olt];
    html += `<div class="card" style="border-color:var(--warn)">
      <div class="ct">${E(olt)} <span class="badge bwarn2">ошибка</span></div>
      <div style="color:var(--err);font-size:11px">❌ ${E(res.error)}</div>
    </div>`;
  }

  // --- Clean OLTs — collapsed summary, no individual cards ---
  if(clean.length){
    html += `<details style="margin-top:6px">
      <summary style="cursor:pointer;font-size:11px;color:var(--txt3);padding:4px 0">
        ✅ ${clean.length} OLT без незарегистрированных ONU
      </summary>
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px">
        ${clean.map(olt => {
          const ts = results[olt].checked_at
            ? new Date(results[olt].checked_at).toLocaleTimeString('ru') : '';
          return `<span class="badge bok2" style="font-size:10px">${E(olt)}${ts ? ' '+ts : ''}</span>`;
        }).join('')}
      </div>
    </details>`;
  }

  el.innerHTML = html;

  // Badge in nav
  const badge = document.getElementById('rogue-badge');
  if(totalUncfg > 0){badge.textContent = totalUncfg; badge.classList.remove('h');}
  else badge.classList.add('h');

  // Last check time
  const last = Object.values(results)
    .filter(r => r.checked_at).map(r => r.checked_at).sort().pop();
  if(last) document.getElementById('rogue-last').textContent =
    _parseDbTime(last);
}

function regGoToOlt(olt, port, sn, suggested_type) {
  nav('reg', document.querySelector('.ni[onclick*="reg"]'));
  setTimeout(async () => {
    const oltSel = document.getElementById('r-olt');
    if(oltSel) { oltSel.value = olt; gv2('r-olt-search', olt); S.regOlt = olt; }
    await regSelect(port, sn, 0, suggested_type);
    toast(`Регистрация: ${olt} / ${sn}`, 'ok');
  }, 150);
}

// ════════════════════════════════════
// MIGRATIONS
// ════════════════════════════════════
async function migLoad(page){
  S.migPage=page;
  const p=new URLSearchParams({page,per_page:50,search:gv('mf-s')||'',
    source_olt:gv('mf-src')||'',target_olt:gv('mf-dst')||'',
    date_from:gv('mf-df')||'',date_to:gv('mf-dt')||''});
  try{const d=await GET('/migrations?'+p);renderMig(d);}catch(e){}
}

function renderMig(d){
  const tbody=document.getElementById('mig-tbody');
  if(!d.items.length){
    tbody.innerHTML=`<tr><td colspan="9"><div class="empty"><div class="ei">📜</div>Нет записей</div></td></tr>`;
  } else {
    tbody.innerHTML=d.items.map(m=>`<tr>
      <td style="font-size:10px;color:var(--txt3)">${_parseDbTime(m.timestamp)}</td>
      <td class="mono">${E(m.sn)}</td>
      <td style="color:var(--txt3)">${E(m.source_olt)}</td>
      <td class="mono" style="font-size:10px">${E(m.source_port)}</td>
      <td style="color:var(--acc)">${E(m.target_olt)}</td>
      <td class="mono" style="font-size:10px">${E(m.target_port)}</td>
      <td>${E(m.operator||'—')}</td>
      <td style="color:var(--txt3)">${E(m.notes||'—')}</td>
      <td><button class="btn be bsm bic" onclick="migDel(${m.id})">✕</button></td>
    </tr>`).join('');
  }
  document.getElementById('mig-total').textContent=`Всего: ${d.total}`;
  renderPag(d.total,d.per_page,d.page);
}

const _PAG_CBS = {};
function _pagInvoke(id, p) {
  if(_PAG_CBS[id]) _PAG_CBS[id](p);
}

function renderPag(idOrTotal, pageOrPer, pagesOrPage, cb) {
  // Two call signatures:
  // Old: renderPag(total, per, page)           → uses #mig-pag + migLoad
  // New: renderPag(containerId, page, pages, cb)
  let el, page, pages, onclick;
  if(typeof idOrTotal === 'string') {
    // New signature
    el     = document.getElementById(idOrTotal);
    page   = pageOrPer;
    pages  = pagesOrPage;
    if(typeof cb === 'function' && !cb.name) {
      _PAG_CBS[idOrTotal] = cb;
      onclick = p => `_pagInvoke('${EA(idOrTotal)}',${p})`;
    } else {
      delete _PAG_CBS[idOrTotal];
      const cbName = typeof cb === 'string' ? cb : cb.name;
      onclick = p => `${cbName}(${p})`;
    }
  } else {
    // Old signature
    el     = document.getElementById('mig-pag');
    pages  = Math.ceil(idOrTotal / pageOrPer);
    page   = pagesOrPage;
    onclick = p => `migLoad(${p})`;
  }
  if(!el) return;
  page = Number(page) || 1;
  pages = Number(pages) || 0;
  if(pages <= 1) { el.innerHTML = ''; return; }
  const pageNums = [];
  const start = Math.max(1, page - 2);
  const end = Math.min(pages, page + 2);
  if(start > 1) {
    pageNums.push(1);
    if(start === 3) pageNums.push(2);
    else if(start > 3) pageNums.push('…');
  }
  for(let p = start; p <= end; p++) pageNums.push(p);
  if(end < pages) {
    if(end === pages - 2) pageNums.push(pages - 1);
    else if(end < pages - 2) pageNums.push('…');
    pageNums.push(pages);
  }
  let h = '';
  if(page > 1) h += `<button class="pb" onclick="${onclick(page-1)}">‹</button>`;
  for(const p of pageNums) {
    if(p === '…') h += `<span class="pag-dots" style="color:var(--txt3);padding:0 3px;font-size:11px;user-select:none">…</span>`;
    else h += `<button class="pb ${p===page?'act':''}" onclick="${onclick(p)}">${p}</button>`;
  }
  if(page < pages) h += `<button class="pb" onclick="${onclick(page+1)}">›</button>`;
  el.innerHTML = h;
}

async function migDel(id){
  if(!confirm('Удалить запись?'))return;
  try{await DEL('/migrations/'+id);migLoad(S.migPage);toast('Удалено','ok');}
  catch(e){toast('Ошибка','err');}
}

function migReset(){
  ['mf-s','mf-df','mf-dt'].forEach(id=>{const e=document.getElementById(id);if(e)e.value='';});
  ['mf-src','mf-dst'].forEach(id=>{const e=document.getElementById(id);if(e)e.value='';});
  migLoad(1);
}

// ════════════════════════════════════
// UTILS
// ════════════════════════════════════
// get/set value
function gv(id){const e=document.getElementById(id);return e?e.value:'';}
function gv2(id,val){const e=document.getElementById(id);if(e)e.value=val;}

// show/hide
function show(id,yes=true){const e=document.getElementById(id);if(e)e.classList.toggle('h',!yes);}
function hide(id){show(id,false);}

// escape html (preserve numeric 0, match EA null-handling)
function E(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');}

// escape for JS string literal inside an HTML attribute: onclick="fn('${EA(v)}')"
function EA(s){return E(String(s==null?'':s).replace(/[^A-Za-z0-9 .,:\/@_-]/g,c=>'\\u'+('0000'+c.charCodeAt(0).toString(16)).slice(-4)));}

// button loading — sets text + spinner, no disabled (avoids spinner-stuck bug)
function setBtnLoad(id, on, label) {
  const btn = document.getElementById(id);
  if (!btn) return;
  if (on) {
    btn.classList.add('loading');
    btn.innerHTML = `<span class="sp"></span> ${label||'...'}`;
    btn.disabled = true;
  } else {
    btn.classList.remove('loading');
    btn.innerHTML = label||'';
    btn.disabled = false;
  }
}

function termClear(id){const e=document.getElementById(id);if(e)e.innerHTML='';}
function termPrint(id,text,cls){
  const el=document.getElementById(id);if(!el)return;
  const span=document.createElement('span');
  if(cls)span.className=cls;
  span.textContent=(el.textContent?'\n':'')+text;
  el.appendChild(span);el.scrollTop=el.scrollHeight;
}

function toast(msg, type='ok', duration=4500, copyText='', opts=null){
  const el=document.createElement('div');
  el.className=`toast ${type}${opts?.wide ? ' toast-wide' : ''}`;
  const onClick = opts?.onClick || (copyText ? () => cpText(copyText) : null);
  el.style.cursor = onClick ? 'pointer' : '';
  el.title = opts?.title || (copyText ? 'Нажмите чтобы скопировать' : '');
  const icon = document.createElement('span');
  icon.textContent = {ok:'✅',err:'❌',warn:'⚠️'}[type] || '•';
  const body = document.createElement('span');
  body.style.whiteSpace = 'pre-line';
  body.textContent = String(msg ?? '');
  el.append(icon, body);
  if(onClick) {
    el.onclick = () => { try { onClick(); } finally { el.remove(); } };
  }
  document.getElementById('toasts').appendChild(el);
  setTimeout(()=>el.remove(), duration);
}

function openModal(id){document.getElementById(id).classList.remove('h');}
function closeModal(id){document.getElementById(id).classList.add('h');}

// COPY TEXT — fixed version
function macCellDblClick(td) {
  const mac    = td.dataset.mac    || '';
  const vendor = td.dataset.vendor || '';
  const monUrl = (S.settings?.monitor_url || '').trim();
  const isNag  = vendor.toUpperCase().includes('NAGTECH');

  // Debug — remove after fix confirmed
  console.log('[MAC dbl]', {mac, vendor, monUrl, isNag});

  if(isNag && monUrl) {
    openNagtechMac(mac);
  } else if(isNag && !monUrl) {
    toast(`NAGTECH (${vendor}) — укажите Monitor URL в Настройках → Zabbix`, 'warn');
    cpText(mac);
  } else {
    cpText(mac);
    toast('MAC скопирован', 'ok');
  }
}

function macNavBtn(btn) {
  const td  = btn.closest('tr')?.querySelector('.mac-cell');
  const mac = td?.dataset.mac || '';
  openNagtechMac(mac);
}

function brasGoMac(mac) {
  nav('bras', document.querySelector('.ni[onclick*=bras]'));
  document.getElementById('bq').value = mac;
  brasSearch();
}

function openNagtechMac(mac) {
  const monUrl = (S.settings?.monitor_url || '').trim();
  if(!mac) return;
  if(!monUrl) {
    toast('Укажите Monitor URL в Настройках → Zabbix/NMS', 'warn');
    cpText(mac);
    return;
  }
  // Normalize MAC to aa:bb:cc:dd:ee:ff (lowercase with colons)
  const macNorm = mac.replace(/[^0-9a-fA-F]/g, '').toLowerCase()
    .replace(/(.{2})(?=.)/g, '$1:');
  window.open(monUrl.replace(/\/+$/, '') + `/#!/devices?filter=Q("MAC"%2C%20"${macNorm}")`, '_blank');
}

function _onMacDblClick(mac, vendor, ev) {
  ev && ev.stopPropagation();
  const monUrl = (S.settings?.monitor_url || '').trim();
  const isNagtech = (vendor||'').toUpperCase().includes('NAGTECH');
  if(isNagtech && !monUrl) {
    toast('NAGTECH: укажите URL мониторинга в Настройках', 'warn');
    cpText(mac);
    return;
  }
  if(monUrl && isNagtech) { openNagtechMac(mac); return; }
  cpText(mac);
  toast('MAC скопирован', 'ok');
}


// ════════════════════════════════════
// OXIDIZED OLT IMPORT
// ════════════════════════════════════

let _oxdImportCandidates = [];

async function oxdImportPreview() {
  const status = document.getElementById('oxd-import-status');
  openModal('oxd-import-modal');
  document.getElementById('oxd-import-tbody').innerHTML =
    '<tr><td colspan="5" style="text-align:center;padding:16px">⏳ Загружаем список из Oxidized...</td></tr>';
  if(status) status.textContent = '';

  try {
    const d = await POST('/oxidized/import_preview', {});
    if(d.error) { toast('Ошибка: '+d.error, 'err'); return; }
    _oxdImportCandidates = d.candidates || [];
    _renderOxdImportTable();
    if(status) status.textContent = `Найдено: ${d.total}`;
  } catch(e) {
    document.getElementById('oxd-import-tbody').innerHTML =
      `<tr><td colspan="5" style="color:var(--err);padding:12px">Ошибка: ${E(e.message)}</td></tr>`;
  }
}

function _renderOxdImportTable() {
  const tbody = document.getElementById('oxd-import-tbody');
  if(!_oxdImportCandidates.length) {
    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:12px;color:var(--txt3)">Нет кандидатов</td></tr>';
    return;
  }

  tbody.innerHTML = _oxdImportCandidates.map((c, i) => {
    // Determine row status
    let icon = '🟢', statusText = 'новый', rowStyle = '';
    if(c.ip_changed) {
      icon = '🔵'; statusText = `обновить IP (было: ${E(c.current_ip)})`;
    } else if(c.name_mismatch) {
      icon = '🟡'; statusText = `обновить имя (было: ${E(c.current_name)})`;
    } else if(c.alias_missing) {
      icon = '🔶'; statusText = `добавить алиас: ${E(c.oxd_name)}`;
    } else if(c.dup_ip && c.dup_name) {
      icon = '⚫'; statusText = 'без изменений'; rowStyle = 'color:var(--txt3)';
    }

    const hasAction = icon !== '⚫';
    const hostname  = c.hostname || c.oxd_name;

    return `<tr style="${rowStyle}">
      <td><input type="checkbox" class="oxd-import-cb" data-idx="${i}"
        ${hasAction ? 'checked' : ''} ${!hasAction ? 'disabled' : ''}></td>
      <td style="font-weight:${hasAction ? 600 : 400}">${E(hostname)}</td>
      <td class="mono" style="font-size:10.5px">${E(c.host)}</td>
      <td style="color:var(--txt3);font-size:10px">${E(c.oxd_name)}</td>
      <td>${icon} ${statusText}</td>
    </tr>`;
  }).join('');
}

function oxdImportToggleAll(cb) {
  document.querySelectorAll('.oxd-import-cb:not(:disabled)').forEach(c => c.checked = cb.checked);
}

async function oxdImportApply() {
  const mode = document.getElementById('oxd-import-mode').value;
  const checked = [...document.querySelectorAll('.oxd-import-cb:checked')]
    .map(cb => parseInt(cb.dataset.idx))
    .filter(i => !isNaN(i));

  if(!checked.length) { toast('Выберите хотя бы один OLT', 'warn'); return; }

  const selected = checked.map(i => _oxdImportCandidates[i]);
  setBtnLoad('btn-oxd-import-apply', true, '⏳ Применение...');
  try {
    const d = await POST('/oxidized/import_apply', {candidates: selected, mode});
    if(d.error) { toast('Ошибка: '+d.error, 'err'); return; }
    toast(`Добавлено: ${d.added}, обновлено: ${d.updated}, пропущено: ${d.skipped}`, 'ok');
    closeModal('oxd-import-modal');
    // Reload settings so OLT list updates
    await loadSettings();
    fillDropdowns();
    renderOltCfg();
  } catch(e) { toast('Ошибка: '+e.message, 'err'); }
  finally { setBtnLoad('btn-oxd-import-apply', false, '✅ Применить выбранные'); }
}

function _parseDbTime(str) {
  // DB stores datetime as 'YYYY-MM-DD HH:MM:SS' without timezone.
  // Server runs in UTC (typical Linux) — treat as UTC for display.
  if(!str || str === 'N/A') return str;
  // Append 'Z' to indicate UTC
  const d = new Date(str.replace(' ', 'T') + 'Z');
  if(isNaN(d)) return str;
  return d.toLocaleString('ru');
}


// ════════════════════════════════════
// ONU MODEL MAP settings
// ════════════════════════════════════

function renderModelMap(map) {
  const el = document.getElementById('cfg-onu-map-list') || document.getElementById('c-model-map-list');
  if(!el) return;
  if(!map || !map.length) { el.innerHTML = '<div style="color:var(--txt3);font-size:11px">Нет записей</div>'; return; }
  el.innerHTML = map.map((e, i) => `
    <div class="fr" style="gap:6px;margin-bottom:5px;align-items:center">
      <input class="fc" style="width:180px" value="${E(e.model)}" oninput="modelMapUpdate(${i},'model',this.value)" placeholder="F620G">
      <span style="color:var(--txt3)">→</span>
      <input class="fc" style="width:160px" value="${E(e.type)}" oninput="modelMapUpdate(${i},'type',this.value)" placeholder="ZTEG-F620G / 4ETH-bridge">
      <select class="fc" style="width:110px" onchange="modelMapUpdate(${i},'vendor',this.value)" title="Для какого OLT применять">
        <option value="" ${!e.vendor?'selected':''}>C320/C300</option>
        <option value="zte_c620" ${e.vendor==='zte_c620'?'selected':''}>C620</option>
      </select>
      <button class="btn be bic bsm" onclick="modelMapRemove(${i})">✕</button>
    </div>`).join('');
}

function modelMapUpdate(i, key, val) {
  if(!S.settings) return;
  S.settings.onu_model_map = S.settings.onu_model_map || [];
  if(S.settings.onu_model_map[i]) S.settings.onu_model_map[i][key] = val;
}

function modelMapAdd() {
  if(!S.settings) return;
  S.settings.onu_model_map = S.settings.onu_model_map || [];
  S.settings.onu_model_map.push({model: '', type: ''});
  renderModelMap(S.settings.onu_model_map);
}

function modelMapRemove(i) {
  if(!S.settings) return;
  S.settings.onu_model_map.splice(i, 1);
  renderModelMap(S.settings.onu_model_map);
}

// Same rules as parsers.resolve_onu_type on the server:
// entries without vendor → C320/C300 only, entries with vendor 'zte_c620' → C620 only.
const _C620_DEFAULT_MAP = [
  {model:'F620G',          type:'4ETH-bridge', vendor:'zte_c620'},
  {model:'POINT-ONU-XPON', type:'1ETH-bridge', vendor:'zte_c620'},
];
function _resolveOnuType(model, map, vendor) {
  if(!model) return '';
  const isC620 = (vendor||'') === 'zte_c620';
  const mu = model.toUpperCase();
  const entries = (map||[]).concat(isC620 ? _C620_DEFAULT_MAP : []);
  for(const e of entries) {
    if(isC620 !== ((e.vendor||'') === 'zte_c620')) continue;
    if(e.model && mu.includes(e.model.toUpperCase())) return e.type;
  }
  return '';
}


// ════════════════════════════════════
// REG — interface / pon-onu-mng preview
// ════════════════════════════════════

function _regIsC620() {
  const name = (document.getElementById('r-olt')||{}).value || '';
  const o = (S.settings?.olts||[]).find(x => x.name === name || (x.aliases||[]).includes(name));
  return (o?.vendor||'') === 'zte_c620';
}

function regUpdatePreview() {
  const port    = gv('r-port').trim();
  const vlan    = gv('r-vlan').trim();
  const lead    = gv('r-lead').trim() || '1';
  const desc    = gv('r-description').trim();
  const svcProf = document.getElementById('r-profile')?.value || '';
  const is4port = document.getElementById('r-4port')?.checked;
  const useGem  = document.getElementById('r-gem')?.checked;
  const portNum = port.replace('gpon-olt_', '');
  const onuIface = portNum ? `gpon-onu_${portNum}:${lead}` : '';

  if(!port || !vlan) {
    const ifSum = document.getElementById('r-iface-summary');
    const ponSum = document.getElementById('r-ponmng-summary');
    if(ifSum) ifSum.textContent = '';
    if(ponSum) ponSum.textContent = '';
    return;
  }

  // ── ZTE C620: vport section + pon-onu-mng (4ETH only) ──
  if(_regIsC620()) {
    const typ   = gv('r-type').trim();
    const is4   = /^4ETH/i.test(typ);
    const gems  = useGem ? _regGetGemServices() : [];
    let vl = [];
    if(gems.length)      gems.forEach((g,i) => vl.push(`service-port ${i+1} user-vlan ${g.vlan} vlan ${g.vlan}`));
    else if(is4)         vl.push(`service-port 1 user-vlan ${vlan} vlan ${vlan}`);
    else {
      vl.push(`service-port 1 user-vlan untagged vlan ${vlan}`);
      vl.push('port-identification operator-profile service-port 1 POINT');
    }
    const ex = (document.getElementById('r-iface-extra')?.value||'').trim();
    if(ex) vl = vl.concat(ex.split('\n').filter(l=>l.trim()));
    let pl = [];
    if(is4 || gems.length) {
      if(gems.length) gems.forEach((g,i) => pl.push(`service ${g.name} gemport ${i+1} vlan ${g.vlan}`));
      else pl.push(`service INET gemport 1 vlan ${vlan}`);
      for(let n=1; n<=(is4?4:1); n++) {
        const ev = (gv(`r-eth${n}`)||'').trim() || vlan;
        pl.push(`vlan port eth_0/${n} mode hybrid def-vlan ${ev}`);
      }
      const pe = (document.getElementById('r-pon-mng-extra')?.value||'').trim();
      if(pe) pl = pl.concat(pe.split('\n').filter(l=>l.trim()));
    }
    const ta1 = document.getElementById('r-iface-cmds'), ta2 = document.getElementById('r-ponmng-cmds');
    if(ta1 && ta1.dataset.userEdited !== '1') ta1.value = vl.join('\n');
    if(ta2 && ta2.dataset.userEdited !== '1') ta2.value = pl.join('\n');
    const s1 = document.getElementById('r-iface-summary'), s2 = document.getElementById('r-ponmng-summary');
    if(s1) s1.textContent = `(vport-${portNum}.${lead}:1)`;
    if(s2) s2.textContent = onuIface ? `(${onuIface})` : '';
    return;
  }

  // ── interface lines ──
  let ifaceLines = [];
  if(desc) ifaceLines.push(`description ${desc}`);

  // service-port lines
  if(useGem) {
    const gems = _regGetGemServices();
    if(gems.length) {
      gems.forEach((g,i) => ifaceLines.push(`service-port ${i+1} vport ${i+1} user-vlan ${g.vlan} vlan ${g.vlan}`));
    } else {
      ifaceLines.push(`service-port 1 vport 1 user-vlan ${vlan} vlan ${vlan}`);
    }
  } else if(is4port) {
    const ethVlans = [1,2,3,4].map(n => (gv(`r-eth${n}`)||'').trim() || vlan);
    ethVlans.forEach((ev, i) => {
      if(ev) ifaceLines.push(`service-port ${i+1} vport ${i+1} user-vlan ${ev} vlan ${ev}`);
    });
  } else {
    ifaceLines.push(`service-port 1 vport 1 user-vlan ${vlan} vlan ${vlan}`);
  }

  if(svcProf) {
    ifaceLines.push('port-identification format PPPOE vport 1');
    ifaceLines.push('port-identification sub-option remote-id enable vport 1');
    ifaceLines.push('pppoe-intermediate-agent enable vport 1');
  }

  const ifaceExtra = (document.getElementById('r-iface-extra')?.value||'').trim();
  if(ifaceExtra) ifaceLines = ifaceLines.concat(ifaceExtra.split('\n').filter(l=>l.trim()));

  // ── pon-onu-mng lines ──
  let ponLines = [];
  if(svcProf) {
    // Profile already configures pon-onu-mng — leave empty by default
    // User can still type manually if needed
    ponLines = [];
  } else if(is4port && !useGem) {
    const ethVlans = [1,2,3,4].map(n => (gv(`r-eth${n}`)||'').trim() || vlan);
    ethVlans.forEach((ev, i) => {
      const ep = `eth_0/${i+1}`;
      ponLines.push(`vlan-filter ethuni ${ep} pri 0 vlan ${ev}`);
      ponLines.push(`onu-vlan ethuni ${ep} up-mode add up-pri 0 up-vlan ${ev} down-mode untag`);
      ponLines.push(`vlan-filter-mode ethuni ${ep} tag-filter vlan-filter untag-filter transparent`);
    });
  } else if(useGem) {
    const gems = _regGetGemServices();
    if(gems.length > 1) {
      gems.forEach((g,i) => ponLines.push(`service ${g.name} gemport ${i+1} vlan ${g.vlan}`));
      ponLines.push('loop-detect ethuni eth_0/1 enable');
      ponLines.push('vlan port eth_0/1 mode hybrid');
      ponLines.push(`vlan port eth_0/1 vlan ${gems.map(g=>g.vlan).join(',')}`);
      gems.forEach((_,i) => ponLines.push(`vlan gemport ${i+1} mode hybrid`));
    } else if(gems.length === 1) {
      ponLines.push(`service ${gems[0].name} gemport 1 vlan ${gems[0].vlan}`);
      ponLines.push(`vlan port eth_0/1 mode hybrid def-vlan ${gems[0].vlan}`);
      ponLines.push('loop-detect ethuni eth_0/1 enable');
    } else {
      ponLines.push(`service INET gemport 1 vlan ${vlan}`);
      ponLines.push(`vlan port eth_0/1 mode hybrid def-vlan ${vlan}`);
      ponLines.push('loop-detect ethuni eth_0/1 enable');
    }
  } else if(!is4port && !useGem) {
    ponLines.push(`service INET gemport 1 vlan ${vlan}`);
    ponLines.push(`vlan port eth_0/1 mode hybrid def-vlan ${vlan}`);
    ponLines.push('loop-detect ethuni eth_0/1 enable');
  }

  const ponExtra = (document.getElementById('r-pon-mng-extra')?.value||'').trim();
  if(ponExtra) ponLines = ponLines.concat(ponExtra.split('\n').filter(l=>l.trim()));

  // Render into editable textareas
  // Only overwrite if user hasn't manually edited (track with data-auto)
  const ifaceTa = document.getElementById('r-iface-cmds');
  const ponTa   = document.getElementById('r-ponmng-cmds');
  const ifaceSumEl = document.getElementById('r-iface-summary');
  const ponSumEl   = document.getElementById('r-ponmng-summary');

  if(ifaceTa && ifaceTa.dataset.userEdited !== '1') ifaceTa.value = ifaceLines.join('\n');
  if(ponTa   && ponTa.dataset.userEdited   !== '1') ponTa.value   = ponLines.join('\n');
  if(ifaceSumEl) ifaceSumEl.textContent = onuIface ? `(${onuIface})` : '';
  if(ponSumEl)   ponSumEl.textContent   = onuIface ? `(${onuIface})` : '';
}

function _regMarkEdited(el) {
  el.dataset.userEdited = '1';
}
function _regClearEdited() {
  ['r-iface-cmds','r-ponmng-cmds'].forEach(id => {
    const el = document.getElementById(id);
    if(el) { delete el.dataset.userEdited; el.value = ''; }
  });
  document.getElementById('r-iface-edited')?.textContent && (document.getElementById('r-iface-edited').textContent = '');
  document.getElementById('r-ponmng-edited')?.textContent && (document.getElementById('r-ponmng-edited').textContent = '');
  // Re-generate preview after clearing manual edits
  regUpdatePreview();
}

function _regGetGemServices() {
  const gems = [];
  const rows = document.querySelectorAll('#r-gem-rows > div[id^="gem-row-"]');
  rows.forEach(row => {
    const i = row.id.replace('gem-row-','');
    const name = (document.getElementById(`gem-n-${i}`)?.value||'').trim();
    const v    = (document.getElementById(`gem-v-${i}`)?.value||'').trim();
    if(name && v) gems.push({name, vlan: v});
  });
  return gems;
}

function _filterRegOutput(raw) {
  // Remove ZTE noise: %Info 20272, %Error 20200, ^ marker, Invalid command
  // But KEEP other %Error lines — they indicate real problems
  return (raw || '').split('\n').filter(line => {
    const l = line.trim();
    if(!l) return false;
    if(l.startsWith('%Info')) return false;
    if(l.includes('Enter configuration commands')) return false;
    if(l.includes('one per line')) return false;
    if(l.includes('CTRL/Z')) return false;
    if(l === '^') return false;
    if(/^%Error 20200/.test(l)) return false;
    if(/^%Error.*Invalid input detected at/.test(l)) return false;
    if(l === 'Invalid command') return false;
    return true;
  }).join('\n').trim();
}

function cpText(text, notify = toast){
  if(!text){notify('Нечего копировать','warn');return;}
  // Modern clipboard API (requires HTTPS or localhost, must be in user gesture)
  if(navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text)
      .then(() => notify('Скопировано','ok'), () => _cpTextFallback(text, notify));
    return;
  }
  _cpTextFallback(text, notify);
}

function _cpTextFallback(text, notify = toast){
  const ta=document.createElement('textarea');
  ta.value=text;ta.style.position='fixed';ta.style.opacity='0';
  // A modal dialog makes elements outside it inert, including a clipboard textarea.
  const focus = document.activeElement;
  (document.querySelector('dialog[open]') || document.body).appendChild(ta);
  ta.focus({preventScroll:true});ta.select();
  let copied = false;
  try { copied = document.execCommand('copy'); } catch {}
  ta.remove();
  focus?.focus({preventScroll:true});
  if(copied) notify('Скопировано','ok');
  else notify('Ошибка копирования — скопируйте вручную','warn');
}

function fmtBytes(b){
  if(b===null||b===undefined)return'—';
  if(b<1024)return b+' B';
  if(b<1048576)return(b/1024).toFixed(1)+' KB';
  if(b<1073741824)return(b/1048576).toFixed(1)+' MB';
  return(b/1073741824).toFixed(2)+' GB';
}

function fmtBps(bytesPerSec){
  // bytes/sec → bits/sec
  const bps = bytesPerSec * 8;
  if(bps>=1e9) return(bps/1e9).toFixed(2)+' Gbps';
  if(bps>=1e6) return(bps/1e6).toFixed(2)+' Mbps';
  if(bps>=1e3) return(bps/1e3).toFixed(1)+' Kbps';
  return bps.toFixed(0)+' bps';
}
// ════════════════════════════════════
// DIAG — OLT search + SN search
// ════════════════════════════════════

let _oltSearchTimer = null;
let _oltDd = {items: [], idx: 0};

function diagOltSearch(q) {
  const dd = document.getElementById('d-olt-dropdown');
  const olts = S.settings?.olts || [];
  const ql = (q || '').trim().toLowerCase();
  const matches = ql ? olts.filter(o =>
    o.name.toLowerCase().includes(ql) || (o.host||'').includes(ql)
  ) : olts;
  _oltDd = {items: matches.map(o => o.name), idx: 0};

  if (!matches.length) { dd.classList.add('h'); return; }
  dd.classList.remove('h');
  dd.innerHTML = matches.map((o, i) => `
    <div data-i="${i}" style="padding:6px 10px;cursor:pointer;font-size:11px;border-bottom:1px solid var(--b1)"
      onmousedown="diagOltSelect('${EA(o.name)}','${EA(o.name)}')"
      onmouseover="_oltDdHl(${i})">
      <span style="color:var(--acc)">${E(o.name)}</span>
      <span style="color:var(--txt3);margin-left:6px">${E(o.host)}</span>
    </div>`).join('');
  _oltDdHl(0);
}

function _oltDdHl(i) {
  const dd = document.getElementById('d-olt-dropdown');
  if(!dd) return;
  _oltDd.idx = i;
  dd.querySelectorAll('[data-i]').forEach(el => {
    const on = +el.dataset.i === i;
    el.style.background = on ? 'var(--s3)' : '';
    if(on) el.scrollIntoView({block: 'nearest'});
  });
}

function diagOltKey(ev) {
  const dd = document.getElementById('d-olt-dropdown');
  const n = _oltDd.items.length;
  const open = dd && !dd.classList.contains('h');
  if(ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
    ev.preventDefault();
    if(!open) { diagOltSearch(gv('d-olt-search')); return; }
    if(!n) return;
    _oltDdHl((_oltDd.idx + (ev.key === 'ArrowDown' ? 1 : n - 1)) % n);
  } else if(ev.key === 'Enter') {
    if(!open || !n) return;
    ev.preventDefault();
    const name = _oltDd.items[_oltDd.idx] ?? _oltDd.items[0];
    diagOltSelect(name, name);
    document.getElementById('d-onu')?.focus();
  } else if(ev.key === 'Escape') {
    dd?.classList.add('h');
  }
}

function diagOltSelect(name, display) {
  const prevOlt = S.diagOlt;
  gv2('d-olt-search', display);
  document.getElementById('d-olt').value = name;
  document.getElementById('d-olt-dropdown').classList.add('h');
  S.diagOlt = name;
  // Clear ONU when OLT changes to avoid wrong commands
  if(prevOlt && prevOlt !== name) {
    gv2('d-onu', '');
    S.diagOnu = '';
  }
  _portSync();
  _syncOltTools();
  // Also sync reg/copy selects
  ['r-olt','cp-s-olt','cp-d-olt'].forEach(id => {
    const el = document.getElementById(id);
    if(el) el.value = name;
  });
}

function diagOltSearchClear() {
  gv2('d-olt-search','');
  document.getElementById('d-olt').value = '';
  _portSync();
  _syncOltTools();
  document.getElementById('d-olt-dropdown').classList.add('h');
}

// Close dropdown on outside click
document.addEventListener('click', e => {
  if(!e.target.closest('#d-olt-dropdown') && !e.target.closest('#d-olt-search'))
    document.getElementById('d-olt-dropdown')?.classList.add('h');
});

async function diagSearchBySn() {
  const olt = document.getElementById('d-olt').value || gv('d-olt-search');
  const sn  = gv('d-sn').trim();
  if(!olt){ toast('Выберите OLT','warn'); return; }
  if(!sn){  toast('Введите SN','warn'); return; }
  setBtnLoad('btn-sn-search', true, '🔍 SN');
  try {
    const d = await POST('/diag/search_by_sn', {olt, sn});
    if(!d.found?.length){
      toast(`ONU с SN ${sn} не найден`, 'warn');
    } else if(d.found.length === 1) {
      gv2('d-onu', d.found[0]);
      S.diagOnu = d.found[0];
      toast(`Найден: ${d.found[0]}`, 'ok');
    } else {
      // Multiple — show picker modal
      _showOnuPicker(d.found, sn);
    }
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-sn-search', false, '🔍 SN'); }
}

async function diagSearchByMac() {
  const olt = document.getElementById('d-olt').value || gv('d-olt-search');
  const raw = gv('d-mac').trim();
  if(!olt){ toast('Выберите OLT','warn'); return; }
  const hex = raw.replace(/[^0-9a-fA-F]/g, '').toLowerCase();
  if(hex.length !== 12){ toast('MAC: нужно 12 hex-символов','warn'); return; }
  const mac = `${hex.slice(0,4)}.${hex.slice(4,8)}.${hex.slice(8)}`;
  gv2('d-mac', mac);
  setBtnLoad('btn-mac-search', true, '🔍 MAC');
  try {
    const d = await POST('/diag/search_by_mac', {olt, mac});
    if(!d.found?.length){
      toast(`MAC ${mac} не найден на ${olt}`, 'warn');
    } else if(d.found.length === 1) {
      gv2('d-onu', d.found[0]);
      S.diagOnu = d.found[0];
      toast(`Найден: ${d.found[0]}`, 'ok');
    } else {
      _showOnuPicker(d.found, mac, 'MAC');
    }
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-mac-search', false, '🔍 MAC'); }
}

function _showOnuPicker(onus, sn, kind) {
  // Reuse a simple inline modal
  let existing = document.getElementById('onu-picker-modal');
  if(existing) existing.remove();
  const m = document.createElement('div');
  m.id = 'onu-picker-modal';
  m.className = 'mbk';
  m.innerHTML = `<div class="modal" style="min-width:320px">
    <div class="mt">Найдено ${onus.length} ONU с ${kind||'SN'} ${E(sn)}</div>
    <div style="display:flex;flex-direction:column;gap:5px;margin-bottom:14px">
      ${onus.map(o=>`<button class="btn bg" onclick="
        gv2('d-onu','${E(o)}');S.diagOnu='${E(o)}';
        document.getElementById('onu-picker-modal').remove();
        toast('Выбран: ${E(o)}','ok')
      ">${E(o)}</button>`).join('')}
    </div>
    <div class="mf"><button class="btn bg" onclick="document.getElementById('onu-picker-modal').remove()">Отмена</button></div>
  </div>`;
  document.body.appendChild(m);
}

// ════════════════════════════════════
// SIGNALS — filter by attenuation
// ════════════════════════════════════

// Attenuation = TX_OLT - RX_ONU (downstream) or TX_ONU - RX_OLT (upstream)
// Threshold: > 31 dB = bad
// GPON attenuation thresholds:
// < 28 dB — good (green), 28-31 dB — warning (yellow), > 31 dB — bad (red)
// Signal thresholds — overridden from S.settings after load
let ATTEN_WARN = 28;
let ATTEN_ERR  = 31;
let RX_WARN    = -25;
let RX_ERR     = -28;

function _applySignalThresholds() {
  const s = S.settings || {};
  ATTEN_WARN = s.atten_warn ?? 28;
  ATTEN_ERR  = s.atten_err  ?? 31;
  RX_WARN    = s.rx_warn    ?? -25;
  RX_ERR     = s.rx_err     ?? -28;
}

function _calcAtten(sigs) {
  const res = {};
  if(sigs.olt_tx !== undefined && sigs.onu_rx !== undefined)
    res.dn_atten = +(sigs.olt_tx - sigs.onu_rx).toFixed(2);
  else if(sigs.dn_atten !== undefined)
    res.dn_atten = sigs.dn_atten;
  if(sigs.onu_tx !== undefined && sigs.olt_rx !== undefined)
    res.up_atten = +(sigs.onu_tx - sigs.olt_rx).toFixed(2);
  else if(sigs.up_atten !== undefined)
    res.up_atten = sigs.up_atten;
  return res;
}

function _attenColor(atten) {
  if(atten === undefined) return 'var(--txt3)';
  if(atten > ATTEN_ERR)  return 'var(--err)';
  if(atten > ATTEN_WARN) return 'var(--warn)';
  return 'var(--ok)';
}

function _attenLabel(atten) {
  if(atten === undefined) return '';
  if(atten > ATTEN_ERR)  return `⚠️ > ${ATTEN_ERR} dB`;
  if(atten > ATTEN_WARN) return `${atten} dB`;
  return 'OK';
}

function renderSigsFiltered() { _renderSigsFull('d-sigs', S.diagSigData); }

function _renderSigsFull(containerId, sigs) {
  const el = document.getElementById(containerId);
  if(!el) return;
  const atten = _calcAtten(sigs);

  function sigColor(dbm) {
    if(dbm === undefined || dbm === null) return 'var(--txt3)';
    return dbm >= RX_WARN ? 'var(--ok)' : dbm >= RX_ERR ? 'var(--warn)' : 'var(--err)';
  }
  function attenColor(db) {
    if(db === undefined || db === null) return 'var(--txt3)';
    return db <= ATTEN_WARN ? 'var(--ok)' : db <= ATTEN_ERR ? 'var(--warn)' : 'var(--err)';
  }
  function sigColorNeutral(dbm) {
    // For OLT Rx — don't color by absolute level, always neutral
    return 'var(--txt2)';
  }
  function bar(dbm) {
    if(dbm === undefined) return '';
    const pct = Math.max(0, Math.min(100, ((dbm+40)/25)*100));
    const col = sigColor(dbm);
    return `<div class="sig-bar" style="flex:1"><div class="sig-fill" style="width:${pct}%;background:${col}"></div></div>`;
  }
  function sigRow(lbl, dbm, neutral, attenDb) {
    if(dbm === undefined) return '';
    // If attenDb provided — color by attenuation, else by absolute rx level
    const col = attenDb !== undefined ? attenColor(attenDb) : sigColor(dbm);
    const pct = Math.max(0, Math.min(100, ((dbm+40)/25)*100));
    return `<div style="display:flex;align-items:center;gap:8px;margin:3px 0">
      <div style="width:60px;font-size:10px;color:var(--txt3);text-align:right;flex-shrink:0">${lbl}</div>
      <div style="width:74px;font-size:13px;font-weight:600;color:${col};flex-shrink:0;font-family:monospace">${dbm} <span style="font-size:10px;font-weight:400">dBm</span></div>
      <div class="sig-bar" style="flex:1"><div class="sig-fill" style="width:${pct}%;background:${col}"></div></div>
    </div>`;
  }
  function attenRow(label, db) {
    if(db === undefined) return '';
    const col = attenColor(db);
    const lbl = _attenLabel(db);
    return `<div style="display:flex;align-items:center;gap:8px;margin:5px 0 2px 0;padding:4px 0;border-top:1px solid var(--b1)">
      <div style="width:60px;font-size:9px;color:var(--txt3);text-align:right;flex-shrink:0">${label}</div>
      <div style="font-size:12px;font-weight:700;color:${col};min-width:74px;flex-shrink:0;font-family:monospace">${db} <span style="font-size:10px;font-weight:400">dB</span></div>
      <div style="font-size:10px;color:${col}">${lbl}</div>
    </div>`;
  }
  function section(title, rows, attenDb, attenLabel) {
    const content = rows.filter(Boolean).join('');
    const att = attenDb !== undefined ? attenRow(attenLabel, attenDb) : '';
    if(!content && !att) return '';
    return `<div style="padding:8px 10px;background:var(--s2);border-radius:6px;margin-bottom:6px">
      <div style="font-size:9px;color:var(--txt3);text-transform:uppercase;letter-spacing:.8px;margin-bottom:4px">${title}</div>
      ${content}${att}
    </div>`;
  }

  const upAttenVal = atten.up_atten;
  const up = section('↑ Upstream  (ONU → OLT)',
    [sigRow('ONU Tx', sigs.onu_tx), sigRow('OLT Rx', sigs.olt_rx, false, upAttenVal)],
    upAttenVal, 'Затухание');

  const dnAttenVal = atten.dn_atten;
  const dn = section('↓ Downstream  (OLT → ONU)',
    [sigRow('OLT Tx', sigs.olt_tx), sigRow('ONU Rx', sigs.onu_rx, false, dnAttenVal)],
    dnAttenVal, 'Затухание');

  el.innerHTML = (up || dn)
    ? up + dn
    : '<div style="color:var(--txt3);font-size:11px;padding:8px">Нет данных</div>';
}

function diagSigsAll() {
  const s = S.diagSigData;
  const a = _calcAtten(s);
  const up = [
    s.olt_rx !== undefined ? `OLT Rx: ${s.olt_rx} dBm` : '',
    s.onu_tx !== undefined ? `ONU Tx: ${s.onu_tx} dBm` : '',
    a.up_atten !== undefined ? `↑ Затухание: ${a.up_atten} dB` : '',
  ].filter(Boolean).join('  ');
  const dn = [
    s.onu_rx !== undefined ? `ONU Rx: ${s.onu_rx} dBm` : '',
    s.olt_tx !== undefined ? `OLT Tx: ${s.olt_tx} dBm` : '',
    a.dn_atten !== undefined ? `↓ Затухание: ${a.dn_atten} dB` : '',
  ].filter(Boolean).join('  ');
  return [up, dn].filter(Boolean).join('\n');
}

function diagMacsText() {
  // Copy all MACs
  const rows = [...document.querySelectorAll('#d-mac-tbody tr')].map(tr => {
    const tds = [...tr.querySelectorAll('td')];
    return [tds[0]?.textContent, tds[1]?.textContent, tds[2]?.textContent]
      .filter(Boolean).join('\t');
  });
  return rows.join('\n');
}

// ════════════════════════════════════
// ZABBIX
// ════════════════════════════════════

let _zbxCandidates = [];

async function zabbixPreview() {
  // url/token: send current field values; if empty, backend uses saved settings
  const url    = gv('c-zbx-url').trim();
  const token  = gv('c-zbx-token').trim();
  const models = gv('c-zbx-models').split(',').map(x=>x.trim()).filter(Boolean);
  setBtnLoad('btn-zbx-preview', true, '🔍 Предпросмотр');
  try {
    const d = await POST('/zabbix/preview', {url, token, models});
    _zbxCandidates = d.candidates || [];
    const wrap = document.getElementById('zbx-preview-wrap');
    wrap.classList.remove('h');
    document.getElementById('zbx-preview-count').textContent = `Найдено: ${_zbxCandidates.length}`;
    const tbody = document.getElementById('zbx-tbody');
    tbody.innerHTML = _zbxCandidates.map((c,i) => {
      const dupIp   = c.dup_ip;
      const dupName = c.dup_name;
      // Row style: yellow bg if dup_ip (will be skipped on import), grey if only dup_name
      const rowStyle = dupIp
        ? 'background:rgba(247,162,79,.12)'
        : '';
      const dupBadge = dupIp
        ? `<span class="badge" style="background:rgba(247,162,79,.3);color:#f7a24f;margin-left:4px" title="Этот IP уже есть в OLT-списке — при импорте будет пропущен">⚠️ дубль IP</span>`
        : dupName
          ? `<span class="badge" style="background:rgba(100,100,255,.2);color:var(--acc);margin-left:4px" title="OLT '${E(c.dup_name)}' уже есть — IP ${E(c.dup_current_ip||'?')} → ${E(c.host)}">🔄 обновление IP</span>`
          : '';
      return `<tr style="${rowStyle}">
        <td><input type="checkbox" class="zbx-cb" data-i="${i}" ${dupIp ? '' : 'checked'}></td>
        <td>
          <input class="fc" style="padding:3px 6px;font-size:11px" value="${E(c.name)}"
            oninput="_zbxCandidates[${i}].name=this.value" title="Имя OLT (можно изменить)">
          <div style="font-size:9px;color:var(--txt3)">${E(c.tech_host||'')}${dupBadge}</div>
        </td>
        <td class="mono">${E(c.host)}</td>
        <td><span class="badge binfo2">${E(c.vendor)}</span></td>
        <td>${E(c.model)}</td>
        <td style="font-size:10px;color:var(--txt3);max-width:180px;overflow:hidden;text-overflow:ellipsis" title="${E(c.sysdescr)}">${E(c.sysdescr)}</td>
      </tr>`;
    }).join('');
    const dupCount = _zbxCandidates.filter(c => c.dup_ip).length;
    if(dupCount) toast(`Найдено ${_zbxCandidates.length} OLT, из них ${dupCount} дублей по IP (сняты галочки)`, 'warn');
    else toast(`Найдено ${_zbxCandidates.length} OLT`, 'ok');
    document.getElementById('btn-zbx-import').disabled = false;
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-zbx-preview', false, '🔍 Предпросмотр'); }
}

function zbxCheckAll(checked) {
  document.querySelectorAll('.zbx-cb').forEach(cb => cb.checked = checked);
}

async function zabbixImport() {
  const selected = _zbxCandidates.filter((_, i) => {
    const cb = document.querySelector(`.zbx-cb[data-i="${i}"]`);
    return cb && cb.checked;
  });
  if(!selected.length){ toast('Выберите OLT','warn'); return; }
  const mode = gv('zbx-mode');
  setBtnLoad('btn-zbx-import', true, '📥 Импорт...');
  try {
    const d = await POST('/zabbix/import', {candidates: selected, mode});
    const parts = [`Добавлено: ${d.added}`, `обновлено: ${d.updated}`, `пропущено: ${d.skipped}`];
    if(d.dup_ip_skipped) parts.push(`дублей IP пропущено: ${d.dup_ip_skipped}`);
    toast(parts.join(', '), 'ok');
    await loadSettings();
    fillDropdowns();
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-zbx-import', false, '📥 Импортировать выбранные'); }
}

// ════════════════════════════════════
// CLEAR BUTTONS for inputs (✕)
// ════════════════════════════════════
// Generic clear — for inputs without inline ✕, add data-clearable
document.addEventListener('DOMContentLoaded', () => {
  // Sync OLT search display when OLT select changes programmatically
  const dOlt = document.getElementById('d-olt');
  if(dOlt) dOlt.addEventListener('change', () => {
    const name = dOlt.options[dOlt.selectedIndex]?.text?.split(' (')[0] || '';
    gv2('d-olt-search', name !== '— OLT —' ? name : '');
  });
});

// ════════════════════════════════════
// API KEY MANAGEMENT
// ════════════════════════════════════

async function apiKeysLoad() {
  try {
    const d = await GET('/v1/keys');
    const tbody = document.getElementById('apikeys-tbody');
    if(!d.data?.length) {
      tbody.innerHTML = `<tr><td colspan="6"><div class="empty" style="padding:10px">Нет ключей</div></td></tr>`;
      return;
    }
    tbody.innerHTML = d.data.map(k => `<tr>
      <td><strong>${E(k.name)}</strong></td>
      <td><span class="badge ${k.role==='admin'?'binfo2':'bok2'}">${k.role}</span></td>
      <td style="font-size:10px;color:var(--txt3)">${E(k.created_at||'')}</td>
      <td>${k.enabled
        ? '<span class="badge bok2">активен</span>'
        : '<span class="badge berr2">отключён</span>'}</td>
      <td class="mono" style="font-size:10.5px;color:var(--txt3)">${E(k.key)}</td>
      <td style="display:flex;gap:4px">
        ${k.enabled
          ? `<button class="btn bw bsm" onclick="apiKeyRevoke('${EA(k.name)}','disable')">Откл.</button>`
          : `<button class="btn bok bsm" onclick="apiKeyRevoke('${EA(k.name)}','enable')">Вкл.</button>`}
        <button class="btn be bsm" onclick="apiKeyRevoke('${EA(k.name)}','delete')">✕</button>
      </td>
    </tr>`).join('');
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

async function apiKeyCreate() {
  const name = gv('apikey-name').trim();
  const role = gv('apikey-role');
  if(!name){ toast('Введите название','warn'); return; }
  try {
    const d = await POST('/v1/keys', {name, role});
    // Show full key once
    document.getElementById('apikey-new-val').textContent = d.data.key;
    document.getElementById('apikey-new-wrap').classList.remove('h');
    gv2('apikey-name', '');
    toast('Ключ создан', 'ok');
    apiKeysLoad();
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

async function apiKeyRevoke(name, action) {
  if(action === 'delete' && !confirm(`Удалить ключ "${name}"?`)) return;
  try {
    await api('DELETE', `/v1/keys/${encodeURIComponent(name)}`, {action});
    toast(action === 'delete' ? 'Ключ удалён' : action === 'disable' ? 'Ключ отключён' : 'Ключ активирован', 'ok');
    apiKeysLoad();
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

function cfgTab(id, el) {
  document.querySelectorAll('.cfg-sub').forEach(s => s.classList.add('h'));
  document.querySelectorAll('#p-cfg .stab').forEach(t => t.classList.remove('act'));
  document.getElementById('cfg-'+id).classList.remove('h');
  el.classList.add('act');
  if(id === 'apikeys') apiKeysLoad();
  if(id === 'onu-map') renderModelMap(S.settings?.onu_model_map || []);
  // Show global save button only for tabs without their own save button
  const hasSave = ['oxidized','onu-map','addrbook','pools','zabbix','apikeys','esb','signals'].includes(id);
  const globalSave = document.getElementById('btn-cfg-save');
  if(globalSave) globalSave.style.display = hasSave ? 'none' : '';
}

// ════════════════════════════════════
// REG — profile loading, SN/VLAN auto-detect
// ════════════════════════════════════

async function regLoadProfiles() {
  const olt = gv('r-olt');
  if(!olt){ toast('Выберите OLT','warn'); return; }
  setBtnLoad('btn-r-profiles', true, '📋');
  try {
    const d = await POST('/reg/profiles', {olt});
    const sel = document.getElementById('r-profile');
    const cur = sel.value;
    sel.innerHTML = '<option value="">simple (без remote профиля)</option>' +
      (d.profiles||[]).map(p => `<option value="${E(p)}" ${p===cur?'selected':''}>${E(p)}</option>`).join('');
    toast(`Профили загружены: ${(d.profiles||[]).length}`, 'ok');
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-r-profiles', false, '📋'); }
}

// A manual choice takes precedence over pending and delayed auto-detection.
let _regProfileManual = false;
let _regProfileRequest = 0;

function _regResetProfileChoice() {
  _regProfileRequest++;
  _regProfileManual = false;
  gv2('r-profile', '');
  document.getElementById('r-profile-warning').textContent = '';
}

function regVlanEdited() {
  const previous = gv('r-profile');
  const notice = document.getElementById('r-profile-warning');
  _regProfileRequest++;
  _regProfileManual = true;
  gv2('r-profile', '');
  if(!notice.textContent) {
    const change = previous ? `Вместо «${previous}» выбран` : 'Выбран';
    notice.textContent = `VLAN изменён вручную. ${change} simple (без remote профиля).`;
    if(previous) toast(notice.textContent, 'warn');
  }
  _regInvalidateVlanMatch();
  _regClearEdited();
}

function _regApplyProfilesAndVlan(d) {
  if(Array.isArray(d.profiles)) _regFillProfiles(d.profiles);
  if(d.line_profile) _regSetProfile('r-line-profile', d.line_profile);
  if(_regProfileManual) {
    regUpdatePreview();
    return;
  }
  _regSetProfile('r-profile', d.service_profile || '');
  if(d.vlan) {
    gv2('r-vlan', d.vlan);
    toast(`VLAN ${d.vlan} (профиль: ${d.service_profile||'—'})`, 'ok');
  }
  regUpdatePreview();
}

async function regSnChanged() {
  const sn = gv('r-sn').trim();
  if(sn.length < 4) return;
  const olt = document.getElementById('r-olt').value;

  // Reset type and hint — will be re-detected
  gv2('r-type', '');
  document.getElementById('r-type-hint').textContent = '';

  try {
    const d = await POST('/reg/detect', {sn, olt});
    if(gv('r-olt') !== olt || gv('r-sn').trim() !== sn) return;
    // Set type from line_profile (SNMP model map not available here)
    if(d.line_profile || d.onu_type) {
      gv2('r-type', d.onu_type || d.line_profile);
      document.getElementById('r-type-hint').textContent = '(по SN)';
    }
    _regApplyProfilesAndVlan(d);
  } catch(e) {}
}

async function regVlanFromProfile() {
  const request = ++_regProfileRequest;
  _regProfileManual = true;
  document.getElementById('r-profile-warning').textContent = '';
  _regClearEdited();
  const olt     = document.getElementById('r-olt').value;
  const profile = document.getElementById('r-profile').value;
  if(!profile) return;
  if(!olt) { toast('Выберите OLT', 'warn'); return; }
  try {
    const d = await POST('/reg/vlan_from_profile', {olt, profile});
    if(request !== _regProfileRequest || gv('r-olt') !== olt || gv('r-profile') !== profile) return;
    // Always update vlan field — even if empty string (clears stale value)
    gv2('r-vlan', d.vlan || '');
    _regClearEdited();
    if(d.vlan) toast(`VLAN ${d.vlan} ← профиль ${profile}`, 'ok');
    else toast(`Профиль ${profile}: VLAN не найден — введите вручную`, 'warn');
  } catch(e) {
    if(request === _regProfileRequest) toast('Ошибка получения VLAN: ' + e.message, 'err');
  }
}

async function regFreeLead() {
  const olt  = gv('r-olt');
  const port = gv('r-port').trim();
  if(!olt || !port || !port.startsWith('gpon-olt_')) return;
  setBtnLoad('btn-r-lead', true, '🎯');
  try {
    const d = await POST('/reg/free_lead', {olt, olt_port: port});
    if(d.lead) {
      gv2('r-lead', d.lead);
      document.getElementById('btn-r-reg').disabled = false;
      toast(`Свободный лид: ${d.lead}`, 'ok');
    } else {
      gv2('r-lead', '');
      document.getElementById('btn-r-reg').disabled = true;
      toast('Нет свободных мест на этом порту', 'err');
    }
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
  finally { setBtnLoad('btn-r-lead', false, '🎯'); }
}

// ════════════════════════════════════
// REG — OLT search (same pattern as diag)
// ════════════════════════════════════

function regOltSearch(q) {
  const dd = document.getElementById('r-olt-dropdown');
  const olts = S.settings?.olts || [];
  const ql = q.toLowerCase();
  const matches = q ? olts.filter(o =>
    o.name.toLowerCase().includes(ql) || (o.host||'').includes(ql)
  ) : olts;
  if(!matches.length) { dd.classList.add('h'); return; }
  dd.classList.remove('h');
  dd.innerHTML = matches.map(o => `
    <div style="padding:6px 10px;cursor:pointer;font-size:11px;border-bottom:1px solid var(--b1)"
      onmousedown="regOltSelect('${EA(o.name)}')"
      onmouseover="this.style.background='var(--s3)'"
      onmouseout="this.style.background=''">
      <span style="color:var(--acc)">${E(o.name)}</span>
      <span style="color:var(--txt3);margin-left:6px">${E(o.host)}</span>
    </div>`).join('');
}

function regOltSelect(name) {
  if(name !== gv('r-olt')) _regResetProfileChoice();
  gv2('r-olt-search', name);
  document.getElementById('r-olt').value = name;
  document.getElementById('r-olt-dropdown').classList.add('h');
  // Auto-load profiles from OLT
  regAutoLoadProfiles(name);
}

async function regAutoLoadProfiles(olt) {
  if(!olt) return;
  const sn = gv('r-sn').trim();
  if(sn.length >= 4) { await regSnChanged(); return; }
  try {
    const d = await POST('/reg/profiles', {olt});
    if(Array.isArray(d.profiles)) _regFillProfiles(d.profiles);
  } catch(e) {}
}

function regOltSearchClear() {
  _regResetProfileChoice();
  gv2('r-olt-search', '');
  document.getElementById('r-olt').value = '';
  document.getElementById('r-olt-dropdown').classList.add('h');
}

document.addEventListener('click', e => {
  if(!e.target.closest('#r-olt-dropdown') && !e.target.closest('#r-olt-search'))
    document.getElementById('r-olt-dropdown')?.classList.add('h');
});

// reg free_lead auto on port change
async function regFreeLeadAuto() {
  const olt  = document.getElementById('r-olt').value;
  const port = gv('r-port').trim();
  if(!olt || !port) return;
  // Normalize: gpon-olt_ prefix
  const oltPort = port.startsWith('gpon-olt_') ? port
                : port.startsWith('gpon-onu_') ? port.replace('gpon-onu_','gpon-olt_').split(':')[0]
                : `gpon-olt_${port}`;
  try {
    const d = await POST('/reg/free_lead', {olt, olt_port: oltPort});
    if(d.lead !== null && d.lead !== undefined) {
      gv2('r-lead', d.lead);
      document.getElementById('btn-r-reg').disabled = false;
    } else {
      gv2('r-lead', '');
      document.getElementById('btn-r-reg').disabled = true;
      toast('Все 128 мест заняты!', 'err');
    }
  } catch(e) {}
}

// Override regPortChanged to also auto-fetch lead
const _origRegPortChanged = typeof regPortChanged === 'function' ? regPortChanged : null;
function regPortChanged() {
  document.getElementById('r-type-hint').textContent = '';
  // Clear stale profile value when port changes
  const profSel = document.getElementById('r-profile');
  if(profSel && !_regProfileManual) profSel.value = '';
  regFreeLeadAuto();
  // Delay SN check slightly so free_lead completes first (avoid read buffer collision)
  const sn = gv('r-sn').trim();
  if(sn.length >= 4) setTimeout(() => regSnChanged(), 400);
}

// Override regLineProfileChanged
function regLineProfileChanged() {
  const lp = gv('r-line-profile');
  // Show/hide 4-port VLAN section based on line profile
  const is4 = lp === 'ZTEG-F620G';
  const el4 = document.getElementById('r-4port-section');
  if(el4) el4.classList.toggle('h', !is4);
}

// ════════════════════════════════════
// REG — Replace ONU workflow
// ════════════════════════════════════

// State: {onu, lead, replace_confirmed}
const REP = { onu: null, lead: null, confirmed: false, vlanChanged: false };

function _regInvalidateVlanMatch() {
  if(!REP.onu) return;
  REP.vlanChanged = true;
  REP.confirmed = false;
  const checkbox = document.getElementById('r-replace-confirm');
  if(checkbox) checkbox.checked = false;
  const status = document.getElementById('r-replace-vlan');
  if(status) status.textContent = '⚠️ VLAN изменён. Проверьте параметры и подтвердите замену ещё раз.';
}

async function regCheckReplace() {
  const olt         = document.getElementById('r-olt').value;
  const replace_sn  = gv('r-replace-sn').trim();
  const target_vlan = gv('r-vlan').trim();
  const sel_port    = gv('r-port').trim();  // already filled if ONU selected from list

  if(!olt)        { toast('Выберите OLT', 'warn'); return; }
  if(!replace_sn) { toast('Введите SN старой ONU', 'warn'); return; }

  setBtnLoad('btn-r-replace-check', true, '🔍 Найти');
  REP.onu = null; REP.lead = null; REP.confirmed = false;

  try {
    const d = await POST('/reg/check_replace', {
      olt,
      replace_sn,
      target_vlan,
      selected_port: sel_port,
    });

    const st = document.getElementById('r-replace-status');
    st.classList.remove('h');

    if(!d.found?.length) {
      st.style.background = 'rgba(247,79,79,.15)';
      st.innerHTML = `❌ ONU с SN <b>${E(replace_sn)}</b> не найдена на OLT`;
      return;
    }

    const onu = d.target_onu;
    // Extract lead from gpon-onu_X/X/X:N
    const leadMatch = onu.match(/:(\d+)$/);
    const lead = leadMatch ? parseInt(leadMatch[1]) : null;

    // Check if it's on same port as selected
    const onSamePort = d.same_port?.length > 0;

    if(d.found.length > 1 && !onSamePort) {
      // Multiple on different ports — show warning
      st.style.background = 'rgba(247,162,79,.15)';
      st.innerHTML = `⚠️ Найдено на нескольких портах:<br>` +
        d.found.map(o => `<code>${E(o)}</code>`).join('<br>') +
        `<br>Выбрана: <b>${E(onu)}</b>`;
    }

    // VLAN check
    let vlanHtml = '';
    if(d.config_vlans?.length) {
      if(d.vlan_match) {
        vlanHtml = `<span style="color:var(--ok)">✅ VLAN совпадает: ${d.config_vlans.join(', ')}</span>`;
      } else {
        vlanHtml = `<span style="color:var(--warn)">⚠️ VLAN в конфиге: <b>${d.config_vlans.join(', ')}</b> — текущий VLAN: <b>${E(target_vlan)||'не задан'}</b></span>`;
      }
    }

    const color = d.vlan_match ? 'rgba(61,220,132,.12)' : 'rgba(247,162,79,.15)';
    st.style.background = color;
    st.innerHTML = `✅ Найдена: <b>${E(onu)}</b>` +
      (onSamePort ? ' <span style="color:var(--ok)">(тот же порт)</span>' : ' <span style="color:var(--warn)">(другой порт)</span>') +
      `<br><span id="r-replace-vlan">${vlanHtml}</span>` +
      `<br><label class="chk-row" style="margin-top:6px">
        <input type="checkbox" id="r-replace-confirm" ${d.vlan_match ? 'checked' : ''}
          onchange="REP.confirmed=this.checked">
        Удалить <b>${E(onu)}</b> и зарегистрировать новую ONU на лиде <b>${lead}</b>
      </label>`;

    // Pre-fill port and lead
    const portFromOnu = 'gpon-olt_' + onu.replace('gpon-onu_','').split(':')[0];
    gv2('r-port', portFromOnu);
    if(lead !== null) gv2('r-lead', lead);

    REP.onu       = onu;
    REP.lead      = lead;
    REP.confirmed = !!d.vlan_match;
    REP.vlanChanged = false;
    if(target_vlan !== gv('r-vlan').trim()) _regInvalidateVlanMatch();

    // Refresh profile/vlan/lead based on new port
    regFreeLeadAuto();
    const sn = gv('r-sn').trim();
    if(sn.length >= 4) setTimeout(() => regSnChanged(), 400);

    // Show raw config in terminal
    termClear('r-term');
    termPrint('r-term', `--- ${onu} config ---\n${d.config_raw || 'нет данных'}`);

  } catch(e) {
    toast('Ошибка: ' + e.message, 'err');
  } finally {
    setBtnLoad('btn-r-replace-check', false, '🔍 Найти');
  }
}

function regReplaceClear() {
  REP.onu = null; REP.lead = null; REP.confirmed = false;
  document.getElementById('r-replace-status').classList.add('h');
}

// ════════════════════════════════════
// COPY — OLT search (source + dest)
// ════════════════════════════════════

function cpOltSearch(side, q) {
  const ddId = `cp-${side}-olt-dropdown`;
  const dd   = document.getElementById(ddId);
  const olts = S.settings?.olts || [];
  const ql   = q.toLowerCase();
  const matches = q ? olts.filter(o =>
    o.name.toLowerCase().includes(ql) || (o.host||'').includes(ql)
  ) : olts;

  if(!matches.length) { dd.classList.add('h'); return; }
  dd.classList.remove('h');
  dd.innerHTML = matches.map(o => `
    <div style="padding:6px 10px;cursor:pointer;font-size:11px;border-bottom:1px solid var(--b1)"
      onmousedown="cpOltSelect('${side}','${EA(o.name)}')"
      onmouseover="this.style.background='var(--s3)'"
      onmouseout="this.style.background=''">
      <span style="color:var(--acc)">${E(o.name)}</span>
      <span style="color:var(--txt3);margin-left:6px">${E(o.host)}</span>
    </div>`).join('');
}

function cpOltSelect(side, name) {
  document.getElementById(`cp-${side}-olt-search`).value = name;
  document.getElementById(`cp-${side}-olt`).value = name;
  document.getElementById(`cp-${side}-olt-dropdown`).classList.add('h');
}

function cpOltClear(side) {
  document.getElementById(`cp-${side}-olt-search`).value = '';
  document.getElementById(`cp-${side}-olt`).value = '';
  document.getElementById(`cp-${side}-olt-dropdown`).classList.add('h');
}

document.addEventListener('click', e => {
  ['s','d'].forEach(side => {
    const dd = document.getElementById(`cp-${side}-olt-dropdown`);
    const inp = document.getElementById(`cp-${side}-olt-search`);
    if(dd && inp && !e.target.closest(`#cp-${side}-olt-dropdown`) && e.target !== inp)
      dd.classList.add('h');
  });
});

// ════════════════════════════════════
// REG — lookup ONU by SN in DB
// ════════════════════════════════════

async function diagLookupSn() {
  // Called from SN search in diag — after finding ONU, also check DB for registration history
  const sn = gv('d-sn').trim();
  if(!sn) return;
  try {
    const d = await GET(`/migrations/locate?sn=${encodeURIComponent(sn)}`);
    if(!d.located) return;
    const gone = {deleted: ' — удалена', replaced: ' — заменена'}[d.event_type] || '';
    toast(`${sn} → ${d.olt} ${d.port}${gone} (${d.timestamp.slice(0,10)})`, 'ok');
  } catch(e) {}
}

// ════════════════════════════════════
// AUDIT panel — tabs + data loaders
// ════════════════════════════════════

function auditInit(tab, page = 1) {
  // Hide admin-only tabs for non-admins
  if(S.role !== 'admin') {
    document.querySelectorAll('.adm-only').forEach(el => el.classList.add('h'));
  }
  if (tab) return auditTab(tab.id.slice('atab-'.length), tab, page);
  return regHistLoad(1);
}

function auditTab(id, el, page = 1) {
  document.querySelectorAll('#p-mig .audit-sub').forEach(s => s.classList.add('h'));
  document.querySelectorAll('#audit-tabs .stab').forEach(t => t.classList.remove('act'));
  document.getElementById('asub-' + id).classList.remove('h');
  el.classList.add('act');
  // Lazy-load on first switch
  if(id === 'mig')  return migLoad(page);
  if(id === 'log')  return auditLogLoad(page);
  if(id === 'reg')  return regHistLoad(page);
}

// ── Registrations tab ─────────────────────────────────────────────────────────

async function regHistLoad(page) {
  S.regHistPage = page;
  const sn     = gv('rf-sn').trim();
  const olt    = document.getElementById('rf-olt')?.value    || '';
  const df     = gv('rf-df').trim();
  const dt     = gv('rf-dt').trim();
  const signal = document.getElementById('rf-signal')?.value || '';
  const per    = 50;

  const params = new URLSearchParams({page, per_page: per});
  if(sn)     params.set('sn', sn);
  if(olt)    params.set('olt', olt);
  if(df)     params.set('date_from', df);
  if(dt)     params.set('date_to', dt);
  if(signal) params.set('signal', signal);

  try {
    const d = await GET(`/reg/registered?${params}`);
    const tbody = document.getElementById('reg-hist-tbody');
    if(!d.rows?.length) {
      tbody.innerHTML = `<tr><td colspan="10"><div class="empty"><div class="ei">📭</div>Нет записей</div></td></tr>`;
    } else {
      tbody.innerHTML = d.rows.map(r => {
        const rx = r.signal_rx != null ? r.signal_rx.toFixed(2) : '—';
        const rxColor = r.signal_rx == null ? 'var(--txt3)'
          : r.signal_rx > RX_WARN ? 'var(--ok)'
          : r.signal_rx > RX_ERR  ? 'var(--warn)' : 'var(--err)';
        const rxIcon = r.signal_rx == null ? ''
          : r.signal_rx > RX_WARN ? '✅ '
          : r.signal_rx > RX_ERR  ? '⚠️ ' : '🔴 ';
        return `<tr>
          <td style="font-size:10px;color:var(--txt3);white-space:nowrap">${E((r.timestamp||'').slice(0,16))}</td>
          <td class="mono" style="font-size:10.5px">${E(r.sn)}</td>
          <td><span class="badge binfo2" style="cursor:pointer"
            onclick="document.getElementById('rf-olt').value='${EA(r.olt)}';regHistLoad(1)">${E(r.olt)}</span></td>
          <td class="mono" style="font-size:10px">${E(r.onu_iface)}</td>
          <td style="font-size:10px">${E(r.onu_type||'')}</td>
          <td>${E(r.vlan||'')}</td>
          <td style="font-size:10px;color:var(--txt3);max-width:120px;overflow:hidden;
              text-overflow:ellipsis;white-space:nowrap" title="${E(r.description||'')}"
            >${E(r.description||'')}</td>
          <td style="font-size:11px;color:${rxColor};white-space:nowrap">${rxIcon}${rx}</td>
          <td style="font-size:10px;color:var(--txt3)">${E(r.operator||'')}</td>
          <td style="white-space:nowrap">
            <button class="btn bg bic bsm" title="Диагностика"
              onclick="regHistOpenDiag('${EA(r.olt)}','${EA(r.onu_iface)}')">🔍</button>
            <button class="btn bg bic bsm" title="Найти в аудите"
              onclick="gv2('audit-sn-search','${E(r.sn)}');
                       nav('mig',document.querySelector('.ni[onclick*=mig]'));
                       auditInit();auditLocate()">📋</button>
          </td>
        </tr>`;
      }).join('');
    }
    const pages = Math.ceil((d.total||0) / per);
    document.getElementById('reg-hist-total').textContent =
      `Всего: ${d.total}` + (pages > 1 ? ` — стр. ${page} из ${pages}` : '');
    renderPag('reg-hist-pag', page, pages, regHistLoad);
  } catch(e) { console.error(e); }
}

function regHistReset() {
  ['rf-sn','rf-df','rf-dt'].forEach(id => gv2(id,''));
  ['rf-olt','rf-signal'].forEach(id => {
    const el = document.getElementById(id);
    if(el) el.value = '';
  });
  regHistLoad(1);
}

function oxdGoToCopy(olt, sn) {
  // Go to copy panel with SN pre-filled and source OLT set
  nav('copy', document.querySelector('.ni[onclick*="copy"]'));
  setTimeout(() => {
    cpOltSelect('s', olt);
    const snEl = document.getElementById('cp-s-sns-area');
    if(snEl) { snEl.value = sn; }
    toast(`Перенос: ${olt} / ${sn}`, 'ok');
  }, 150);
}

function regHistOpenDiag(olt, onu_iface) {
  nav('diag', document.querySelector('.ni[onclick*="diag"]'));
  // olt here is already the canonical name resolved server-side via aliases
  // Use diagOltSelect to set both select value and search field
  diagOltSelect(olt, olt);
  gv2('d-onu', onu_iface);
  S.diagOlt = olt; S.diagOnu = onu_iface;
  setTimeout(() => diagRun(), 150);
}

// Populate rf-olt filter from settings
function _fillRegHistOlts() {
  const sel = document.getElementById('rf-olt');
  if(!sel) return;
  const olts = S.settings?.olts || [];
  sel.innerHTML = '<option value="">Все</option>' +
    olts.map(o => `<option value="${E(o.name)}">${E(o.name)}</option>`).join('');
}

// ── Audit log tab ─────────────────────────────────────────────────────────────

async function auditLogLoad(page) {
  S.logPage = page;
  const q = gv('al-s').trim();
  const u = gv('al-u').trim();
  try {
    const params = new URLSearchParams({page, per_page: 50});
    if(q) params.set('search', q);
    if(u) params.set('username', u);
    const d = await GET('/audit?' + params);
    const tbody = document.getElementById('audit-log-tbody');
    const auditRows = d.rows || d.items || [];
    if(!auditRows.length) {
      tbody.innerHTML = `<tr><td colspan="6"><div class="empty"><div class="ei">📭</div>Нет записей</div></td></tr>`;
    } else {
      tbody.innerHTML = auditRows.map(r => `<tr>
        <td style="font-size:10px;color:var(--txt3)">${E((r.timestamp||'').slice(0,16))}</td>
        <td>${E(r.username||'')}</td>
        <td><span class="badge binfo2">${E(r.action||'')}</span></td>
        <td style="font-size:10.5px">${E(r.olt||'')}</td>
        <td style="font-size:10px;color:var(--txt3);max-width:220px;overflow:hidden;text-overflow:ellipsis"
          title="${E(r.detail||'')}">${E(r.detail||'')}</td>
        <td><span class="badge ${r.result==='ok'?'bok2':'berr2'}">${E(r.result||'ok')}</span></td>
      </tr>`).join('');
    }
    renderPag('audit-log-pag', page, Math.ceil((d.total||0)/50), auditLogLoad);
  } catch(e) { console.error(e); }
}

// rf-olt fill happens in renderCfg — no hook needed

// ════════════════════════════════════
// AUDIT — locate ONU by SN
// ════════════════════════════════════

async function auditLocate() {
  const sn = document.getElementById('audit-sn-search').value.trim();
  if(!sn) { toast('Введите серийный номер', 'warn'); return; }

  setBtnLoad('btn-audit-locate', true, '🎯 Найти');
  const res = document.getElementById('audit-locate-result');
  res.classList.remove('h');
  res.innerHTML = '⏳ Поиск...';

  try {
    const d = await GET(`/migrations/locate?sn=${encodeURIComponent(sn)}`);

    if(!d.located) {
      res.innerHTML = `<span style="color:var(--txt3)">❌ ONU <b>${E(sn)}</b> не найдена в базе</span>`;
      return;
    }

    const EV = {registration:['📝','зарегистрирована','Регистрация'], migration:['🚚','перенесена','Перенос'],
      deleted:['🗑','удалена','Удаление'], replaced:['♻️','заменена другой','Замена']};
    const [typeIcon, typeLabel] = EV[d.event_type] || EV.migration;
    const ts = (d.timestamp||'').slice(0, 16);

    // Build history table
    const histRows = (d.history||[]).map(h => {
      const [icon, , label] = EV[h.event_type] || EV.migration;
      const from = h.source_olt ? `${E(h.source_olt)} ${E(h.source_port||'')} →` : '';
      return `<tr>
        <td style="color:var(--txt3)">${E((h.timestamp||'').slice(0,16))}</td>
        <td>${icon} ${label}</td>
        <td>${from} <b>${E(h.olt)}</b> ${E(h.port||'')}</td>
        <td style="color:var(--txt3)">${E(h.operator||'')}</td>
      </tr>`;
    }).join('');

    res.innerHTML = `
      <div style="margin-bottom:8px">
        ${typeIcon} <b>${E(sn)}</b> — ${typeLabel} <b>${ts}</b>
        &nbsp;→&nbsp;
        <span style="color:var(--acc)"><b>${E(d.olt)}</b></span>
        <span class="mono" style="margin-left:4px">${E(d.port)}</span>
        <button class="btn bg bsm bic" style="margin-left:8px" title="Открыть в диагностике"
          onclick="regHistOpenDiag('${EA(d.olt)}','${EA(d.port)}')">🔍</button>
      </div>
      ${histRows ? `<details style="margin-top:6px">
        <summary style="cursor:pointer;color:var(--txt3);font-size:11px">История (${d.history.length})</summary>
        <table style="width:100%;margin-top:6px;font-size:11px">
          <thead><tr style="color:var(--txt3)"><th>Дата</th><th>Событие</th><th>Место</th><th>Оператор</th></tr></thead>
          <tbody>${histRows}</tbody>
        </table>
      </details>` : ''}`;

  } catch(e) {
    res.innerHTML = `<span style="color:var(--err)">Ошибка: ${E(e.message)}</span>`;
  } finally {
    setBtnLoad('btn-audit-locate', false, '🎯 Найти');
  }
}

// ════════════════════════════════════
// AUDIT — reverse lookup (OLT+port → ONU history)
// ════════════════════════════════════

function auditRevOltSearch(q) {
  const dd   = document.getElementById('audit-rev-olt-dropdown');
  const olts = S.settings?.olts || [];
  const ql   = q.toLowerCase();
  const hits  = q ? olts.filter(o =>
    o.name.toLowerCase().includes(ql) || (o.host||'').includes(ql)) : olts;
  if(!hits.length) { dd.classList.add('h'); return; }
  dd.classList.remove('h');
  dd.innerHTML = hits.map(o => `
    <div style="padding:6px 10px;cursor:pointer;font-size:11px;border-bottom:1px solid var(--b1)"
      onmousedown="auditRevOltSelect('${EA(o.name)}')"
      onmouseover="this.style.background='var(--s3)'"
      onmouseout="this.style.background=''">
      <span style="color:var(--acc)">${E(o.name)}</span>
      <span style="color:var(--txt3);margin-left:6px">${E(o.host)}</span>
    </div>`).join('');
}

function auditRevOltSelect(name) {
  document.getElementById('audit-rev-olt-search').value = name;
  document.getElementById('audit-rev-olt').value = name;
  document.getElementById('audit-rev-olt-dropdown').classList.add('h');
}

function auditRevOltClear() {
  document.getElementById('audit-rev-olt-search').value = '';
  document.getElementById('audit-rev-olt').value = '';
  document.getElementById('audit-rev-olt-dropdown').classList.add('h');
}

document.addEventListener('click', e => {
  if(!e.target.closest('#audit-rev-olt-dropdown') &&
     !e.target.closest('#audit-rev-olt-search'))
    document.getElementById('audit-rev-olt-dropdown')?.classList.add('h');
});

async function auditReverse() {
  const olt  = document.getElementById('audit-rev-olt').value.trim();
  const port = gv('audit-rev-port').trim();
  if(!olt && !port) { toast('Укажите OLT и/или порт', 'warn'); return; }

  setBtnLoad('btn-audit-reverse', true, '🔄 Найти');
  const res = document.getElementById('audit-reverse-result');
  res.classList.remove('h');
  res.innerHTML = '⏳ Поиск...';

  try {
    const params = new URLSearchParams();
    if(olt)  params.set('olt', olt);
    if(port) params.set('port', port);
    const d = await GET('/migrations/reverse?' + params);

    if(!d.found) {
      res.innerHTML = `<span style="color:var(--txt3)">Нет данных для ${E(olt)} ${E(port)}</span>`;
      return;
    }

    const rows = d.results.map(r => {
      const events = {registration: ['📝','зарег.'], migration: ['🚚','перенесена'],
        deleted: ['🗑','удалена'], replaced: ['♻️','заменена']};
      const [lastIcon, lastLabel] = events[r.last_event] || ['','—'];
      const ts = (r.last_ts||'').slice(0, 16);
      const gone = ['deleted','replaced'].includes(r.last_event);
      const samePort = port.startsWith('gpon-olt_')
        ? r.last_port?.startsWith(port.replace('gpon-olt_', 'gpon-onu_') + ':')
        : r.last_port === port;
      const isCurrent = !gone && (!olt || r.last_olt === olt) && (!port || samePort);
      const rowStyle = isCurrent ? '' : 'color:var(--acc)';

      // Build compact history tooltip
      const histSummary = (r.history||[]).slice(0, 5).map(h => {
        const icon = events[h.event_type]?.[0] || '';
        return `${icon} ${(h.timestamp||'').slice(0,10)} → ${h.olt} ${h.port||''}`;
      }).join('\n');

      return `<tr>
        <td class="mono" style="font-size:10.5px">${E(r.sn)}</td>
        <td style="${rowStyle};font-size:10.5px">
          <b>${E(r.last_olt)}</b>
          <span class="mono" style="margin-left:4px">${E(r.last_port)}</span>
        </td>
        <td style="font-size:10px;color:var(--txt3)">${lastIcon} ${lastLabel}</td>
        <td style="font-size:10px;color:var(--txt3)">${E(ts)}</td>
        <td style="display:flex;gap:3px">
          ${gone ? '' : `<button class="btn bg bic bsm" title="Диагностика текущего места"
            onclick="regHistOpenDiag('${EA(r.last_olt)}','${EA(r.last_port)}')">🔍</button>`}
          <button class="btn bg bic bsm" title="Найти по SN\n${E(histSummary)}"
            onclick="gv2('audit-sn-search','${EA(r.sn)}');auditLocate()">📋</button>
        </td>
      </tr>`;
    }).join('');

    res.innerHTML = `
      <div style="margin-bottom:8px;font-size:11px;color:var(--txt2)">
        Найдено <b>${d.found}</b> ONU связанных с <b>${E(olt||'')}</b> ${E(port||'')}
        ${d.found > 1 ? '— цветом выделены перемещённые, удалённые и заменённые ONU' : ''}
      </div>
      <div class="tw" style="max-height:280px;overflow-y:auto">
        <table>
          <thead><tr>
            <th>Серийный номер</th>
            <th>Последнее место</th>
            <th>Событие</th>
            <th>Дата</th>
            <th></th>
          </tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>`;

  } catch(e) {
    res.innerHTML = `<span style="color:var(--err)">Ошибка: ${E(e.message)}</span>`;
  } finally {
    setBtnLoad('btn-audit-reverse', false, '🔄 Найти');
  }
}

// ════════════════════════════════════
// OXIDIZED
// ════════════════════════════════════

let _oxdSearchTimer = null;
let _oxdSearchCtrl = null;
let _oxdSearchSeq = 0;

function _oxdCancelSearch() {
  clearTimeout(_oxdSearchTimer);
  _oxdSearchTimer = null;
  _oxdSearchSeq++;
  if(_oxdSearchCtrl) {
    _oxdSearchCtrl.abort();
    _oxdSearchCtrl = null;
  }
  setBtnLoad('btn-oxd-search', false, '🔍 Найти');
}

function oxdTab(id, el) {
  // Correct scope: use el.querySelectorAll on the parent container
  const oxdPanel = document.getElementById('p-oxd');
  if(oxdPanel) oxdPanel.querySelectorAll('.audit-sub').forEach(s => s.classList.add('h'));
  document.querySelectorAll('#oxd-tabs .stab').forEach(t => t.classList.remove('act'));
  const sub = document.getElementById('osub-' + id);
  if(sub) sub.classList.remove('h');
  el.classList.add('act');
}

async function oxdInit() {
  try {
    const d = await GET('/oxidized/status');
    const line = document.getElementById('oxd-stat-line');
    if(line) {
      if(d.total_onus) {
        line.textContent = `кэш: ${d.total_onus} ONU на ${d.total_olts} OLT, дублей: ${d.duplicates}`;
        line.style.color = '';
      } else {
        line.textContent = 'кэш пустой — выполните синхронизацию в Настройки → Oxidized';
        line.style.color = 'var(--warn)';
      }
      if(d.last_syncs?.length) {
        const last = d.last_syncs.reduce((a, b) => a.synced_at > b.synced_at ? a : b);
        const ts = _parseDbTime(last.synced_at);
        line.textContent += `  |  последняя синхр.: ${ts}`;
        line.style.color = '';
      }
      // Show DB path for debugging
      if(d.db_path) {
        const dbEl = document.getElementById('oxd-db-path');
        if(dbEl) { dbEl.textContent = `БД: ${d.db_path}`; dbEl.classList.remove('h'); }
      }
    }

    // Show OLT list in search tab if cache has data
    const listWrap = document.getElementById('oxd-olt-list-wrap');
    const listEl   = document.getElementById('oxd-olt-list');
    if(listEl && d.olt_counts?.length) {
      const syncMap = {};
      (d.last_syncs||[]).forEach(s => { syncMap[s.olt_name] = s.synced_at; });
      // Store for filtering
      _oxdOltCounts = d.olt_counts.map(r => ({...r, ts: syncMap[r.olt_name] ? _parseDbTime(syncMap[r.olt_name]) : '—'}));
      oxdRenderOltList('');
      listWrap?.classList.remove('h');
    } else if(listWrap) {
      listWrap.classList.add('h');
    }
  } catch(e) {}
}

let _oxdOltCounts = [];

function oxdRenderOltList(filter) {
  const listEl = document.getElementById('oxd-olt-list');
  if(!listEl) return;
  const q = filter.toLowerCase();
  const rows = _oxdOltCounts.filter(r => !q || r.olt_name.toLowerCase().includes(q));
  if(!rows.length) {
    listEl.innerHTML = `<div style="padding:8px;color:var(--txt3);font-size:11px">Ничего не найдено</div>`;
    return;
  }
  listEl.innerHTML = rows.map(r =>
    `<div style="display:flex;align-items:center;gap:10px;padding:4px 0;border-bottom:1px solid var(--b1)">
      <span style="font-size:11px;color:var(--acc);min-width:180px">${E(r.olt_name)}</span>
      <span class="badge bok2">${r.cnt} ONU</span>
      <span style="font-size:10px;color:var(--txt3);margin-left:auto">${r.ts}</span>
      <button class="btn bg bsm" style="font-size:10px" title="Скопировать логины"
        onclick="oxdCopyLogins('${EA(r.olt_name)}')">📋 Логины</button>
    </div>`
  ).join('');
}

function oxdFilterOlts() {
  const q = document.getElementById('oxd-olt-filter')?.value || '';
  oxdRenderOltList(q);
}

async function oxdCopyLogins(olt_name) {
  const btn = [...document.querySelectorAll('button')]
    .find(b => b.textContent.includes('Логины') && b.getAttribute('onclick')?.includes(olt_name));
  if(btn) setBtnLoad(btn.id || null, true, '⏳');
  try {
    const d = await GET(`/oxidized/logins?olt=${encodeURIComponent(olt_name)}`);
    const logins = d.logins || [];
    if(!logins.length) { toast(`Логины не найдены для ${olt_name}`, 'warn'); return; }
    cpText(logins.join('\n'));
    toast(`Скопировано ${logins.length} логинов (${olt_name})`, 'ok');
  } catch(e) {
    toast('Ошибка: ' + e.message, 'err');
  }
}

function oxdSearchDebounced() {
  _oxdCancelSearch();
  const q = gv('oxd-sn-q').trim();
  if(q.length >= 4) {
    _oxdSearchTimer = setTimeout(() => oxdSearch(false), 450);
  } else {
    document.getElementById('oxd-search-results')?.classList.add('h');
    document.getElementById('oxd-search-meta')?.classList.add('h');
    if(q.length === 0) {
      // Cleared — show OLT list again, hide results
      const listWrapEl = document.getElementById('oxd-olt-list-wrap');
      if(listWrapEl && _oxdOltCounts.length) listWrapEl.classList.remove('h');
    }
  }
}

async function oxdSearch(manual = true) {
  _oxdCancelSearch();
  const q = gv('oxd-sn-q').trim();
  if(q.length < 4) {
    if(manual) toast('Минимум 4 символа', 'warn');
    return;
  }

  // Hide OLT list while searching
  document.getElementById('oxd-olt-list-wrap')?.classList.add('h');

  const ctrl = new AbortController();
  _oxdSearchCtrl = ctrl;
  const reqSeq = ++_oxdSearchSeq;

  setBtnLoad('btn-oxd-search', true, '🔍 Найти');
  try {
    const d = await GET(`/oxidized/search?q=${encodeURIComponent(q)}`, {signal: ctrl.signal});
    if(reqSeq !== _oxdSearchSeq || ctrl.signal.aborted) return;
    S.oxdQuery = q;

    const tbody = document.getElementById('oxd-search-tbody');
    const res   = document.getElementById('oxd-search-results');
    const meta  = document.getElementById('oxd-search-meta');
    const rows  = d.results || [];
    const total = d.total ?? rows.length;

    if(meta) {
      if(!rows.length) {
        meta.textContent = '';
        meta.classList.add('h');
      } else if(d.truncated && total > rows.length) {
        meta.textContent = `Показаны первые ${rows.length} из ${total} совпадений — уточните SN для полного списка`;
        meta.style.color = 'var(--warn)';
        meta.classList.remove('h');
      } else {
        meta.textContent = `Найдено: ${rows.length} ONU`;
        meta.style.color = 'var(--txt3)';
        meta.classList.remove('h');
      }
    }

    if(!rows.length) {
      tbody.innerHTML = `<tr><td colspan="6"><div class="empty"><div class="ei">🔎</div>Не найдено в кэше Oxidized</div></td></tr>`;
      res.classList.remove('h');
      return;
    }

    tbody.innerHTML = rows.map(r => {
      const inSettings = r.in_settings;
      // canonical_name = resolved OLT name via aliases; olt_name = Oxidized name
      const cname = r.canonical_name || r.olt_name;
      const diagBtn = `<button class="btn bg bic bsm"
           title="${inSettings ? 'Диагностика ONU' : 'OLT не в настройках'}"
           onclick="regHistOpenDiag('${EA(cname)}','${EA(r.onu_iface)}')"
           style="${inSettings ? '' : 'opacity:.6'}">🔍</button>`;
      const copyBtn = inSettings
        ? `<button class="btn bg bic bsm" title="Перенос ONU"
               onclick="oxdGoToCopy('${EA(cname)}','${EA(r.sn)}')">📋</button>`
        : '';
      const ts = (r.updated_at||'').slice(0, 16);
      return `<tr>
        <td class="mono" style="font-size:10.5px"><b>${E(r.sn)}</b></td>
        <td><span class="badge binfo2" title="${E(r.olt_name)}">${E(cname)}</span>
          ${r.olt_ip ? `<span style="font-size:9px;color:var(--txt3);margin-left:4px">${E(r.olt_ip)}</span>` : ''}</td>
        <td class="mono" style="font-size:10px">${E(r.onu_iface)}</td>
        <td style="font-size:10px">${E(r.onu_type||'')}</td>
        <td style="font-size:10px;color:var(--txt3)">${E(ts)}</td>
        <td style="display:flex;gap:3px">${diagBtn}${copyBtn}</td>
      </tr>`;
    }).join('');
    res.classList.remove('h');
    if(manual) {
      toast(
        d.truncated && total > rows.length
          ? `Показаны ${rows.length} из ${total} ONU — уточните SN`
          : `Найдено ${total} ONU`,
        d.truncated ? 'warn' : 'ok',
      );
    }
  } catch(e) {
    if(e?.name === 'AbortError' || ctrl.signal.aborted || reqSeq !== _oxdSearchSeq) return;
    toast('Ошибка: ' + e.message, 'err');
  } finally {
    if(reqSeq === _oxdSearchSeq) {
      if(_oxdSearchCtrl === ctrl) _oxdSearchCtrl = null;
      setBtnLoad('btn-oxd-search', false, '🔍 Найти');
    }
  }
}

let _oxdDupsData = [];       // cached duplicates for check/delete
let _oxdLastStatusMap = {};  // last poll results

async function oxdLoadDups() {
  setBtnLoad('btn-oxd-dups', true, '🔄 Загрузить');
  try {
    const d = await GET('/oxidized/duplicates');
    const card  = document.getElementById('oxd-dups-card');
    const tbody = document.getElementById('oxd-dups-tbody');

    if(!d.duplicates?.length) {
      tbody.innerHTML = `<tr><td colspan="4"><div class="empty"><div class="ei">✅</div>Дублей не найдено</div></td></tr>`;
      card.classList.remove('h');
      hide('btn-oxd-dups-check');
      return;
    }

    _oxdDupsData = d.duplicates;
    oxdRenderDups();
    card.classList.remove('h');
    show('btn-oxd-dups-check');
    hide('btn-oxd-dups-delete-all');
    toast(`Дублей: ${d.total}`, d.total > 0 ? 'warn' : 'ok');
  } catch(e) {
    toast('Ошибка: ' + e.message, 'err');
  } finally {
    setBtnLoad('btn-oxd-dups', false, '🔄 Загрузить');
  }
}

function oxdRenderDups(statusMap) {
  const tbody = document.getElementById('oxd-dups-tbody');

  // Sort: groups with actionable offline ONU (has online + has deletable offline) first
  const scored = _oxdDupsData.map(dup => {
    if(!statusMap) return {dup, score: 0};
    const hasOnline  = dup.locations.some(l => statusMap[`${l.olt_name}|${l.onu_iface}`]?.status === 'working');
    const hasOffline = dup.locations.some(l => {
      const st = statusMap[`${l.olt_name}|${l.onu_iface}`];
      return st && st.status !== 'working' && st.status !== 'error' && l.in_settings !== false;
    });
    return {dup, score: (hasOnline && hasOffline) ? 2 : hasOnline ? 1 : 0};
  }).sort((a, b) => b.score - a.score);

  tbody.innerHTML = scored.map(({dup}) => {
    const hasOnline = statusMap && dup.locations.some(l =>
      statusMap[`${l.olt_name}|${l.onu_iface}`]?.status === 'working');

    const locs = dup.locations.map(l => {
      const cname = l.canonical_name || l.olt_name;
      const key   = `${l.olt_name}|${l.onu_iface}`;
      const st    = statusMap?.[key];
      const isOnline  = st?.status === 'working';
      const isDeletable = statusMap && !isOnline && hasOnline && l.in_settings !== false
                          && st?.status !== 'error';
      const cbId  = `oxd-del-cb-${key.replace(/[^a-z0-9]/gi,'_')}`;

      let stBadge = '';
      if(st) {
        const color = isOnline ? 'var(--ok)' : st.status === 'error' ? 'var(--err)' : 'var(--txt3)';
        const label = isOnline ? '🟢 online' : `🔴 ${st.status}`;
        const since = st.last_change ? ` · ${st.last_change}` : '';
        stBadge = `<span style="font-size:9px;color:${color};margin-left:4px">${label}${E(since)}</span>`;
      }

      const cb = isDeletable
        ? `<input type="checkbox" id="${cbId}" checked
            data-olt="${E(l.olt_name)}" data-iface="${E(l.onu_iface)}"
            data-cname="${E(cname)}" data-sn="${E(dup.sn)}"
            class="oxd-del-cb" style="margin-left:6px;cursor:pointer"
            title="Отметить для удаления">`
        : '';

      return `<div style="font-size:10px;padding:2px 0;display:flex;align-items:center;flex-wrap:wrap;gap:2px">
        <span class="badge binfo2" title="${E(l.olt_name)}">${E(cname)}</span>
        <span class="mono">${E(l.onu_iface)}</span>
        ${l.in_settings !== false
          ? `<button class="btn bg bic bsm" title="Диагностика"
              onclick="regHistOpenDiag('${EA(cname)}','${EA(l.onu_iface)}')">🔍</button>`
          : `<span style="font-size:9px;color:var(--txt3)">⚠️ нет в OLT</span>`}
        ${stBadge}${cb}
      </div>`;
    }).join('');

    // Delete button per group — only if has deletable entries
    const hasDeleteable = statusMap && dup.locations.some(l => {
      const st = statusMap[`${l.olt_name}|${l.onu_iface}`];
      return st && !isOnlineSt(st) && hasOnline && l.in_settings !== false;
    });
    const delGroupBtn = hasDeleteable
      ? `<button class="btn berr bsm" style="font-size:10px;margin-top:4px"
          onclick="oxdDeleteChecked('${EA(dup.sn)}')">🗑️ Удалить отмеченные</button>`
      : '';

    return `<tr>
      <td class="mono" style="font-size:10.5px;vertical-align:top;padding-top:8px">
        <b>${E(dup.sn)}</b>
        <span class="badge berr2" style="margin-left:4px">${dup.olt_count} OLT</span>
      </td>
      <td>${locs}${delGroupBtn}</td>
      <td style="vertical-align:top">
        <button class="btn bg bsm" style="font-size:10px;white-space:nowrap"
          onclick="gv2('audit-sn-search','${E(dup.sn)}');
                   nav('mig',document.querySelector('.ni[onclick*=mig]'));
                   auditInit();auditLocate()">📋 История</button>
      </td>
    </tr>`;
  }).join('');
}

function isOnlineSt(st) { return st?.status === 'working'; }

async function oxdDeleteAllChecked() {
  const checked = [...document.querySelectorAll('.oxd-del-cb:checked')];
  if(!checked.length) { toast('Ничего не отмечено','warn'); return; }

  // Group by OLT
  const byOlt = {};
  checked.forEach(cb => {
    if(!byOlt[cb.dataset.olt]) byOlt[cb.dataset.olt] = [];
    byOlt[cb.dataset.olt].push({olt_name: cb.dataset.olt, onu_iface: cb.dataset.iface});
  });
  const oltList = Object.keys(byOlt);
  const summary = oltList.map(olt => `${olt}: ${byOlt[olt].length} ONU`).join('\n');
  if(!confirm(`Удалить ${checked.length} ONU на ${oltList.length} OLT?\n\n${summary}\n\nWrite выполнится по одному разу на каждый OLT.`)) return;

  // Show progress bar
  const progressId = 'oxd-del-progress';
  let progressEl = document.getElementById(progressId);
  if(!progressEl) {
    progressEl = document.createElement('div');
    progressEl.id = progressId;
    progressEl.style.cssText = 'margin-top:8px;font-size:11px';
    document.getElementById('oxd-dups-card').appendChild(progressEl);
  }

  const btn = document.getElementById('btn-oxd-dups-delete-all');
  btn.disabled = true;
  btn.textContent = '⏳ Удаление...';

  let totalOk = 0, totalFail = 0;
  const allDeleted = new Set();

  for(let i = 0; i < oltList.length; i++) {
    const olt = oltList[i];
    const items = byOlt[olt];
    progressEl.innerHTML =
      `<div style="color:var(--txt2)">OLT ${i+1}/${oltList.length}: <b>${E(olt)}</b> — ${items.length} ONU...</div>` +
      `<div style="margin-top:4px;height:4px;background:var(--b1);border-radius:2px">` +
      `<div style="width:${Math.round(i/oltList.length*100)}%;height:100%;background:var(--acc);border-radius:2px;transition:width .3s"></div></div>`;
    try {
      const res  = await POST('/oxidized/duplicates/delete', {items});
      const ok   = (res.results||[]).filter(r => r.ok);
      const fail = (res.results||[]).filter(r => !r.ok);
      ok.forEach(r => allDeleted.add(`${r.olt_name}|${r.onu_iface}`));
      totalOk   += ok.length;
      totalFail += fail.length;
      const status = fail.length ? `⚠️ ${ok.length} ok, ${fail.length} ошибок` : `✅ ${ok.length} удалено`;
      progressEl.innerHTML =
        `<div style="color:var(--txt2)">OLT ${i+1}/${oltList.length}: <b>${E(olt)}</b> — ${status}</div>` +
        `<div style="margin-top:4px;height:4px;background:var(--b1);border-radius:2px">` +
        `<div style="width:${Math.round((i+1)/oltList.length*100)}%;height:100%;background:var(--ok);border-radius:2px;transition:width .3s"></div></div>`;
    } catch(e) {
      totalFail += items.length;
      progressEl.innerHTML += `<div style="color:var(--err)">${E(olt)}: ${E(e.message)}</div>`;
    }
    // Small pause to let UI update
    await new Promise(r => setTimeout(r, 100));
  }

  // Final state
  progressEl.innerHTML =
    `<div style="color:var(--ok);margin-top:4px">✅ Готово: ${totalOk} удалено${totalFail ? `, ${totalFail} ошибок` : ''}</div>`;
  setTimeout(() => { if(progressEl) progressEl.remove(); }, 4000);

  btn.disabled = false;
  btn.textContent = '🗑️ Удалить все отмеченные';

  // Update data
  _oxdDupsData = _oxdDupsData
    .map(d => ({...d, locations: d.locations.filter(l => !allDeleted.has(`${l.olt_name}|${l.onu_iface}`))}))
    .filter(d => d.locations.length > 1);
  oxdRenderDups(_oxdLastStatusMap);
  if(!document.querySelectorAll('.oxd-del-cb').length) hide('btn-oxd-dups-delete-all');
  if(!_oxdDupsData.length) {
    document.getElementById('oxd-dups-tbody').innerHTML =
      `<tr><td colspan="4"><div class="empty"><div class="ei">✅</div>Дублей не найдено</div></td></tr>`;
    hide('btn-oxd-dups-check'); hide('btn-oxd-dups-delete-all');
  }
}

async function oxdDeleteChecked(sn) {
  const checked = [...document.querySelectorAll('.oxd-del-cb:checked')]
    .filter(cb => cb.dataset.sn === sn);
  if(!checked.length) { toast('Ничего не отмечено','warn'); return; }
  const list = checked.map(cb => `${cb.dataset.cname} (${cb.dataset.iface})`).join('\n');
  if(!confirm(`Удалить ${checked.length} ONU:\n${list}\n\nИзменения будут сохранены на OLT.`)) return;

  const items = checked.map(cb => ({olt_name: cb.dataset.olt, onu_iface: cb.dataset.iface}));
  try {
    const res = await POST('/oxidized/duplicates/delete', {items});
    const ok   = (res.results || []).filter(r => r.ok);
    const fail = (res.results || []).filter(r => !r.ok);

    // Remove deleted from local data
    const deleted = new Set(ok.map(r => `${r.olt_name}|${r.onu_iface}`));
    _oxdDupsData = _oxdDupsData.map(d => ({
      ...d,
      locations: d.locations.filter(l => !deleted.has(`${l.olt_name}|${l.onu_iface}`))
    })).filter(d => d.locations.length > 1);

    if(ok.length)   toast(`Удалено: ${ok.length} ONU (write выполнен)`, 'ok');
    if(fail.length) toast(`Ошибок: ${fail.length} — ${fail[0].error || ''}`, 'err');
  } catch(e) {
    toast(`Ошибка: ${e.message}`, 'err');
  }

  oxdRenderDups(_oxdLastStatusMap);
  if(!_oxdDupsData.length) {
    document.getElementById('oxd-dups-tbody').innerHTML =
      `<tr><td colspan="4"><div class="empty"><div class="ei">✅</div>Дублей не найдено</div></td></tr>`;
    hide('btn-oxd-dups-check');
  }
}

async function oxdCheckDups() {
  if(!_oxdDupsData.length) { toast('Сначала загрузите список','warn'); return; }

  // Count unique OLTs for status message
  const oltSet = new Set(_oxdDupsData.flatMap(d => d.locations.map(l => l.olt_name)));
  const oltCount = oltSet.size;
  const onuCount = _oxdDupsData.reduce((s, d) => s + d.locations.length, 0);

  setBtnLoad('btn-oxd-dups-check', true, `⏳ Опрос ${oltCount} OLT...`);

  // Animated progress while waiting
  const card = document.getElementById('oxd-dups-card');
  let progEl = document.getElementById('oxd-check-progress');
  if(!progEl) {
    progEl = document.createElement('div');
    progEl.id = 'oxd-check-progress';
    progEl.style.cssText = 'margin:6px 0;font-size:11px';
    card.insertBefore(progEl, card.firstChild);
  }
  progEl.innerHTML =
    `<div style="color:var(--txt2)">Опрашиваем ${oltCount} OLT (${onuCount} ONU) параллельно...</div>` +
    `<div style="margin-top:3px;height:3px;background:var(--b1);border-radius:2px;overflow:hidden">` +
    `<div id="oxd-check-bar" style="width:0%;height:100%;background:var(--acc);border-radius:2px;transition:width 30s linear"></div></div>`;

  // Animate bar over expected duration (~2s per OLT SNMP, max 30s)
  setTimeout(() => {
    const bar = document.getElementById('oxd-check-bar');
    if(bar) bar.style.width = '90%';
  }, 100);

  // Single request — backend runs all OLTs in parallel (ThreadPoolExecutor)
  const locations = _oxdDupsData.flatMap(d => d.locations.map(l => ({
    olt_name: l.olt_name, onu_iface: l.onu_iface, sn: d.sn
  })));

  try {
    const res = await POST('/oxidized/duplicates/check', {locations});
    _oxdLastStatusMap = {};
    for(const r of (res.results || []))
      _oxdLastStatusMap[`${r.olt_name}|${r.onu_iface}`] = r;

    oxdRenderDups(_oxdLastStatusMap);
    if(document.querySelectorAll('.oxd-del-cb').length) show('btn-oxd-dups-delete-all');

    const online  = Object.values(_oxdLastStatusMap).filter(r => r.status === 'working').length;
    const offline = Object.values(_oxdLastStatusMap).filter(r => r.status !== 'working'
                                                               && r.status !== 'error'
                                                               && r.status !== 'not_found').length;
    const nf      = Object.values(_oxdLastStatusMap).filter(r => r.status === 'not_found').length;

    const bar = document.getElementById('oxd-check-bar');
    if(bar) { bar.style.transition = 'none'; bar.style.width = '100%'; bar.style.background = 'var(--ok)'; }
    progEl.innerHTML =
      `<div style="color:var(--ok)">✅ ${oltCount} OLT, ${onuCount} ONU: ` +
      `${online} online · ${offline} offline${nf ? ` · ${nf} не найдено` : ''}</div>`;
    setTimeout(() => progEl?.remove(), 5000);

    toast(`${online} online, ${offline} offline`, 'ok');
  } catch(e) {
    toast('Ошибка опроса: ' + e.message, 'err');
    progEl?.remove();
  } finally {
    setBtnLoad('btn-oxd-dups-check', false, '📡 Опросить состояние');
  }
}

async function oxdDeleteDup(cname, olt_name, onu_iface, sn) {
  // Route through batch delete (one write per OLT)
  if(!confirm(`Удалить ${sn} с ${cname} (${onu_iface})?\nИзменения будут сохранены на OLT.`)) return;
  try {
    const res = await POST('/oxidized/duplicates/delete', {items: [{olt_name, onu_iface}]});
    const ok = (res.results || []).find(r => r.ok);
    if(ok) {
      toast(`Удалено: ${onu_iface} с ${cname}`, 'ok');
      _oxdDupsData = _oxdDupsData.map(d => ({
        ...d,
        locations: d.locations.filter(l => !(l.olt_name === olt_name && l.onu_iface === onu_iface))
      })).filter(d => d.locations.length > 1);
      oxdRenderDups(_oxdLastStatusMap);
      if(!_oxdDupsData.length) {
        document.getElementById('oxd-dups-tbody').innerHTML =
          `<tr><td colspan="4"><div class="empty"><div class="ei">✅</div>Дублей не найдено</div></td></tr>`;
        hide('btn-oxd-dups-check');
      }
    } else {
      toast('Ошибка: ' + ((res.results||[])[0]?.error || 'неизвестно'), 'err');
    }
  } catch(e) {
    toast('Ошибка удаления: ' + e.message, 'err');
  }
}

async function oxdSync(force = false) {
  const btn = document.getElementById('btn-oxd-sync-cfg') || document.getElementById('btn-oxd-sync');
  setBtnLoad(btn?.id || 'btn-oxd-sync-cfg', true, '⏳ Синхронизация...');
  const res = document.getElementById('oxd-sync-result');
  res?.classList.remove('h');
  if(res) res.innerHTML = '⏳ Подключаемся к Oxidized...';

  try {
    // Save only oxidized fields (url/model) without touching other settings
    // This avoids overwriting auto_sync if the checkbox isn't currently visible
    const urlField = document.getElementById('c-oxd-url');
    if(urlField?.value?.trim() && S.settings) {
      S.settings.oxidized = {
        ...(S.settings.oxidized || {}),
        url:   urlField.value.trim(),
        model: (document.getElementById('c-oxd-model')?.value || 'ZTEOLT, ZTEOLT620').trim(),
        // Preserve auto_sync — read from checkbox if visible, else from S.settings
        auto_sync: document.getElementById('c-oxd-auto')?.checked
                   ?? S.settings.oxidized?.auto_sync ?? false,
        auto_sync_interval: parseInt(document.getElementById('c-oxd-interval')?.value)
                            || S.settings.oxidized?.auto_sync_interval || 3600,
      };
      await POST('/settings', S.settings);
    }
    const d = await POST('/oxidized/sync', {force});
    const msg = `✅ Обновлено: ${d.updated}, пропущено: ${d.skipped}, ошибок: ${d.errors}`;
    if(res) res.innerHTML = msg + (d.errors
      ? `<br><span style="color:var(--err)">${d.details.filter(x=>x.error).map(x=>E(x.olt)+': '+E(x.error)).join('<br>')}</span>`
      : '');
    toast(msg, d.errors ? 'warn' : 'ok');
    // Синхронизация могла переименовать/добавить OLT: перечитать без F5.
    await loadSettings();
    fillDropdowns();
    await oxdInit();  // refresh stats
  } catch(e) {
    if(res) res.innerHTML = `<span style="color:var(--err)">❌ ${E(e.message)}</span>`;
    toast('Ошибка: ' + e.message, 'err');
  } finally {
    setBtnLoad(btn?.id || 'btn-oxd-sync-cfg', false, '🔄 Синхронизировать');
  }
}

// Render Oxidized settings in cfgTab
function renderOxdCfg() {
  const oxd = S.settings?.oxidized || {};
  gv2('c-oxd-url',   oxd.url   || '');
  gv2('c-oxd-model', oxd.model || 'ZTEOLT, ZTEOLT620');
}

// Oxidized fields now integrated directly into renderCfg() and cfgSave()

async function oxdSyncIPs() {
  if(!confirm('Обновить IP всех OLT из Oxidized nodes.json?\n\nIP будет взят из Oxidized — пулы соединений для изменённых OLT будут пересозданы.')) return;
  try {
    const d = await POST('/oxidized/sync_ips', {});
    if(d.error) { toast('Ошибка: ' + d.error, 'err'); return; }
    const upd = d.updated || [];
    if(!upd.length) {
      toast(`IP не изменился ни у одного OLT (проверено ${d.total_olts}, в Oxidized ${d.total_oxd})`, 'warn');
      return;
    }
    const lines = upd.map(u => `${u.name}: ${u.old_ip} → ${u.new_ip}`).join('\n');
    toast(`Обновлено IP: ${upd.length}\n${lines}`, 'ok', 8000);
    // Reload settings so UI shows new IPs
    await loadSettings();
  } catch(e) { toast('Ошибка: ' + e.message, 'err'); }
}

// ════════════════════════════════════
// UNCFG ONU NOTIFICATION
// ════════════════════════════════════

// Server occurrence IDs are shared by polling and Socket.IO.
// Web Locks serializes delivery across tabs of the same origin.
async function _notifyNewUncfg(results) {
  if (!results || typeof results !== 'object') return;
  const key = 'uncfg_events_v3:' + (S.user || '');
  const deliver = () => {
    try {
      const now = Date.now();
      const seen = new Map(JSON.parse(localStorage.getItem(key) || '[]')
        .filter(([, ts]) => now - ts < 7 * 86400000));
      const fresh = new Map();
      for (const [olt, data] of Object.entries(results)) {
        if (!data || data.error || !Array.isArray(data.rogues)) continue;
        for (const r of data.rogues) {
          if (r.event_id && seen.has(r.event_id)) seen.set(r.event_id, now);
          else if (r.event_id) fresh.set(r.event_id, {olt, ...r});
        }
      }
      if (!fresh.size) { localStorage.setItem(key, JSON.stringify([...seen].slice(-10000))); return; }
      const rows = [...fresh.values()];
      if (_uncfgNotifyOn()) {
        const delivered = _bn('OLT Manager — Unconfigured ONU',
          rows.map(o => `${o.olt}: ${o.sn} (${o.port || '—'})`).join('\n'),
          {tag: 'uncfg-' + rows[0].event_id, onclick: () => nav('rogue', document.querySelector("[onclick*=\"nav('rogue'\"]"))});
        if (!delivered) return;
        toast(`📡 Новых незарег. ONU: ${rows.length}`, 'warn');
      }
      for (const id of fresh.keys()) seen.set(id, now);
      localStorage.setItem(key, JSON.stringify([...seen].slice(-10000)));
    } catch (e) { console.warn('Uncfg notification failed', e); }
  };
  if (navigator.locks) {
    try { await navigator.locks.request(key, deliver); }
    catch (e) { console.warn('Uncfg notification lock failed', e); }
  } else deliver(); // best effort on browsers without Web Locks
}

window.addEventListener('storage', e => {
  if (e.key === 'notify_uncfg' || e.key === 'notify_signals_prefs') _syncNotifyChecks();
});

// ════════════════════════════════════
// BAD SIGNAL NOTIFICATION
// ════════════════════════════════════

function _badSignalNotifyOn() {
  const v = localStorage.getItem('notify_bad_signal');
  return v === 'true' || (v === null && _bnOk());
}
function _badSignalToastOn() {
  return localStorage.getItem('notify_bad_signal') !== 'false';
}

async function badSignalNotifyToggle(cb) {
  if(cb.checked && !(await _bnEnable())) { cb.checked = false; return; }
  localStorage.setItem('notify_bad_signal', cb.checked ? 'true' : 'false');
  toast('Уведомления о плохом сигнале: ' + (cb.checked ? 'включены' : 'выключены'), 'ok', 2500);
  if(cb.checked) _bn('🔔 Уведомления включены', 'Плохой сигнал (>31 dB)', {tag: 'test-bad-signal'});
}

function _notifyBadSignal(d) {
  if(!_badSignalToastOn()) return;
  const atten = d.atten?.toFixed(1) ?? '?';
  const sn    = d.sn ? ` | SN: ${d.sn}` : '';

  // 1. In-app toast
  toast(`⚠️ Плохой сигнал: ${d.olt} ${d.onu} затухание ↓${atten} dB${sn}`, 'err');

  // 2. Системное уведомление через общий слой (только если включено)
  if(_badSignalNotifyOn()) _bn(`⚠️ Плохой сигнал — ${d.olt}`, `${d.onu}${sn}\nЗатухание ↓ (OLT→ONU): ${atten} dB`, {
    tag: `bad-signal-${d.onu}`, sticky: true,
    onclick: () => {
      nav('diag', document.querySelector('.ni[onclick*="diag"]'));
      document.getElementById('d-olt').value = d.olt;
      gv2('d-olt-search', d.olt);
      gv2('d-onu', d.onu);
      S.diagOlt = d.olt; S.diagOnu = d.onu;
      toast(`Диагностика: ${d.olt} / ${d.onu}`, 'ok');
    }
  });
}

// ════════════════════════════════════
// SNMP DIAG
// ════════════════════════════════════

function _snmpOlt() {
  const olt = S.diagOlt || document.getElementById('d-olt')?.value || '';
  if(!olt) { toast('Выберите OLT', 'warn'); return null; }
  document.getElementById('snmp-host').textContent = olt;
  return olt;
}

function _fmtBps(bps) {
  if(bps == null) return '—';
  if(bps >= 1e9) return (bps/1e9).toFixed(2) + ' Gbps';
  if(bps >= 1e6) return (bps/1e6).toFixed(1) + ' Mbps';
  if(bps >= 1e3) return (bps/1e3).toFixed(0) + ' Kbps';
  return bps + ' bps';
}

function _statusBadge(st) {
  return st === 'up'
    ? '<span class="badge bok2">up</span>'
    : '<span class="badge berr2">down</span>';
}

async function snmpSysInfo() {
  const olt = _snmpOlt(); if(!olt) return;
  setBtnLoad('btn-snmp-sys', true, '🖥 Системная информация');
  const card = document.getElementById('snmp-sysinfo-card');
  card.classList.remove('h');
  card.innerHTML = '⏳ Запрос...';
  try {
    const d = await POST('/diag/snmp/sysinfo', _withNoCache('d-snmp-nocache', {olt}));
    if(d.error) { card.innerHTML = `<span style="color:var(--err)">❌ ${E(d.error)}</span>`; return; }
    card.innerHTML = `
      <div class="fr" style="flex-wrap:wrap;gap:12px 24px">
        <div><span style="color:var(--txt3)">Имя:</span> <b>${E(d.name||'—')}</b></div>
        <div><span style="color:var(--txt3)">Uptime:</span> <b>${E(d.uptime_str||'—')}</b></div>
        <div><span style="color:var(--txt3)">Контакт:</span> ${E(d.contact||'—')}</div>
        <div><span style="color:var(--txt3)">Расположение:</span> ${E(d.location||'—')}</div>
      </div>
      <div style="margin-top:6px;color:var(--txt3);font-size:10px">${E(d.descr||'')}</div>`;
  } catch(e) {
    card.innerHTML = `<span style="color:var(--err)">Ошибка: ${E(e.message)}</span>`;
  } finally {
    setBtnLoad('btn-snmp-sys', false, '🖥 Системная информация');
  }
}

async function snmpInterfaces() {
  const olt = _snmpOlt(); if(!olt) return;
  const interval = parseFloat(document.getElementById('snmp-interval')?.value || 5);
  setBtnLoad('btn-snmp-ifaces', true, `⏳ Опрос ${interval}с...`);
  const wrap = document.getElementById('snmp-ifaces-wrap');
  wrap.classList.remove('h');
  document.getElementById('snmp-ifaces-tbody').innerHTML =
    `<tr><td colspan="8" style="text-align:center;color:var(--txt3)">
       ⏳ Два SNMP-опроса с интервалом ${interval}с — ждите...
     </td></tr>`;
  try {
    const d = await POST('/diag/snmp/interfaces', {olt, interval});
    const ifaces = d.interfaces || [];
    if(!ifaces.length) {
      document.getElementById('snmp-ifaces-tbody').innerHTML =
        '<tr><td colspan="8"><div class="empty"><div class="ei">📡</div>Нет данных</div></td></tr>';
      return;
    }
    document.getElementById('snmp-ifaces-tbody').innerHTML = ifaces.map(i => {
      const ip = i.in_pct, op = i.out_pct;
      const ic = !ip ? 'var(--txt2)' : ip > 80 ? 'var(--err)' : ip > 50 ? 'var(--warn)' : 'var(--ok)';
      const oc = !op ? 'var(--txt2)' : op > 80 ? 'var(--err)' : op > 50 ? 'var(--warn)' : 'var(--ok)';
      const pct = v => v != null ? v + '%' : '—';
      return `<tr>
        <td class="mono" style="font-size:10px;white-space:nowrap">${E(i.name||i.descr||'#'+i.index)}</td>
        <td style="font-size:10px;color:var(--txt3);max-width:150px;overflow:hidden;
            text-overflow:ellipsis;white-space:nowrap"
            title="${E(i.alias||i.descr||'')}">${E(i.alias||i.descr||'')}</td>
        <td>${_statusBadge(i.status)}</td>
        <td style="font-size:10px;white-space:nowrap">${i.speed_mbps ? i.speed_mbps+' Mb' : '—'}</td>
        <td style="font-size:11px;color:${ic};white-space:nowrap">${_fmtBps(i.in_bps)}</td>
        <td style="font-size:10px;color:${ic}">${pct(ip)}</td>
        <td style="font-size:11px;color:${oc};white-space:nowrap">${_fmtBps(i.out_bps)}</td>
        <td style="font-size:10px;color:${oc}">${pct(op)}</td>
      </tr>`;
    }).join('');
    const active = ifaces.filter(i => i.in_bps > 0 || i.out_bps > 0).length;
    toast(`${ifaces.length} интерфейсов, активных: ${active}`, 'ok');
  } catch(e) {
    toast('Ошибка SNMP: ' + e.message, 'err');
  } finally {
    setBtnLoad('btn-snmp-ifaces', false, '📊 Интерфейсы + трафик');
  }
}


// ════════════════════════════════════
// SNMP OID DEBUG WALK
// ════════════════════════════════════

async function snmpWalkDebug() {
  const olt = _snmpOlt(); if(!olt) return;
  const oid = gv('snmp-debug-oid').trim();
  if(!oid) { toast('Введите OID', 'warn'); return; }

  setBtnLoad('btn-snmp-walk', true, '🔍 Walk');
  const res = document.getElementById('snmp-walk-result');
  res.classList.remove('h');
  res.textContent = '⏳ Запрос...';

  try {
    const d = await POST('/diag/snmp/walk_debug', {olt, oid});
    if(d.error) { res.textContent = '❌ ' + d.error; return; }

    if(!d.rows?.length) {
      res.textContent = `Нет данных для OID ${d.oid} на ${d.host}`;
      return;
    }

    res.innerHTML = `<div style="color:var(--txt3);margin-bottom:4px">
      ${d.host} — OID ${E(d.oid)} — строк: ${d.count}
    </div>` + d.rows.map(r =>
      `<div style="margin-bottom:2px">
        <span style="color:var(--acc)">.${E(r.suffix)}</span>
        <span style="color:var(--txt2);margin-left:8px">${E(r.value)}</span>
      </div>`
    ).join('');
  } catch(e) {
    res.textContent = '❌ ' + e.message;
  } finally {
    setBtnLoad('btn-snmp-walk', false, '🔍 Walk');
  }
}

// ════════════════════════════════════
// ADDRESS BOOK
// ════════════════════════════════════

let _addrAutoFixData = null;

async function addrAutoFixCheck() {
  const raw    = document.getElementById('addr-autofix-logins').value;
  const logins = raw.split('\n').map(l => l.trim()).filter(Boolean);
  if(!logins.length) { toast('Введите логины','warn'); return; }

  const st  = document.getElementById('addr-autofix-status');
  const btn = document.getElementById('btn-autofix-check');
  btn.disabled = true; btn.textContent = '⏳';
  st.innerHTML = `Проверяем ${logins.length} логинов... <span id="autofix-prog">0/${logins.length}</span>`;
  document.getElementById('btn-autofix-apply').classList.add('h');
  _addrAutoFixData = null;

  try {
    // Use POST + fetch streaming to avoid logins in URL (nginx logs)
    const resp = await fetch('/api/address/autofix_progress', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest'},
      body: JSON.stringify({logins, apply: false})
    });
    if(!resp.ok) throw new Error('HTTP ' + resp.status);

    const reader  = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';

    while(true) {
      const {done, value} = await reader.read();
      if(done) break;
      buf += decoder.decode(value, {stream: true});
      const lines = buf.split('\n\n');
      buf = lines.pop();
      for(const line of lines) {
        if(!line.startsWith('data: ')) continue;
        const d = JSON.parse(line.slice(6));
        if(d.error) throw new Error(d.error);
        if(d.progress !== undefined) {
          const pg = document.getElementById('autofix-prog');
          if(pg) pg.textContent = d.progress + '/' + d.total + ' (найдено: ' + d.fixes + ')';
        }
        if(d.done) {
          const fixes = d.fixes || [];
          let msg = `Найдено расхождений: <b>${fixes.length}</b>`;
          if(d.not_bras?.length) msg += ` | Нет на BRAS: ${d.not_bras.length}`;
          if(d.not_addr?.length) msg += ` | Нет в справочнике: ${d.not_addr.length}`;
          if(fixes.length) {
            msg += '<br><br>' + fixes.map(f =>
              `<span style="color:var(--txt3)">${E(f.login)}:</span> ` +
              `<span style="color:var(--err)">${E(f.old_sn)}</span> → ` +
              `<span style="color:var(--ok)">${E(f.new_sn)}</span>`
            ).join('<br>');
            _addrAutoFixData = {logins};
            document.getElementById('btn-autofix-apply').classList.remove('h');
          }
          st.innerHTML = msg;
        }
      }
    }
  } catch(e) {
    st.textContent = '❌ ' + e.message;
  } finally {
    btn.disabled = false; btn.textContent = '🔍 Проверить';
  }
}


async function addrAutoFixApply() {
  if(!_addrAutoFixData) return;
  const {logins} = _addrAutoFixData;
  const btn = document.getElementById('btn-autofix-apply');
  btn.disabled = true; btn.textContent = '⏳';
  const st = document.getElementById('addr-autofix-status');
  try {
    const resp2 = await fetch('/api/address/autofix_progress', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({logins, apply: true})});
    // Read full SSE stream and get last done event
    const reader = resp2.body.getReader(); const dec = new TextDecoder(); let buf2='', d=null;
    while(true){const{done,value}=await reader.read(); if(done)break; buf2+=dec.decode(value,{stream:true}); const parts=buf2.split('\n\n'); buf2=parts.pop(); for(const p of parts){if(!p.startsWith('data: '))continue; const ev=JSON.parse(p.slice(6)); if(ev.done)d=ev;}}
    if(!d || d.error) { st.textContent = '❌ ' + (d?.error || 'Нет ответа'); return; }
    st.innerHTML = `✅ Исправлено: <b>${d.fixed}</b>${d.errors?.length ? `, ошибок: ${d.errors.length}` : ''}`;
    document.getElementById('btn-autofix-apply').classList.add('h');
    _addrAutoFixData = null;
    toast(`Исправлено ${d.fixed} серийников`, 'ok');
  } finally {
    btn.disabled = false; btn.textContent = '✅ Применить';
  }
}

async function brasAddrBook(i) {
  const s = window._sessions?.[i];
  if(!s) return;
  const login     = s.username || '';
  const cpe       = (s.cpe || '').toUpperCase();
  const circuitId = s.hardware || s.circuit_id || '';

  document.getElementById('bras-addr-info').innerHTML =
    `Логин: <b>${E(login)}</b>` +
    (cpe ? ` &nbsp;|&nbsp; CPE: <b class="mono">${E(cpe)}</b>` : '') +
    (circuitId ? ` &nbsp;|&nbsp; <span style="color:var(--txt3);font-size:10px">${E(circuitId)}</span>` : '');
  gv2('bras-addr-login',   login);
  gv2('bras-addr-sn',      cpe);   // CPE = correct SN from BRAS
  gv2('bras-addr-address', '');
  gv2('bras-addr-sn-old',  '');
  document.getElementById('bras-addr-sn-cur').textContent = '';
  document.getElementById('bras-addr-upd-sn').classList.add('h');
  openModal('bras-addr-modal');

  // Lookup in address book — first by CPE, then by login
  let rec = null;
  if(cpe) {
    try {
      const d = await POST('/address/lookup', {sns: [cpe]});
      if(d[cpe]) rec = {sn: cpe, ...d[cpe]};
    } catch(e) {}
  }
  if(!rec && login) {
    try {
      const d = await fetch(`/api/address/by_login?login=${encodeURIComponent(login)}`).then(r=>r.json());
      if(d.results?.length) rec = d.results[0];
    } catch(e) {}
  }

  if(rec) {
    gv2('bras-addr-address', rec.address);
    if(rec.sn !== cpe && cpe) {
      // Found by login with different SN — offer to update SN
      document.getElementById('bras-addr-sn-cur').textContent = `в справочнике: ${rec.sn}`;
      gv2('bras-addr-sn-old', rec.sn);
      const updBtn = document.getElementById('bras-addr-upd-sn');
      updBtn.classList.remove('h');
      updBtn.textContent = `🔄 Заменить SN: ${rec.sn} → ${cpe}`;
    } else {
      document.getElementById('bras-addr-sn-cur').textContent = `в справочнике ✓`;
    }
  }
}

async function brasAddrUpdSn() {
  const snOld = gv('bras-addr-sn-old').trim().toUpperCase();
  const snNew = gv('bras-addr-sn').trim().toUpperCase();
  const login = gv('bras-addr-login').trim();
  const addr  = gv('bras-addr-address').trim();
  if(!snOld || !snNew) return;
  try {
    await POST('/address/delete', {sn: snOld});
    await POST('/address/update', {sn: snNew, login, address: addr});
    // Update state so Save button won't duplicate
    gv2('bras-addr-sn-old', snNew);
    document.getElementById('bras-addr-sn-cur').textContent = 'в справочнике ✓';
    document.getElementById('bras-addr-upd-sn').classList.add('h');
    toast(`SN обновлён: ${snOld} → ${snNew}`, 'ok');
  } catch(e) { toast('Ошибка: '+e.message, 'err'); }
}

let _brasAddrOldSn = null;

async function brasAddrSave() {
  const sn      = gv('bras-addr-sn').trim().toUpperCase();
  const login   = gv('bras-addr-login').trim();
  const address = gv('bras-addr-address').trim();
  const snOld   = gv('bras-addr-sn-old').trim().toUpperCase();
  if(!sn) { toast('Введите SN','warn'); return; }
  try {
    // snOld is updated by brasAddrUpdSn to snNew after replacement
    // so if snOld===sn, the replacement already happened — just update address
    if(snOld && snOld !== sn) {
      await POST('/address/delete', {sn: snOld});
    }
    await POST('/address/update', {sn, login, address});
    closeModal('bras-addr-modal');
    toast(`Сохранено: ${sn}`, 'ok');
  } catch(e) { toast('Ошибка: '+e.message, 'err'); }
}




async function addrBookLoad() {
  try {
    const d = await GET('/address/stats');
    const txt = d.total
      ? `${d.total} записей, обновлено: ${d.updated_at||'—'}${d.last_msg_id ? `, последний msg_id: ${d.last_msg_id}` : ''}`
      : 'Пусто — загрузите telegram.json';
    ['addr-stats', 'addr-stats-cfg'].forEach(id => {
      const el = document.getElementById(id);
      if(el) el.textContent = txt;
    });
    // If search field has value — trigger search immediately
    // Import button: available for all users (non-admins get incremental only)
    const importBtn = document.getElementById('addr-import-btn');
    if(importBtn) importBtn.classList.remove('h');
    // Full reset checkbox: admin only
    const fullWrap = document.getElementById('addr-import-full-wrap');
    if(fullWrap) fullWrap.classList.toggle('h', S.role !== 'admin');
    const q = document.getElementById('addr-search')?.value?.trim();
    if(q && q.length >= 1) {
      addrSearch(q);
    } else if(d.total > 0) {
      const r = await GET('/address/list?limit=50');
      _renderAddrTable(r.results || []);
      hide('addr-results-card');
      show('addr-list-wrap');
    }
  } catch(e) {}
}

function _renderAddrTable(rows) {
  const tbody = document.getElementById('addr-tbody');
  if(!tbody) return;
  if(!rows.length) {
    tbody.innerHTML = '<tr><td colspan=4 style="color:var(--txt3)">Ничего не найдено</td></tr>';
    return;
  }
  tbody.innerHTML = rows.map(r => {
    const brasBtn = r.login
      ? `<button class="btn bg bsm bic" title="Найти на BRAS" onclick="addrGoToBras('${EA(r.login)}')">🌐</button>`
      : '';
    const oxdBtn  = `<button class="btn bg bsm bic" title="Найти в Oxidized" onclick="addrGoToOxd('${EA(r.sn)}')">🔍</button>`;
    const editBtn = `<button class="btn bg bsm bic" title="Редактировать" onclick="addrEditOpen(this)" data-sn="${E(r.sn)}" data-login="${E(r.login)}" data-addr="${E(r.address)}">✏️</button>`;
    return `<tr>
      <td class="mono">${E(r.sn)}</td>
      <td>${r.login ? _brasLink(r.login) : ''}</td>
      <td>${E(r.address)}</td>
      <td style="white-space:nowrap">${brasBtn} ${oxdBtn} ${editBtn}</td>
    </tr>`;
  }).join('');
}

let _addrEditSn = null;

function addrEditOpen(elOrNull) {
  let sn = '', login = '', address = '';
  const isNew = !elOrNull || elOrNull === null;
  if(!isNew) {
    sn      = elOrNull.dataset.sn    || '';
    login   = elOrNull.dataset.login || '';
    address = elOrNull.dataset.addr  || '';
  }
  _addrEditSn = isNew ? null : sn;
  gv2('addr-edit-sn',    sn);
  gv2('addr-edit-login', login);
  gv2('addr-edit-addr',  address);
  gv2('addr-edit-sn-old', sn);  // remember original SN for update
  document.getElementById('addr-edit-del').classList.toggle('h', isNew);
  document.getElementById('addr-edit-sn').readOnly = false;  // always editable
  openModal('addr-edit-modal');
}

async function addrEditSave() {
  const sn      = gv('addr-edit-sn').trim().toUpperCase();
  const snOld   = gv('addr-edit-sn-old').trim().toUpperCase();
  const login   = gv('addr-edit-login').trim();
  const address = gv('addr-edit-addr').trim();
  if(!sn) { toast('Введите SN','warn'); return; }
  try {
    // If SN changed — delete old record first
    if(snOld && snOld !== sn) {
      await POST('/address/delete', {sn: snOld});
    }
    await POST('/address/update', {sn, login, address});
    closeModal('addr-edit-modal');
    toast('Сохранено','ok');
    const q = document.getElementById('addr-search')?.value?.trim();
    if(q?.length >= 1) addrSearch(q);
    else addrBookLoad();
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

async function addrEditDelete() {
  if(!_addrEditSn) return;
  if(!confirm(`Удалить ${_addrEditSn}?`)) return;
  try {
    await POST('/address/delete', {sn: _addrEditSn});
    closeModal('addr-edit-modal');
    toast('Удалено','ok');
    const q = document.getElementById('addr-search')?.value?.trim();
    if(q?.length >= 1) addrSearch(q);
    else addrBookLoad();
  } catch(e) { toast('Ошибка: '+e.message,'err'); }
}

function _brasLink(q, label, style = 'color:var(--acc);font-weight:700') {
  const val = String(q || '').trim();
  if(!val) return E(label ?? '');
  const href = `/?module=bras&q=${encodeURIComponent(val)}`;
  return `<a class="bras-link" href="${E(href)}" title="Проверить сессию на BRAS"` +
    ` onclick="event.preventDefault();event.stopPropagation();addrGoToBras('${EA(val)}')" style="${style}">${E(label ?? val)}</a>`;
}

function addrGoToBras(login) {
  nav('bras', document.querySelector('.ni[onclick*="bras"]'));
  const el = document.getElementById('bq');
  if(el) el.value = login;
  brasSearch();
}

function addrGoToOxd(sn) {
  nav('oxd', document.querySelector('.ni[onclick*="oxd"]'));
  gv2('oxd-sn-q', sn);
  oxdSearch();
}

async function addrImport(input, full=false) {
  const file = input.files[0];
  if(!file) return;
  const st = document.getElementById('addr-import-status');
  st.textContent = '⏳ Парсинг и загрузка...';
  const fd = new FormData();
  fd.append('file', file);
  if(full) fd.append('full', '1');
  try {
    const r = await fetch('/api/address/import', {method:'POST', body: fd, headers: {'X-Requested-With':'XMLHttpRequest'}});
    let d;
    try { d = await r.json(); } catch(e) {
      st.textContent = r.status === 413
        ? '❌ 413: файл больше лимита прокси (nginx client_max_body_size)'
        : `❌ Сервер вернул ошибку (${r.status})`;
      return;
    }
    if(d.error) { st.textContent = '❌ ' + d.error; return; }
    const mode = d.incremental ? `инкрементально (с msg_id ${d.since_id})` : 'полностью';
    st.textContent = `✅ Импортировано ${d.count} записей ${mode}, новый msg_id: ${d.max_id}`;
    addrBookLoad();
    toast(`Адресная книга: +${d.count} записей`, 'ok');
  } catch(e) { st.textContent = '❌ ' + e.message; }
  input.value = '';
}

let _addrSearchTimer = null;
function addrSearch(q) {
  clearTimeout(_addrSearchTimer);
  if(q.length < 1) { addrBookLoad(); return; }
  _addrSearchTimer = setTimeout(async () => {
    try {
      const d = await fetch(`/api/address/search?q=${encodeURIComponent(q)}`).then(r=>r.json());
      // Show search results, hide main list
      const searchTbody = document.getElementById('addr-search-tbody');
      const searchCard  = document.getElementById('addr-results-card');
      if(searchTbody) {
        const rows = d.results || [];
        searchTbody.innerHTML = rows.length
          ? rows.map(r => {
              const brasBtn = r.login
                ? `<button class="btn bg bsm bic" title="Найти на BRAS" onclick="addrGoToBras('${EA(r.login)}')">🌐</button>`
                : '';
              const oxdBtn = `<button class="btn bg bsm bic" title="Найти в Oxidized" onclick="addrGoToOxd('${EA(r.sn)}')">🔍</button>`;
              const editBtn = `<button class="btn bg bsm bic" title="Редактировать" onclick="addrEditOpen(this)"
                data-sn="${E(r.sn)}" data-login="${E(r.login)}" data-addr="${E(r.address)}">✏️</button>`;
              return `<tr>
                <td class="mono">${E(r.sn)}</td>
                <td>${r.login ? _brasLink(r.login) : ''}</td>
                <td>${E(r.address)}</td>
                <td style="white-space:nowrap">${brasBtn} ${oxdBtn} ${editBtn}</td>
              </tr>`;
            }).join('')
          : `<tr><td colspan=4 style="color:var(--txt3)">Ничего не найдено</td></tr>`;
      }
      show('addr-results-card');
      hide('addr-list-wrap');
    } catch(e) {}
  }, 350);
}

function addrSearchFromBras(q) {
  nav('addr', document.querySelector('.ni[onclick*="addr"]'));
  const el = document.getElementById('addr-search');
  if(el) { el.value = q; addrSearch(q); }
}

function addrSearchDebounced() {
  const q = document.getElementById('addr-search')?.value?.trim() || '';
  clearTimeout(window._addrSearchTimer);
  window._addrSearchTimer = setTimeout(() => addrSearch(q), 300);
}

function addrImportModal() { openModal('addr-import-modal'); }
function addrAutoFixModal() { openModal('addr-autofix-modal'); }


// ─── ESB Batch MAC Search ─────────────────────────────────────────────────────

let _esbBatchResults = [];

async function esbBatchSearch() {
  const raw = document.getElementById('esb-batch-input')?.value || '';
  const macs = raw.split('\n').map(s => s.trim()).filter(Boolean);
  if(!macs.length) { toast('Введите MAC-адреса','warn'); return; }

  setBtnLoad('btn-esb-batch', true, '🔍 Найти');
  hide('esb-batch-result');
  hide('btn-esb-batch-copy');

  try {
    const d = await POST('/esb/batch', {macs});
    _esbBatchResults = d.results || [];

    const lines = _esbBatchResults.map(r => {
      if(!r.found) return `${r.mac.padEnd(17)}  —  не найден${r.error ? ' ('+r.error+')' : ''}`;
      const onus = (r.port && r.llid) ? `gpon-onu_${r.port}:${r.llid}` : '';
      const loginCol = r.lk_login
        ? `${r.lk_login} (${r.pppoe || '—'})`
        : (r.pppoe || '—');
      return [
        r.mac.padEnd(17),
        loginCol.padEnd(30),
        (r.olt || '').padEnd(18),
        onus,
      ].join('  ').trimEnd();
    });

    document.getElementById('esb-batch-table').textContent = lines.join('\n');
    document.getElementById('esb-batch-stats').textContent =
      `найдено ${d.found} из ${d.total}`;
    show('esb-batch-result');
    if(d.found) show('btn-esb-batch-copy');
  } catch(e) {
    toast('Ошибка: ' + e.message, 'err');
  } finally {
    setBtnLoad('btn-esb-batch', false, '🔍 Найти');
  }
}

function esbBatchCopy() {
  const logins = _esbBatchResults
    .filter(r => r.found && r.login)
    .map(r => r.lk_login || r.pppoe || r.login);
  if(!logins.length) { toast('Нет логинов','warn'); return; }
  cpText(logins.join('\n'));
  toast('Скопировано логинов: ' + logins.length, 'ok');
}

// ─── ESB Multi-record sort ───────────────────────────────────────────────────

let _esbMultiRecords = [];
let _esbMultiSort    = {col: 'User_Name', asc: true};

function _esbMkBtn(text, onClick, compact) {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'btn bg bsm';
  if(compact) b.style.cssText = 'padding:1px 5px;font-size:10px';
  b.textContent = text;
  b.addEventListener('click', onClick);
  return b;
}

function esbMultiRender() {
  const {col, asc} = _esbMultiSort;
  const colKey = {login:'User_Name', sn:'onusn', olt:'_olt_real', onu:'_iface'}[col] || col;
  const sorted = [..._esbMultiRecords].sort((a, b) => {
    const av = (colKey === '_iface' ? a._iface : (a[colKey]||'') ).toLowerCase();
    const bv = (colKey === '_iface' ? b._iface : (b[colKey]||'') ).toLowerCase();
    return asc ? av.localeCompare(bv) : bv.localeCompare(av);
  });
  const arrow = asc ? '↑' : '↓';
  const th = (key, label) => {
    const active = col === key;
    return `<th style="padding:2px 6px;text-align:left;cursor:pointer;user-select:none;${active?'color:var(--acc)':''}"
      onclick="esbMultiSortBy('${EA(key)}')">${E(label)}${active?' '+arrow:''}</th>`;
  };
  const rows = sorted.map((r, idx) => {
    const rOlt   = r._olt_real || r.olt || '';
    const rIface = r._iface || '';
    const rLogin = r.User_Name || '';
    const rSn    = r.onusn || '';
    return `<tr style="border-top:1px solid var(--brd)">
      <td style="padding:3px 6px">${E(rLogin||'—')}</td>
      <td style="padding:3px 6px">${E(rSn||'—')}</td>
      <td style="padding:3px 6px">${E(rOlt||'—')}</td>
      <td style="padding:3px 6px">${E(rIface||'—')}</td>
      <td class="esb-m-acts" data-idx="${idx}" style="padding:3px 4px;white-space:nowrap"></td>
    </tr>`;
  }).join('');
  const grid = document.getElementById('esb-result-grid');
  grid.innerHTML =
    `<div class="dk" style="grid-column:1/-1;color:var(--acc);margin-bottom:4px">Найдено записей: ${_esbMultiRecords.length}</div>` +
    `<div style="grid-column:1/-1"><table style="font-size:11px;border-collapse:collapse;width:100%">` +
    `<tr style="color:var(--txt3)">${th('login','ЛОГИН')}${th('sn','SN')}${th('olt','OLT')}${th('onu','ONU')}<th></th></tr>` +
    rows + `</table></div>`;
  grid.querySelectorAll('td.esb-m-acts').forEach(td => {
    const r = sorted[Number(td.dataset.idx)];
    if(!r) return;
    const rOlt   = r._olt_real || r.olt || '';
    const rIface = r._iface || '';
    const rLogin = r.User_Name || '';
    const rSn    = r.onusn || '';
    if(rIface && rOlt) {
      td.append(_esbMkBtn('🔍', () => {
        nav('diag', document.querySelector('.ni[onclick*=diag]'));
        setTimeout(() => { diagOltSelect(rOlt, rOlt); gv2('d-onu', rIface); setTimeout(diagRun, 300); }, 200);
      }, true));
    }
    if(rLogin) {
      td.append(_esbMkBtn('🌐', () => {
        nav('bras', document.querySelector('.ni[onclick*=bras]'));
        gv2('bq', rLogin);
        brasSearch();
      }, true));
    }
    if(rSn) td.append(_esbMkBtn('📋SN', () => cpText(rSn), true));
    if(rIface) td.append(_esbMkBtn('📋ONU', () => cpText(rIface), true));
  });
}

function esbMultiSortBy(col) {
  if(_esbMultiSort.col === col) _esbMultiSort.asc = !_esbMultiSort.asc;
  else { _esbMultiSort.col = col; _esbMultiSort.asc = true; }
  esbMultiRender();
}

// ─── ESB Search ───────────────────────────────────────────────────────────────

async function esbSearch(force=false) {
  const q = document.getElementById('esb-q')?.value?.trim();
  if(!q) { toast('Введите логин или серийный номер','warn'); return; }

  setBtnLoad('btn-esb-search', true, '🔍 Найти');
  hide('esb-result-card'); hide('esb-error-card');

  try {
    const url = `/esb/search?q=${encodeURIComponent(q)}` + (force ? '&force=1' : '');
    const d = await GET(url);
    S.esbQuery = q;

    if(!d.found) {
      const hint = d.hint ? `\n${d.hint}` : '';
      document.getElementById('esb-error-text').textContent = `Абонент не найден: ${q}${hint}`;
      show('esb-error-card'); return;
    }

    const data = d.data || {};
    const bras = data._bras || null;
    const addr = data._address || null;
    const onuIface = (data.port && data.llid) ? `gpon-onu_${data.port}:${data.llid}` : '—';

    // Multiple records — sortable table
    if(d.count > 1 && d.all) {
      _esbMultiRecords = d.all.map(r => ({
        ...r,
        _iface: (r.port && r.llid) ? `gpon-onu_${r.port}:${r.llid}` : '',
        _olt_real: r._olt_real || r.olt || '',
      }));
      _esbMultiSort = {col: 'login', asc: true};
      document.getElementById('esb-result-card').style.maxWidth = '';
      esbMultiRender();
    } else {
      const fields = [
        ['Логин',        data.User_Name || '—'],
        ['ONU SN',       data.onusn     || '—'],
        ['OLT',          data._olt_real || data.olt || '—'],
        ['ONU',          onuIface],
        ['Адрес',        addr?.address  || '—'],
        ['Получен',      data.recv_date ? new Date(data.recv_date).toLocaleString('ru') : '—'],
        ['Обновлён',     data.last_update_date ? new Date(data.last_update_date).toLocaleString('ru') : '—'],
        ['Источник',     (d.cached ? '📦 кэш' : '') + (d.source || '—')],
      ];
      document.getElementById('esb-result-card').style.maxWidth = '500px';
      document.getElementById('esb-result-grid').innerHTML =
        fields.map(([k,v]) => `<div class="dk">${E(k)}</div><div class="dv">${E(String(v))}</div>`).join('');
    }

    // Cache badge
    d.cached ? show('esb-cache-badge') : hide('esb-cache-badge');

    // BRAS block hidden — use BRAS button to look up session
    hide('esb-bras-wrap');

    // Action buttons — only for single record mode (DOM listeners, no inline JS string interpolation)
    const actionBtns = [];
    if(!(d.count > 1 && d.all)) {
      const sn      = data.onusn || '';
      const login   = data.User_Name || '';
      const olt     = data._olt_real || data.olt || '';
      const llid    = data.llid || '';
      const onuAddr = (data.port && llid) ? `gpon-onu_${data.port}:${llid}` : '';
      if(onuAddr && olt) {
        actionBtns.push(_esbMkBtn('🔍 Диагностика', () => {
          nav('diag', document.querySelector('.ni[onclick*=diag]'));
          setTimeout(() => { diagOltSelect(olt, olt); gv2('d-onu', onuAddr); setTimeout(diagRun, 300); }, 200);
        }));
      } else if(sn) {
        actionBtns.push(_esbMkBtn('🔍 Диагностика', () => {
          nav('diag', document.querySelector('.ni[onclick*=diag]'));
          setTimeout(() => { gv2('d-sn', sn); document.getElementById('d-sn').dispatchEvent(new Event('input')); }, 150);
        }));
      }
      if(login) {
        actionBtns.push(_esbMkBtn('🌐 BRAS', () => {
          nav('bras', document.querySelector('.ni[onclick*=bras]'));
          gv2('bq', login);
          brasSearch();
        }));
      }
      if(sn) actionBtns.push(_esbMkBtn('📋 SN', () => cpText(sn)));
      if(onuIface !== '—') actionBtns.push(_esbMkBtn('📋 ONU', () => cpText(onuIface)));
    }
    document.getElementById('esb-actions').replaceChildren(...actionBtns);

    show('esb-result-card');
  } catch(e) {
    document.getElementById('esb-error-text').textContent = 'Ошибка: ' + e.message;
    show('esb-error-card');
  } finally {
    setBtnLoad('btn-esb-search', false, '🔍 Найти');
  }
}

// ESB settings — load/save url & token
function _esbRenderCfg(s) {
  const url = s?.esb?.url || '';
  gv2('c-esb-url', url.startsWith('***') ? '' : url);
  const token = s?.esb?.token || '';
  // Show placeholder if token exists but masked
  gv2('c-esb-token', token.startsWith('***') ? '' : token);
  const inp = document.getElementById('c-esb-token');
  if(inp) inp.placeholder = token ? '(сохранён)' : 'Bearer токен ESB API';
}

function _esbCollectCfg(s) {
  const url = gv('c-esb-url').trim().replace(/\/+$/, '');
  const token = gv('c-esb-token').trim();
  if(!s.esb) s.esb = {};
  s.esb.url = url;
  if(token) s.esb.token = token;
  // If empty — keep existing token (don't overwrite with empty)
}


// ════════════════════════════════════
// АВАРИИ
// ════════════════════════════════════
let _incArchive = 0;
let _incPage = 1;
let _incSearchTimer;
const _incSort = [{key:'id', order:'desc'}, {key:'closed_at', order:'desc'}];
const _incColumns = [
  ['id', '#'], ['title', 'Объект'], ['started_at', 'Начало'], ['closed_at', 'Закрыта / восст.'],
  ['peak_stops', 'Stop'], ['recovery_pct', 'Восстановление'], ['pending', 'Без Start'], ['cause_tag', 'Причина'],
  ['close_reason', 'Причина закрытия'], ['status', 'Статус']
];
let _incList = [];
let _incCurr = null;
let _incOpenSeq = 0;
let _incSessionTimer;
let _incLoadTimer = null;

function _incScheduleLoad(delay = 500) {
  clearTimeout(_incLoadTimer);
  _incLoadTimer = setTimeout(() => incLoad(), delay);
}
const _INC_ST = {active:'🔴 Активна', partial:'🟠 Частично восстановлена', recovered:'🟢 Восстановлена',
                 closed:'⚪ Закрыта', merged:'↳ В составе'};
const _INC_TAG = {mass_dying_gasp:'⚡ Массовый DyingGasp', mass_los:'✂️ Массовый LOS',
                  olt_unreachable:'📵 OLT недоступна', switch_down:'📵 Коммутатор недоступен',
                  uplink_down:'🔌 Аплинк/коммутатор', power_outage:'⚡ Питание узла', olt_ports:'🧩 Много портов OLT', switch_ports:'🧩 Много интерфейсов коммутатора'};

// по умолчанию включено; хранится в этом браузере
// без явного выбора: включено, если разрешение уже выдано (галка и логика совпадают)
function _incNotifyOn(){        // системное уведомление
  const v = localStorage.getItem('notify_inc');
  return v === 'true' || (v === null && _bnOk());
}
function _incToastOn(){ return localStorage.getItem('notify_inc') !== 'false'; }   // toast в приложении

async function incNotifyToggle(cb){
  if(cb.checked && !(await _bnEnable())){ cb.checked = false; return; }
  localStorage.setItem('notify_inc', cb.checked ? 'true' : 'false');
  toast('Уведомления об авариях: ' + (cb.checked ? 'включены' : 'выключены'), 'ok', 2500);
  if(cb.checked) _bn('🔔 Уведомления включены', 'Аварии', {tag: 'test-inc'});
}

const _incSeenToast = new Set();
function _incMarkSeen(key) {
  if(!key) return false;
  if(_incSeenToast.has(key)) return true;
  _incSeenToast.add(key);
  if(_incSeenToast.size > 200) {
    const first = _incSeenToast.values().next().value;
    _incSeenToast.delete(first);
  }
  return false;
}

let _incExactLogin = false;
function incFromBras(value) {
  const login = value.trim();
  if(!login) return toast('Введите логин абонента', 'warn');
  nav('inc', document.querySelector(".ni[onclick*=\"nav('inc'\"]"));
  for(const key of ['inc-filter', 'inc-date-from', 'inc-date-to']) gv2(key, '');
  _incExactLogin = true;
  gv2('inc-login', login);
  return incTab(0, true);
}

async function _incOpenFromToast(id, archive = false) {
  const navEl = document.querySelector(".ni[onclick*=\"nav('inc'\"]");
  if(navEl) nav('inc', navEl);
  _incExactLogin = false;
  gv2('inc-login', '');
  if(archive) {
    for(const key of ['inc-filter', 'inc-date-from', 'inc-date-to']) document.getElementById(key).value = '';
    _incSort[1] = {key:'closed_at', order:'desc'};
    await incTab(1);
    if(!_incArchive) return;
  } else await incLoad();
  if(id) await incOpen(id, {toggle: false, scrollToRow: true});
}

function _incTargetText(d) {
  if(!d) return '';
  if(d.title) return String(d.title);
  const parts = [d.olt, d.port].filter(Boolean);
  if(parts.length) return (d.scope === 'switch' ? 'Коммутатор ' : '') + parts.join(' ');
  const cached = _incList.find(x => x.id === d.id);
  return cached?.title || [cached?.olt, cached?.port].filter(Boolean).join(' ') || '';
}

async function _incStatusNotify(d){
  if(!_incToastOn() || !d || (d.status !== 'recovered' && d.status !== 'partial')) return;
  if(d._relay_event_id && _incMarkSeen('relay:' + d._relay_event_id)) return;
  let info = d;
  let target = _incTargetText(d);
  if((!target || info.sessions_total == null) && d.id) {
    try{
      const fetched = await GET('/incidents/'+d.id);
      if(fetched) info = {...d, ...fetched};
      if(!target) target = _incTargetText(info);
    }catch(e){}
  }
  const rec = d.status === 'recovered';
  const head = 'Авария #' + d.id + (rec ? ' восстановлена' : ' восстанавливается') + (target ? ' — ' + target : '');
  const lines = [head];
  if(rec && info.close_reason) lines.push(info.close_reason);
  if(Number(info.sessions_total) > 0) {
    lines.push(`RADIUS Start: ${_incRatio(info.sessions_recovered, info.sessions_total)}`);
    const pending = info.sessions_total - (info.sessions_recovered || 0);
    if(rec && pending > 0) lines.push(`Без подтверждения Start RADIUS: ${pending}`);
  }
  if(info.cause_note) lines.push(info.cause_note);
  toast(lines.join('\n'), rec ? 'ok' : 'warn', 12000, '', {
    wide: true,
    title: 'Нажмите чтобы открыть аварию',
    onClick: () => _incOpenFromToast(d.id, rec),
  });
  if(_incNotifyOn()) _bn((rec ? '✅ ' : '🟡 ') + head, lines.slice(1).join('\n') || target, {
    tag: 'incident-'+d.id+'-'+d.status,
    onclick: () => _incOpenFromToast(d.id, rec),
  });
}

function _incNotify(d){
  _incScheduleLoad(300);
  if(!_incToastOn() || !d) return;
  if(d._relay_event_id && _incMarkSeen('relay:' + d._relay_event_id)) return;
  const target = _incTargetText(d);
  const head = 'Авария #' + d.id + (target ? ' — ' + target : '');
  const lines = [head];
  if(d.cause_note) lines.push(d.cause_note);
  else if(d.cause_tag) lines.push(_INC_TAG[d.cause_tag] || d.cause_tag);
  const meta = [];
  if(d.stops != null) meta.push('Stop: ' + d.stops);
  if(d.started_at) meta.push(d.started_at);
  if(meta.length) lines.push(meta.join(' · '));
  else if(d.text) lines.push(String(d.text).replace(/^🚨\s*Авария\s*#\d+[^:\n]*:?\s*/u, '').replace(/\n+/g, ' · '));
  toast(lines.join('\n'), 'err', 20000, '', {
    wide: true,
    title: 'Нажмите чтобы открыть аварию',
    onClick: () => _incOpenFromToast(d.id),
  });
  if(_incNotifyOn()) _bn('🚨 ' + head, d.text || lines.slice(1).join('\n'),
      {tag: 'incident-'+d.id, sticky: true,
       onclick: () => _incOpenFromToast(d.id)});
}

function incTab(a, checkArchive = false, page = 1){
  _incArchive = a;
  document.getElementById('inc-tab-a').className = 'btn bsm ' + (a ? 'bg' : 'bw');
  document.getElementById('inc-tab-h').className = 'btn bsm ' + (a ? 'bw' : 'bg');
  document.getElementById('inc-date-field').classList.toggle('h', !a);
  return incLoad(page, checkArchive);
}
function incSearch(){
  clearTimeout(_incSearchTimer);
  _incRequest++;
  _incPage = 1;
  _incSearchTimer = setTimeout(() => incLoad(1), 300);
}
async function incGoPage(page){
  await incLoad(page);
  document.getElementById('inc-total').scrollIntoView({block:'nearest'});
}
function incSortBy(key){
  const sort = _incSort[_incArchive];
  const first = ['title', 'cause_tag', 'close_reason', 'status'].includes(key) ? 'asc' : 'desc';
  sort.order = sort.key === key ? (sort.order === 'asc' ? 'desc' : 'asc') : first;
  sort.key = key;
  return incLoad(1);
}
function _incHeaders(subscriber = false){
  const sort = _incSort[_incArchive];
  return _incColumns.map(([key, label]) => {
    if(!_incArchive && (key === 'closed_at' || key === 'close_reason')) return '';
    if(subscriber){
      if(key === 'started_at') label = 'Начало аварии';
      if(key === 'closed_at') label = 'Закрытие аварии';
      if(key === 'status') label = 'Статус аварии';
    }
    const active = sort.key === key;
    const asc = sort.order === 'asc';
    const aria = active ? ` aria-sort="${asc ? 'ascending' : 'descending'}"` : '';
    const arrow = active ? (asc ? '↑' : '↓') : '↕';
    const extra = subscriber && key === 'id' ? '<th scope="col">Абонент · RADIUS</th>' : '';
    return `<th scope="col"${aria}><button type="button" class="inc-sort" data-sort="${key}"
      onclick="incSortBy('${key}')" title="Сортировать по полю «${label}»">${label} <span aria-hidden="true">${arrow}</span></button></th>${extra}`;
  }).join('');
}
function _incBadges(i){
  let h = '';
  if(i.cause_tag) h += `<span class="badge berr2">${E(_INC_TAG[i.cause_tag]||i.cause_tag)}</span> `;
  if(i.olt_reach === 'down') h += '<span class="badge berr2">узел недоступен</span> ';
  if(!h) {
    const tip = i.cause_note ? ` title="${E(i.cause_note)}"` : '';
    const causes = Object.entries(i.cause?.causes || {});
    if(i.olt_reach === 'unknown_olt')
      h += `<span class="badge bwarn2"${tip}>⚠️ OLT нет в настройках</span> `;
    else if(i.olt_reach === 'unknown_service')
      h += `<span class="badge bwarn2"${tip}>⚠️ Ошибка проверки OLT</span> `;
    else if(i.cause && i.cause.total > 0 && i.cause.mass === 'Unknown')
      h += `<span class="badge"${tip}>❓ SNMP: Unknown (${i.cause.total})</span> `;
    else if(causes.length) {
      const top = causes.slice(0, 2).map(([k, v]) => `${k}: ${v}`).join(', ');
      h += `<span class="badge bwarn2"${tip}>🔀 ${E(top)}${causes.length > 2 ? '…' : ''}</span> `;
    } else if(i.terminate && Object.keys(i.terminate).length) {
      const topT = Object.entries(i.terminate).slice(0, 2).map(([k, v]) => `${k}: ${v}`).join(', ');
      h += `<span class="badge"${tip}>RADIUS: ${E(topT)}</span> `;
    } else if(i.olt_reach === 'up' && i.cause && i.cause.total === 0)
      h += '<span class="badge" title="OLT отвечает; массового ухода ONU в офлайн на GPON по SNMP и syslog не зафиксировано (возможен сброс PPPoE/BRAS или короткий разрыв до опроса)">🟢 OLT в сети · нет офлайна ONU</span> ';
    else if(i.scope === 'switch' && i.olt_reach === 'up')
      h += '<span class="badge">🟢 Коммутатор в сети</span> ';
  }
  return h || '—';
}
function _incTime(row, field){
  const utc = row[field + '_utc'];
  const d = utc && new Date(utc);
  if(!d || !Number.isFinite(d.getTime())) return row[field] || '';
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
function _incTimeHtml(row, field){
  const utc = row[field + '_utc'];
  const label = E(_incTime(row, field) || '—');
  return utc ? `<time datetime="${E(utc)}" title="UTC · ${E(utc)}">${label}</time>` : label;
}
function _incRatio(count, total){
  return `${count || 0}/${total} (${Math.floor((count || 0) * 100 / total)}%)`;
}
function _incRecovery(i){
  if(i.sessions_total) {
    const restored = Math.max(i.sessions_restored || 0, i.sessions_recovered || 0);
    return `<div>ONU или Start: <b>${_incRatio(restored, i.sessions_total)}</b></div>
      <div>Подъём ONU: ${_incRatio(i.onu_recovered, i.sessions_total)}</div>
      <div>RADIUS Start: ${_incRatio(i.sessions_recovered, i.sessions_total)}</div>`;
  }
  if(i.status === 'recovered') return i.closed_at ? _incTimeHtml(i, 'closed_at') : 'Восстановлена';
  return 'Нет данных RADIUS';
}
function _incStatus(i){
  const status = _INC_ST[i.status] || E(i.status);
  return i.needs_attention
    ? `<span class="badge berr2" title="Истёк таймаут Alertmanager. Проверка восстановления продолжается">Требует внимания</span> ${status}`
    : status;
}
function _incPending(i){
  if(i.pending == null) return '<span title="Нет данных RADIUS">—</span>';
  if(!i.pending) return '0';
  return `<button class="btn be bsm" title="Показать абонентов без подтверждённого Start RADIUS"
    onclick="event.stopPropagation();incSessionPage(1,'pending',${i.id})">${i.pending}</button>`;
}
function incSessionPage(page, state = _incCurr.session_state, id = null, reset = false){
  const search = document.getElementById('inc-sess-filter');
  const port = document.getElementById('inc-sess-port');
  const size = document.getElementById('inc-sess-size');
  return incOpen(id || _incCurr.id, {toggle:false, sessionState:state, sessionPage:page,
    sessionSearch:id || reset ? '' : (search?.value ?? _incCurr.session_search),
    sessionPort:id || reset ? '' : (port?.value ?? _incCurr.session_port),
    sessionSize:id ? 10 : Number(size?.value || _incCurr.session_per_page || 10),
    login:id ? '' : (_incCurr.session_login || ''), scrollToRow:!!id})
    .catch(e => toast(e.message || 'Ошибка загрузки абонентов','err'));
}
function incSessionSearch(){
  clearTimeout(_incSessionTimer);
  const seq = ++_incOpenSeq;
  _incSessionTimer = setTimeout(() => {
    if(_incCurr && seq === _incOpenSeq) incSessionPage(1);
  }, 250);
}
function _incSearchFocus(){
  const el = document.activeElement;
  if(el?.id !== 'inc-sess-filter') return;
  return {value:el.value, start:el.selectionStart, end:el.selectionEnd};
}
function _incSubscriberHtml(i){
  const summary = i.subscriber_summary;
  if(!summary) return i.login_recovered ? '<span class="badge bok2">Есть Start</span>'
                                      : '<span class="badge bwarn2">Нет подтверждения Start</span>';
  const {count, pending, session: s} = summary;
  if(!s) return `<b>Совпадений ${count}</b>
    <div class="inc-match-count">Со Start ${count - pending} · Без Start ${pending}</div>`;
  const duration = s.recovered && _incOutageDuration(s);
  const name = s.login || s.mac || s.onu || s.port || '—';
  const start = s.recovered ? (_incTime(s, 'started_at') ? _incTimeHtml(s, 'started_at') : 'Время неизвестно')
                            : 'Нет подтверждения';
  return `<div class="inc-match">
    <div class="inc-match-head"><strong>${E(name)}</strong>
      ${duration ? `<span class="badge bok2">Перерыв ${duration}</span>` : ''}</div>
    <div><span>Stop</span> ${_incTimeHtml(s, 'stopped_at')}</div>
    <div class="${s.recovered ? 'inc-match-up' : 'inc-match-wait'}"><span>Start</span> ${start}</div>
    ${!s.recovered && s.onu_up ? `<div>Подъём ONU · ${_incTimeHtml(s, 'onu_up_at')}</div>` : ''}
    ${count > 1 ? `<div class="inc-match-count">Ещё совпадений ${count - 1}</div>` : ''}
  </div>`;
}
function incRender(){
  const el = document.getElementById('inc-out');
  if(!el) return;
  const scrollLeft = el.querySelector('.tw')?.scrollLeft || 0;
  const focusedSort = document.activeElement?.closest('.inc-sort')?.dataset.sort;
  const prevFilter = _incSearchFocus();
  if(!_incList.length){
    const filtered = ['inc-filter','inc-date-from','inc-date-to'].some(id => document.getElementById(id).value.trim());
    el.innerHTML = gv('inc-login').trim() ? '<div class="empty">По заданным фильтрам нет аварий с подходящей сессией RADIUS</div>'
                 : filtered ? '<div class="empty">По фильтру ничего не найдено</div>'
                            : '<div class="empty"><div class="ei">✅</div>Нет аварий</div>';
    _incMountCard(prevFilter);
    return;
  }
  const closeCell = i => {
    const [reason, by] = [i.close_reason, i.closed_by].map(s => (s || '').trim());
    if(!reason && !by) return '—';
    return (reason ? E(reason) : '—') + (by ? ` <span style="font-size:10px;color:var(--txt3)">(${E(by)})</span>` : '');
  };
  const subscriber = _incList[0].login_recovered != null;
  el.innerHTML = `<div class="tw"><table><thead><tr>${_incHeaders(subscriber)}<th></th></tr></thead><tbody>` +
    _incList.map(i => `<tr data-inc-id="${i.id}" class="${_incCurr && _incCurr.id === i.id ? 'sel' : ''}" style="cursor:pointer" onclick="incOpen(${i.id})">
      <td>${i.id}</td>${subscriber ? `<td>${_incSubscriberHtml(i)}</td>` : ''}<td>${E(i.title)}${i.scope==='rca'?' <span class="badge">RCA</span>':((i.affected_ports||[]).length>1?' <span class="badge">+'+((i.affected_ports||[]).length-1)+'</span>':'')}</td>
      <td>${_incTimeHtml(i,'started_at')}</td>${_incArchive ? `<td>${_incTimeHtml(i,'closed_at')}</td>` : ''}<td>${i.peak_stops}</td>
      <td>${_incRecovery(i)}</td><td>${_incPending(i)}</td><td>${_incBadges(i)}</td>${_incArchive ? `<td>${closeCell(i)}</td>` : ''}<td>${_incStatus(i)}</td>
      <td><button class="btn bg bsm bic" title="Открыть диагностику" onclick="event.stopPropagation();incDiag(${i.id})">🔍</button></td></tr>`).join('') + '</tbody></table></div>';
  el.querySelector('.tw').scrollLeft = scrollLeft;
  if(focusedSort) el.querySelector(`.inc-sort[data-sort="${focusedSort}"]`)?.focus({preventScroll:true});
  _incMountCard(prevFilter);
}
let _incRequest = 0;
async function incLoad(page, checkArchive = false){
  if(page !== undefined){
    _incPage = page;
    _incOpenSeq++;
    _incCurr = null;
  }
  clearTimeout(_incSearchTimer);
  const seq = ++_incRequest;
  const {key, order} = _incSort[_incArchive];
  const params = new URLSearchParams({archive: _incArchive ? '1' : '0', sort:key, order,
    page:_incPage, per_page:document.getElementById('inc-per-page').value});
  const search = document.getElementById('inc-filter').value.trim();
  if(search) params.set('search', search);
  const login = gv('inc-login').trim();
  if(login) params.set(_incExactLogin ? 'login' : 'subscriber', login);
  if(page !== undefined && (login || _incList[0]?.login_recovered != null)){
    // Never leave another subscriber's results under a new login while loading.
    _incList = [];
    for(const id of ['inc-total','inc-pag-top','inc-pag','inc-card']) document.getElementById(id).replaceChildren();
    document.getElementById('inc-out').textContent = 'Поиск аварий…';
  }
  if(_incArchive) params.set('date_field', document.getElementById('inc-date-field').value);
  for (const [key,id] of [['from','inc-date-from'],['to','inc-date-to']]) {
    const v = document.getElementById(id)?.value;
    if(v){
      params.set(key,v);
      const local = new Date(v + (key === 'from' ? 'T00:00:00' : 'T23:59:59'));
      params.set(key+'_offset', -local.getTimezoneOffset());
    }
  }
  try {
    const d = await GET('/incidents?' + params);
    if(seq !== _incRequest) return;
    if(checkArchive && login && !_incArchive && !d.total) {
      toast('Активных аварий по логину нет. Проверяю архив', 'ok');
      return incTab(1);
    }
    _incList = d.incidents || [];
    _incPage = d.page;
    const pages = Math.ceil(d.total / d.per_page);
    document.getElementById('inc-total').textContent =
      `Всего: ${d.total}` + (pages > 1 ? ` · стр. ${d.page} из ${pages}` : '');
    for(const id of ['inc-pag-top','inc-pag']) renderPag(id, d.page, pages, incGoPage);
    incRender();
    const current = _incCurr && _incList.find(i => i.id === _incCurr.id);
    if(current && (_incCurr.needsReload || ['pending','status','needs_attention','sessions_total','onu_recovered','sessions_restored'].some(k => current[k] !== _incCurr[k])
        || (_incCurr.session_login && !_incCurr.session_search && !_incCurr.session_port &&
            current.login_recovered !== Number(_incCurr.session_counts?.pending === 0)))){
      await incSessionPage(_incCurr.session_page);
      if(seq !== _incRequest) return;
    }
    if(!_incArchive && !search && !login && !params.has('from') && !params.has('to')) {
      const b = document.getElementById('inc-badge');
      if(b){ b.textContent = d.total; b.classList.toggle('h', !d.total); }
    }
  } catch(e) {
    if(seq !== _incRequest) return;
    if(!_incList.length) document.getElementById('inc-out').textContent = 'Не удалось загрузить аварии';
    toast(e.message || 'Ошибка загрузки аварий','err');
  }
}
async function incDiag(id){
  try {
    const i = await GET('/incidents/'+id);
    if(['switch','rca'].includes(i.scope)) { await incOpen(id, {toggle: false}); toast('Выберите дочернюю аварию OLT','warn'); return; }
    const p = new URLSearchParams({module:'diag',olt:i.olt});
    const port = _parsePort(i.port || '');
    if(port) p.set('port',port); else p.set('check','olt');
    location.href = location.pathname + '?' + p;
  } catch(e) { toast(e.message || 'Ошибка','err'); }
}
function _incOutageDuration(s) {
  const end = s.recovered ? s.started_at : s.onu_up ? s.onu_up_at : '';
  if(!s.stopped_at || !end) return '';
  // Fall back to the original wall-clock fields on older servers.
  const timestamp = value => {
    const iso = value.replace(' ', 'T') + '.000Z';
    const ms = Date.parse(iso);
    return Number.isFinite(ms) && new Date(ms).toISOString() === iso ? ms : NaN;
  };
  const endUtc = s.recovered ? s.started_at_utc : s.onu_up_at_utc;
  const seconds = s.stopped_at_utc && endUtc
    ? (Date.parse(endUtc) - Date.parse(s.stopped_at_utc)) / 1000
    : (timestamp(end) - timestamp(s.stopped_at)) / 1000;
  if(!Number.isFinite(seconds) || seconds < 0) return '';
  const days = Math.floor(seconds / 86400);
  const clock = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60]
    .map(n => String(n).padStart(2, '0')).join(':');
  return days ? `${days} дн. ${clock}` : clock;
}

function incCopySession(index) {
  const s = _incCurr?.sessions?.[index];
  if(!s) return;
  const restored = s.recovered ? (_incTime(s,'started_at') || 'время неизвестно') : 'не подтверждено (нет Start RADIUS)';
  cpText([
    s.login ? `Логин: ${s.login}` : `MAC: ${s.mac || 'нет данных'}`,
    `Отключение: ${_incTime(s,'stopped_at') || 'время неизвестно'}`,
    `Восстановление ONU: ${s.onu_up ? _incTime(s,'onu_up_at') : 'не подтверждено'}`,
    `Восстановление сессии: ${restored}`,
    ...(s.stopped_at_utc ? [`Часовой пояс: ${Intl.DateTimeFormat().resolvedOptions().timeZone}`] : []),
    `Длительность перерыва: ${_incOutageDuration(s) || 'неизвестна'}`,
    `Причина отключения (RADIUS): ${s.cause || 'не указана'}`,
  ].join('\n'));
}

const _incSessionGroups = {
  none: ['Нет подтверждений', 'berr2'],
  onu_only: ['Только ONU', 'bwarn2'],
  start_only: ['Только Start', 'bwarn2'],
  both: ['ONU и Start', 'bok2'],
  mixed: ['Разные подтверждения', 'bwarn2'],
};
const _incSessionHints = {
  all: 'Start означает начало сессии. Если ONU не отключалась или опрос пропустил отключение, отметки о подъёме может не быть.',
  pending: 'После отключения не найден RADIUS Start. У части абонентов ONU уже могла подняться.',
  mixed: 'У абонента несколько отключений. Для одних подтверждён только подъём ONU, для других только Start. Показано отключение без Start.',
  start_only: 'Сессия началась. ONU могла всё время оставаться в сети или опрос пропустил её отключение.',
  onu_only: 'OLT подтвердила подъём ONU. Запись RADIUS Start пока не найдена.',
  none: 'Нет ни записи RADIUS Start, ни подтверждения подъёма ONU от OLT.',
  both: 'OLT подтвердила подъём ONU, а RADIUS зарегистрировал начало сессии.',
};

function _incSessionFilters(i, search = i.session_search || ''){
  const counts = i.session_counts;
  if(!counts || (!counts.all && !search && !i.session_port)) return '';
  const ports = i.session_ports || [];
  const total = counts[i.session_state];
  const first = (i.session_page - 1) * i.session_per_page + 1;
  const pages = Math.ceil(total / i.session_per_page);
  const button = (key, label) => {
    const active = i.session_state === key;
    if(key === 'mixed' && !active && !counts.mixed) return '';
    return `<button type="button" class="btn bsm ${active ? 'bp' : 'bg'}" title="${E(_incSessionHints[key])}" aria-pressed="${active}"
      onclick="incSessionPage(1,'${key}')">${label} <b>${counts[key]}</b></button>`;
  };
  return `<div id="inc-sess-groups" class="inc-sess-tools" role="group" aria-label="Подтверждения по абонентам">
      ${button('all','Все')}
      ${Object.entries(_incSessionGroups).map(([key,[label]]) => button(key,label)).join('')}
      ${button('pending','Без Start')}
    </div>
    <div class="inc-sess-tools">
      <input class="fc" type="search" id="inc-sess-filter" placeholder="Логин, MAC, ONU, порт, причина или время"
        aria-label="Поиск по всем страницам аварии" oninput="incSessionSearch()" value="${E(search)}">
      ${ports.length > 1 || i.session_port ? `<select class="fc" id="inc-sess-port" aria-label="Порт" onchange="incSessionPage(1)">
        <option value="">Все порты</option>${ports.map(p => `<option value="${E(p)}" ${p === i.session_port ? 'selected' : ''}>${E(p)}</option>`).join('')}
      </select>` : ''}
      <button class="btn bg bsm" type="button" onclick="incSessionPage(1,'all',null,true)">Сбросить</button>
      <span class="inc-sess-range" aria-live="polite">${total ? `${first}–${first+i.sessions.length-1} из ${total}` : 'Нет совпадений'}</span>
      <select class="fc" id="inc-sess-size" aria-label="Абонентов на странице" onchange="incSessionPage(1)">
        ${[10,25,50,100].map(n => `<option value="${n}" ${n === i.session_per_page ? 'selected' : ''}>По ${n}</option>`).join('')}
      </select>
      ${pages > 1 ? `<button type="button" class="pb" title="Первая страница" onclick="incSessionPage(1)">«</button>
        <div class="pag" id="inc-sess-pag"></div>
        <button type="button" class="pb" title="Последняя страница" onclick="incSessionPage(${pages})">»</button>` : ''}
    </div>`;
}

function _incRenderSessions() {
  const wrap = document.getElementById('inc-sess-tables');
  if(!wrap || !_incCurr) return;
  const sess = _incCurr.sessions || [];
  const row = (x, index) => {
    const main = x.login || x.mac || '';
    const mainHtml = main ? _brasLink(main, main) : '—';
    const macHtml = (x.login && x.mac)
      ? ` ${_brasLink(x.mac, x.mac, 'font-size:10px;color:var(--txt3)')}`
      : '';
    const key = x.mixed ? 'mixed' : x.recovered ? (x.onu_up ? 'both' : 'start_only') : (x.onu_up ? 'onu_only' : 'none');
    const [label, badge] = _incSessionGroups[key];
    return `<tr><td>${mainHtml}${macHtml}</td><td>${E(x.onu||x.port)}</td>
      <td><span class="badge ${badge}" title="${E(_incSessionHints[key])}">${label}</span></td><td>${E(x.cause)}</td>
      <td>${_incTimeHtml(x,'stopped_at')}</td><td>${x.onu_up ? _incTimeHtml(x,'onu_up_at') : '—'}</td><td>${x.recovered ? _incTimeHtml(x,'started_at') : '—'}</td>
      <td>${_incOutageDuration(x) || '—'}</td>
      <td><button type="button" class="btn bg bsm" onclick="incCopySession(${index})"
        title="Скопировать данные об отключении абонента ${E(main)}">📋 Копировать</button></td></tr>`;
  };
  wrap.innerHTML = `<div class="tw" style="margin-top:10px;max-height:380px;overflow:auto"><table><thead><tr>
      <th>Абонент</th><th>ONU / порт</th><th>Подтверждено</th><th>Причина</th><th>Упал</th><th>Подъём ONU</th><th>RADIUS Start</th><th>Перерыв</th><th></th>
    </tr></thead><tbody>${sess.map(row).join('')}</tbody></table></div>`;
}

function _incCardHtml(i, search = i.session_search || ''){
  const sess = i.sessions || [];
  const snmp = i.cause ? Object.entries(i.cause.causes).map(([k,v])=>k+': '+v).join(', ') : '';
  const term = i.terminate ? Object.entries(i.terminate).map(([k,v])=>k+': '+v).join(', ') : '';
  const ev = i.rca?.evidence;
  const closedLabel = i.status === 'recovered' ? 'Восстановлена' : 'Закрыта';
  const closedInfo = i.closed_at
    ? `${closedLabel}: <b>${_incTimeHtml(i,'closed_at')}</b>` +
      (i.closed_by ? ` (${E(i.closed_by)})` : '') +
      (i.close_reason ? ` · <b>Причина закрытия:</b> ${E(i.close_reason)}` : '')
    : '';
  return `<div class="card"><div class="ct">Авария #${i.id} — ${E(i.title)}<button class="btn bg bsm bic" style="margin-left:auto" title="Свернуть" onclick="incCollapse()">✕</button></div>
    <div style="font-size:12px;line-height:1.8">
      ${_incStatus(i)} · Начало: ${_incTimeHtml(i,'started_at')} ${i.started_at_utc ? E(Intl.DateTimeFormat().resolvedOptions().timeZone) : ''} · Сигналов: ${i.alerts_count} · Пик Stop: ${i.peak_stops}<br>
      ${i.needs_attention ? '<b style="color:var(--err)">Истёк таймаут Alertmanager. Проверка восстановления продолжается.</b><br>' : ''}
      ${i.cause_note ? `<b style="color:var(--${(i.cause_tag || i.olt_reach === 'down' || i.olt_reach === 'unknown_service') ? 'err' : 'warn'})">${E(i.cause_note)}</b><br>` : ''}
      ${i.olt_reach ? 'Доступность узла: <b>'+E({up:'в сети',down:'НЕ ОТВЕЧАЕТ',unknown_olt:'OLT нет в настройках'}[i.olt_reach]||i.olt_reach)+'</b><br>' : ''}
      ${snmp ? 'Причины отключения ONU (SNMP): '+E(snmp)+'<br>' : ''}
      ${term ? 'Acct-Terminate-Cause: '+E(term)+'<br>' : ''}
      ${i.enrich_error ? '<span style="color:var(--err)">'+E(i.enrich_error)+'</span><br>' : ''}
      ${i.affected_ports.length ? 'Затронуто: '+E(i.affected_ports.join(', '))+'<br>' : ''}
      ${closedInfo}
    </div>
    <div style="margin-top:8px;display:flex;gap:8px">
      <button class="btn bg bsm" onclick="incDiag(${i.id})">🔍 Диагностика</button>
      ${['active','partial','merged','recovered','closed'].includes(i.status) ? `<button class="btn bg bsm" title="Пересчитать состав абонентов, Stop и Start по VictoriaLogs" onclick="incRefresh(${i.id})">🔄 Обновить данные</button>` : ''}
      ${['active','partial'].includes(i.status) ? `<button class="btn be bsm" onclick="incClose(${i.id})">Закрыть аварию</button>` : ''}
    </div>
    ${i.session_login ? `<div class="ct" style="margin-top:12px">Абонент · ${E(i.session_login)}
      <button class="btn bg bsm" onclick="incOpen(${i.id}, {toggle:false,login:''})">Все сессии</button>
      ${i.session_counts?.all || search || i.session_port ? '' : '<span>В этой аварии абонент не найден</span>'}</div>` : ''}
    ${_incSessionFilters(i, search)}
    ${sess.length ? '<div id="inc-sess-tables"></div>' : ''}
    ${i.children?.length ? `<div class="ct" style="margin-top:12px">Объединённые аварии (${i.children.length})</div><div class="tw"><table><tbody>${i.children.map(k=>`<tr style="cursor:pointer" onclick="incOpen(${k.id}, {toggle: false})"><td>#${k.id}</td><td>${E(k.title)}</td><td>${k.peak_stops} Stop</td><td>${k.recovery_pct>=0?k.recovery_pct+'%':'—'}</td><td>${_incBadges(k)}</td></tr>`).join('')}</tbody></table></div>` : ''}
    ${ev && ev.syslog?.length ? `<div class="ct" style="margin-top:12px">Syslog коммутатора</div><div style="font-size:11px;font-family:monospace">${ev.syslog.map(l=>_incTimeHtml(l,'ts')+' '+E(l.msg)).join('<br>')}</div>` : ''}
    ${i.logs?.length ? `<div class="ct" style="margin-top:12px">Syslog оборудования (${i.logs.length})</div><div style="font-size:11px;font-family:monospace;max-height:260px;overflow:auto">${i.logs.map(l=>_incTimeHtml(l,'ts')+' '+E(l.host+' '+l.msg)).join('<br>')}</div>` : ''}
  </div>`;
}
function _incMountCard(focus){
  document.querySelectorAll('#inc-out tr.inc-detail-row').forEach(tr => tr.remove());
  document.querySelectorAll('#inc-out tbody tr.sel').forEach(tr => tr.classList.remove('sel'));
  const fallback = document.getElementById('inc-card');
  if(fallback) fallback.innerHTML = '';
  if(!_incCurr) return;
  const html = _incCardHtml(_incCurr, focus?.value);
  const row = document.querySelector(`#inc-out tbody tr[data-inc-id="${_incCurr.id}"]`);
  if(row) {
    row.classList.add('sel');
    const detailTr = document.createElement('tr');
    detailTr.className = 'inc-detail-row';
    const td = document.createElement('td');
    td.colSpan = row.children.length;
    td.innerHTML = html;
    detailTr.appendChild(td);
    row.insertAdjacentElement('afterend', detailTr);
  } else if(fallback && !_incList.some(x => x.id === _incCurr.id)) {
    fallback.innerHTML = html;
  }
  if(_incCurr.session_counts) renderPag('inc-sess-pag', _incCurr.session_page,
    Math.ceil(_incCurr.session_counts[_incCurr.session_state] / _incCurr.session_per_page), incSessionPage);
  if((_incCurr.sessions || []).length && document.getElementById('inc-sess-tables')) _incRenderSessions();
  if(focus){
    const input = document.getElementById('inc-sess-filter');
    input?.focus({preventScroll:true});
    input?.setSelectionRange(focus.start, focus.end);
  }
}
function incCollapse(){
  _incOpenSeq++;
  _incCurr = null;
  _incMountCard();
}
async function incOpen(id, opts = {}){
  const { toggle = true, scrollToRow = false, sessionState = 'all', sessionPage = 1,
    sessionSearch = '', sessionPort = '', sessionSize = 10, login = gv('inc-login').trim() } = opts;
  if(toggle && _incCurr && _incCurr.id === id) {
    incCollapse();
    return;
  }
  const seq = ++_incOpenSeq;
  const params = new URLSearchParams({session_per_page:sessionSize});
  const query = sessionSearch.trim();
  if(query){
    params.set('session_search', query);
    if(/^(?:\d{4}-\d\d-\d\d )?\d\d:\d\d(?::\d\d)?$/.test(query)){
      const local = query.includes(' ') ? new Date(query.replace(' ', 'T')) : new Date(_incCurr?.started_at_utc);
      if(Number.isFinite(local.getTime())) params.set('session_offset', -local.getTimezoneOffset());
    }
  }
  if(sessionPort) params.set('session_port', sessionPort);
  if(sessionState !== 'all') params.set('session_state', sessionState);
  if(sessionPage > 1) params.set('session_page', sessionPage);
  if(login) params.set(_incExactLogin ? 'login' : 'subscriber', login);
  const i = await GET('/incidents/'+id+'?'+params);
  if(seq !== _incOpenSeq) return;
  const focus = _incCurr?.id === id && !scrollToRow ? _incSearchFocus() : null;
  _incCurr = i;
  _incMountCard(focus);
  if(scrollToRow) {
    const row = document.querySelector(`#inc-out tbody tr[data-inc-id="${i.id}"]`);
    const target = sessionState === 'pending' && document.getElementById('inc-sess-groups');
    (target || row || document.getElementById('inc-card'))?.scrollIntoView({behavior:'smooth', block:'nearest'});
  }
}
async function incRefresh(id){
  toast('Обновляю…','ok');
  try{
    await POST('/incidents/'+id+'/refresh', {});
    if(_incCurr?.id === id) await incSessionPage(_incCurr.session_page);
    incLoad();
  }
  catch(e){ toast(e.message||'Ошибка','err'); }
}
async function incClose(id){
  const reason = prompt('Укажите причину закрытия аварии:');
  if(reason === null) return;
  if(!reason.trim()) return toast('Укажите причину закрытия аварии', 'warn');
  try{
    await POST('/incidents/'+id+'/close', {reason});
    toast(`Авария #${id} закрыта · Открыть в архиве`, 'ok', 7000, '', {
      onClick: () => _incOpenFromToast(id, true).catch(e => toast(e.message || 'Ошибка загрузки аварии', 'err'))
    });
    incCollapse();
    incLoad();
  }
  catch(e){ toast(e.message||'Ошибка','err'); }
}

// ── Настройки аварий ──
const _INC_FIELDS = [
  ['Причина отключения ONU', null],
  ['mass_ratio','Массовый DyingGasp/LOS: доля ONU, %',60,'number'],
  ['mass_min','Массовый: минимум ONU с одной причиной',5,'number'],
  ['window_min','Окно давности отключения, мин',15,'number'],
  ['Отбор абонентов по RADIUS Stop', null],
  ['stop_before_min','До начала аварии, мин',2,'number',1440],
  ['stop_after_min','После начала аварии, мин',5,'number',1440],
  ['Обработка', null],
  ['notify_delay_sec','Задержка уведомления (сбор шторма), сек',15,'number'],
  ['recheck_sec','Период фоновой сверки Start, сек',120,'number'],
  ['Labels алертов', null],
  ['label_olt','Label OLT','olt','text'],
  ['label_port','Label PON-порта','pon_port','text'],
  ['label_switch','Label коммутатора (через запятую)','switch,device','text'],
  ['label_iface','Label интерфейса (через запятую)','ifname,interface','text'],
  ['skip_alertname_re','alertname «восстановления» (regex)','start|recover','text'],
  ['Уведомления (браузер всем пользователям — всегда)', null],
  ['telegram_token','Telegram bot token','','password'],
  ['telegram_chat_id','Telegram chat id','','text'],
  ['notify_url','Webhook-URL уведомлений','','text'],
  ['notify_health','Telegram/webhook: недоступность OLT/BRAS (1=да, 0=нет)',0,'number'],
  ['VictoriaLogs', null],
  ['vlogs_url','URL (https://logs.svc.ccs.ru)','','text'],
  ['vlogs_user','Пользователь','','text'],
  ['vlogs_password','Пароль','','password'],
  ['vl_radius_filter','Фильтр Radius (LogsQL)','log_source:radius_accounting circuit_node:*','text'],
  ['vl_f_status','Поле статуса Acct','status','text'],
  ['vl_stop_value','Значение Stop','Stop','text'],
  ['vl_start_value','Значение Start','Start','text'],
  ['vl_f_login','Поле логина','radius_user','text'],
  ['vl_f_mac','Поле MAC','client_mac','text'],
  ['vl_f_node','Поле OLT/узла (пусто = regex по Circuit-ID)','circuit_node','text'],
  ['vl_f_port','Поле порта OLT','circuit_port','text'],
  ['vl_f_llid','Поле LLID / ONU ID','circuit_llid','text'],
  ['vl_f_cause','Поле Terminate-Cause (если есть)','Acct-Terminate-Cause','text'],
  ['vl_f_circuit','Legacy поле Circuit-ID','Agent-Circuit-Id','text'],
  ['vl_syslog_filter','Фильтр syslog (LogsQL)','log_source:network_equipment','text'],
  ['vl_f_host','Поле host в syslog','host','text'],
  ['RCA / группировка', null],
  ['rca_window_min','Окно группировки, мин',15,'number'],
  ['rca_port_min','Портов на OLT для «OLT-аварии»',3,'number'],
  ['rca_olt_min','OLT за узлом/коммутатором для группировки',2,'number'],
];
function _incCfgRender(s){
  const el = document.getElementById('cfg-inc-body'); if(!el) return;
  const v = s.incidents || {};
  let h = '<div class="card">';
  for(const f of _INC_FIELDS){
    if(f[1] === null){ h += `</div><div class="card"><div class="ct">${f[0]}</div>`; continue; }
    const [k,l,d,t,max] = f;
    const bounds = max == null ? '' : ` min="0" max="${max}" step="1" required`;
    let val = v[k] ?? d;
    if(k === 'mass_ratio' && v[k] !== undefined && v[k] <= 1) val = Math.round(v[k]*100);
    h += `<div class="fg" style="max-width:420px"><label class="fl" for="inc-c-${k}">${l}</label><input class="fc" type="${t}" id="inc-c-${k}" value="${E(String(val))}"${bounds}></div>`;
    if(k === 'stop_after_min'){
      h += '<div style="font-size:12px;color:var(--txt3)">Поздние Stop учитываются только у уже отобранных абонентов. Для пересчёта существующей аварии нажмите «Обновить данные» в её карточке.</div>';
    }
  }
  const topo = JSON.stringify(v.topology || {olts:{}, switches:{}}, null, 2);
  h += `</div><div class="card"><div class="ct">Топология</div>
    <div style="font-size:11px;color:var(--txt3);margin-bottom:6px">{"olts":{"OLT1":{"uplink":"SW1","site":"Узел-5"}},"switches":{"SW1":{"ip":"10.0.0.2","parent":"SW-CORE","syslog":["sw1"]}}}</div>
    <textarea class="fc" id="inc-c-topology" rows="10" style="font-family:monospace;font-size:11px">${E(topo)}</textarea></div>`;
  el.innerHTML = h;
}
function _incCfgCollect(s){
  if(!document.getElementById('inc-c-topology')) return true;   // вкладка не рендерилась
  const v = Object.assign({}, s.incidents || {});
  for(const f of _INC_FIELDS){
    if(f[1] === null) continue;
    const [k,label,,t,max] = f;
    const raw = gv('inc-c-'+k).trim();
    if(max != null && (!/^\d+$/.test(raw) || Number(raw) > max)){
      toast(`${label} — укажите целое число от 0 до ${max}`,'err');
      return false;
    }
    v[k] = t === 'number' ? (raw === '' ? undefined : parseFloat(raw)) : raw;
  }
  if(v.mass_ratio !== undefined) v.mass_ratio = Math.min(100, Math.max(1, v.mass_ratio)) / 100;
  try{ v.topology = JSON.parse(gv('inc-c-topology') || '{}'); }
  catch(e){ toast('Топология: неверный JSON','err'); return false; }
  s.incidents = v;
  return true;
}


// ════════════════════════════════════
// MONITOR — статус всех OLT
// ════════════════════════════════════
let _monData = null, _monTimer = null;

const _monDur = s => s == null ? '—' : s < 60 ? s + 'с' : s < 3600 ? Math.floor(s / 60) + 'м' : Math.floor(s / 3600) + 'ч ' + Math.floor(s % 3600 / 60) + 'м';

function _monState(o) {
  if(o.reset === 'closing') return ['warn', 'Закрытие сессий'];
  if(o.reset === 'connecting') return ['warn', 'Подключение'];
  if(o.health?.dead) return ['err', 'DEAD ' + _monDur(o.health.dead_s)];
  if(o.tcp_error)    return ['err', 'TCP недоступен'];
  if(o.down_reason)  return ['err', 'Недоступен'];
  const pool = o.pool || [];
  if(o.health?.fails > 0 && !pool.some(x => x.connected)) return ['warn', `Нет ответа (${o.health.fails})`];
  if(!o.pool_started) return (o.probed || (o.health && o.health.fails === 0)) ? ['ok', 'Доступен (TCP)'] : ['na', 'Не проверялся'];
  const ok = pool.filter(x => x.connected).length;
  if(ok === pool.length) return ['ok', 'OK'];
  if(ok > 0) return ['warn', `Частично ${ok}/${pool.length}`];
  return ['err', 'Нет соединения'];
}

function _brasState(b) {
  if(b.health?.dead) return ['err', 'DEAD ' + _monDur(b.health.dead_s)];
  if(b.tcp_error)    return ['err', 'TCP недоступен'];
  if(!b.client)      return ['na', 'Не инициализирован'];
  return b.client.connected ? ['ok', 'OK'] : ['err', 'Нет соединения'];
}

let _monPrev = null;   // host -> true (down) / false (up) — предыдущее состояние

function monInit() {
  _syncNotifyChecks();
  const on = localStorage.getItem('notify_mon') === 'true';
  if(on) { _monEnsureTimer(); monLoad(true); }
}

function _monEnsureTimer() {
  if(_monTimer) return;
  _monTimer = setInterval(() => {
    const panelAuto = document.getElementById('p-mon')?.classList.contains('act') && document.getElementById('mon-auto')?.checked;
    const notify = localStorage.getItem('notify_mon') === 'true';
    if(panelAuto) monLoad();
    else if(notify) monLoad(true);
  }, 15000);
}

async function monNotifyToggle(cb) {
  if(cb.checked) {
    if(!(await _bnEnable())) { cb.checked = false; return; }
    localStorage.setItem('notify_mon', 'true');
    _monEnsureTimer();
    toast('Уведомления о статусе OLT: включены', 'ok', 2500);
    _bn('🔔 Уведомления включены', 'Статус OLT', {tag: 'test-mon'});
  } else {
    localStorage.setItem('notify_mon', 'false');
    toast('Уведомления о статусе OLT: выключены', 'ok', 2500);
  }
}

function _monNotify(olts) {
  // Состояние по хосту: 'up' | 'down'. warn/na (после рестарта сервера health ещё пуст,
  // fails=1 и т.п.) — не подтверждено, предыдущее состояние не меняем и не уведомляем.
  const prev = _monPrev || {};
  const cur = {...prev};
  const names = {}, down = [], up = [];
  for(const o of olts) {
    names[o.host] = o.name || o.host;
    const c = _monState(o)[0];
    const st = c === 'err' ? 'down' : c === 'ok' ? 'up' : null;
    if(!st) continue;
    if(prev[o.host] === 'up' && st === 'down') down.push(names[o.host]);
    if(prev[o.host] === 'down' && st === 'up') up.push(names[o.host]);
    cur[o.host] = st;
  }
  _monPrev = cur;   // первая загрузка: prev пуст → уведомлений нет
  if(localStorage.getItem('notify_mon') !== 'true') return;
  const send = (title, list, tag) => {
    if(!list.length) return;
    const body = list.join(', ');
    toast(`${title}: ${body}`, tag === 'down' ? 'err' : 'ok');
    _bn(title, body, {tag: 'olt-mon-' + tag});
  };
  send('🔴 OLT недоступен', down, 'down');
  send('🟢 OLT восстановлен', up, 'up');
}

async function monLoad(silent) {
  if(silent !== true) { _monEnsureTimer(); setBtnLoad('btn-mon', true, '🔄 Обновить'); }
  try {
    const probe = silent !== true && document.getElementById('mon-probe')?.checked ? '?probe=1' : '';
    _monData = await GET('/monitor/connections' + probe);
    _monNotify(_monData.olts || []);
    monRender();
  } catch(e) {
    if(silent !== true) {
      document.getElementById('mon-tbody').innerHTML = `<tr><td colspan="9" style="color:var(--err)">❌ ${E(e.message)}</td></tr>`;
      const bt = document.getElementById('mon-bras-tbody');
      if(bt) bt.innerHTML = `<tr><td colspan="6" style="color:var(--err)">❌ ${E(e.message)}</td></tr>`;
    }
  } finally { if(silent !== true) setBtnLoad('btn-mon', false, '🔄 Обновить'); }
}

function monRender() {
  if(!_monData) return;
  const q = (document.getElementById('mon-q')?.value || '').toLowerCase();
  const onlyBad = document.getElementById('mon-bad')?.checked;
  const cnt = {ok:0, warn:0, err:0, na:0};
  const emptyMsg = onlyBad ? 'Проблемных узлов нет (снимите галку «только проблемные» для просмотра всех)' : '—';
  let rows = '';
  for(const o of _monData.olts || []) {
    const [c, t] = _monState(o); cnt[c]++;
    if(q && !((o.name||'') + ' ' + o.host).toLowerCase().includes(q)) continue;
    if(onlyBad && c !== 'err' && c !== 'warn') continue;
    const pool = o.pool || [];
    const idleVals = pool.map(x => x.idle_s).filter(x => x != null);
    const lastVals = pool.map(x => x.last_ok_s).filter(x => x != null);
    const idleStr = idleVals.length ? _monDur(Math.min(...idleVals)) : '—';
    const lastStr = lastVals.length ? _monDur(Math.min(...lastVals)) + ' назад' : '—';
    const errs = [...new Set([o.tcp_error, o.health?.reason, o.down_reason, ...pool.map(x => x.error)].filter(Boolean))];
    const cls = c === 'ok' ? 'bok2' : c === 'err' ? 'berr2' : c === 'warn' ? 'bwarn2' : '';
    rows += `<tr style="cursor:pointer" title="Открыть диагностику" onclick="monOpenDiag('${EA(o.name || o.host)}')">
      <td><span class="badge ${cls}">${E(t)}</span></td>
      <td>${E(o.name||'')}</td><td class="mono" style="font-size:11px">${E(o.host)}</td><td>${E(o.vendor||'')}</td>
      <td>${pool.filter(x => x.connected).length}/${o.configured_sessions ?? pool.length} ${pool.map(x => x.connected ? (x.busy ? '🟡' : '🟢') : '🔴').join(' ')}<br><small>Очередь: ${o.waiting ?? 0}</small></td>
      <td class="mono" style="font-size:11px">${E(idleStr)}</td>
      <td class="mono" style="font-size:11px">${E(lastStr)}</td>
      <td style="font-size:11px;color:var(--txt3);white-space:normal">${E(errs.join('; '))}</td>
      <td>${S.role === 'admin' ? `<button class="btn bg bsm" onclick="event.stopPropagation();monReset('${EA(o.host)}')">Сброс</button>` : ''}</td>
    </tr>`;
  }
  document.getElementById('mon-tbody').innerHTML = rows || `<tr><td colspan="9" style="color:var(--txt3)">${emptyMsg}</td></tr>`;

  let brasRows = '';
  for(const b of _monData.bras || []) {
    const [c, t] = _brasState(b); cnt[c]++;
    if(q && !((b.name||'') + ' ' + (b.host||'')).toLowerCase().includes(q)) continue;
    if(onlyBad && c !== 'err' && c !== 'warn') continue;
    const x = b.client || {};
    const idleStr = _monDur(x.idle_s);
    const lastStr = x.last_ok_s != null ? _monDur(x.last_ok_s) + ' назад' : '—';
    const errs = [...new Set([b.tcp_error, b.health?.reason, x.error].filter(Boolean))];
    const cls = c === 'ok' ? 'bok2' : c === 'err' ? 'berr2' : c === 'warn' ? 'bwarn2' : '';
    brasRows += `<tr>
      <td><span class="badge ${cls}">${E(t)}</span></td>
      <td>${E(b.name||'')}</td><td class="mono" style="font-size:11px">${E(b.host||'')}</td>
      <td class="mono" style="font-size:11px">${E(idleStr)}</td>
      <td class="mono" style="font-size:11px">${E(lastStr)}</td>
      <td style="font-size:11px;color:var(--txt3);white-space:normal">${E(errs.join('; '))}</td>
    </tr>`;
  }
  const brasBody = document.getElementById('mon-bras-tbody');
  if(brasBody) brasBody.innerHTML = brasRows || `<tr><td colspan="6" style="color:var(--txt3)">${emptyMsg}</td></tr>`;

  document.getElementById('mon-sum').innerHTML =
    `<span class="badge bok2">✅ OK: ${cnt.ok}</span>` +
    (cnt.warn ? `<span class="badge bwarn2">⚠️ Частично: ${cnt.warn}</span>` : '') +
    (cnt.err  ? `<span class="badge berr2">❌ Проблемы: ${cnt.err}</span>` : '') +
    (cnt.na   ? `<span class="badge">Не проверялись: ${cnt.na}</span>` : '');
  document.getElementById('mon-ts').textContent = _monData.ts ? new Date(_monData.ts*1000).toLocaleTimeString('ru') : '';
  const b = document.getElementById('mon-badge');
  if(b) { b.textContent = cnt.err; b.classList.toggle('h', !cnt.err); }
}

function monOpenDiag(name) {
  nav('diag', document.querySelector('.ni[onclick*="\'diag\'"]'));
  diagOltSelect(name, name);
}

async function monReset(host) {
  if(!confirm('Сбросить пул ' + host + '?')) return;
  try { await POST('/monitor/reset-olt', {host}); toast('Сброс запущен; состояние в таблице', 'ok'); setTimeout(monLoad, 1500); }
  catch(e) { toast(e.message, 'err'); }
}


// ════════════════════════════════════
// Браузерные уведомления — общий слой
// ════════════════════════════════════
const _bnWarned = {};

function _bnOk() {
  return 'Notification' in window && window.isSecureContext && Notification.permission === 'granted';
}

// Проверка/запрос разрешения с понятной причиной отказа
async function _bnEnable() {
  if(!('Notification' in window)) { toast('Браузер не поддерживает уведомления', 'warn'); return false; }
  if(!window.isSecureContext) {
    toast('Уведомления работают только по HTTPS (или localhost). Страница открыта по HTTP — браузер их блокирует.', 'warn', 12000);
    return false;
  }
  let p = Notification.permission;
  if(p === 'default') p = await Notification.requestPermission();
  if(p !== 'granted') {
    toast('Уведомления запрещены: разрешите их для этого сайта в настройках браузера (значок 🔒 у адреса)', 'warn', 12000);
    return false;
  }
  return true;
}

// Показать уведомление; при невозможности — один раз объяснить почему
function _bn(title, body, o = {}) {
  const fail = why => { if(!_bnWarned[why]) { _bnWarned[why] = 1; toast('🔕 ' + why, 'warn', 12000); } return false; };
  if(!('Notification' in window)) return fail('Браузер не поддерживает уведомления');
  if(!window.isSecureContext) return fail('Уведомления работают только по HTTPS (или localhost) — страница открыта по HTTP');
  if(Notification.permission !== 'granted') return fail('Уведомления не разрешены в браузере для этого сайта');
  try {
    const n = new Notification(title, {body, tag: o.tag, icon: '/static/favicon.ico', requireInteraction: !!o.sticky, renotify: !!o.tag});
    if(o.onclick) n.onclick = () => { window.focus(); try { o.onclick(); } catch(e) {} n.close(); };
    return true;
  } catch(e) {
    return fail('Не удалось показать уведомление: ' + e.message + ' (на Android Chrome нужен Service Worker)');
  }
}

function _uncfgNotifyOn() {
  return localStorage.getItem('notify_uncfg') === 'true';
}

async function uncfgNotifyToggle(cb) {
  const on = cb.checked;
  if(on && !(await _bnEnable())) { cb.checked = false; return; }
  localStorage.setItem('notify_uncfg', on ? 'true' : 'false');
  toast('Уведомления о незарег. ONU: ' + (on ? 'включены' : 'выключены'), 'ok', 2500);
  if(on) _bn('🔔 Уведомления включены', 'Unconfigured ONU', {tag: 'test-uncfg'});
}

function _syncNotifyChecks() {
  const set = (id, v) => { const el = document.getElementById(id); if(el) el.checked = !!v; };
  const ok = _bnOk();
  set('rogue-notify', _uncfgNotifyOn() && ok);
  set('inc-notify', _incNotifyOn() && ok);
  set('mon-notify', localStorage.getItem('notify_mon') === 'true' && ok);
  const sigPrefs = _sigNotifyPrefs();
  set('sig-n-onu-prob', sigPrefs.onu_problem && ok);
  set('sig-n-onu-rec',  sigPrefs.onu_recovered && ok);
  set('sig-n-olt-prob', sigPrefs.olt_problem && ok);
  set('sig-n-olt-rec',  sigPrefs.olt_recovered && ok);
  _sigUpdateNotifyCount(sigPrefs, ok);
  set('reg-bad-signal-notify', _badSignalNotifyOn() && ok);
}

// ════════════════════════════════════
// SIGNAL ATTENUATION MONITORING & SVG HISTORY CHART
// ════════════════════════════════════

function _sigSetOlt(id, name) {
  gv2(id, name);
  gv2(id + '-search', name);
}

function _sigOltFields(o) {
  return [o.name, o.host, ...(o.aliases || [])].map(_oltNorm);
}

function _sigOltMatches(query) {
  const q = _oltNorm(query);
  const olts = (S.settings?.olts || []).filter(o => o.name);
  if (!q) return [{name:'', host:''}, ...olts];
  const exact = [], prefix = [], partial = [];
  for (const o of olts) {
    const fields = _sigOltFields(o);
    if (fields.includes(q)) exact.push(o);
    else if (fields.some(v => v.startsWith(q))) prefix.push(o);
    else if (fields.some(v => v.includes(q))) partial.push(o);
  }
  return [...exact, ...prefix, ...partial];
}

// Keep the select as the canonical API value. Typing only filters local suggestions.
function _sigInitOltSearch(select) {
  const id = select.id;
  const wrap = document.createElement('div');
  wrap.className = 'sig-olt-search';
  wrap.innerHTML = `<input class="fc" type="search" id="${id}-search" autocomplete="off"
    placeholder="Все OLT · имя или IP" aria-label="Поиск OLT по имени, IP или псевдониму"
    role="combobox" aria-controls="${id}-list" aria-autocomplete="list" aria-expanded="false">
    <div class="sig-olt-list h" role="listbox" id="${id}-list" aria-label="Станции OLT"></div>`;
  select.classList.add('h');
  select.after(wrap);
  const input = wrap.querySelector('input'), list = wrap.querySelector('[role=listbox]');
  let matches = [], index = -1;

  function close() {
    input.value = select.value;
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
    list.classList.add('h');
    index = -1;
  }

  function apply(name) {
    const changed = select.value !== name;
    _sigSetOlt(id, name);
    close();
    if (!changed) return;
    if (id === 'sig-e-olt') sigMonEvents(1);
    else select.dispatchEvent(new Event('change'));
  }

  function highlight(i) {
    if (!matches.length) return;
    list.children[index]?.setAttribute('aria-selected', 'false');
    index = (i + matches.length) % matches.length;
    const option = list.children[index];
    option.setAttribute('aria-selected', 'true');
    input.setAttribute('aria-activedescendant', option.id);
    option.scrollIntoView({block:'nearest'});
  }

  function suggest(query) {
    matches = _sigOltMatches(query);
    index = -1;
    list.innerHTML = matches.map((o, i) => `<div role="option" id="${id}-opt-${i}" data-index="${i}">
      <span>${E(o.name || 'Все OLT')}</span><span>${E(o.host || '')}</span></div>`).join('')
      || '<div role="status">OLT не найдены</div>';
    list.classList.remove('h');
    input.setAttribute('aria-expanded', 'true');
    input.removeAttribute('aria-activedescendant');
    highlight(query ? 0 : Math.max(0, matches.findIndex(o => o.name === select.value)));
  }

  input.onfocus = () => { input.select(); suggest(''); };
  input.onclick = () => { if (list.classList.contains('h')) { input.select(); suggest(''); } };
  input.oninput = () => {
    if (!input.value) apply('');
    else suggest(input.value);
  };
  input.onkeydown = e => {
    if (e.isComposing) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      close();
    } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (list.classList.contains('h')) suggest('');
      highlight(index + (e.key === 'ArrowDown' ? 1 : -1));
    } else if (e.key === 'Enter' && !list.classList.contains('h')) {
      e.preventDefault();
      if (index >= 0) apply(matches[index].name);
    }
  };
  input.onblur = () => {
    const best = matches[0];
    const exact = best && _sigOltFields(best).includes(_oltNorm(input.value));
    if (input.value !== select.value && (matches.length === 1 || exact)) apply(best.name);
    else close();
  };
  list.onmousedown = e => e.preventDefault();
  list.onclick = e => {
    const option = e.target.closest('[role=option]');
    if (option) apply(matches[Number(option.dataset.index)].name);
  };
}

const _sigMonState = {
  tab: 'ports',
  eventPage: 1,
  progress: {},
  page: 1,
  diagHistDays: 30,
  thresholds: { atten_onu: 28, atten_olt: 28 },
  summary: null,
  ports: [],
  portSort: { col: null, dir: -1 },
  onuSort: { col: 'dn', dir: -1 },
  oltSort: { col: 'olt', dir: 1 },
};

function _sigUpdateSortIndicators(attr, col, dir) {
  document.querySelectorAll(`[${attr}]`).forEach(el => {
    el.textContent = el.getAttribute(attr) === col ? (dir === 1 ? ' ↑' : ' ↓') : '';
  });
}

function _sigFmtTs(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '—';
  const d = new Date(n * 1000);
  const p = x => String(x).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function _sigFmtShortTs(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '';
  const d = new Date(n * 1000);
  const p = x => String(x).padStart(2, '0');
  return `${p(d.getDate())}.${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function _sigFmtDb(v, unit = 'dB') {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
  return `${Number(v).toFixed(2)} ${unit}`;
}

function _sigReading(row, field, stamp, unit = 'dB') {
  const value = _sigFmtDb(row[field], unit);
  if (value === '—') return value;
  const at = Number(row[stamp]);
  if (row.is_online && at && at === Number(row.updated_at)) return value;
  const date = at ? _sigFmtTs(at) : 'время неизвестно';
  return `<span title="Последний замер: ${date}" style="border-bottom:1px dotted currentColor">${value} 🕘</span>`;
}

function _sigUpdateBadge(count) {
  const b = document.getElementById('sig-badge');
  if (!b) return;
  const n = Number(count) || 0;
  b.textContent = n;
  b.classList.toggle('h', n <= 0);
}

function _sigSyncThresholdHints(thrOnu, thrOlt) {
  const o = Number(thrOnu);
  const l = Number(thrOlt);
  const oTxt = Number.isFinite(o) ? String(o) : '';
  const lTxt = Number.isFinite(l) ? String(l) : '';
  const dnMin = document.getElementById('sig-f-dn-min');
  const dnMax = document.getElementById('sig-f-dn-max');
  const upMin = document.getElementById('sig-f-up-min');
  const upMax = document.getElementById('sig-f-up-max');
  if (dnMin) dnMin.placeholder = oTxt;
  if (dnMax) dnMax.placeholder = '';
  if (upMin) upMin.placeholder = lTxt;
  if (upMax) upMax.placeholder = '';
  const badSel = document.getElementById('sig-f-bad');
  if (badSel) {
    const optOnu = badSel.querySelector('option[value="onu"]');
    const optOlt = badSel.querySelector('option[value="olt"]');
    if (optOnu && oTxt) optOnu.textContent = `Затухание ONU Rx > ${oTxt} dB`;
    if (optOlt && lTxt) optOlt.textContent = `Затухание OLT Rx > ${lTxt} dB`;
  }
}

async function sigBadgeLoad() {
  try {
    const d = await GET('/signals/summary');
    _sigMonState.summary = d;
    if (d?.config) {
      _sigMonState.thresholds = {
        atten_onu: Number(d.config.atten_onu_threshold ?? 28),
        atten_olt: Number(d.config.atten_olt_threshold ?? 28),
      };
      _sigSyncThresholdHints(_sigMonState.thresholds.atten_onu, _sigMonState.thresholds.atten_olt);
    }
    _sigUpdateBadge(d?.counts?.problem_ports || 0);
  } catch (e) {}
}

const _SIG_NOTIFY_KEYS = ['onu_problem', 'onu_recovered', 'olt_problem', 'olt_recovered'];
const _sigSeenEvents = new Set();

function _sigNotifyPrefs() {
  const out = { onu_problem: false, onu_recovered: false, olt_problem: false, olt_recovered: false };
  try {
    const raw = localStorage.getItem('notify_signals_prefs');
    if (raw) {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') {
        for (const k of _SIG_NOTIFY_KEYS) out[k] = !!parsed[k];
      }
    }
  } catch (e) {}
  return out;
}

function _sigUpdateNotifyCount(prefs = _sigNotifyPrefs(), ok = _bnOk()) {
  const el = document.getElementById('sig-notify-cnt');
  if (!el) return;
  const n = ok ? _SIG_NOTIFY_KEYS.filter(k => prefs[k]).length : 0;
  el.textContent = n > 0 ? ` (${n}/4)` : '';
}

function sigNotifyPanelToggle() {
  const panel = document.getElementById('sig-notify-panel');
  if (!panel) return;
  panel.classList.toggle('h');
  _syncNotifyChecks();
}

async function sigNotifyPrefToggle(key, cb) {
  if (!_SIG_NOTIFY_KEYS.includes(key)) return;
  const prefs = _sigNotifyPrefs();
  if (cb.checked && !(await _bnEnable())) {
    cb.checked = false;
    _sigUpdateNotifyCount(prefs, false);
    return;
  }
  prefs[key] = !!cb.checked;
  localStorage.setItem('notify_signals_prefs', JSON.stringify(prefs));
  _sigUpdateNotifyCount(prefs, _bnOk());
  toast('Уведомления о затухании: ' + (cb.checked ? 'включено' : 'выключено'), 'ok', 2000);
  if (cb.checked) _bn('🔔 Уведомления включены', 'Мониторинг затухания GPON', { tag: `test-sig-${key}` });
}

function _sigNotifyEvent(d) {
  if (!d) return;
  if (d.problem_ports !== undefined) _sigUpdateBadge(d.problem_ports);
  const key = `${d.direction || ''}_${d.event || ''}`;
  if (!_SIG_NOTIFY_KEYS.includes(key)) return;
  const seenKey = d._relay_event_id || `${d.olt || ''}|${d.port || ''}|${key}|${d.ts || ''}`;
  if (seenKey && _sigSeenEvents.has(seenKey)) return;
  if (seenKey) {
    _sigSeenEvents.add(seenKey);
    if (_sigSeenEvents.size > 200) {
      const first = _sigSeenEvents.values().next().value;
      _sigSeenEvents.delete(first);
    }
  }
  const prefs = _sigNotifyPrefs();
  if (!prefs[key]) return;
  const title = d.event === 'recovered' ? '✅ Порт восстановлен' : '⚠️ Проблемный порт';
  const body = d.text || `${d.olt || ''} ${d.port || ''}`;
  const open = () => {
    nav('signals', document.querySelector('.ni[onclick*="signals"]'));
    document.getElementById('sig-e-form').reset();
    gv2('sig-e-id', String(d.event_id || ''));
    sigSubTab('events', document.getElementById('sig-tab-events'));
  };
  toast(`${title}: ${body.replace(/\n/g, ' · ')}`, d.event === 'recovered' ? 'ok' : 'warn',
        6000, '', { onClick: open, title: 'Открыть событие' });
  if (_bnOk()) {
    _bn(title, body, {
      tag: `sig-${d.olt || ''}-${d.port || ''}-${d.direction || ''}`,
      onclick: open,
    });
  }
}

function sigSubTab(id, el, load = true) {
  _sigMonState.tab = id;
  document.querySelectorAll('.sig-sub').forEach(x => x.classList.add('h'));
  document.querySelectorAll('#sig-tabs .stab').forEach(x => x.classList.remove('act'));
  document.getElementById('sig-sub-' + id)?.classList.remove('h');
  if (el) el.classList.add('act');
  if (!load) return;
  if (id === 'ports') sigMonPorts();
  else if (id === 'onus') sigMonOnus(_sigMonState.page);
  else if (id === 'olts') { sigMonRenderOlts(); sigRefreshProgress(); }
  else if (id === 'events') sigMonEvents();
}

let _sigTimer = null, _sigLoading = false, _sigDirty = false;
let _sigOnusRequest = 0, _sigPortsRequest = 0, _diagHistoryRequest = 0;

function _sigScheduleLoad(final = false) {
  if (!document.getElementById('p-signals')?.classList.contains('act')) return;
  if (_sigLoading) { _sigDirty = true; return; }
  if (_sigTimer !== null) {
    if (!final) return;
    clearTimeout(_sigTimer);
  }
  _sigTimer = setTimeout(() => {
    _sigTimer = null;
    if (document.getElementById('p-signals')?.classList.contains('act')) sigMonLoad();
  }, final ? 250 : 5000);
}

async function sigMonLoad() {
  if (_sigLoading) { _sigDirty = true; return; }
  if (_sigTimer !== null) { clearTimeout(_sigTimer); _sigTimer = null; }
  _sigLoading = true;
  const pollBtn = document.getElementById('btn-sig-poll');
  if (pollBtn) pollBtn.classList.toggle('h', S.role !== 'admin');
  try {
    const d = await GET('/signals/summary');
    _sigMonState.summary = d;
    if (d?.config) {
      _sigMonState.thresholds = {
        atten_onu: Number(d.config.atten_onu_threshold ?? 28),
        atten_olt: Number(d.config.atten_olt_threshold ?? 28),
      };
      _sigSyncThresholdHints(_sigMonState.thresholds.atten_onu, _sigMonState.thresholds.atten_olt);
    }
    const c = d.counts || {};
    _sigUpdateBadge(c.problem_ports || 0);
    const sumEl = document.getElementById('sig-summary');
    if (sumEl) {
      const stBadge = d.config?.enabled
        ? `<span class="badge bok2">Авто: каждые ${E(d.config.interval_min)} мин</span>`
        : `<span class="badge binfo2">Авто: выключено</span>`;
      const chip = (label, val, cls = '') =>
        `<span class="badge ${cls}" style="padding:4px 8px;font-size:11px">${label}: <b>${E(val)}</b></span>`;
      sumEl.innerHTML = [
        stBadge,
        chip('Последний опрос', _sigFmtTs(d.last_poll_at)),
        d.config?.enabled && d.next_poll_at ? chip('Следующий', _sigFmtTs(d.next_poll_at)) : '',
        chip('Проблемные порты', `${c.problem_ports || 0} / ${c.total_ports || 0}`, (c.problem_ports || 0) > 0 ? 'berr2' : ''),
        chip('ONU Rx портов', c.onu_problem_ports || 0, (c.onu_problem_ports || 0) > 0 ? 'berr2' : ''),
        chip('OLT Rx портов', c.olt_problem_ports || 0, (c.olt_problem_ports || 0) > 0 ? 'berr2' : ''),
        chip('Online ONU', `${c.online_onus || 0} / ${c.total_onus || 0}`),
        chip(`ONU > ${d.config?.atten_onu_threshold ?? 28} dB`, c.bad_onu_onus || 0),
        chip(`OLT > ${d.config?.atten_olt_threshold ?? 28} dB`, c.bad_olt_onus || 0),
      ].filter(Boolean).join('');
    }
    sigMonRenderOlts();
    if (_sigMonState.tab === 'onus') await sigMonOnus(_sigMonState.page);
    else if (_sigMonState.tab === 'ports') await sigMonPorts();
    else if (_sigMonState.tab === 'events') await sigMonEvents(_sigMonState.eventPage);
    else if (_sigMonState.tab === 'olts') sigRefreshProgress();
  } catch (e) {
    toast('Ошибка загрузки сигналов: ' + e.message, 'err');
  } finally {
    _sigLoading = false;
    if (_sigDirty) { _sigDirty = false; _sigScheduleLoad(); }
  }
}

let _sigEventRequest = 0;
async function sigMonEvents(page = 1) {
  const request = ++_sigEventRequest;
  const tbody = document.getElementById('sig-events-tbody');
  const count = document.getElementById('sig-e-count');
  _sigMonState.eventPage = page;
  const params = new URLSearchParams({page: String(page)});
  for (const key of ['olt','port','direction','status','sort','id']) {
    const value = gv('sig-e-' + key).trim();
    if (value) params.set(key === 'id' ? 'event_id' : key, value);
  }
  for (const key of ['from','to']) {
    const value = gv('sig-e-' + key);
    if (value) {
      const time = new Date(value + (key === 'from' ? 'T00:00:00' : 'T23:59:59'));
      params.set(key + '_ts', String(Math.floor(time.getTime() / 1000)));
    }
  }
  count.textContent = 'Загрузка…';
  try {
    const data = await api('GET', '/signals/events?' + params);
    if (request !== _sigEventRequest) return;
    const pages = Math.ceil(data.total / data.per_page);
    if (page > 1 && page > pages) return sigMonEvents(pages || 1);
    count.textContent = `Событий · ${data.total}`;
    renderPag('sig-events-pag', page, pages, sigMonEvents);
    const expanded = new Set(Array.from(tbody.querySelectorAll('tr[data-event]:not(.h)'), el => el.dataset.event));
    tbody.innerHTML = data.items.map(r => {
      const id = Number(r.id);
      const status = r.status === 'recovered' ? '<span class="badge bok2">Восстановлено</span>' :
        r.status === 'insufficient' ? '<span class="badge" style="color:var(--warn)">Недостаточно данных</span>' :
        '<span class="badge berr2">Проблема</span>';
      const start = r.imported ? 'Последний снимок до обновления' : 'При открытии';
      const limits = r.imported ? 'Исходные пороги неизвестны' :
        `Пороги при открытии · ${E(r.threshold_db)} дБ и ${E(r.threshold_pct)}% Online`;
      const show = expanded.has(String(id)) || params.has('event_id');
      return `<tr>
        <td><button class="btn bg bsm" onclick="document.getElementById('sig-event-${id}').classList.toggle('h')" title="Подробности события">№${id} ▾</button></td>
        <td>${E(r.olt)}<br><span class="mono">${E(r.port)}</span></td>
        <td>${E(r.direction.toUpperCase())} Rx</td><td>${status}</td>
        <td>${_sigFmtTs(r.started_at)}</td><td>${_sigFmtTs(r.recovered_at)}</td>
        <td>${_sigDuration(r.duration_sec)}</td><td>${Number(r.peak_pct).toFixed(1)}%</td>
        <td style="white-space:nowrap">
          <button class="btn bg bsm" onclick="sigOpenPortOnus('${EA(r.olt)}','${EA(r.port)}')">ONU</button>
          <button class="btn bg bsm" onclick="sigOpenDiag('${EA(r.olt)}','${EA(r.port)}',true)">Диагностика</button>
        </td></tr>
        <tr id="sig-event-${id}" data-event="${id}" class="${show ? '' : 'h'}"><td colspan="9">
          ${start} · выше порога ${E(r.start_bad)} из ${E(r.start_online)} Online (${Number(r.start_pct).toFixed(1)}%). ${limits}<br>
          ${_sigFmtTs(r.updated_at)} · выше порога ${E(r.last_bad)} из ${E(r.last_online)} Online
          (${Number(r.last_pct).toFixed(1)}%) · измерено ${E(r.last_measured ?? '—')} из ${E(r.last_online)}
        </td></tr>`;
    }).join('') || '<tr><td colspan="9">Событий по заданным фильтрам нет</td></tr>';
  } catch (e) {
    if (request !== _sigEventRequest) return;
    count.textContent = '';
    tbody.innerHTML = `<tr><td colspan="9">${E(e.message)}</td></tr>`;
    renderPag('sig-events-pag', 1, 0, sigMonEvents);
  }
}

async function sigMonPorts() {
  const requestId = ++_sigPortsRequest;
  const tbody = document.getElementById('sig-ports-tbody');
  if (!tbody) return;
  const params = new URLSearchParams({
    olt: gv('sig-p-olt'),
    q: gv('sig-p-q').trim(),
    dir: gv('sig-p-dir') || 'all',
    only_problem: document.getElementById('sig-p-only-prob')?.checked ? '1' : '0',
  });
  try {
    const d = await GET('/signals/ports?' + params);
    if (requestId !== _sigPortsRequest) return;
    _sigMonState.ports = d.ports || [];
    const totalEl = document.getElementById('sig-p-total');
    if (totalEl) totalEl.textContent = `Портов: ${d.total || 0}`;
    sigMonRenderPorts();
  } catch (e) {
    if (requestId !== _sigPortsRequest) return;
    tbody.innerHTML = `<tr><td colspan="8" style="color:var(--err)">Ошибка: ${E(e.message)}</td></tr>`;
  }
}

function _sigPortSince(p) {
  const onuProb = !!Number(p.onu_problem);
  const oltProb = !!Number(p.olt_problem);
  const vals = [onuProb ? Number(p.onu_problem_since) : 0, oltProb ? Number(p.olt_problem_since) : 0].filter(Boolean);
  return vals.length ? Math.min(...vals) : 0;
}

function sigSortPorts(col) {
  const st = _sigMonState.portSort;
  if (st.col === col) {
    st.dir *= -1;
  } else {
    st.col = col;
    st.dir = ['olt', 'port'].includes(col) ? 1 : -1;
  }
  sigMonRenderPorts();
}

function sigMonRenderPorts() {
  const tbody = document.getElementById('sig-ports-tbody');
  if (!tbody) return;
  const st = _sigMonState.portSort;
  _sigUpdateSortIndicators('data-sig-psort', st.col, st.dir);
  const ports = (_sigMonState.ports || []).slice();
  if (st.col) {
    const dir = st.dir;
    ports.sort((a, b) => {
      let cmp = 0;
      if (st.col === 'olt') {
        cmp = String(a.olt || '').localeCompare(String(b.olt || ''), undefined, { numeric: true })
          || String(a.port || '').localeCompare(String(b.port || ''), undefined, { numeric: true });
      } else if (st.col === 'port') {
        cmp = String(a.port || '').localeCompare(String(b.port || ''), undefined, { numeric: true })
          || String(a.olt || '').localeCompare(String(b.olt || ''), undefined, { numeric: true });
      } else if (st.col === 'online') {
        cmp = (Number(a.online_count) || 0) - (Number(b.online_count) || 0);
      } else if (st.col === 'bad_onu_cnt') {
        cmp = (Number(a.bad_onu_count) || 0) - (Number(b.bad_onu_count) || 0)
          || (Number(a.bad_onu_pct) || 0) - (Number(b.bad_onu_pct) || 0);
      } else if (st.col === 'bad_onu') {
        cmp = (Number(a.bad_onu_pct) || 0) - (Number(b.bad_onu_pct) || 0)
          || (Number(a.bad_onu_count) || 0) - (Number(b.bad_onu_count) || 0);
      } else if (st.col === 'bad_olt_cnt') {
        cmp = (Number(a.bad_olt_count) || 0) - (Number(b.bad_olt_count) || 0)
          || (Number(a.bad_olt_pct) || 0) - (Number(b.bad_olt_pct) || 0);
      } else if (st.col === 'bad_olt') {
        cmp = (Number(a.bad_olt_pct) || 0) - (Number(b.bad_olt_pct) || 0)
          || (Number(a.bad_olt_count) || 0) - (Number(b.bad_olt_count) || 0);
      } else if (st.col === 'status') {
        const score = x => (Number(x.onu_problem) ? 2 : 0) + (Number(x.olt_problem) ? 1 : 0);
        cmp = score(a) - score(b);
      } else if (st.col === 'since') {
        const sa = _sigPortSince(a), sb = _sigPortSince(b);
        if (!sa && !sb) cmp = 0;
        else if (!sa) return 1;
        else if (!sb) return -1;
        else cmp = sa - sb;
      }
      return cmp * dir;
    });
  }
  if (!ports.length) {
    tbody.innerHTML = `<tr><td colspan="8" style="color:var(--txt3);text-align:center;padding:12px">Нет портов по заданному фильтру</td></tr>`;
    return;
  }
  tbody.innerHTML = ports.map(p => {
    const tags = [];
    function counts(dir) {
      const bad = Number(p[`bad_${dir}_count`]);
      const measured = p[`${dir}_measured`];
      const problem = Number(p[`${dir}_problem`]);
      const missing = Number(p[`${dir}_insufficient`]);
      const label = dir.toUpperCase() + ' Rx';
      if (missing) tags.push(`<span class="badge" style="color:var(--warn)">${label} · Недостаточно данных</span>`);
      else if (problem) tags.push(`<span class="badge berr2">${label}</span>`);
      const pct = p.online_count ? Number(p[`bad_${dir}_pct`] || 0).toFixed(1) + '% Online' : '—';
      const measuredPct = measured ? (100 * bad / measured).toFixed(1) + '%' : '—';
      return `<td><span style="${problem && !missing ? 'color:var(--err);font-weight:600' : ''}">
        ${bad} (${pct})</span>
        <div style="font-size:11px;color:var(--txt3)">Замеры ${E(measured ?? '—')}/${E(p.online_count)} · выше порога ${measuredPct}</div></td>`;
    }
    const cells = counts('onu') + counts('olt');
    if (!tags.length) tags.push('<span class="badge bok2">OK</span>');
    const since = _sigPortSince(p);
    return `<tr>
      <td>${E(p.olt)}</td>
      <td class="mono">${E(p.port)}</td>
      <td>${E(p.online_count)} / ${E(p.total_count)}</td>
      ${cells}
      <td><div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center">${tags.join('')}</div></td>
      <td class="mono" style="font-size:10.5px">${since ? _sigFmtTs(since) : '—'}</td>
      <td style="white-space:nowrap">
        <button class="btn bg bsm" onclick="sigOpenPortOnus('${EA(p.olt)}','${EA(p.port)}')" title="Показать ONU порта">ONU</button>
        <button class="btn bg bsm bic" onclick="sigOpenDiag('${EA(p.olt)}','${EA(p.port)}',true)" title="Диагностика порта">🔍</button>
      </td>
    </tr>`;
  }).join('');
}

function sigOpenPortOnus(olt, port) {
  // A port opened from the journal may have no Online ONUs left.
  if (_sigMonState.tab === 'events') {
    sigMonResetFilters(false);
    document.getElementById('sig-f-online').checked = false;
  }
  _sigSetOlt('sig-f-olt', olt);
  gv2('sig-f-port', port);
  const prob = document.getElementById('sig-f-prob');
  if (prob) prob.checked = false;
  _sigMonState.page = 1;
  sigSubTab('onus', document.getElementById('sig-tab-onus'));
}

function sigSortOnus(col) {
  const st = _sigMonState.onuSort;
  if (st.col === col) {
    st.dir *= -1;
  } else {
    st.col = col;
    st.dir = ['dn', 'up', 'updated'].includes(col) ? -1 : 1;
  }
  const sortKey = `${st.col}_${st.dir === 1 ? 'asc' : 'desc'}`;
  const sel = document.getElementById('sig-f-sort');
  if (sel && Array.from(sel.options).some(o => o.value === sortKey)) sel.value = sortKey;
  _sigUpdateSortIndicators('data-sig-osort', st.col, st.dir);
  sigMonOnus(1);
}

function sigOnuSortSelectChanged() {
  const val = gv('sig-f-sort') || 'dn_desc';
  const idx = val.lastIndexOf('_');
  if (idx > 0) {
    _sigMonState.onuSort = {
      col: val.slice(0, idx),
      dir: val.slice(idx + 1) === 'asc' ? 1 : -1,
    };
  }
  sigMonOnus(1);
}

function sigMonResetFilters(reload = true) {
  _sigSetOlt('sig-f-olt', '');
  gv2('sig-f-port', '');
  gv2('sig-f-q', '');
  gv2('sig-f-dn-min', '');
  gv2('sig-f-dn-max', '');
  gv2('sig-f-up-min', '');
  gv2('sig-f-up-max', '');
  gv2('sig-f-bad', 'all');
  gv2('sig-f-sort', 'dn_desc');
  _sigMonState.onuSort = { col: 'dn', dir: -1 };
  const on = document.getElementById('sig-f-online'); if (on) on.checked = true;
  const pr = document.getElementById('sig-f-prob'); if (pr) pr.checked = false;
  if (reload) sigMonOnus(1);
}

async function sigMonOnus(page = 1) {
  const requestId = ++_sigOnusRequest;
  const tbody = document.getElementById('sig-onus-tbody');
  if (!tbody) return;
  _sigMonState.page = page;
  const ost = _sigMonState.onuSort;
  const sortKey = `${ost.col}_${ost.dir === 1 ? 'asc' : 'desc'}`;
  _sigUpdateSortIndicators('data-sig-osort', ost.col, ost.dir);
  const params = new URLSearchParams({
    olt: gv('sig-f-olt'),
    port: gv('sig-f-port').trim(),
    q: gv('sig-f-q').trim(),
    dn_min: gv('sig-f-dn-min').trim(),
    dn_max: gv('sig-f-dn-max').trim(),
    up_min: gv('sig-f-up-min').trim(),
    up_max: gv('sig-f-up-max').trim(),
    bad_dir: gv('sig-f-bad') || 'all',
    sort: sortKey,
    online_only: document.getElementById('sig-f-online')?.checked ? '1' : '0',
    problem_ports_only: document.getElementById('sig-f-prob')?.checked ? '1' : '0',
    page: String(page),
    per_page: '50',
  });
  try {
    const d = await GET('/signals/onus?' + params);
    if (requestId !== _sigOnusRequest) return;
    const items = d.items || [];
    const thrOnu = Number(d.thresholds?.atten_onu ?? 28);
    const thrOlt = Number(d.thresholds?.atten_olt ?? 28);
    _sigSyncThresholdHints(thrOnu, thrOlt);
    const totalEl = document.getElementById('sig-o-total');
    if (totalEl) totalEl.textContent = `Найдено ONU: ${d.total || 0}`;
    const pages = Math.max(1, Math.ceil((d.total || 0) / (d.per_page || 50)));
    renderPag('sig-onus-pag', d.page || 1, pages, sigMonOnus);
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="9" style="color:var(--txt3);text-align:center;padding:12px">Нет ONU по заданному фильтру</td></tr>`;
      return;
    }
    tbody.innerHTML = items.map(r => {
      const dnBad = r.dn_atten !== null && Number(r.dn_atten) > thrOnu;
      const upBad = r.up_atten !== null && Number(r.up_atten) > thrOlt;
      const snBadge = r.sn_changes_count > 0
        ? ` <span class="badge binfo2" title="Замен модема зафиксировано: ${E(r.sn_changes_count)}">🔄 ${E(r.sn_changes_count)}</span>`
        : '';
      const sub = [r.login, r.address].filter(Boolean).join(' · ');
      const dot = r.is_online
        ? '<span style="color:var(--ok)">●</span>'
        : '<span style="color:var(--txt3)">○</span>';
      return `<tr>
        <td>${E(r.olt)}</td>
        <td class="mono">${dot} ${E(r.onu_iface)}</td>
        <td class="mono" style="font-size:10.5px">${E(r.sn || '—')}${snBadge}</td>
        <td style="font-size:10.5px;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${E(sub)}">${E(sub || '—')}</td>
        <td class="mono" style="${dnBad ? 'color:var(--err);font-weight:600' : ''}">${_sigReading(r, 'dn_atten', 'dn_at')}</td>
        <td class="mono" style="${upBad ? 'color:var(--err);font-weight:600' : ''}">${_sigReading(r, 'up_atten', 'up_at')}</td>
        <td class="mono" style="font-size:10.5px">${_sigReading(r, 'onu_rx', 'onu_rx_at', 'dBm')} / ${_sigReading(r, 'olt_rx', 'olt_rx_at', 'dBm')}</td>
        <td class="mono" style="font-size:10px">${_sigFmtTs(r.updated_at)}</td>
        <td style="white-space:nowrap">
          <button class="btn bg bsm bic" onclick="sigMonOpenHistory('${EA(r.olt)}','${EA(r.onu_iface)}')" title="График истории">📈</button>
          <button class="btn bg bsm bic" onclick="sigOpenDiag('${EA(r.olt)}','${EA(r.onu_iface)}',false)" title="Диагностика ONU">🔍</button>
        </td>
      </tr>`;
    }).join('');
  } catch (e) {
    if (requestId !== _sigOnusRequest) return;
    tbody.innerHTML = `<tr><td colspan="9" style="color:var(--err)">Ошибка: ${E(e.message)}</td></tr>`;
  }
}

function sigSortOlts(col) {
  const st = _sigMonState.oltSort;
  if (st.col === col) {
    st.dir *= -1;
  } else {
    st.col = col;
    st.dir = ['olt', 'host'].includes(col) ? 1 : -1;
  }
  sigMonRenderOlts();
}

let _sigProgressTimer = null, _sigProgressBusy = false;
function _sigProgressVisible() {
  return _sigMonState.tab === 'olts' && !document.hidden &&
    document.getElementById('p-signals')?.classList.contains('act');
}

async function sigRefreshProgress() {
  if (!_sigProgressVisible() || _sigProgressBusy) return;
  clearTimeout(_sigProgressTimer);
  _sigProgressBusy = true;
  const error = document.getElementById('sig-progress-error');
  let delay = 10000;
  try {
    const data = await api('GET', '/signals/status');
    _sigMonState.progress = data.progress || {};
    if (data.poll_in_progress) delay = 3000;
    error.textContent = '';
  } catch (e) {
    _sigMonState.progress = {};
    error.textContent = 'Ход опроса недоступен. ' + e.message;
  } finally {
    _sigProgressBusy = false;
    if (_sigProgressVisible()) {
      sigMonRenderOlts();
      _sigProgressTimer = setTimeout(sigRefreshProgress, delay);
    }
  }
}

document.addEventListener('visibilitychange', sigRefreshProgress);

function _sigDuration(seconds) {
  const n = Math.max(0, Math.floor(seconds || 0));
  return [Math.floor(n / 86400) + ' д', Math.floor(n / 3600) % 24 + ' ч',
          Math.floor(n / 60) % 60 + ' мин', n % 60 + ' с'].filter(x => !x.startsWith('0 ')).join(' ') || '0 с';
}

function _sigProgressText(row) {
  if (!row) return '—';
  if (row.state === 'queued') return 'В очереди';
  const stage = row.state === 'done' ? 'Готово' :
    (row.state === 'error' ? 'Ошибка · ' : '') + E(row.stage);
  const count = row.total != null ? `${Number(row.processed)}/${Number(row.total)} ONU` :
    (row.processed && row.state !== 'done' ? `${Number(row.processed)} строк` : '');
  return [stage, count, _sigDuration(row.elapsed_sec)].filter(Boolean).join(' · ');
}

function sigMonRenderOlts() {
  const tbody = document.getElementById('sig-olts-tbody');
  if (!tbody) return;
  const st = _sigMonState.oltSort;
  _sigUpdateSortIndicators('data-sig-lsort', st.col, st.dir);
  const rows = (_sigMonState.summary?.olts || []).slice();
  const progress = new Map(Object.entries(_sigMonState.progress));
  const known = new Set(rows.map(r => r.olt));
  for (const olt of progress.keys()) {
    if (!known.has(olt)) rows.push({olt, host:'—', online_onus:'—', total_onus:'—'});
  }
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="10" style="color:var(--txt3);text-align:center;padding:12px">Опросы ещё не выполнялись</td></tr>`;
    return;
  }
  const dir = st.dir;
  rows.sort((a, b) => {
    let cmp = 0;
    if (st.col === 'olt' || st.col === 'host') {
      cmp = String(a[st.col] || '').localeCompare(String(b[st.col] || ''), undefined, { numeric: true });
    } else if (st.col === 'last_error') {
      const ea = String(a.last_error || ''), eb = String(b.last_error || '');
      if (!ea && !eb) cmp = 0;
      else if (!ea) return 1;
      else if (!eb) return -1;
      else cmp = ea.localeCompare(eb);
    } else {
      cmp = (Number(a[st.col]) || 0) - (Number(b[st.col]) || 0);
    }
    return cmp * dir;
  });
  const isAdmin = S.role === 'admin';
  tbody.innerHTML = rows.map(r => `<tr>
    <td>${E(r.olt)}</td>
    <td class="mono">${E(r.host)}</td>
    <td>${_sigProgressText(progress.get(r.olt))}</td>
    <td class="mono" style="font-size:10.5px">${_sigFmtTs(r.last_poll_at)}</td>
    <td class="mono" style="font-size:10.5px">${_sigFmtTs(r.last_ok_at)}</td>
    <td class="mono" style="font-size:10.5px">${_sigFmtTs(r.next_poll_at)}</td>
    <td>${r.last_duration_ms ? (Number(r.last_duration_ms) / 1000).toFixed(1) + ' с' : '—'}</td>
    <td>${E(r.online_onus)} / ${E(r.total_onus)}</td>
    <td style="color:var(--err);font-size:10.5px;max-width:260px">${E(r.last_error || '')}</td>
    <td>${isAdmin ? `<button class="btn bg bsm bic" onclick="sigPollNow('${EA(r.olt)}')" title="Опросить OLT">▶</button>` : ''}</td>
  </tr>`).join('');
}

async function sigPollNow(olt = null) {
  try {
    const body = olt ? { olt } : {};
    const d = await POST('/signals/poll', body);
    if (_sigProgressVisible()) setTimeout(sigRefreshProgress, 500);
    if (d.started) {
      toast(olt ? `Опрос ${olt} запущен` : 'Фоновый опрос всех ZTE OLT запущен', 'ok', 4000);
    } else {
      toast('Опрос уже выполняется', 'warn', 3000);
    }
  } catch (e) {
    toast('Ошибка запуска опроса: ' + e.message, 'err');
  }
}

async function sigPruneNow() {
  try {
    const days = parseInt(gv('c-sig-retention'), 10);
    const body = Number.isInteger(days) && days >= 1 && days <= 365 ? { retention_days: days } : {};
    const d = await POST('/signals/prune', body);
    const parts = d.dropped_partitions?.length || 0;
    toast(`Очистка выполнена: удалено строк ${d.deleted_rows || 0}, партиций ${parts}`, 'ok', 5000);
  } catch (e) {
    toast('Ошибка очистки истории: ' + e.message, 'err');
  }
}

function sigOpenDiag(olt, target, isPort) {
  const ni = document.querySelector('.ni[onclick*="diag"]');
  if (ni) nav('diag', ni);
  const sel = document.getElementById('d-olt');
  if (sel) sel.value = olt;
  gv2('d-olt-search', olt);
  gv2('d-onu', target.replace(/^gpon-olt_/, '').replace(/^gpon-onu_/, ''));
  if (isPort) {
    diagTab('port', document.getElementById('dtab-port'));
    _portSync();
    if (typeof diagPortState === 'function') diagPortState();
  } else {
    diagRun();
  }
}

// Separate targets and request counters keep the monitoring card and port dialog independent.
const _ifaceHistory = {
  'sig-mon-hist': { days: 30, request: 0 },
  'd-port-hist': { days: 30, request: 0 },
};

function sigMonOpenHistory(olt, onuIface, prefix = 'sig-mon-hist') {
  _ifaceHistory[prefix].target = { olt, onu_iface: onuIface };
  document.getElementById(prefix + '-title').textContent = `${olt} / ${onuIface}`;
  if (prefix === 'd-port-hist') document.getElementById(prefix).showModal();
  else show(prefix + '-card');
  return sigMonLoadHistory(prefix);
}

function sigMonSetHistDays(days, prefix = 'sig-mon-hist') {
  _ifaceHistory[prefix].days = days;
  [7, 30, 0].forEach(d => {
    const b = document.getElementById(prefix + '-d' + d);
    if (b) { b.classList.toggle('bp', d === days); b.classList.toggle('bg', d !== days); }
  });
  return sigMonLoadHistory(prefix);
}

async function sigMonLoadHistory(prefix) {
  const view = _ifaceHistory[prefix];
  if (!view.target) return;
  const requestId = ++view.request;
  const bodyId = prefix + '-body';
  const body = document.getElementById(bodyId);
  body.innerHTML = '<div style="font-size:11px;color:var(--txt3)">Загрузка истории…</div>';
  try {
    const params = new URLSearchParams({ ...view.target, days: String(view.days), period:'measured' });
    const d = await GET('/signals/history?' + params);
    if (requestId === view.request) renderSignalHistoryChart(bodyId, d);
  } catch (e) {
    if (requestId !== view.request) return;
    body.innerHTML = `<div style="color:var(--err);font-size:11px">Ошибка: ${E(e.message)}</div>`;
  }
}

function _setDiagHistoryRange(days) {
  _sigMonState.diagHistDays = days;
  [7, 30, 0].forEach(d => {
    const b = document.getElementById('d-sig-hist-d' + d);
    if (b) { b.classList.toggle('bp', d === days); b.classList.toggle('bg', d !== days); }
  });
}

function diagSetSigHistDays(days) {
  _setDiagHistoryRange(days);
  diagLoadSignalHistory();
}

async function diagLoadSignalHistory() {
  const requestId = ++_diagHistoryRequest;
  const olt = S.diagOlt || gv('d-olt');
  const onu = S.diagOnu || '';
  const mode = gv('d-sig-hist-mode') || 'onu';
  const sn = (S.diagInfoData?.['Serial number'] || '').trim();
  const card = document.getElementById('d-sig-hist-card');
  const body = document.getElementById('d-sig-hist-body');
  if (!card || !body) return;
  if (mode === 'sn' && !sn) {
    body.innerHTML = '<div style="font-size:11px;color:var(--txt3)">Серийный номер ONU не определён.</div>';
    show('d-sig-hist-card');
    return;
  }
  if (mode === 'onu' && (!olt || !onu)) return;
  body.innerHTML = '<div style="font-size:11px;color:var(--txt3)">Загрузка истории…</div>';
  const params = new URLSearchParams({ days: String(_sigMonState.diagHistDays), period:'measured' });
  if (mode === 'sn') params.set('sn', sn);
  else { params.set('olt', olt); params.set('onu_iface', onu); }
  try {
    const d = await GET('/signals/history?' + params);
    if (requestId !== _diagHistoryRequest) return;
    if (olt !== (S.diagOlt || gv('d-olt')) || onu !== (S.diagOnu || '')) return;
    if (mode === 'sn' && sn !== (S.diagInfoData?.['Serial number'] || '').trim()) return;
    renderSignalHistoryChart('d-sig-hist-body', d);
    show('d-sig-hist-card');
  } catch (e) {
    if (requestId !== _diagHistoryRequest) return;
    if (olt !== (S.diagOlt || gv('d-olt')) || onu !== (S.diagOnu || '')) return;
    if (mode === 'sn' && sn !== (S.diagInfoData?.['Serial number'] || '').trim()) return;
    body.innerHTML = `<div style="font-size:11px;color:var(--txt3)">История недоступна: ${E(e.message)}</div>`;
    show('d-sig-hist-card');
  }
}

function _sigChartPoints(points, thrOnu, thrOlt, breaks = new Set()) {
  if (points.length <= 800) return points;
  const keep = new Set([0, points.length - 1]);
  const step = Math.ceil(points.length / 160);
  for (const [field, threshold] of [['dn_atten', thrOnu], ['up_atten', thrOlt]]) {
    let prev = -1;
    for (let start = 0; start < points.length; start += step) {
      let lo = -1, hi = -1;
      for (let i = start; i < Math.min(points.length, start + step); i++) {
        const p = points[i];
        if (i && (p.sn !== points[i - 1].sn || breaks.has(p))) { keep.add(i - 1); keep.add(i); }
        if (p[field] == null) continue;
        if (lo < 0 || p[field] < points[lo][field]) lo = i;
        if (hi < 0 || p[field] > points[hi][field]) hi = i;
        if (prev >= 0 && (p[field] > threshold) !== (points[prev][field] > threshold)) {
          keep.add(prev);
          keep.add(i);
        }
        prev = i;
      }
      if (lo >= 0) { keep.add(lo); keep.add(hi); }
    }
  }
  return points.filter((_, i) => keep.has(i));
}

function _sigHistoryDirection(receiver, transmitter, arrow, rx, attenuation) {
  // History stores only rounded Rx and attenuation from the same poll.
  const tx = Number.isFinite(rx) && Number.isFinite(attenuation)
    ? '≈' + _sigFmtDb(rx + attenuation, 'dBm') : '—';
  return `${receiver} Rx: ${_sigFmtDb(rx, 'dBm')}  ${transmitter} Tx: ${tx}  ${arrow} Затухание: ${_sigFmtDb(attenuation)}`;
}

function _sigMeasurementsText(points, current) {
  const lines = [];
  const multiple = points.length > 1;
  if (multiple) lines.push(`Замеры GPON · ${points.length}`);
  let previous = '';
  for (let i = points.length - 1; i >= 0; i--) {
    const p = points[i];
    // In SN mode an ONU may have moved. Each point carries its original location.
    const location = `OLT ${p.olt || current?.olt || '—'} · ${p.onu_iface || current?.onu_iface || '—'} · SN ${p.sn || '—'}`;
    if (lines.length) lines.push('');
    if (multiple && location !== previous) {
      lines.push(location);
      previous = location;
    }
    const timestamp = _sigFmtTs(p.ts) + ':' + String(new Date(p.ts * 1000).getSeconds()).padStart(2, '0');
    lines.push(multiple ? timestamp : `${location} · ${timestamp}`,
      _sigHistoryDirection('OLT', 'ONU', '↑', p.olt_rx, p.up_atten),
      _sigHistoryDirection('ONU', 'OLT', '↓', p.onu_rx, p.dn_atten));
  }
  return lines.join('\n');
}

function renderSignalHistoryChart(containerId, data) {
  const el = document.getElementById(containerId);
  if (!el) return;
  const allPoints = Array.isArray(data?.points) ? data.points : [];
  const changes = Array.isArray(data?.sn_changes) ? data.sn_changes : [];
  const thrOnu = Number(data?.thresholds?.atten_onu ?? 28);
  const thrOlt = Number(data?.thresholds?.atten_olt ?? 28);

  // Detect days without measurements before reducing dense series for display.
  const breaks = new Set();
  let previousDay = null;
  for (const point of allPoints) {
    const day = Math.floor(point.ts / 86400);
    if (previousDay !== null && day > previousDay + 1) breaks.add(point);
    previousDay = day;
  }
  const pts = _sigChartPoints(allPoints, thrOnu, thrOlt, breaks);
  const last = data?.current;
  const previous = last && ['dn_atten','up_atten','onu_rx','olt_rx'].some(k => last[k] != null)
    && (!last.is_online || ['dn_at','up_at','onu_rx_at','olt_rx_at'].some(k => last[k] !== last.updated_at));
  const saved = previous ? `<div style="margin-bottom:6px;font-size:11px">Последние показания ·
    ONU Rx ${_sigReading(last,'onu_rx','onu_rx_at','dBm')} · OLT Rx ${_sigReading(last,'olt_rx','olt_rx_at','dBm')} ·
    Затухание ONU ${_sigReading(last,'dn_atten','dn_at')} · OLT ${_sigReading(last,'up_atten','up_at')}</div>` : '';
  const warning = data?.duplicate_online
    ? '<div style="color:var(--warn)">Один SN одновременно Online на нескольких интерфейсах.</div>' : '';
  if (!pts.length) {
    el.innerHTML = warning + saved + '<div style="font-size:11px;color:var(--txt3);padding:8px 0">Нет записей истории за выбранный период. Включите опрос в <b>Настройки → Сигналы</b>.</div>';
    return;
  }

  const W = 760, H = 220;
  const padL = 44, padR = 16, padT = 18, padB = 30;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const tsVals = pts.map(p => Number(p.ts)).filter(Number.isFinite);
  const tMin = Math.min(...tsVals);
  const tMax = Math.max(...tsVals);
  const tSpan = Math.max(1, tMax - tMin);

  const yCandidates = [thrOnu, thrOlt];
  for (const p of pts) {
    if (p.dn_atten !== null && p.dn_atten !== undefined) yCandidates.push(Number(p.dn_atten));
    if (p.up_atten !== null && p.up_atten !== undefined) yCandidates.push(Number(p.up_atten));
  }
  let yMin = Math.floor(Math.min(...yCandidates) - 1);
  let yMax = Math.ceil(Math.max(...yCandidates) + 1);
  if (yMax - yMin < 4) { yMin -= 2; yMax += 2; }
  const ySpan = Math.max(1, yMax - yMin);

  const xOf = t => padL + ((Number(t) - tMin) / tSpan) * plotW;
  const yOf = v => padT + plotH - ((Number(v) - yMin) / ySpan) * plotH;

  // Gridlines & Y labels
  const grid = [];
  const yTicks = 4;
  for (let i = 0; i <= yTicks; i++) {
    const val = yMin + (ySpan * i) / yTicks;
    const y = yOf(val);
    grid.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--b1)" stroke-width="1"/>`);
    grid.push(`<text x="${padL - 6}" y="${(y + 3).toFixed(1)}" text-anchor="end" fill="var(--txt3)" font-size="10">${val.toFixed(0)}</text>`);
  }
  // X labels (start, mid, end)
  const xTickTimes = tMax > tMin ? [tMin, (tMin + tMax) / 2, tMax] : [tMin];
  xTickTimes.forEach((t, idx) => {
    const x = xOf(t);
    const anchor = idx === 0 ? 'start' : idx === xTickTimes.length - 1 ? 'end' : 'middle';
    grid.push(`<text x="${x.toFixed(1)}" y="${H - 8}" text-anchor="${anchor}" fill="var(--txt3)" font-size="10">${E(_sigFmtShortTs(t))}</text>`);
  });

  // Threshold dashed lines
  const thrLines = [
    `<line x1="${padL}" y1="${yOf(thrOnu).toFixed(1)}" x2="${W - padR}" y2="${yOf(thrOnu).toFixed(1)}" stroke="var(--acc)" stroke-width="1" stroke-dasharray="4 4" opacity="0.55"/>`,
  ];
  if (Math.abs(thrOlt - thrOnu) >= 0.1) {
    thrLines.push(`<line x1="${padL}" y1="${yOf(thrOlt).toFixed(1)}" x2="${W - padR}" y2="${yOf(thrOlt).toFixed(1)}" stroke="var(--warn)" stroke-width="1" stroke-dasharray="4 4" opacity="0.55"/>`);
  }

  // SN change vertical markers
  const snMarkers = changes.map(c => {
    const x = xOf(c.ts).toFixed(1);
    return `<line x1="${x}" y1="${padT}" x2="${x}" y2="${H - padB}" stroke="var(--err)" stroke-width="1.2" stroke-dasharray="3 3" opacity="0.8"/>`
      + `<text x="${x}" y="${padT - 4}" text-anchor="middle" fill="var(--err)" font-size="9">SN</text>`;
  }).join('');

  // Two polylines: ONU Rx attenuation & OLT Rx attenuation
  const buildPath = field => {
    const segs = [];
    let move = true;
    for (const p of pts) {
      if (breaks.has(p)) move = true;
      if (p[field] === null || p[field] === undefined) continue;
      segs.push(`${move ? 'M' : 'L'}${xOf(p.ts).toFixed(1)},${yOf(p[field]).toFixed(1)}`);
      move = false;
    }
    return segs.join(' ');
  };
  const dnPath = buildPath('dn_atten');
  const upPath = buildPath('up_atten');

  // Interactive points
  const dots = [];
  for (const p of pts) {
    const tip = `${_sigFmtTs(p.ts)}\nONU Rx: ${_sigFmtDb(p.dn_atten)}\nOLT Rx: ${_sigFmtDb(p.up_atten)}\nRx ONU: ${_sigFmtDb(p.onu_rx, 'dBm')} | Rx OLT: ${_sigFmtDb(p.olt_rx, 'dBm')}\nSN: ${p.sn || '—'}`;
    if (p.dn_atten !== null && p.dn_atten !== undefined) {
      dots.push(`<circle cx="${xOf(p.ts).toFixed(1)}" cy="${yOf(p.dn_atten).toFixed(1)}" r="2.8" fill="var(--acc)"><title>${E(tip)}</title></circle>`);
    }
    if (p.up_atten !== null && p.up_atten !== undefined) {
      dots.push(`<circle cx="${xOf(p.ts).toFixed(1)}" cy="${yOf(p.up_atten).toFixed(1)}" r="2.8" fill="var(--warn)"><title>${E(tip)}</title></circle>`);
    }
  }

  const legend = `<div style="display:flex;gap:14px;flex-wrap:wrap;font-size:10.5px;color:var(--txt2);margin-bottom:6px;align-items:center">
    ${data.days ? `<span>Последние ${E(data.days)} дней с замерами (UTC)</span>` : ''}
    <span><span style="display:inline-block;width:14px;height:2px;background:var(--acc);vertical-align:middle;margin-right:4px"></span>Затухание ONU Rx (порог ${E(thrOnu)} dB)</span>
    <span><span style="display:inline-block;width:14px;height:2px;background:var(--warn);vertical-align:middle;margin-right:4px"></span>Затухание OLT Rx (порог ${E(thrOlt)} dB)</span>
    ${changes.length ? `<span style="color:var(--err)">┆ Смена SN: ${changes.length}</span>` : ''}
    <span style="margin-left:auto;color:var(--txt3)">точек: ${pts.length}${pts.length < allPoints.length ? ' из ' + allPoints.length : ''}</span>
  </div>`;

  const svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;max-height:240px;display:block;background:var(--s2);border:1px solid var(--b1);border-radius:6px">
    ${grid.join('')}
    ${thrLines.join('')}
    ${snMarkers}
    ${dnPath ? `<path d="${dnPath}" fill="none" stroke="var(--acc)" stroke-width="2"/>` : ''}
    ${upPath ? `<path d="${upPath}" fill="none" stroke="var(--warn)" stroke-width="2"/>` : ''}
    ${dots.join('')}
  </svg>`;

  const fmtDelta = (b, a) => {
    if (b === null || b === undefined || a === null || a === undefined) return `${_sigFmtDb(b)} → ${_sigFmtDb(a)}`;
    const diff = Number(a) - Number(b);
    const cls = diff <= -0.5 ? 'color:var(--ok)' : diff >= 0.5 ? 'color:var(--err)' : 'color:var(--txt2)';
    const sign = diff > 0 ? '+' : '';
    return `${Number(b).toFixed(2)} → ${Number(a).toFixed(2)} dB <span style="${cls}">(${sign}${diff.toFixed(2)})</span>`;
  };

  const changesHtml = changes.length ? `<div style="margin-top:8px;padding:7px 9px;background:var(--s3);border:1px solid var(--b1);border-radius:6px;font-size:10.5px">
    <div style="font-weight:600;margin-bottom:4px">🔄 Замены модема (смена SN):</div>
    ${changes.map(c => `<div style="line-height:1.6">
      <span class="mono" style="color:var(--txt3)">${_sigFmtTs(c.ts)}</span>
      <span class="mono">${E(c.old_sn)}</span> → <span class="mono" style="color:var(--acc)">${E(c.new_sn)}</span>
      · ONU: ${fmtDelta(c.dn_before, c.dn_after)}
      · OLT: ${fmtDelta(c.up_before, c.up_after)}
    </div>`).join('')}
  </div>` : '';

  const changeTsSet = new Set(changes.map(c => `${c.ts}|${c.new_sn}`));
  const renderRow = (p, index) => {
    const isSw = changeTsSet.has(`${p.ts}|${p.sn}`);
    return `<tr style="${isSw ? 'background:rgba(239,68,68,.10)' : ''}">
      <td class="mono" style="font-size:10px">${_sigFmtTs(p.ts)}</td>
      <td class="mono" style="font-size:10px">${isSw ? '🔄 ' : ''}${E(p.sn || '—')}</td>
      <td class="mono">${_sigFmtDb(p.dn_atten)}</td>
      <td class="mono">${_sigFmtDb(p.up_atten)}</td>
      <td class="mono" style="font-size:10px">${_sigFmtDb(p.onu_rx, 'dBm')} / ${_sigFmtDb(p.olt_rx, 'dBm')}</td>
      <td><button class="btn bg bsm bic" type="button" data-copy-point="${index}" title="Копировать замер" aria-label="Копировать замер за ${_sigFmtTs(p.ts)}">📋</button></td>
    </tr>`;
  };

  const pageSize = 100;
  const tableHtml = `<details style="margin-top:8px">
    <summary style="cursor:pointer;font-size:11px;color:var(--txt2)">Таблица замеров (${allPoints.length})</summary>
    <div class="fr" style="margin-top:6px;align-items:center">
      <button class="btn bg bsm" type="button" data-copy-point="all">📋 Копировать всё (${allPoints.length})</button>
      <span role="status" style="font-size:11px"></span>
    </div>
    <div class="tw" style="margin-top:6px;max-height:240px;overflow-y:auto"><table>
      <thead><tr><th>Дата</th><th>SN</th><th>Затухание ONU</th><th>Затухание OLT</th><th>Rx ONU / Rx OLT</th><th>Копия</th></tr></thead>
      <tbody></tbody>
    </table></div>
    ${allPoints.length > pageSize ? '<button class="btn bg bsm" type="button" data-more>Показать ещё</button>' : ''}
  </details>`;

  el.innerHTML = warning + saved + legend + svg + changesHtml + tableHtml;
  const details = el.querySelector('details');
  const more = details.querySelector('[data-more]');
  const status = details.querySelector('[role=status]');
  details.addEventListener('click', event => {
    const button = event.target.closest('[data-copy-point]');
    if (!button) return;
    const index = button.dataset.copyPoint;
    const points = index === 'all' ? allPoints : [allPoints[Number(index)]];
    status.textContent = '';
    cpText(_sigMeasurementsText(points, last), (message, kind) => {
      status.style.color = kind === 'ok' ? 'var(--ok)' : 'var(--warn)';
      status.textContent = kind === 'ok' ? `Скопировано замеров · ${points.length}` : message;
    });
  });
  let end = allPoints.length;
  const appendRows = () => {
    const start = Math.max(0, end - pageSize);
    const html = allPoints.slice(start, end).reverse().map((p, i) => renderRow(p, end - 1 - i)).join('');
    details.querySelector('tbody').insertAdjacentHTML('beforeend', html);
    end = start;
    if (end === 0) more?.remove();
  };
  details.addEventListener('toggle', () => {
    if (details.open && end === allPoints.length) appendRows();
  });
  more?.addEventListener('click', appendRows);
}
