"""Assign an occurrence ID to each ONU on successful scans only."""
from uuid import uuid4


class UncfgEvents:
    def __init__(self):
        self.active = {}

    def update(self, host, rows):
        previous = self.active.get(host)
        current = {}
        for row in rows:
            sn = str(row.get('sn') or '').strip().upper()
            if not sn:
                continue
            if sn not in current:
                current[sn] = previous[sn] if previous is not None and sn in previous else (uuid4().hex if previous is not None else '')
            row['event_id'] = current[sn]
        self.active[host] = current

    def retain(self, hosts):
        self.active = {k: v for k, v in self.active.items() if k in hosts}
