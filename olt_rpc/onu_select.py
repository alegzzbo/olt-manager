"""Shared ONU selection for live and Oxidized copy-source reads."""
from __future__ import annotations

import re

NO_STATE_WARNING = "Нет данных о состоянии ONU. По фильтру not_working ничего не выбрано."
# Match OFFLINE_PHASES in static/js/main.js. Keep the legacy not_working API value.
_OFFLINE_PHASES = frozenset({
    "offline", "los", "dyinggasp", "sfi", "lofi", "losi", "roguedyinggasp",
})
# Registration and authentication phases are known, but do not confirm an outage.
_EXCLUDED_PHASES = frozenset({
    "working", "logging", "syncmib", "configuringme", "bisinit", "downloadphase",
    "authfail", "authfailed",
})


def select_onu_ids(phase_filter: str, sn_ids, pairs) -> tuple[set[str], str]:
    """Select configured IDs only. Omit missing, unrecognized or conflicting states."""
    ids = {str(onu_id) for onu_id in sn_ids}
    if phase_filter == "all":
        return ids, ""
    if phase_filter != "not_working":
        raise ValueError("invalid phase_filter")

    phases = {}
    for onu_id, phase in pairs:
        key = str(onu_id)
        if key in ids:
            phases.setdefault(key, set()).add(str(phase or "").strip().lower())

    selected = set()
    unknown = []
    for key in ids:
        values = phases.get(key, set())
        if len(values) != 1:
            unknown.append(key)
            continue
        phase = next(iter(values))
        if phase in _OFFLINE_PHASES:
            selected.add(key)
        elif phase not in _EXCLUDED_PHASES:
            unknown.append(key)
    if not ids or len(unknown) == len(ids):
        return set(), NO_STATE_WARNING
    if unknown:
        return selected, f"Пропущено ONU с неопределённым состоянием: {len(unknown)}."
    return selected, ""


def select_port_onus(phase_filter, sn_map, states, state_raw=""):
    """Keep the original phases, including duplicate observations, for selection."""
    if states:
        pairs = [(str(row["idx"]).rsplit(":", 1)[-1], row.get("phase"))
                 for row in states if isinstance(row, dict) and row.get("idx")]
    else:
        pairs = re.findall(r"^[ \t]*\d+/\d+/\d+:(\d+)[ \t]+\S+[ \t]+\S+[ \t]+(\S+)",
                           state_raw, re.MULTILINE)
    return select_onu_ids(phase_filter, sn_map, pairs)
