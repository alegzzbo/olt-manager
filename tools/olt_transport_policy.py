"""Delta 4D5E-D2: enforce the reviewed OLT transport ownership baseline.

This is deliberately conservative: legacy direct calls already present in Flask
routes are frozen by a reviewed fingerprint baseline. New route-level OLT
transport sites fail CI until migrated to typed RPC or explicitly reviewed.
"""
from __future__ import annotations

import argparse
import ast
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from tools.olt_transport_ast import scan_tree

PROTECTED_CATEGORIES = {
    "olt_cli_read_or_write", "olt_write", "snmp_transport_or_helper",
    "connection_manager_olt_api", "connection_manager_olt_mutation",
    "olt_reachability_probe", "telnet_transport", "raw_tcp_transport",
}
PROTECTED_CONTEXTS = {"flask_route", "flask_or_background_mixed"}
REFLECTIVE_NAMES = {
    "olt_run", "olt_run_write", "SnmpSession", "TelnetClient",
    "_session", "olt_run_async", "create_connection", "open_connection",
}
TRANSPORT_MODULES = {
    "olt_driver", "snmp", "snmp_first", "gufo.snmp", "telnetlib3",
}


def _scope_map(tree: ast.AST) -> dict[int, str]:
    """Map source lines to their innermost lexical function/class scope."""
    scopes: dict[int, str] = {}

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.stack: list[str] = []

        def _visit_scope(self, node, name):
            self.stack.append(name)
            for child in node.body:
                self.visit(child)
            self.stack.pop()

        def visit_FunctionDef(self, node):
            self._visit_scope(node, node.name)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node):
            self._visit_scope(node, node.name)

        def visit_Call(self, node):
            scopes[node.lineno] = ".".join(self.stack) or "<module>"
            self.generic_visit(node)

    Visitor().visit(tree)
    return scopes


def route_fingerprints(root: Path) -> list[dict[str, Any]]:
    """Stable callsite identity, independent of line-number-only changes."""
    inventory = scan_tree(root)
    result = []
    counters: dict[tuple[str, str, str, str], int] = defaultdict(int)
    by_path: dict[str, list[dict]] = defaultdict(list)
    for call in inventory["calls"]:
        if call["context"] not in PROTECTED_CONTEXTS:
            continue
        if call["category"] not in PROTECTED_CATEGORIES:
            continue
        by_path[call["path"]].append(call)

    for rel, calls in sorted(by_path.items()):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        scopes = _scope_map(tree)
        for call in sorted(calls, key=lambda x: (x["line"], x["column"], x["symbol"])):
            scope = scopes.get(call["line"], "<module>")
            key = (rel, scope, call["category"], call["symbol"])
            counters[key] += 1
            result.append({
                "path": rel,
                "scope": scope,
                "category": call["category"],
                "symbol": call["symbol"],
                "ordinal": counters[key],
                "line_at_baseline": call["line"],
            })
    return result


