"""
Этап 4: поиск первопричины и топологическая группировка аварий.

Топология (settings.incidents.topology):
  {"olts":     {"OLT1": {"uplink": "SW-AGG1", "site": "Узел-5"}},
   "switches": {"SW-AGG1": {"ip": "10.0.0.2", "parent": "SW-CORE",
                            "syslog": ["sw-agg1", "10.0.0.2"]}}}

Правила (по убыванию специфичности):
  0. новый алерт по OLT, уже входящей в активный мастер → присоединяем к нему;
  1. OLT-авария + порт-аварии той же OLT → порты внутрь OLT-аварии;
  2. ≥rca_olt_min OLT одного узла (site) с mass DyingGasp / недоступны → «питание узла»;
  3. ≥rca_olt_min «сильных» OLT за одним коммутатором (или коммутатор недоступен) →
     авария коммутатора/аплинка; поднимаемся выше, если родитель затронут шире;
  4. ≥rca_port_min портов одной OLT без OLT-аварии → мастер «OLT».
«Сильная» OLT: недоступна, либо есть OLT-авария, либо ≥rca_port_min портов в аварии.
"""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict

import incidents as I
from db import db_conn, execute, fetchall

log = logging.getLogger(__name__)
_alive_cache: dict = {}      # ip -> (ts, bool)


def _alive(ip: str) -> bool | None:
    if not ip:
        return None
    v = _alive_cache.get(ip)
    if v and time.monotonic() - v[0] < 60:
        return v[1]
    from olt_service.ownership import flask_owns_olt_connections
    if flask_owns_olt_connections():
        r = I.host_alive(ip)
    else:
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().incidents_host_alive(ip)
            r = bool(result.get("alive"))
        except Exception as exc:
            # Unknown is not down: an RPC outage must not manufacture a
            # topology-wide outage or trigger a false RCA master incident.
            log.warning("RCA reachability RPC unavailable for %s: %s", ip, exc)
            r = None
    _alive_cache[ip] = (time.monotonic(), r)
    return r


def _chain(olt: str, topo: dict) -> list[str]:
    sw = (topo.get('olts', {}).get(olt) or {}).get('uplink')
    out, seen = [], set()
    while sw and sw not in seen:
        out.append(sw)
        seen.add(sw)
        sw = (topo.get('switches', {}).get(sw) or {}).get('parent')
    return out


def run_rca() -> list[int]:
    """Возвращает id вновь созданных мастер-аварий (для уведомления)."""
    from cluster_state import dist_lock
    with dist_lock('incident_rca', ttl_sec=30, wait_sec=15.0):
        return _run_rca_locked()


