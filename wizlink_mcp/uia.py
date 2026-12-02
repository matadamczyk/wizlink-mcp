"""Windows UI Automation helpers: inspect running applications and build Wizlink AppControl selectors.

A Wizlink AppControl identifies an element by its UIA properties (AutomationId, Name, ClassName,
ControlTypeId) and by a path from the application window: for every level, the element's index among
siblings of the same control type, the number of such siblings, and the control type id.
"""
from __future__ import annotations

import ctypes
import re
import uuid
from datetime import datetime, timezone
from xml.sax.saxutils import quoteattr

from .scenario import NS_SCG_CORE, NS_SCG_MSCORLIB, NS_SYSTEM, NS_X, Flow, ScenarioError

NS_CGC = "clr-namespace:ConnectaLibrary.GuiControls.Controls;assembly=ConnectaLibrary"
NS_CA = "clr-namespace:ConnectaLibrary.Applications;assembly=ConnectaLibrary"


def _auto():
    try:
        import uiautomation as auto  # imported lazily: it initializes COM
    except ImportError as e:  # pragma: no cover
        raise ScenarioError("The 'uiautomation' package is required for UI inspection.") from e
    return auto


def _process_path(pid: int) -> str | None:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_uint32(len(buf))
        if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        ctypes.windll.kernel32.CloseHandle(h)


def list_windows() -> list[dict]:
    auto = _auto()
    out = []
    for w in auto.GetRootControl().GetChildren():
        if not w.Name:
            continue
        out.append({
            "name": w.Name,
            "class": w.ClassName,
            "process": _process_path(w.ProcessId),
        })
    return out


def find_window(window: str):
    """Find a top-level window by exact name, then by substring / regex."""
    auto = _auto()
    top = [w for w in auto.GetRootControl().GetChildren() if w.Name]
    for w in top:
        if w.Name == window:
            return w
    for w in top:
        if window.lower() in w.Name.lower():
            return w
    try:
        rx = re.compile(window, re.I)
        for w in top:
            if rx.search(w.Name):
                return w
    except re.error:
        pass
    names = ", ".join(sorted({w.Name for w in top})[:40])
    raise ScenarioError(f"No window matching '{window}'. Open windows: {names}")


def _control_type_id(control_type: str | None):
    if not control_type:
        return None
    auto = _auto()
    name = control_type if control_type.endswith("Control") else control_type + "Control"
    ct = getattr(auto.ControlType, name, None)
    if ct is None:
        raise ScenarioError(f"Unknown control type '{control_type}' (e.g. Button, Edit, CheckBox, ComboBox, MenuItem).")
    return ct


def inspect_window(window: str, max_depth: int = 8, max_nodes: int = 400, filter_text: str | None = None) -> str:
    """Return the UI tree of a window as indented text lines."""
    auto = _auto()
    win = find_window(window)
    lines = [f"Window: {win.Name!r} class={win.ClassName} process={_process_path(win.ProcessId)}"]
    count = 0
    ft = (filter_text or "").lower()

    def walk(ctrl, depth):
        nonlocal count
        if depth > max_depth or count >= max_nodes:
            return
        for child in ctrl.GetChildren():
            if count >= max_nodes:
                lines.append("... (truncated, raise max_nodes or use filter_text)")
                return
            desc = f"{child.ControlTypeName[:-7] if child.ControlTypeName.endswith('Control') else child.ControlTypeName}"
            parts = [desc]
            if child.Name:
                parts.append(f"name={child.Name!r}")
            if child.AutomationId:
                parts.append(f"id={child.AutomationId!r}")
            if child.ClassName:
                parts.append(f"class={child.ClassName!r}")
            text = " ".join(parts)
            if not ft or ft in text.lower():
                lines.append("  " * depth + text)
                count += 1
            walk(child, depth + 1)

    walk(win, 0)
    return "\n".join(lines)


def find_element(window: str, automation_id: str | None = None, name: str | None = None,
                 control_type: str | None = None, class_name: str | None = None, max_depth: int = 30):
    if not (automation_id or name):
        raise ScenarioError("Pass automation_id or name to identify the element (see inspect_window).")
    win = find_window(window)
    conds = {"searchDepth": max_depth}
    if automation_id:
        conds["AutomationId"] = automation_id
    if name:
        conds["Name"] = name
    if class_name:
        conds["ClassName"] = class_name
    ct = _control_type_id(control_type)
    if ct is not None:
        conds["ControlType"] = ct
    auto = _auto()
    el = auto.Control(searchFromControl=win, **conds)
    if not el.Exists(3, 0.3):
        raise ScenarioError(f"Element not found in '{win.Name}' with {conds}. Check inspect_window output.")
    return win, el


def _pattern(el, pid) -> bool:
    try:
        return el.GetPattern(pid) is not None
    except Exception:
        return False


