#!/usr/bin/env python3
"""
Inspect Zabbix items for OLT hosts — helps decide if dashboard data can come from Zabbix.

Usage:
    ZABBIX_TOKEN=YOUR_TOKEN python3 tools/zbx_olt_items.py --url http://192.0.2.28:3000
    ZABBIX_TOKEN=YOUR_TOKEN python3 tools/zbx_olt_items.py --url http://192.0.2.28:3000 --host OLT-Name
    ZABBIX_TOKEN=YOUR_TOKEN python3 tools/zbx_olt_items.py --url http://192.0.2.28:3000 --search onu
    ZABBIX_TOKEN=YOUR_TOKEN python3 tools/zbx_olt_items.py --url http://192.0.2.28:3000 --search online --limit 100
"""
import argparse, os, sys, re
from datetime import datetime


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--url',    required=True)
    p.add_argument('--token',  default=os.environ.get('ZABBIX_TOKEN', ''),
                   help='Zabbix API token (prefer ZABBIX_TOKEN env var)')
    p.add_argument('--host',   default=None,  help='Filter by host name (partial)')
    p.add_argument('--search', default=None,  help='Filter items by key_ or name')
    p.add_argument('--limit',  type=int, default=50, help='Max items per group')
    args = p.parse_args()
    if not args.token:
        p.error('--token or ZABBIX_TOKEN env var is required')

    try:
        from zabbix_utils import ZabbixAPI
    except ImportError:
        print('ERROR: pip install zabbix-utils', file=sys.stderr)
        sys.exit(1)

    print(f'Connecting to {args.url} ...')
    try:
        zapi = ZabbixAPI(url=args.url, token=args.token)
        version = zapi.apiinfo.version()
        print(f'Zabbix {version}\n')
    except Exception as e:
        print(f'ERROR: {e}', file=sys.stderr)
        sys.exit(1)

    # Get hosts
    host_params = dict(output=['hostid', 'host', 'name', 'status'], limit=200)
    if args.host:
        host_params['search'] = {'host': args.host}
        host_params['searchWildcardsEnabled'] = True
    hosts = zapi.host.get(**host_params)

    if not hosts:
        print('No hosts found.')
        return
    print(f'Found {len(hosts)} host(s)\n')

    all_prefixes = set()

    for h in hosts:
        name = h['name'] or h['host']
        status = 'enabled' if h['status'] == '0' else 'disabled'
        print(f'{"="*60}')
        print(f'{name}  [{status}]  id={h["hostid"]}')
        print(f'{"="*60}')

        items = zapi.item.get(
            hostids=[h['hostid']],
            output=['key_', 'name', 'lastvalue', 'lastclock', 'units', 'state'],
            sortfield='key_',
            limit=500,
        )

        if args.search:
            q = args.search.lower()
            items = [i for i in items
                     if q in i['key_'].lower() or q in i['name'].lower()]

        if not items:
            print('  (no items matching filter)\n')
            continue

        # Group by key_ prefix
        groups = {}
        for item in items:
            prefix = re.split(r'[\[_]', item['key_'])[0]
            groups.setdefault(prefix, []).append(item)
            all_prefixes.add(prefix)

        for prefix, grp in sorted(groups.items()):
            print(f'\n  [{prefix}]  {len(grp)} item(s)')
            for item in grp[:args.limit]:
                val   = item['lastvalue']
                units = item['units']
                clock = item['lastclock']
                state = '  ⚠ NOT_SUPPORTED' if item['state'] == '1' else ''
                ts    = datetime.fromtimestamp(int(clock)).strftime('%H:%M %d.%m') if clock and clock != '0' else '—'
                val_str = f'{val} {units}'.strip() if units else (val or '—')
                print(f'    {item["key_"]}')
                print(f'      {item["name"]}')
                print(f'      {val_str}  [{ts}]{state}')
            if len(grp) > args.limit:
                print(f'    ... +{len(grp) - args.limit} more (увеличь --limit)')
        print()

    print(f'{"="*60}')
    print('Все префиксы key_:')
    for pf in sorted(all_prefixes):
        print(f'  {pf}')


if __name__ == '__main__':
    main()