def _find_reflective_access(root: Path) -> list[dict]:
    hits = []
    for path in sorted(root.rglob("*.py")):
        rel_parts = path.relative_to(root).parts
        if "tests" in rel_parts or any(x in {".git", "__pycache__", ".venv", "venv", "node_modules"} for x in rel_parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
                attr = node.args[1]
                if isinstance(attr, ast.Constant) and attr.value in REFLECTIVE_NAMES:
                    hits.append({"path": path.relative_to(root).as_posix(), "line": node.lineno,
                                 "kind": "getattr", "name": attr.value})
            if isinstance(node.func, ast.Name) and node.func.id == "__import__" and node.args:
                mod = node.args[0]
                if isinstance(mod, ast.Constant) and isinstance(mod.value, str) and any(
                    mod.value == m or mod.value.startswith(m + ".") for m in TRANSPORT_MODULES
                ):
                    hits.append({"path": path.relative_to(root).as_posix(), "line": node.lineno,
                                 "kind": "__import__", "name": mod.value})
            if isinstance(node.func, ast.Attribute) and node.func.attr == "import_module" and node.args:
                mod = node.args[0]
                if isinstance(mod, ast.Constant) and isinstance(mod.value, str) and any(
                    mod.value == m or mod.value.startswith(m + ".") for m in TRANSPORT_MODULES
                ):
                    hits.append({"path": path.relative_to(root).as_posix(), "line": node.lineno,
                                 "kind": "import_module", "name": mod.value})
    return hits


def _function_node(tree: ast.AST, name: str):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _contains_call(node: ast.AST, dotted_suffix: str) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        fn = child.func
        parts = []
        while isinstance(fn, ast.Attribute):
            parts.append(fn.attr)
            fn = fn.value
        if isinstance(fn, ast.Name):
            parts.append(fn.id)
        if ".".join(reversed(parts)).endswith(dotted_suffix):
            return True
    return False


def _handler_registry(root: Path) -> tuple[set[str], set[str]]:
    service_tree = ast.parse((root / "olt_connection_service.py").read_text(encoding="utf-8"))
    build = _function_node(service_tree, "build_handlers")
    handlers: set[str] = set()
    if build:
        for stmt in build.body:
            if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
                handlers = {
                    key.value for key in stmt.value.keys
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                }
                break
    server_path = root / "olt_rpc" / "server.py"
    if not server_path.exists():
        server_path = root / "olt_rpc_server.py"
    server_tree = ast.parse(server_path.read_text(encoding="utf-8"))
    allowed: set[str] = set()
    for stmt in server_tree.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "ALLOWED_METHODS" for t in stmt.targets
        ):
            value = stmt.value
            if isinstance(value, ast.Call) and value.args:
                value = value.args[0]
            if isinstance(value, (ast.Set, ast.List, ast.Tuple)):
                allowed = {e.value for e in value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
            break
    return handlers, allowed


def _guard_contracts(root: Path) -> list[str]:
    errors = []
    required = {
        "olt_driver.py": ("olt_run", "olt_run_write"),
        "snmp.py": ("_session",),
    }
    for rel, functions in required.items():
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        for name in functions:
            node = _function_node(tree, name)
            if node is None or not _contains_call(node, "assert_flask_direct_olt_access_allowed"):
                errors.append(f"{rel}:{name} missing assert_flask_direct_olt_access_allowed()")
    # Raw gufo SnmpSession in the Flask debug endpoint bypasses snmp._session().
    diag_tree = ast.parse((root / "routes/diag.py").read_text(encoding="utf-8"))
    raw_session_sites = [
        n for n in ast.walk(diag_tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "SnmpSession"
    ]
    for call in raw_session_sites:
        containing = [
            node for node in ast.walk(diag_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.lineno <= call.lineno <= node.end_lineno
        ]
        if not containing:
            errors.append(f"routes/diag.py:{call.lineno} raw SnmpSession has no function owner")
            continue
        # The route performs the guard before defining its nested async walker.
        # Accept a guard in any lexical ancestor, but it must precede construction.
        guarded = False
        for owner in containing:
            guard_lines = [
                n.lineno for n in ast.walk(owner)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "assert_flask_direct_olt_access_allowed"
                and n.lineno < call.lineno
            ]
            if guard_lines:
                guarded = True
                break
        if not guarded:
            errors.append(f"routes/diag.py:{call.lineno} raw SnmpSession is not preceded by ownership guard")
    return errors



def _function_has_if_selector(root: Path, rel: str, function_name: str, call_names: set[str]) -> bool:
    tree = ast.parse((root / rel).read_text(encoding="utf-8"))
    node = _function_node(tree, function_name)
    if node is None:
        return False
    for branch in ast.walk(node):
        if not isinstance(branch, ast.If):
            continue
        for child in ast.walk(branch.test):
            if not isinstance(child, ast.Call):
                continue
            fn = child.func
            parts = []
            while isinstance(fn, ast.Attribute):
                parts.append(fn.attr)
                fn = fn.value
            if isinstance(fn, ast.Name):
                parts.append(fn.id)
            dotted = ".".join(reversed(parts))
            if dotted in call_names or any(dotted.endswith("." + name) for name in call_names):
                return True
    return False


def _path_sensitive_contracts(root: Path) -> list[str]:
    """Require owner selection to be an actual conditional, not a dead reference."""
    errors = []
    contracts = [
        ("routes/api_v1.py", "v1_olt_unconfigured_all", {"olt_rpc_route_enabled"}),
        ("routes/diag.py", "_fast_fail_dead_olt", {"olt_rpc_route_enabled"}),
        ("routes/oxidized.py", "_sync_olts_from_nodes", {"flask_owns_olt_connections"}),
        ("routes/oxidized.py", "sync_ips_from_oxidized", {"flask_owns_olt_connections"}),
        ("routes/settings.py", "settings_post", {"flask_owns_olt_connections"}),
        ("routes/reg.py", "register", {"olt_rpc_route_enabled"}),
        ("routes/rogue.py", "status", {"olt_rpc_route_enabled"}),
        ("routes/rogue.py", "check_now", {"olt_rpc_route_enabled"}),
    ]
    for rel, function_name, calls in contracts:
        if not _function_has_if_selector(root, rel, function_name, calls):
            errors.append(f"{rel}:{function_name} missing owner/RPC selection call ({', '.join(sorted(calls))})")
    return errors

def check_policy(root: Path, baseline_path: Path) -> dict:
    inventory = scan_tree(root)
    baseline_doc = json.loads(baseline_path.read_text(encoding="utf-8"))
    baseline = {
        (x["path"], x["scope"], x["category"], x["symbol"], x["ordinal"])
        for x in baseline_doc["route_call_sites"]
    }
    current = route_fingerprints(root)
    current_keys = {
        (x["path"], x["scope"], x["category"], x["symbol"], x["ordinal"])
        for x in current
    }
    new_sites = sorted(current_keys - baseline)
    reflective = _find_reflective_access(root)
    handlers, allowed = _handler_registry(root)
    registry_errors = sorted(handlers - allowed)
    guard_errors = _guard_contracts(root)
    path_errors = _path_sensitive_contracts(root)
    syntax_errors = inventory["syntax_errors"]
    errors = []
    if syntax_errors:
        errors.append(f"{len(syntax_errors)} Python syntax error(s)")
    if new_sites:
        errors.append(f"{len(new_sites)} new unreviewed direct OLT transport site(s) in Flask/mixed modules")
    if reflective:
        errors.append(f"{len(reflective)} reflective/dynamic transport access pattern(s)")
    if registry_errors:
        errors.append(f"{len(registry_errors)} registered RPC handler(s) missing from ALLOWED_METHODS")
    errors.extend(guard_errors)
    errors.extend(path_errors)
    return {
        "ok": not errors,
        "errors": errors,
        "summary": {
            "python_files_scanned": inventory["python_files_scanned"],
            "syntax_errors": len(syntax_errors),
            "baseline_route_sites": len(baseline),
            "current_route_sites": len(current),
            "new_route_sites": len(new_sites),
            "reflective_access_sites": len(reflective),
            "registered_rpc_handlers": len(handlers),
            "rpc_allowlisted_methods": len(allowed),
            "rpc_handlers_missing_allowlist": len(registry_errors),
            "guard_contract_errors": len(guard_errors),
            "path_sensitive_contract_errors": len(path_errors),
        },
        "new_route_sites": [
            {"path": x[0], "scope": x[1], "category": x[2], "symbol": x[3], "ordinal": x[4]}
            for x in new_sites
        ],
        "reflective_access": reflective,
        "rpc_handlers_missing_allowlist": registry_errors,
        "guard_contract_errors": guard_errors,
        "path_sensitive_contract_errors": path_errors,
        "syntax_errors": syntax_errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--baseline", default="policy/olt_transport_route_baseline.json")
    parser.add_argument("--write-baseline", action="store_true")
    parser.add_argument("--report")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    baseline_path = root / args.baseline
    if args.write_baseline:
        data = {"schema_version": 1, "policy": "No new direct OLT transport sites in Flask routes or mixed Flask/background modules without review/migration.",
                "source_checkpoint": "Delta 4D5E-D1",
                "route_call_sites": route_fingerprints(root)}
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print(f"wrote {len(data['route_call_sites'])} baseline call sites to {baseline_path}")
        return 0
    result = check_policy(root, baseline_path)
    rendered = json.dumps(result, indent=2)
    if args.report:
        (root / args.report).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
