#!/usr/bin/env python3
"""
Тест получения MAC адресов ONU по SNMP.
Запуск: python3 tests/test_mac_snmp.py <host> <community> <onu_iface>
Пример: python3 tests/test_mac_snmp.py 10.21.250.10 public gpon-onu_1/1/13:25
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

async def run_diagnostic(host, community, onu_iface):
    from snmp import get_onu_macs_snmp
    print(f'Запрос MAC для {onu_iface} на {host} (community={community})')

    # Показываем что будет в OID
    s = onu_iface.replace('gpon-onu_','').replace('gpon-olt_','')
    port_part, ont_str = s.rsplit(':',1)
    parts = port_part.split('/')
    shelf, slot, port, ont_id = int(parts[0]), int(parts[1]), int(parts[2]), int(ont_str)
    port_idx = (1<<28)|(1<<24)|(shelf<<16)|(slot<<8)|port
    ont_idx  = (2<<27)|((ont_id&0x7FF)<<16)|(1<<8)|0
    base_oid = f'1.3.6.1.4.1.3902.1082.40.10.2.1.2.1.50.1.{port_idx}.{ont_idx}'
    print(f'port_idx={port_idx}  ont_idx={ont_idx}')
    print(f'Запрашиваемый OID: {base_oid}')

    macs = await get_onu_macs_snmp(host, community, onu_iface, timeout=10.0)
    if macs:
        print(f'\n✅ Найдено {len(macs)} MAC:')
        for m in macs:
            print(f'  MAC: {m["mac"]}  VLAN: {m["vlan"]}  STD: {m.get("mac_std","")}')
    else:
        print('\n❌ MAC не найден (пустой результат)')

if __name__ == '__main__':
    if len(sys.argv) < 4:
        print('Использование: python3 tests/test_mac_snmp.py <host> <community> <onu_iface>')
        print('Пример: python3 tests/test_mac_snmp.py 10.21.250.10 public gpon-onu_1/1/13:25')
        sys.exit(1)
    asyncio.run(run_diagnostic(sys.argv[1], sys.argv[2], sys.argv[3]))
