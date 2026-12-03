"""Static checks for a scenario, run before saving work is considered done.

The real WF engine cannot load Wizlink activities outside the Designer (their constructors need the
Designer's DI container), so these checks use the activity catalog plus heuristics for VB expressions.
Running the scenario (runner.run_scenario) is the final check.
"""
from __future__ import annotations

import re

from . import catalog
from .scenario import NS_WF, Flow, Scenario, _local, _ns, parse_clr_namespace

# Identifiers that may appear in VB expressions without being scenario variables.
VB_KNOWN = {
    # keywords / operators / literals
    "and", "or", "not", "andalso", "orelse", "xor", "mod", "true", "false", "nothing", "new", "if", "is",
    "isnot", "like", "typeof", "ctype", "directcast", "trycast", "gettype", "me", "function", "sub", "from",
    "of", "as", "in", "select", "where", "order", "by", "ascending", "descending", "group", "into", "let",
    "join", "on", "equals", "distinct", "take", "skip", "while", "aggregate", "with", "key", "then", "else",
    # conversion and VB runtime functions
    "cstr", "cint", "cdbl", "cbool", "cdate", "cdec", "clng", "csng", "cobj", "cbyte", "cchar", "cshort",
    "now", "today", "len", "trim", "ucase", "lcase", "mid", "left", "right", "instr", "replace", "split",
    "val", "format", "isnothing", "isnumeric", "isdate", "chr", "asc", "join", "space", "strreverse", "abs", "int", "fix", "round", "rnd",
    # common types / namespaces
    "system", "string", "datetime", "math", "convert", "integer", "double", "decimal", "boolean", "char",
    "object", "long", "short", "byte", "single", "date", "timespan", "guid", "path", "file", "directory",
    "array", "list", "dictionary", "enumerable", "regex", "text", "io", "linq", "data", "datatable",
    "datarow", "environment", "humanizer", "stringcomparison", "stringsplitoptions", "culture",
    "cultureinfo", "globalization", "encoding", "keys", "by", "openqa", "selenium", "ienumerable",
}

# Microsoft.VisualBasic constants are not imported in Wizlink scenarios: the compiler reports them undeclared.
VB_CONSTANTS = {"vbcrlf": "Environment.NewLine", "vbnewline": "Environment.NewLine", "vblf": "ChrW(10)",
                "vbcr": "ChrW(13)", "vbtab": "ChrW(9)"}
# Names a VB expression declares itself: lambda parameters and LINQ range variables.
LAMBDA_PARAMS = re.compile(r"(?i)\b(?:Function|Sub)\s*\(([^()]*)\)")
RANGE_VARS = re.compile(r"(?i)\b(?:From|Let|Aggregate|Join)\s+([A-Za-z_]\w*)")

STRING_LIT = re.compile(r'"(?:[^"]|"")*"')
IDENT = re.compile(r"(?<![\w.#])([A-Za-z_]\w*)")


def expression_identifiers(expr: str) -> list[tuple[str, bool]]:
    """Return (identifier, is_followed_by_member_or_call) pairs from a VB expression (without brackets)."""
    stripped = STRING_LIT.sub('""', expr)
    out = []
    for m in IDENT.finditer(stripped):
        rest = stripped[m.end():].lstrip()
        out.append((m.group(1), rest[:1] in (".", "(")))
    return out


def _expression(value: str) -> str | None:
    if value.startswith("[") and value.endswith("]") and not value.startswith("[["):
        return value[1:-1]
    return None


def _scope_names(flow: Flow, extra: set[str]) -> set[str]:
    names = set(flow.variable_names()) | extra
    # Variables / arguments declared inside containers (Sequence, ForEach, ...) of raw XAML.
    for n in flow.nodes.values():
        if n.activity is not None:
            for el in n.activity.iter():
                if not isinstance(el.tag, str):
                    continue
                if _local(el.tag) in ("Variable", "DelegateInArgument", "DelegateOutArgument") and el.get("Name"):
                    names.add(el.get("Name"))
    return {x.lower() for x in names}


