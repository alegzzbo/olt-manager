#!/usr/bin/env python3
"""AST inventory of direct OLT/network transport access.

This is an inventory/reporting tool for Delta 4D5E-D1. It intentionally does
not enforce the future Flask/Service policy yet. It resolves common import
aliases and records concrete call sites rather than treating an import alone
as proof of transport access.
"""
from __future__ import annotations

import argparse
import ast
import csv
import json
from collections import defaultdict
from pathlib import Path
from typing import Iterable

EXCLUDED_PARTS = {".git", "__pycache__", ".venv", "venv", "node_modules"}
TRANSPORT_MODULES = (
    "olt_driver", "snmp", "snmp_first", "gufo.snmp", "telnetlib3",
)
NETWORK_MODULES = ("socket", "subprocess")
CM_ROOTS = {"connection_manager.cm", "connection_manager.ConnectionManager"}


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _module_kind(path: Path) -> str:
    parts = path.parts
    if "routes" in parts:
        return "flask_route"
    if "olt_rpc" in parts or path.name.startswith("olt_rpc_") or path.name == "olt_connection_service.py":
        return "service_rpc"
    if path.name in {"connection_manager.py", "olt_driver.py", "snmp.py", "snmp_first.py"}:
        return "shared_transport_library"
    if path.name in {"app.py", "incidents.py", "incident_rca.py"}:
        return "flask_or_background_mixed"
    return "application_or_other"


def _classify(qname: str) -> tuple[str, str] | None:
    q = qname.lstrip(".")
    if q.startswith("olt_driver.olt_run_write") or q.endswith(".olt_run_write"):
        return "olt_write", "critical"
    if q.startswith("olt_driver.olt_run") or q.endswith(".olt_run"):
        return "olt_cli_read_or_write", "high"
    if q.startswith("snmp.") or q.startswith("snmp_first.") or q.startswith("gufo.snmp."):
        return "snmp_transport_or_helper", "high"
    if q.startswith("telnetlib3."):
        return "telnet_transport", "critical"
    if q.startswith("connection_manager.cm.bras_"):
        return "bras_manager_api", "low"
    if q.startswith("connection_manager.cm._sio."):
        return "event_or_socketio_side_effect", "medium"
    if q.startswith("connection_manager.cm._submit_bg"):
        return "background_dispatch", "medium"
    if q.startswith("connection_manager.cm."):
        member = q.rsplit(".", 1)[-1]
        if member in {"start_oxidized_timer", "stop_oxidized_timer"}:
            return "oxidized_timer_lifecycle", "medium"
        if "write" in member.lower() or member in {"reset_olt_pool", "close_removed_olt_pools"}:
            return "connection_manager_olt_mutation", "critical"
        return "connection_manager_olt_api", "high"
    if q.startswith("connection_manager.host_is_down"):
        return "olt_reachability_probe", "high"
    if (q.startswith("socket.create_connection") or q.startswith("socket.socket.connect")
            or q.startswith("asyncio.open_connection")):
        return "raw_tcp_transport", "high"
    if q.startswith("subprocess.") or q.startswith("asyncio.create_subprocess"):
        return "subprocess_probe_or_command", "medium"
    return None


def _aliases(tree: ast.AST) -> dict[str, set[str]]:
    aliases: dict[str, set[str]] = defaultdict(set)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                local = item.asname or item.name.split(".")[0]
                # `import package.submodule` binds package unless aliased.
                bound = item.name if item.asname else item.name.split(".")[0]
                aliases[local].add(bound)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for item in node.names:
                if item.name == "*":
                    continue
                local = item.asname or item.name
                aliases[local].add(f"{module}.{item.name}" if module else item.name)
    return aliases


def _resolve(expr: str | None, aliases: dict[str, set[str]]) -> set[str]:
    if not expr:
        return set()
    head, dot, tail = expr.partition(".")
    roots = aliases.get(head)
    if not roots:
        return {expr}
    return {f"{root}.{tail}" if dot else root for root in roots}


def scan_file(path: Path, root: Path) -> tuple[list[dict], list[dict]]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    aliases = _aliases(tree)
    rel = path.relative_to(root).as_posix()
    context = _module_kind(Path(rel))
    imports: list[dict] = []
    calls: list[dict] = []

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.Import):
                names = [(x.name, x.asname) for x in node.names]
            else:
                mod = node.module or ""
                names = [(f"{mod}.{x.name}" if mod else x.name, x.asname) for x in node.names]
            for symbol, alias in names:
                if any(symbol == m or symbol.startswith(m + ".") for m in TRANSPORT_MODULES + NETWORK_MODULES) or symbol.startswith("connection_manager"):
                    imports.append({
                        "path": rel, "line": node.lineno, "column": node.col_offset,
                        "symbol": symbol, "alias": alias or "", "context": context,
                    })
        elif isinstance(node, ast.Call):
            expr = _dotted(node.func)
            resolved = _resolve(expr, aliases)
            for qname in sorted(resolved):
                classification = _classify(qname)
                if classification:
                    category, severity = classification
                    calls.append({
                        "path": rel, "line": node.lineno, "column": node.col_offset,
                        "symbol": qname, "syntax": expr or "<dynamic>",
                        "category": category, "severity": severity,
                        "context": context,
                    })
    # De-duplicate repeated alias resolution while preserving deterministic order.
    imports = sorted({(x["path"], x["line"], x["symbol"], x["alias"]): x for x in imports}.values(),
                     key=lambda x: (x["path"], x["line"], x["symbol"]))
    calls = sorted({(x["path"], x["line"], x["symbol"]): x for x in calls}.values(),
                   key=lambda x: (x["path"], x["line"], x["symbol"]))
    return imports, calls