def _run_rca_locked() -> list[int]:
    c = I.cfg()
    topo = c.get('topology') or {}
    since = I._ago(c['rca_window_min'] * 60)
    with db_conn() as cn:
        roots = fetchall(cn, "SELECT * FROM incidents WHERE status IN (?,?) AND parent_id=0 "
                             "AND (started_at>=? OR scope IN ('rca','switch'))", (*I.ACTIVE, since))
    masters = [r for r in roots if r['scope'] == 'rca']
    sw_plain = [r for r in roots if r['scope'] == 'switch']
    plain = [r for r in roots if r['scope'] not in ('rca', 'switch')]
    m_info = {m['id']: json.loads(m['rca_json'] or '{}') for m in masters}
    upgraded = _recheck_switch_masters(masters, m_info, topo)
    plan: list[dict] = []          # {'master': id|None, 'kind','name','olts','members','tag','note','ev'}
    claimed: set = set()

    # 0. запоздавшие алерты → в существующий мастер
    for m in masters:
        olts = set(m_info[m['id']].get('olts', []))
        late = [p['id'] for p in plain if p['olt'] in olts]
        if late:
            plan.append({'master': m['id'], 'members': late})
            claimed.update(late)
    plain = [p for p in plain if p['id'] not in claimed]
    if not plain and not sw_plain:
        _apply(plan, masters, m_info)
        return upgraded

    # сущности по OLT
    ent: dict = defaultdict(lambda: {'ids': [], 'ports': set(), 'olt_scope': None,
                                     'tags': set(), 'down': False})
    for p in plain:
        e = ent[p['olt']]
        e['ids'].append(p['id'])
        if p['port']:
            e['ports'].add(p['port'])
        if p['scope'] == 'olt':
            e['olt_scope'] = p['id']
        if p['cause_tag']:
            e['tags'].add(p['cause_tag'])
        e['down'] = e['down'] or p['olt_reach'] == 'down'
    for m in masters:                       # существующие мастера участвуют как «сильные» OLT
        for olt in m_info[m['id']].get('olts', []):
            e = ent[olt]
            e['ids'].append(m['id'])
            e['tags'].add(m['cause_tag'])
            e['down'] = e['down'] or m['cause_tag'] == 'olt_unreachable'
            e['master'] = True
    for e in ent.values():
        e['strong'] = bool(e.get('master') or e['down'] or e['olt_scope'] or len(e['ports']) >= c['rca_port_min'])

    def take(olt):
        claimed.update(ent[olt]['ids'])

    # S. аварии коммутаторов (их нет в OLTman, но пришли алертом): корень для нижестоящих
    sw_t0 = topo.get('switches', {})
    sw_inc: dict = {}
    for p in sorted(sw_plain, key=lambda r: (r['port'] != '', r['id'])):
        sw_inc.setdefault(p['olt'], p['id'])

    def _anc(sw):
        out, seen = [], {sw}
        while (sw_t0.get(sw) or {}).get('parent') and sw_t0[sw]['parent'] not in seen:
            sw = sw_t0[sw]['parent']
            seen.add(sw)
            out.append(sw)
        return out

    def _top(chain):
        top = None
        for sw in chain:
            if sw in sw_inc:
                top = sw
        return top

    for p in sw_plain:                                  # коммутатор → вышестоящий с аварией
        top = _top(_anc(p['olt']))
        if top and sw_inc[top] != p['id'] and p['id'] not in claimed:
            plan.append({'master': sw_inc[top], 'members': [p['id']]})
            claimed.add(p['id'])
    for olt, e in ent.items():                          # OLT → коммутатор с аварией
        top = _top(_chain(olt, topo))
        if top and not set(e['ids']) & claimed:
            plan.append({'master': sw_inc[top], 'members': list(e['ids'])})
            claimed.update(e['ids'])

    # S2. много интерфейсов одного коммутатора без аварии «всего коммутатора»
    by_sw: dict = defaultdict(list)
    for p in sw_plain:
        if p['id'] not in claimed:
            by_sw[p['olt']].append(p)
    for name, items in by_sw.items():
        if any(i['port'] == '' for i in items):
            continue
        ids = [i['id'] for i in items]
        ex = next((m for m in masters if m['olt'] == name and m_info[m['id']].get('kind') == 'switch'), None)
        if ex:
            plan.append({'master': ex['id'], 'members': ids})
            claimed.update(ids)
        elif len(ids) >= c['rca_port_min']:
            plan.append({'kind': 'switch', 'name': name, 'olts': [], 'members': ids,
                         'tag': 'switch_ports', 'ev': {'ports': sorted(i['port'] for i in items)},
                         'note': f'Одновременно упало {len(ids)} интерфейсов коммутатора {name}'})
            claimed.update(ids)

    # 1. порты внутрь OLT-аварии
    for olt, e in list(ent.items()):
        if set(e['ids']) & claimed:
            continue
        rest = [i for i in e['ids'] if i != e['olt_scope']]
        if e['olt_scope'] and rest:
            plan.append({'master': e['olt_scope'], 'members': rest})
            claimed.update(rest)
            e['ids'] = [e['olt_scope']]

    free = lambda: [o for o, e in ent.items() if e['strong'] and not set(e['ids']) & claimed]

    # 2. питание узла
    by_site = defaultdict(list)
    for olt in free():
        site = (topo.get('olts', {}).get(olt) or {}).get('site')
        if site and ent[olt]['tags'] & {'mass_dying_gasp', 'olt_unreachable', 'power_outage'}:
            by_site[site].append(olt)
    for site, olts in by_site.items():
        if len(olts) >= c['rca_olt_min']:
            members = list(dict.fromkeys(i for o in olts for i in ent[o]['ids']))
            plan.append({'kind': 'site', 'name': site, 'olts': sorted(olts), 'members': members,
                         'tag': 'power_outage',
                         'note': f'Вероятное отключение питания на узле «{site}»: {len(olts)} OLT '
                                 f'с массовым DyingGasp или недоступны',
                         'ev': [{'olt': o, 'tags': sorted(ent[o]['tags'])} for o in olts]})
            for o in olts:
                take(o)

    # 3. коммутаторы / аплинки
    cand_olts = free()
    counts: dict = defaultdict(set)
    for olt in cand_olts:
        for sw in _chain(olt, topo):
            counts[sw].add(olt)
    sw_t = topo.get('switches', {})
    down = {sw: (_alive((sw_t.get(sw) or {}).get('ip')) is False) for sw in counts}
    cands = {sw for sw, o in counts.items() if len(o) >= c['rca_olt_min'] or down[sw]}

    def depth(sw):
        n, seen = 0, {sw}
        while (sw_t.get(sw) or {}).get('parent') not in (None, '') and n < 20:
            sw = sw_t[sw]['parent']
            if sw in seen:
                break
            seen.add(sw)
            n += 1
        return n

    for sw in sorted(cands, key=depth, reverse=True):
        cur = sw
        if not (counts[cur] - {o for o in ent if set(ent[o]['ids']) & claimed}):
            continue
        visited = {cur}
        while True:
            par = (sw_t.get(cur) or {}).get('parent')
            if par and par in counts and par not in visited and (
                len(counts[par]) > len(counts[cur]) or (down.get(par) and down.get(cur))
            ):
                visited.add(par)
                cur = par
            else:
                break
        olts = sorted(o for o in counts[cur] if not set(ent[o]['ids']) & claimed)
        if not olts:
            continue
        members = list(dict.fromkeys(i for o in olts for i in ent[o]['ids']))
        info = sw_t.get(cur) or {}
        ev = _switch_evidence(c, cur, info, ent, olts)
        if down.get(cur) or _alive(info.get('ip')) is False:
            tag, note = 'switch_down', f'Коммутатор {cur} не отвечает — затронуто OLT: {len(olts)}'
        elif ev.get('syslog'):
            tag, note = 'uplink_down', (f'Проблема на коммутаторе {cur} (по syslog) — '
                                        f'затронуто OLT: {len(olts)}')
        else:
            tag, note = 'uplink_down', (f'{len(olts)} OLT за коммутатором {cur} упали одновременно '
                                        f'(по топологии; логи коммутатора подтверждения не дали)')
        plan.append({'kind': 'switch', 'name': cur, 'olts': olts, 'members': members,
                     'tag': tag, 'note': note, 'ev': ev})
        for o in olts:
            take(o)

    # 4. одна OLT, много портов, нет OLT-аварии
    for olt in free():
        e = ent[olt]
        if len(e['ids']) >= max(2, c['rca_port_min']):
            tag = ('olt_unreachable' if e['down'] else
                   'mass_dying_gasp' if 'mass_dying_gasp' in e['tags'] else
                   'mass_los' if 'mass_los' in e['tags'] else 'olt_ports')
            plan.append({'kind': 'olt', 'name': olt, 'olts': [olt], 'members': e['ids'],
                         'tag': tag, 'note': f'Одновременно упало {len(e["ports"])} PON-портов на {olt}',
                         'ev': {'ports': sorted(e['ports'])}})
            take(olt)

    return upgraded + _apply(plan, masters, m_info)