def local_names(expr: str) -> set[str]:
    """Lambda parameters and LINQ range variables declared inside the expression itself."""
    stripped = STRING_LIT.sub('""', expr)
    names = set()
    for m in LAMBDA_PARAMS.finditer(stripped):
        for param in m.group(1).split(","):
            words = [w for w in param.split() if w.lower() not in ("byval", "byref")]
            if words:
                names.add(words[0].lower())
    names.update(m.group(1).lower() for m in RANGE_VARS.finditer(stripped))
    return names


def _check_expr(where: str, expr: str, scope: set[str], errors: list, warnings: list) -> None:
    local = local_names(expr)
    for ident, member_or_call in expression_identifiers(expr):
        low = ident.lower()
        if low in VB_CONSTANTS and low not in scope:
            errors.append(f"{where}: '{ident}' is not available in Wizlink expressions "
                          f"(Microsoft.VisualBasic is not imported); use {VB_CONSTANTS[low]}.")
            continue
        if low in scope or low in VB_KNOWN or low in local:
            continue
        if member_or_call:
            warnings.append(f"{where}: '{ident}' in [{expr}] is not a declared variable (fine if it is a type or function).")
        else:
            errors.append(f"{where}: variable '{ident}' used in [{expr}] is not declared. Use add_variable.")


def scenario_parameters(sc: Scenario) -> set[str]:
    names = set()
    if sc.data is not None:
        for el in sc.data.iter():
            if isinstance(el.tag, str) and _local(el.tag) == "Name" and el.getparent() is not None:
                parent = el.getparent()
                if parent.getparent() is not None and _local(parent.getparent().tag) == "Parameters":
                    if el.text:
                        names.add(el.text)
    return names


APP_DEFINERS = {"RunApplication", "FindWindow"}


def uses_app(entry: dict) -> bool:
    """Desktop automation activities (GuiControl is an AppControl) act on an application by AppName."""
    if entry["name"] in APP_DEFINERS:
        return False
    return any(p["name"] == "GuiControl" and str(p.get("complex", "")).endswith("AppControl")
               for p in entry["properties"]) and any(p["name"] == "AppName" for p in entry["properties"])


def extra_required(entry: dict) -> set[str]:
    """Arguments Wizlink requires at run time although the assembly metadata does not mark them."""
    if uses_app(entry) or entry["name"] in APP_DEFINERS | {"WindowActivity"}:
        return {"AppName"}
    return RUNTIME_REQUIRED.get(entry["name"], set())


# Checked by the activity at run time ("Value for a required activity argument ... was not supplied").
RUNTIME_REQUIRED = {
    "GetTextFromPdf": {"Text"},
    "ExcelSetRangeActivity": {"WorksheetName"},
    "ExcelGetRangeActivity": {"WorksheetName"},
}


def _literal(value: str) -> str:
    return value.strip().strip('"')


def app_definitions(flow: Flow) -> set[str]:
    """Application names registered by RunApplication / FindWindow steps (literal values only)."""
    names = set()
    for n in flow.nodes.values():
        if n.activity is not None and _local(n.activity.tag) in APP_DEFINERS:
            app = n.activity.get("AppName")
            if app:
                expr = _expression(app)
                names.add(_literal(expr) if expr is not None else _literal(app))
    return names