def scan_tree(root: Path) -> dict:
    imports: list[dict] = []
    calls: list[dict] = []
    syntax_errors: list[dict] = []
    python_files_scanned = 0
    for path in sorted(root.rglob("*.py")):
        rel_parts = path.relative_to(root).parts
        if any(part in EXCLUDED_PARTS for part in rel_parts):
            continue
        if "tests" in rel_parts:
            continue
        python_files_scanned += 1
        try:
            file_imports, file_calls = scan_file(path, root)
            imports.extend(file_imports)
            calls.extend(file_calls)
        except (SyntaxError, UnicodeDecodeError) as exc:
            syntax_errors.append({"path": path.relative_to(root).as_posix(), "error": str(exc)})
    return {
        "schema_version": 1,
        "root": ".",
        "scope": "production Python source; tests and virtual environments excluded",
        "python_files_scanned": python_files_scanned,
        "imports": imports,
        "calls": calls,
        "syntax_errors": syntax_errors,
    }


def render_markdown(data: dict) -> str:
    calls = data["calls"]
    by_context: dict[str, list[dict]] = defaultdict(list)
    by_category: dict[str, int] = defaultdict(int)
    for item in calls:
        by_context[item["context"]].append(item)
        by_category[item["category"]] += 1
    lines = [
        "# Delta 4D5E-D1 — AST Transport Inventory",
        "",
        "> Static source inventory only. A call site is not proof that the path is reachable in every runtime mode.",
        "> This report does not yet enforce policy; enforcement is the next D-stage task.",
        "",
        "## Summary",
        "",
        f"- Production Python files scanned: **{data['python_files_scanned']}**.",
        f"- Syntax errors: **{len(data['syntax_errors'])}**.",
        f"- Transport/network call sites: **{len(calls)}**.",
        f"- Relevant import declarations: **{len(data['imports'])}**.",
        "",
        "### Calls by module context",
        "",
        "| Context | Call sites |",
        "|---|---:|",
    ]
    for context, items in sorted(by_context.items()):
        lines.append(f"| `{context}` | {len(items)} |")
    lines += ["", "### Calls by category", "", "| Category | Call sites |", "|---|---:|"]
    for category, count in sorted(by_category.items()):
        lines.append(f"| `{category}` | {count} |")
    lines += ["", "## Flask route call sites", ""]
    route_calls = [x for x in calls if x["context"] == "flask_route"]
    if not route_calls:
        lines.append("No direct transport call sites detected in route modules.")
    else:
        lines += ["| File | Line | Category | Symbol | Severity |", "|---|---:|---|---|---|"]
        for item in route_calls:
            lines.append(f"| `{item['path']}` | {item['line']} | `{item['category']}` | `{item['symbol']}` | {item['severity']} |")
    lines += ["", "## Service-side and shared-library call sites", ""]
    lines += ["| File | Line | Context | Category | Symbol |", "|---|---:|---|---|---|"]
    for item in calls:
        if item["context"] != "flask_route":
            lines.append(f"| `{item['path']}` | {item['line']} | `{item['context']}` | `{item['category']}` | `{item['symbol']}` |")
    lines += ["", "## Policy design decisions", "",
              "1. **Flask routes:** direct OLT CLI, SNMP, Telnet, ConnectionManager OLT API, and raw OLT reachability calls are prohibited when `OLT_CONNECTION_OWNER=service`; route through typed RPC or fail closed.",
              "2. **Service RPC modules:** direct transport is allowed only behind registered, allowlisted typed RPC handlers and validated parameters.",
              "3. **Shared libraries:** `olt_driver.py`, `snmp.py`, `snmp_first.py`, and `connection_manager.py` are transport implementation modules, not route-level exemptions. They must be invoked only by the active owner process.",
              "4. **Mixed Flask/background modules:** `app.py`, `incidents.py`, and `incident_rca.py` require function-level ownership review; file-level allowlisting is insufficient.",
              "5. **BRAS:** BRAS-only ConnectionManager probes remain permitted in Flask; a mixed/shared OLT+BRAS host is treated as OLT-owned.",
              "6. **Metadata:** `get_olt_config` is not counted as transport by itself. It is inventoried separately in import data and will be checked for route exposure in a later pass.",
              "7. **Dynamic access:** `getattr`, reflective imports, shell commands, and indirect callbacks are not fully resolved by this AST pass and require targeted checks.",
              "",
              "## Limitations and next step", "",
              "The inventory resolves ordinary `import` and `from ... import ...` aliases and records concrete calls. It does not prove runtime reachability, ownership correctness, or absence of dynamic dispatch. D2 will turn the policy above into AST enforcement and negative tests.",
              ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--json", dest="json_path")
    parser.add_argument("--markdown", dest="markdown_path")
    parser.add_argument("--csv", dest="csv_path")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    data = scan_tree(root)
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(data, indent=2), encoding="utf-8")
    if args.markdown_path:
        Path(args.markdown_path).write_text(render_markdown(data), encoding="utf-8")
    if args.csv_path:
        with Path(args.csv_path).open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=["path", "line", "column", "symbol", "syntax", "category", "severity", "context"])
            writer.writeheader()
            writer.writerows(data["calls"])
    print(json.dumps({
        "python_files_syntax_errors": len(data["syntax_errors"]),
        "transport_call_sites": len(data["calls"]),
        "relevant_imports": len(data["imports"]),
        "route_call_sites": sum(x["context"] == "flask_route" for x in data["calls"]),
        "python_files_scanned": data["python_files_scanned"],
        "syntax_errors": data["syntax_errors"],
    }, indent=2))
    return 1 if data["syntax_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