def _switch_evidence(c, name, info, ent, olts) -> dict:
    ev = {'switch': name, 'alive': _alive(info.get('ip')), 'olts': olts}
    try:
        import incident_vlogs as vl
        if vl.enabled(c):
            hosts = list(info.get('syslog') or []) + [name] + ([info['ip']] if info.get('ip') else [])
            first = min(i['started_at'] for o in olts for i in _incs(ent[o]['ids']))
            import datetime
            start = (datetime.datetime.strptime(first, '%Y-%m-%d %H:%M:%S')
                     - datetime.timedelta(minutes=c['syslog_before_min'])).strftime('%Y-%m-%d %H:%M:%S')
            logs = vl.fetch_syslog(c, hosts, start, I._ago(-60), 30,
                                   r'link.?down|port.*down|uplink|lacp|stp|power|reboot|restart')
            ev['syslog'] = logs[:10]
    except Exception as e:
        ev['syslog_error'] = str(e)[:200]
    return ev


def _incs(ids):
    with db_conn() as cn:
        return fetchall(cn, f"SELECT * FROM incidents WHERE id IN ({','.join('?' * len(ids))})",
                        tuple(ids))


def _apply(plan, masters, m_info) -> list[int]:
    created: list[int] = []
    with I._lock:
        for d in plan:
            members = [i for i in d['members']]
            if d.get('master'):                       # присоединение к существующему
                _set_parent(members, d['master'])
                I._refresh_master(d['master'])
                continue
            # уже есть активный мастер с тем же корнем?
            ex = next((m for m in masters if m['olt'] == d['name']
                       and m_info[m['id']].get('kind') == d['kind']), None)
            if ex:
                if d['tag'] == 'switch_down' and ex['cause_tag'] != 'switch_down':
                    with db_conn() as cn:        # уточнили первопричину
                        execute(cn, 'UPDATE incidents SET cause_tag=?, cause_note=? WHERE id=?',
                                (d['tag'], d['note'], ex['id']))
                    created.append(ex['id'])     # повторное уведомление ТП
                _set_parent(members, ex['id'])
                I._refresh_master(ex['id'])
                continue
            # поглощаем существующие мастера, чьи OLT целиком внутри нового
            for m in masters:
                if m['parent_id'] == 0 and set(m_info[m['id']].get('olts', [])) <= set(d['olts']):
                    members.append(m['id'])
            mid = _create_master(d)
            _set_parent(members, mid)
            I._refresh_master(mid)
            created.append(mid)
    for mid in created:
        I._emit_update(mid)
    return created


