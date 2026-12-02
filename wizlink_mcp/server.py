"""MCP server that lets an agent build Wizlink Designer scenarios (.wlns)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

from . import catalog, runner, uia
from .scenario import (
    Flow, Node, Scenario, ScenarioError, _local, apply_properties, build_activity, catalog_entry_for,
)
from .validate import app_definitions, uses_app, validate

INSTRUCTIONS = """\
Builds Wizlink Designer RPA scenarios (.wlns files) without the Designer GUI.

Workflow:
1. create_scenario(path), or describe_scenario(path) on an existing file.
2. Declare variables with add_variable before using them in expressions.
3. Add steps: add_activity (any catalog activity), add_ui_activity (click/type into a desktop app element,
   find it first with list_windows + inspect_window), add_decision (if/else), add_raw_step (hand-written XAML).
   Pass `after` (a node id) to chain steps; on a decision also pass branch='true' or 'false'.
4. validate_scenario, then run_scenario to execute it with the Designer CLI and read the log.

Values: expressions are VB.NET in square brackets, e.g. "[counter + 1]" or "[\\"Hello \\" + name]";
anything else is a literal. Out-arguments take a variable name. Find activities with list_activities
and their properties with get_activity_schema.
The .wlns file must not be open in Wizlink Designer while editing it here.
"""

mcp = MCPServer("wizlink", instructions=INSTRUCTIONS, version="0.1.0")

Branch = Literal["true", "false"] | None
FlowName = Literal["main", "pre", "post", "alt"]


def _err(e: Exception) -> str:
    return f"ERROR: {e}"


def _node_summary(n: Node) -> dict:
    d: dict[str, Any] = {"id": n.id, "kind": n.kind, "name": n.display_name()}
    if n.kind == "decision":
        d["condition"] = n.condition if n.condition is not None else "(element)"
        d["true"] = n.true
        d["false"] = n.false
    else:
        if n.activity is not None:
            entry = catalog_entry_for(n.activity)
            d["activity"] = f"{entry['namespace']}.{entry['name']}" if entry else _local(n.activity.tag)
            skip = {"DisplayName", "UniqueId", "IsToBeRunned", "StopIfFailed", "LogThisActivity",
                    "ExcludeFromTransactionCheck", "BreakpointActive", "Fullscreen", "ShowCursor",
                    "WindowScreenshots"}
            props = {k: v for k, v in n.activity.attrib.items()
                     if not k.startswith("{") and k not in skip and v != "{x:Null}"}
            if props:
                d["properties"] = props
            gui = [c for c in n.activity if _local(c.tag).endswith(".GuiControl")]
            if gui and len(gui[0]):
                ctrl = gui[0][0]
                d["control"] = {k: ctrl.get(k) for k in ("Name", "AutomationId", "ClassName") if ctrl.get(k)}
        d["next"] = n.next
    return d


def _describe(sc: Scenario, flow_name: str) -> dict:
    f = sc.flow(flow_name)
    return {
        "path": str(sc.path),
        "flow": flow_name,
        "flows": list(sc.flows),
        "start": f.start,
        "variables": f.variable_info(),
        "nodes": [_node_summary(n) for n in f.nodes.values()],
        "namespace_prefixes": {k: v for k, v in f.nsmap.items() if k},
    }


def _mutate(path: str, flow_name: str, fn) -> str:
    try:
        sc = Scenario.load(path)
        result = fn(sc.flow(flow_name))
        sc.save()
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    except (ScenarioError, catalog.CatalogError, FileNotFoundError) as e:
        return _err(e)


# ---------------- catalog ----------------
@mcp.tool()
def list_activities(query: str | None = None, namespace: str | None = None, limit: int = 60) -> str:
    """Search the Wizlink activity catalog (~170 activities). `query` matches name/namespace/description,
    `namespace` filters e.g. 'Office', 'Web', 'Automation', 'Email', 'Files'."""
    try:
        acts = catalog.search(query, namespace)
    except catalog.CatalogError as e:
        return _err(e)
    lines = [f"{catalog.full_name(a)}" + (f"  ({a['display_name']})" if a.get("display_name") else "")
             for a in acts[:limit]]
    more = f"\n... {len(acts) - limit} more, refine the query" if len(acts) > limit else ""
    return f"{len(acts)} activities (Wizlink {catalog.wizlink_version()}):\n" + "\n".join(lines) + more


@mcp.tool()
def get_activity_schema(activity: str, include_hidden: bool = False) -> str:
    """Properties of an activity: name, direction (in/out/inout/property), value type, enum values,
    required flag and description. Hidden bookkeeping properties are filled in automatically."""
    try:
        entry = catalog.find(activity)
    except catalog.CatalogError as e:
        return _err(e)
    props = [p for p in entry["properties"] if include_hidden or not p.get("hidden")]
    return json.dumps({**{k: v for k, v in entry.items() if k != "properties"}, "properties": props},
                      ensure_ascii=False, indent=1)


# ---------------- scenario ----------------
@mcp.tool()
def create_scenario(path: str, overwrite: bool = False) -> str:
    """Create a new, empty Wizlink scenario (.wlns) at `path`."""
    p = Path(path)
    if p.suffix.lower() != ".wlns":
        return _err("The path must end with .wlns")
    if p.exists() and not overwrite:
        return _err(f"{p} already exists (pass overwrite=true to replace it).")
    try:
        sc = Scenario.create(p)
        sc.save()
    except ScenarioError as e:
        return _err(e)
    return f"Created {p.resolve()}"


@mcp.tool()
def describe_scenario(path: str, flow: FlowName = "main") -> str:
    """Show a flowchart: start node, variables and every node with its links and properties.
    Flows: main, pre, post, alt (alternative scenario that runs when a step fails)."""
    try:
        return json.dumps(_describe(Scenario.load(path), flow), ensure_ascii=False, indent=1)
    except ScenarioError as e:
        return _err(e)


@mcp.tool()
def add_variable(path: str, name: str, type: str, default: str | None = None, flow: FlowName = "main") -> str:
    """Declare a flowchart variable. Types: String, Boolean, Int32, Int64, Double, Decimal, Object, DateTime,
    TimeSpan, DataTable, DataRow, List<T>, Dictionary<K, V>, T[]. `default` is a literal or [VB expression]."""
    def fn(f: Flow):
        f.add_variable(name, type, default)
        return f"Variable {name} ({type}) added."
    return _mutate(path, flow, fn)


@mcp.tool()
def remove_variable(path: str, name: str, flow: FlowName = "main") -> str:
    """Remove a flowchart variable."""
    def fn(f: Flow):
        f.remove_variable(name)
        return f"Variable {name} removed."
    return _mutate(path, flow, fn)


@mcp.tool()
def add_activity(path: str, activity: str, properties: dict[str, Any] | None = None,
                 display_name: str | None = None, after: str | None = None, branch: Branch = None,
                 flow: FlowName = "main") -> str:
    """Add a step with any catalog activity. `properties` maps property names to values
    (see get_activity_schema). Linked after node `after`; if `after` already had a successor,
    the new step is inserted in between. Without `after`, the first node becomes the start node.
    Returns the new node id."""
    def fn(f: Flow):
        el = build_activity(f, activity, properties, display_name)
        node = Node(id=f.new_id(), kind="step", activity=el)
        how = f.insert_node(node, after, branch)
        return f"Added {node.id}: {activity} ({how})."
    return _mutate(path, flow, fn)


@mcp.tool()
def add_ui_activity(path: str, activity: str, window: str, automation_id: str | None = None,
                    name: str | None = None, control_type: str | None = None, class_name: str | None = None,
                    properties: dict[str, Any] | None = None, display_name: str | None = None,
                    app_name: str | None = None, attach: bool = True,
                    after: str | None = None, branch: Branch = None, flow: FlowName = "main") -> str:
    """Add a desktop-automation step (e.g. AppClick, SetText, GetText, GetValue) targeting an element of a
    running application. The application must be open: the element is located live via UI Automation
    (use list_windows and inspect_window to find window / automation_id / name / control_type) and saved
    as a Wizlink selector.
    Wizlink App* activities act on an application registered under `app_name` (default: the window title)
    by a RunApplication or FindWindow step. With attach=true, a FindWindow step for this window is inserted
    first when the flow has none for that app_name. If the scenario should start the application itself,
    add RunApplication (AppName, AppPath) before and pass the same app_name."""
    def fn(f: Flow):
        entry = catalog.find(activity)
        if not uses_app(entry):
            raise ScenarioError(f"{activity} does not target a desktop control (no GuiControl: AppControl).")
        win, el = uia.find_element(window, automation_id, name, control_type, class_name)
        app = app_name or win.Name
        notes = []
        same_title = [w for w in uia.list_windows() if w["name"] == win.Name]
        if len(same_title) > 1:
            notes.append(f"WARNING: {len(same_title)} windows titled '{win.Name}' are open; Wizlink's FindWindow "
                         "fails at run time when the window is ambiguous, keep only one open")
        nonlocal after, branch
        if attach and app not in app_definitions(f):
            fw = build_activity(f, "WorkflowActivities.FindWindow",
                                {"AppName": app, "WindowName": win.Name, "MatchMode": "Equals (Match Case)"},
                                f"Find window {win.Name}")
            # The window's own selector disambiguates windows sharing a title (e.g. UWP frame + core window).
            win_prop = fw.makeelement(f"{fw.tag}.GuiControl")
            win_prop.append(f.parse_fragment(uia.app_control_xaml(f, win, win)))
            fw.append(win_prop)
            fw_node = Node(id=f.new_id(), kind="step", activity=fw)
            notes.append(f"added {fw_node.id}: FindWindow '{win.Name}' as app '{app}' "
                         f"({f.insert_node(fw_node, after, branch)})")
            after, branch = fw_node.id, None
        act = build_activity(f, activity, {"AppName": app, **(properties or {})}, display_name or el.Name or None)
        ctrl = f.parse_fragment(uia.app_control_xaml(f, win, el))
        prop = act.makeelement(f"{act.tag}.GuiControl")
        prop.append(ctrl)
        act.append(prop)
        node = Node(id=f.new_id(), kind="step", activity=act)
        how = f.insert_node(node, after, branch)
        notes.append(f"added {node.id}: {activity} on '{el.Name or el.AutomationId}' in '{win.Name}' ({how})")
        return "; ".join(notes) + "."
    return _mutate(path, flow, fn)


@mcp.tool()
def add_decision(path: str, condition: str, display_name: str = "Flow Decision", after: str | None = None,
                 branch: Branch = None, true_label: str | None = None, false_label: str | None = None,
                 flow: FlowName = "main") -> str:
    """Add an if/else node. `condition` is a VB expression in brackets, e.g. "[count > 3]".
    Connect its branches with add_activity(after=<id>, branch='true'|'false') or connect."""
    def fn(f: Flow):
        cond = condition if condition.startswith("[") or condition in ("True", "False") else f"[{condition}]"
        attrs = {"DisplayName": display_name}
        if true_label:
            attrs["TrueLabel"] = true_label
        if false_label:
            attrs["FalseLabel"] = false_label
        node = Node(id=f.new_id(), kind="decision", condition=cond, attrs=attrs)
        how = f.insert_node(node, after, branch)
        return f"Added decision {node.id} {cond} ({how})."
    return _mutate(path, flow, fn)


@mcp.tool()
def add_raw_step(path: str, xaml: str, after: str | None = None, branch: Branch = None,
                 flow: FlowName = "main") -> str:
    """Add a step from a hand-written XAML activity element (escape hatch for built-in WF activities such as
    Sequence, Assign, ForEach, While, or nested structures). Use the prefixes listed in describe_scenario's
    namespace_prefixes; the default namespace is WF activities, e.g.
    <Assign><Assign.To><OutArgument x:TypeArguments="x:Int32">[i]</OutArgument></Assign.To>
    <Assign.Value><InArgument x:TypeArguments="x:Int32">[i + 1]</InArgument></Assign.Value></Assign>"""
    def fn(f: Flow):
        el = f.parse_fragment(xaml)
        node = Node(id=f.new_id(), kind="step", activity=el)
        how = f.insert_node(node, after, branch)
        return f"Added {node.id}: {_local(el.tag)} ({how})."
    return _mutate(path, flow, fn)


@mcp.tool()
def update_activity(path: str, node: str, properties: dict[str, Any] | None = None,
                    display_name: str | None = None, condition: str | None = None,
                    flow: FlowName = "main") -> str:
    """Change properties of a step (a value of null removes the property) or the condition of a decision."""
    def fn(f: Flow):
        n = f.node(node)
        if n.kind == "decision":
            if condition:
                n.condition = condition if condition.startswith("[") else f"[{condition}]"
                n.condition_elem = None
            if display_name:
                n.attrs["DisplayName"] = display_name
            return f"Updated decision {node}."
        entry = catalog_entry_for(n.activity)
        if properties:
            if entry is None:
                raise ScenarioError("This step is not a catalog activity; replace it with add_raw_step.")
            apply_properties(n.activity, entry, properties)
        if display_name:
            n.activity.set("DisplayName", display_name)
        return f"Updated {node}."
    return _mutate(path, flow, fn)


@mcp.tool()
def connect(path: str, from_node: str, to_node: str | None, branch: Branch = None,
            flow: FlowName = "main") -> str:
    """Set (or with to_node=null, clear) a link: step -> next, or decision branch 'true'/'false' -> node.
    Loops are allowed (link back to an earlier node)."""
    def fn(f: Flow):
        f.connect(from_node, to_node, branch)
        return f"{from_node}{' (' + branch + ')' if branch else ''} -> {to_node}"
    return _mutate(path, flow, fn)


@mcp.tool()
def set_start(path: str, node: str, flow: FlowName = "main") -> str:
    """Make `node` the first node of the flowchart."""
    def fn(f: Flow):
        f.node(node)
        f.start = node
        return f"Start node: {node}"
    return _mutate(path, flow, fn)


@mcp.tool()
def remove_node(path: str, node: str, relink: bool = True, flow: FlowName = "main") -> str:
    """Delete a node. With relink, links into a removed step are redirected to its successor."""
    def fn(f: Flow):
        f.remove_node(node, relink)
        return f"Removed {node}."
    return _mutate(path, flow, fn)


@mcp.tool()
def validate_scenario(path: str) -> str:
    """Static checks: activity types and properties against the catalog, enum values, required properties,
    GUI controls, undeclared variables in VB expressions, start node and unreachable or dangling links."""
    try:
        return json.dumps(validate(Scenario.load(path)), ensure_ascii=False, indent=1)
    except ScenarioError as e:
        return _err(e)


@mcp.tool()
def run_scenario(path: str, timeout_s: int = 300) -> str:
    """Run the scenario once through the Wizlink Designer CLI (scenario -p <file> -o) and return the exit
    code and the Designer log lines written during the run. The scenario really executes: it clicks and
    types in real applications. Validate first."""
    try:
        return json.dumps(runner.run_scenario(path, timeout_s), ensure_ascii=False, indent=1)
    except FileNotFoundError as e:
        return _err(e)


# ---------------- UI inspection ----------------
@mcp.tool()
def list_windows() -> str:
    """List top-level windows of running applications (name, class, process path)."""
    return json.dumps(uia.list_windows(), ensure_ascii=False, indent=1)


@mcp.tool()
def inspect_window(window: str, max_depth: int = 8, max_nodes: int = 400, filter_text: str | None = None) -> str:
    """Show the UI Automation tree of a window (control type, name, automation id, class) to pick elements
    for add_ui_activity. `window` matches the title exactly, by substring or by regex."""
    try:
        return uia.inspect_window(window, max_depth, max_nodes, filter_text)
    except ScenarioError as e:
        return _err(e)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