def validate_flow(flow_name: str, flow: Flow, extra_scope: set[str],
                  all_apps: set[str] = frozenset()) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    scope = _scope_names(flow, extra_scope)

    if flow.nodes and not flow.start:
        errors.append(f"[{flow_name}] the flowchart has nodes but no start node (use set_start).")
    if flow.start and flow.start not in flow.nodes:
        errors.append(f"[{flow_name}] start node '{flow.start}' does not exist.")

    reachable, stack = set(), [flow.start] if flow.start else []
    while stack:
        cur = stack.pop()
        if cur in reachable or cur not in flow.nodes:
            continue
        reachable.add(cur)
        stack.extend(t for _, t in flow.nodes[cur].links())

    for nid, n in flow.nodes.items():
        where = f"[{flow_name}] {nid} ({n.display_name()})"
        for branch, t in n.links():
            if t not in flow.nodes:
                errors.append(f"{where}: {branch} link points to missing node '{t}'.")
        if nid not in reachable:
            warnings.append(f"{where}: not reachable from the start node, it will never run.")

        if n.kind == "decision":
            if n.condition is None and n.condition_elem is None:
                errors.append(f"{where}: decision has no condition.")
            elif n.condition is not None:
                expr = _expression(n.condition)
                if expr is None:
                    if n.condition not in ("True", "False"):
                        errors.append(f"{where}: condition '{n.condition}' must be a VB expression in brackets, e.g. [x > 5].")
                else:
                    _check_expr(where, expr, scope, errors, warnings)
            if not n.true and not n.false:
                warnings.append(f"{where}: decision has neither a True nor a False branch.")
            continue

        if n.activity is None:
            errors.append(f"{where}: step has no activity.")
            continue
        el = n.activity
        ns = _ns(el.tag)
        clr = parse_clr_namespace(ns)
        if ns == NS_WF:
            entry = None  # built-in WF activity (Assign, Sequence, ...): only expressions are checked
        elif clr:
            entry = catalog.find_by_xml(clr[0], _local(el.tag))
            if entry is None and clr[1] in ("WorkflowActivities", "ActivityDesigners"):
                errors.append(f"{where}: unknown Wizlink activity {clr[0]}.{_local(el.tag)}.")
        else:
            entry = None

        if entry:
            props = {p["name"]: p for p in entry["properties"]}
            for attr, value in el.attrib.items():
                if attr.startswith("{"):
                    continue
                p = props.get(attr)
                if p is None:
                    errors.append(f"{where}: {entry['name']} has no property '{attr}'.")
                    continue
                if p.get("enum") and value not in p["enum"] and value != "{x:Null}":
                    errors.append(f"{where}: {attr}='{value}' is invalid. Allowed: {', '.join(p['enum'])}.")
            for p in entry["properties"]:
                required = (p.get("required") and p["direction"] != "property") or p["name"] in extra_required(entry)
                value = el.get(p["name"])
                if required and (value in (None, "", "{x:Null}")) and el.find(f"{el.tag}.{p['name']}") is None:
                    errors.append(f"{where}: required property '{p['name']}' is not set.")
            if uses_app(entry):
                gui = el.find(f"{el.tag}.GuiControl")
                if gui is None or len(gui) == 0:
                    errors.append(f"{where}: no GUI control is set (use add_ui_activity to target an element).")
            app = el.get("AppName")
            if uses_app(entry) and app and _expression(app) is None and _literal(app) not in all_apps:
                warnings.append(
                    f"{where}: no RunApplication/FindWindow step defines application '{_literal(app)}' "
                    "(App* activities act on an application registered under that name)."
                )

        for sub in el.iter():
            if not isinstance(sub.tag, str):
                continue
            for attr, value in sub.attrib.items():
                if attr.startswith("{") or not isinstance(value, str):
                    continue
                expr = _expression(value)
                if expr is not None:
                    _check_expr(f"{where} {attr}", expr, scope, errors, warnings)
            if sub is not el and sub.text and _local(sub.tag).startswith(("InArgument", "OutArgument")):
                expr = _expression(sub.text.strip())
                if expr is not None:
                    _check_expr(where, expr, scope, errors, warnings)
    return errors, warnings


def validate(sc: Scenario) -> dict:
    params = scenario_parameters(sc)
    errors: list[str] = []
    warnings: list[str] = []
    apps: set[str] = set()
    for flow in sc.flows.values():
        apps |= app_definitions(flow)
    for name, flow in sc.flows.items():
        e, w = validate_flow(name, flow, params, apps)
        errors += e
        warnings += w
    if not sc.flow("main").nodes:
        warnings.append("[main] the main flowchart is empty.")
    return {"ok": not errors, "errors": errors, "warnings": warnings}