def _create_master(d) -> int:
    now = I._now()
    rca = {'kind': d['kind'], 'root': d['name'], 'olts': d['olts'], 'evidence': d.get('ev')}
    with db_conn() as cn:
        return execute(cn, "INSERT INTO incidents (dedup_key,scope,olt,port,cause_tag,cause_note,"
                           "rca_json,started_at,last_signal_at,alerts_count) "
                           "VALUES (?,?,?,?,?,?,?,?,?,0)",
                       (f"rca|{d['kind']}|{d['name']}", 'rca', d['name'], '', d['tag'],
                        d['note'], json.dumps(rca, ensure_ascii=False, default=str), now, now))


def _set_parent(ids: list[int], pid: int) -> None:
    ids = [i for i in ids if i != pid]
    if not ids:
        return
    with db_conn() as cn:
        execute(cn, f"UPDATE incidents SET parent_id=?, status='merged' WHERE parent_id=0 "
                    f"AND status IN ('active','partial') AND id IN ({','.join('?' * len(ids))})",
                (pid, *ids))


def _recheck_switch_masters(masters, m_info, topo) -> list[int]:
    """Мастер «uplink_down» → «switch_down», если коммутатор перестал отвечать."""
    out = []
    for m in masters:
        info = m_info[m['id']]
        if info.get('kind') != 'switch' or m['cause_tag'] == 'switch_down':
            continue
        ip = (topo.get('switches', {}).get(info.get('root')) or {}).get('ip')
        if _alive(ip) is False:
            note = f"Коммутатор {info['root']} не отвечает — затронуто OLT: {len(info.get('olts', []))}"
            with db_conn() as cn:
                execute(cn, "UPDATE incidents SET cause_tag='switch_down', cause_note=? WHERE id=?",
                        (note, m['id']))
            out.append(m['id'])
    return out