def _path_items(win, el) -> list[tuple[int, int, int]]:
    auto = _auto()
    chain = []
    cur = el
    while cur is not None and not auto.ControlsAreSame(cur, win):
        chain.append(cur)
        cur = cur.GetParentControl()
    if cur is None:
        raise ScenarioError("The element is not inside the given window.")
    items = []
    for node in reversed(chain):
        parent = node.GetParentControl()
        same = [s for s in parent.GetChildren() if s.ControlType == node.ControlType]
        idx = next((i for i, s in enumerate(same) if auto.ControlsAreSame(s, node)), 0)
        items.append((idx, len(same), node.ControlType))
    return items


def app_control_xaml(flow: Flow, win, el) -> str:
    """Build a <cgc:AppControl> element (as XAML text with this flow's prefixes) for a live UIA element."""
    auto = _auto()
    px = flow.prefix_for(NS_X) or flow.ensure_ns(NS_X, "x")
    cgc = flow.ensure_ns(NS_CGC, "cgc")
    ca = flow.ensure_ns(NS_CA, "ca")
    scg_list = flow.ensure_ns(NS_SCG_MSCORLIB, "scg")
    scg_set = flow.ensure_ns(NS_SCG_CORE, "scg")
    flow.ensure_ns(NS_SYSTEM, "s")
    null = f"{{{px}:Null}}"

    P = auto.PatternId
    invoke = _pattern(el, P.InvokePattern)
    value = _pattern(el, P.ValuePattern)
    text = _pattern(el, P.TextPattern)
    toggle = _pattern(el, P.TogglePattern)
    sel_item = _pattern(el, P.SelectionItemPattern)
    expand = _pattern(el, P.ExpandCollapsePattern)
    ct = el.ControlType
    C = auto.ControlType
    is_grid = ct in (C.DataGridControl, C.TableControl)

    props = []
    if ct == C.CheckBoxControl:
        props.append("IsCheckbox")
    if ct == C.RadioButtonControl:
        props.append("IsRadio")
    if ct == C.ComboBoxControl:
        props.append("IsComboBox")
    if ct == C.MenuItemControl:
        props.append("IsMenuItem")
    if expand and ct != C.ComboBoxControl:
        props.append("IsExpandCollapse")
    if invoke:
        props.append("IsClickable")
    if is_grid:
        props.append("IsGrid")
    if el.Name:
        props.append("HasName")
    if text:
        props.append("HasText")
    if value:
        props.append("HasValue")

    def b(v: bool) -> str:
        return "True" if v else "False"

    hunted = datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds")
    attrs = {
        "DefaultAction": null, "NewVersionId": null, "ParentMenuItems": null, "Text": null, "Value": null,
        "Values": null, "AcceleratorKey": el.AcceleratorKey or "", "AppControlType": "Automation",
        "AutomationId": el.AutomationId or "", "ClassName": el.ClassName or "", "ControlTypeId": str(ct),
        "Expandable": "False", "HasAppInfo": "True", "HuntedAt": hunted, "Id": str(uuid.uuid4()),
        "IsEnabled": b(el.IsEnabled), "IsExpandCollapsePatternAvailable": b(expand), "IsGlobal": "False",
        "IsGrid": b(is_grid), "IsInvokePatternAvailable": b(invoke), "IsPassword": b(el.IsPassword),
        "IsSelectionItemPatternAvaliable": b(sel_item), "IsTextPatternAvailable": b(text),
        "IsTogglePatternAvailable": b(toggle), "IsValuePatternAvailable": b(value),
        "LocalizedControlType": el.LocalizedControlType or "", "Name": el.Name or "", "Role": "Unknown",
    }
    attr_xml = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items())
    app_path = _process_path(win.ProcessId) or ""
    path_xml = "".join(
        f'<{cgc}:AppControlPathItem AutomationId="{null}" Index="{i}" Role="Unknown" Total="{t}" TypeId="{tid}" />'
        for i, t, tid in _path_items(win, el)
    )
    props_xml = "".join(f"<{cgc}:AppControlPropertyType>{p}</{cgc}:AppControlPropertyType>" for p in props)
    return (
        f"<{cgc}:AppControl {attr_xml}>"
        f"<{cgc}:AppControl.Application>"
        f'<{ca}:GenericApplication Arguments="{null}" WorkingDir="{null}" AppPath={quoteattr(app_path)} '
        f"WindowName={quoteattr(win.Name)} />"
        f"</{cgc}:AppControl.Application>"
        f"<{cgc}:AppControl.Path><{cgc}:AppControlPath><{cgc}:AppControlPath.PathItems>"
        f'<{scg_list}:List {px}:TypeArguments="{cgc}:AppControlPathItem" Capacity="8">{path_xml}</{scg_list}:List>'
        f"</{cgc}:AppControlPath.PathItems></{cgc}:AppControlPath></{cgc}:AppControl.Path>"
        f"<{cgc}:AppControl.PropertiesSet>"
        f'<{scg_set}:HashSet {px}:TypeArguments="{cgc}:AppControlPropertyType">{props_xml}</{scg_set}:HashSet>'
        f"</{cgc}:AppControl.PropertiesSet>"
        f"</{cgc}:AppControl>"
    )
