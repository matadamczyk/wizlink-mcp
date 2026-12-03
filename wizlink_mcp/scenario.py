"""Read, modify and write Wizlink scenarios (.wlns).

A .wlns file is a ZIP archive:
  main_scenario.xaml, pre_scenario.xaml, post_scenario.xaml, alt_scenario.xaml
      Windows Workflow Foundation (WF4) Flowcharts with Wizlink activities.
  scenario_data.xml
      DataContract-serialized metadata (id, parameters, settings, hunted controls).

Each flowchart is parsed into a small graph model (variables, nodes, links, positions).
Activities are kept as lxml elements, so anything we do not model is preserved verbatim.
On save the flowchart is rendered back to XAML: every node at the top level, every link
as <x:Reference>, and a regenerated layout (ViewStateManager) for the Designer.
"""
from __future__ import annotations

import copy
import os
import platform
import re
import tempfile
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from lxml import etree

from . import catalog

NS_X = "http://schemas.microsoft.com/winfx/2006/xaml"
NS_WF = "http://schemas.microsoft.com/netfx/2009/xaml/activities"
NS_SAP = "http://schemas.microsoft.com/netfx/2009/xaml/activities/presentation"
NS_SAP2010 = "http://schemas.microsoft.com/netfx/2010/xaml/activities/presentation"
NS_AV = "http://schemas.microsoft.com/winfx/2006/xaml/presentation"
NS_SADS = "http://schemas.microsoft.com/netfx/2010/xaml/activities/debugger"
NS_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NS_SCG_MSCORLIB = "clr-namespace:System.Collections.Generic;assembly=mscorlib"
NS_SCG_CORE = "clr-namespace:System.Collections.Generic;assembly=System.Core"
NS_SYSTEM = "clr-namespace:System;assembly=mscorlib"
NS_SYSTEM_DATA = "clr-namespace:System.Data;assembly=System.Data"

X_NAME = f"{{{NS_X}}}Name"
X_KEY = f"{{{NS_X}}}Key"
X_TYPEARGS = f"{{{NS_X}}}TypeArguments"
IDREF = f"{{{NS_SAP2010}}}WorkflowViewState.IdRef"

FLOW_FILES = {
    "main": "main_scenario.xaml",
    "pre": "pre_scenario.xaml",
    "post": "post_scenario.xaml",
    "alt": "alt_scenario.xaml",
}
DATA_FILE = "scenario_data.xml"
TEMPLATE_DIR = Path(__file__).parent / "data" / "template"
BOM = b"\xef\xbb\xbf"

STEP_SIZE = (250.0, 60.0)
DECISION_SIZE = (77.0, 87.0)
START_CENTER_X = 300.0
START_BOTTOM = 77.5

# Default values for Wizlink's hidden bookkeeping properties on new activities.
ACTIVITY_DEFAULTS = {
    "IsToBeRunned": "True",
    "StopIfFailed": "True",
    "LogThisActivity": "False",
    "ExcludeFromTransactionCheck": "False",
    "BreakpointActive": "False",
}

# Short type names accepted by add_variable -> XAML type in terms of (namespace uri, preferred prefix, name).
SIMPLE_TYPES = {
    "String": (NS_X, "x", "String"),
    "Boolean": (NS_X, "x", "Boolean"),
    "Int32": (NS_X, "x", "Int32"),
    "Int64": (NS_X, "x", "Int64"),
    "Double": (NS_X, "x", "Double"),
    "Decimal": (NS_X, "x", "Decimal"),
    "Object": (NS_X, "x", "Object"),
    "TimeSpan": (NS_X, "x", "TimeSpan"),
    "Char": (NS_X, "x", "Char"),
    "DateTime": (NS_SYSTEM, "s", "DateTime"),
    "Guid": (NS_SYSTEM, "s", "Guid"),
    "DataTable": (NS_SYSTEM_DATA, "sd", "DataTable"),
    "DataRow": (NS_SYSTEM_DATA, "sd", "DataRow"),
}
TYPE_ALIASES = {
    "string": "String", "str": "String", "bool": "Boolean", "boolean": "Boolean",
    "int": "Int32", "integer": "Int32", "int32": "Int32", "long": "Int64", "int64": "Int64",
    "double": "Double", "float": "Double", "decimal": "Decimal", "object": "Object",
    "datetime": "DateTime", "date": "DateTime", "timespan": "TimeSpan", "char": "Char",
    "guid": "Guid", "datatable": "DataTable", "datarow": "DataRow",
}


class ScenarioError(ValueError):
    pass


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if tag.startswith("{") else tag


def _ns(tag: str) -> str:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else ""


def parse_clr_namespace(uri: str) -> tuple[str, str] | None:
    m = re.match(r"clr-namespace:([^;]+);assembly=(.+)$", uri)
    return (m.group(1), m.group(2)) if m else None


@dataclass
class Node:
    id: str
    kind: str  # "step" | "decision"
    activity: etree._Element | None = None  # step
    next: str | None = None  # step
    condition: str | None = None  # decision, attribute form
    condition_elem: etree._Element | None = None  # decision, element form (preserved)
    attrs: dict = field(default_factory=dict)  # decision attributes (DisplayName, TrueLabel, ...)
    true: str | None = None
    false: str | None = None
    pos: tuple[float, float] | None = None

    @property
    def size(self) -> tuple[float, float]:
        return DECISION_SIZE if self.kind == "decision" else STEP_SIZE

    def links(self) -> list[tuple[str, str]]:
        if self.kind == "step":
            return [("next", self.next)] if self.next else []
        return [(b, t) for b, t in (("true", self.true), ("false", self.false)) if t]

    def display_name(self) -> str:
        if self.kind == "decision":
            return self.attrs.get("DisplayName", "Flow Decision")
        if self.activity is not None:
            return self.activity.get("DisplayName") or _local(self.activity.tag)
        return ""


class Flow:
    """One WF4 Flowchart (main/pre/post/alt scenario)."""

    def __init__(self, root: etree._Element):
        if _local(root.tag) != "Flowchart":
            raise ScenarioError(f"Expected a Flowchart root, got {_local(root.tag)}")
        self.nsmap: dict = dict(root.nsmap)
        self.root_attrs: dict = dict(root.attrib)
        self.preamble: list[etree._Element] = []
        self.extra: list[etree._Element] = []  # unknown Flowchart.* property elements, kept verbatim
        self.variables: list[etree._Element] = []
        self.nodes: dict[str, Node] = {}
        self.start: str | None = None
        self._parse(root)

    # ---------- parsing ----------
    def _parse(self, root: etree._Element) -> None:
        ids: dict[etree._Element, str] = {}
        counter = [0]

        def node_id(el: etree._Element) -> str:
            if el not in ids:
                name = el.get(X_NAME)
                if not name:
                    counter[0] += 1
                    name = f"__Node{counter[0]}"
                ids[el] = name
            return ids[el]

        node_tags = {f"{{{NS_WF}}}FlowStep", f"{{{NS_WF}}}FlowDecision", f"{{{NS_WF}}}FlowSwitch"}
        node_elems = [el for el in root.iter() if el.tag in node_tags]
        for el in node_elems:
            if _local(el.tag) == "FlowSwitch":
                raise ScenarioError("FlowSwitch nodes are not supported yet by wizlink-mcp.")
            node_id(el)

        def target(prop: etree._Element | None) -> str | None:
            if prop is None:
                return None
            for child in prop:
                if child.tag == f"{{{NS_X}}}Reference":
                    return (child.text or child.get("Name") or "").strip() or None
                if child.tag in node_tags:
                    return node_id(child)
                if child.tag == f"{{{NS_X}}}Null":
                    return None
            return None

        positions = self._parse_positions(root)

        for el in node_elems:
            nid = node_id(el)
            kind = _local(el.tag)
            idref = el.get(IDREF)
            pos = positions.get(idref) if idref else None
            if kind == "FlowStep":
                activity = None
                for child in el:
                    ln = _local(child.tag)
                    if ln == "FlowStep.Action":
                        activity = next(iter(child), None)
                    elif "." not in ln and activity is None:
                        activity = child
                self.nodes[nid] = Node(
                    id=nid, kind="step",
                    activity=copy.deepcopy(activity) if activity is not None else None,
                    next=target(el.find(f"{{{NS_WF}}}FlowStep.Next")), pos=pos,
                )
            else:
                attrs = {k: v for k, v in el.attrib.items() if k not in (X_NAME, IDREF) and k != "Condition"}
                cond_prop = el.find(f"{{{NS_WF}}}FlowDecision.Condition")
                self.nodes[nid] = Node(
                    id=nid, kind="decision",
                    condition=el.get("Condition"),
                    condition_elem=copy.deepcopy(cond_prop) if cond_prop is not None else None,
                    attrs=attrs,
                    true=target(el.find(f"{{{NS_WF}}}FlowDecision.True")),
                    false=target(el.find(f"{{{NS_WF}}}FlowDecision.False")),
                    pos=pos,
                )

        for child in root:
            if not isinstance(child.tag, str):
                continue
            ln = _local(child.tag)
            if ln in ("TextExpression.Namespaces", "TextExpression.References"):
                self.preamble.append(copy.deepcopy(child))
            elif ln == "Flowchart.Variables":
                self.variables = [copy.deepcopy(v) for v in child if isinstance(v.tag, str)]
            elif ln == "Flowchart.StartNode":
                self.start = target(child)
            elif ln in ("FlowStep", "FlowDecision", "Reference", "WorkflowViewState.ViewStateManager", "DebugSymbol.Symbol"):
                continue
            elif ln.startswith("Flowchart.") or "." in ln:
                self.extra.append(copy.deepcopy(child))

    @staticmethod
    def _parse_positions(root: etree._Element) -> dict[str, tuple[float, float]]:
        out = {}
        for vsd in root.iter(f"{{{NS_SAP2010}}}ViewStateData"):
            for p in vsd.iter(f"{{{NS_AV}}}Point"):
                if p.get(X_KEY) == "ShapeLocation" and p.text:
                    try:
                        x, y = (float(v) for v in p.text.split(","))
                        out[vsd.get("Id")] = (x, y)
                    except ValueError:
                        pass
        return out

    # ---------- namespaces ----------
    def prefix_for(self, uri: str) -> str | None:
        for p, u in self.nsmap.items():
            if u == uri and p is not None:
                return p
        return None

    def ensure_ns(self, uri: str, preferred: str) -> str:
        existing = self.prefix_for(uri)
        if existing:
            return existing
        prefix, i = preferred, 1
        while prefix in self.nsmap:
            prefix = f"{preferred}{i}"
            i += 1
        self.nsmap[prefix] = uri
        return prefix

    def parse_fragment(self, xml: str) -> etree._Element:
        """Parse a XAML fragment written with this flow's prefixes (see describe())."""
        decls = " ".join(
            (f'xmlns="{u}"' if p is None else f'xmlns:{p}="{u}"') for p, u in self.nsmap.items()
        )
        try:
            wrapper = etree.fromstring(f"<__wrap {decls}>{xml}</__wrap>".encode("utf-8"))
        except etree.XMLSyntaxError as e:
            raise ScenarioError(f"Invalid XAML fragment: {e}") from e
        children = [c for c in wrapper if isinstance(c.tag, str)]
        if len(children) != 1:
            raise ScenarioError("The XAML fragment must contain exactly one root element.")
        return copy.deepcopy(children[0])

    # ---------- variables ----------
    def variable_names(self) -> list[str]:
        return [v.get("Name") for v in self.variables if v.get("Name")]

    def variable_info(self) -> list[dict]:
        return [
            {"name": v.get("Name"), "type": v.get(X_TYPEARGS), "default": v.get("Default")}
            for v in self.variables
        ]

    def xaml_type(self, type_name: str) -> str:
        """Translate 'String', 'List<String>', 'String[]', 'Dictionary<String, Object>' to XAML type syntax."""
        t = type_name.strip()
        if t.endswith("[]"):
            inner = self.xaml_type(t[:-2])
            # XAML intrinsics (x:String, x:Int32...) cannot be array element types: the loader rejects
            # "x:String[]". The same CLR types from the System namespace can.
            px = self.ensure_ns(NS_X, "x")
            if inner.startswith(px + ":") and not inner.endswith("[]"):
                inner = f"{self.ensure_ns(NS_SYSTEM, 's')}:{inner.split(':', 1)[1]}"
            return inner + "[]"
        m = re.match(r"^(List|Dictionary|IEnumerable)\s*<(.+)>$", t)
        if m:
            generic, inner = m.group(1), m.group(2)
            args, depth, cur = [], 0, ""
            for ch in inner:
                if ch == "<":
                    depth += 1
                elif ch == ">":
                    depth -= 1
                if ch == "," and depth == 0:
                    args.append(cur)
                    cur = ""
                else:
                    cur += ch
            args.append(cur)
            p = self.ensure_ns(NS_SCG_MSCORLIB, "scg")
            return f"{p}:{generic}(" + ", ".join(self.xaml_type(a) for a in args) + ")"
        key = TYPE_ALIASES.get(t.lower(), t)
        if key in SIMPLE_TYPES:
            uri, pref, name = SIMPLE_TYPES[key]
            return f"{self.ensure_ns(uri, pref)}:{name}"
        raise ScenarioError(
            f"Unsupported variable type '{type_name}'. Use one of {sorted(SIMPLE_TYPES)}, "
            "List<T>, Dictionary<K, V> or T[]."
        )

    def add_variable(self, name: str, type_name: str, default: str | None = None) -> None:
        if not re.match(r"^[A-Za-z_]\w*$", name):
            raise ScenarioError(f"Invalid variable name '{name}'.")
        if name in self.variable_names():
            raise ScenarioError(f"Variable '{name}' already exists.")
        el = etree.Element(f"{{{NS_WF}}}Variable")
        el.set(X_TYPEARGS, self.xaml_type(type_name))
        if default is not None:
            el.set("Default", str(default))
        el.set("Name", name)
        self.variables.append(el)

    def remove_variable(self, name: str) -> None:
        before = len(self.variables)
        self.variables = [v for v in self.variables if v.get("Name") != name]
        if len(self.variables) == before:
            raise ScenarioError(f"Variable '{name}' does not exist.")

    # ---------- graph editing ----------
    def new_id(self) -> str:
        n = 0
        for nid in self.nodes:
            m = re.match(r"__ReferenceID(\d+)$", nid)
            if m:
                n = max(n, int(m.group(1)) + 1)
        while f"__ReferenceID{n}" in self.nodes:
            n += 1
        return f"__ReferenceID{n}"

    def node(self, nid: str) -> Node:
        if nid not in self.nodes:
            raise ScenarioError(f"Node '{nid}' does not exist. Known nodes: {', '.join(self.nodes) or '(none)'}")
        return self.nodes[nid]

    def _set_link(self, src: Node, branch: str | None, dst: str | None) -> None:
        if src.kind == "step":
            if branch not in (None, "next"):
                raise ScenarioError(f"'{src.id}' is a step; it has no '{branch}' branch.")
            src.next = dst
        else:
            b = (branch or "").lower()
            if b not in ("true", "false"):
                raise ScenarioError(f"'{src.id}' is a decision: pass branch='true' or branch='false'.")
            setattr(src, b, dst)

    def _get_link(self, src: Node, branch: str | None) -> str | None:
        if src.kind == "step":
            return src.next
        return getattr(src, (branch or "").lower(), None)

    def insert_node(self, node: Node, after: str | None, branch: str | None) -> str:
        """Add a node; link it after `after` (inserting into an existing link), or make it the start."""
        self.nodes[node.id] = node
        if after:
            src = self.node(after)
            old = self._get_link(src, branch) if (src.kind == "step" or branch) else None
            self._set_link(src, branch, node.id)
            if old and old != node.id:
                if node.kind == "step":
                    node.next = old
                else:
                    node.true = node.true or old
            return f"linked after {after}" + (f" ({branch})" if src.kind == "decision" else "")
        if self.start is None:
            self.start = node.id
            return "set as start node"
        return "added unconnected (pass `after` or use connect to link it)"

    def connect(self, src: str, dst: str | None, branch: str | None = None) -> None:
        if dst is not None:
            self.node(dst)
        self._set_link(self.node(src), branch, dst)

    def remove_node(self, nid: str, relink: bool = True) -> None:
        n = self.node(nid)
        successor = n.next if n.kind == "step" else None
        for other in self.nodes.values():
            if other.kind == "step" and other.next == nid:
                other.next = successor if relink else None
            if other.kind == "decision":
                if other.true == nid:
                    other.true = successor if relink else None
                if other.false == nid:
                    other.false = successor if relink else None
        if self.start == nid:
            self.start = successor
        del self.nodes[nid]

    # ---------- layout ----------
    def _layout(self) -> dict[str, tuple[float, float]]:
        pos = {nid: n.pos for nid, n in self.nodes.items() if n.pos}
        rects = {nid: (p[0], p[1], *self.nodes[nid].size) for nid, p in pos.items()}

        def overlaps(x, y, w, h):
            for rx, ry, rw, rh in rects.values():
                if x < rx + rw + 20 and rx < x + w + 20 and y < ry + rh + 20 and ry < y + h + 20:
                    return True
            return False

        parents: dict[str, tuple[str, str]] = {}
        for nid, n in self.nodes.items():
            for branch, t in n.links():
                parents.setdefault(t, (nid, branch))

        order, seen = [], set()
        queue = [self.start] if self.start else []
        while queue:
            cur = queue.pop(0)
            if cur in seen or cur not in self.nodes:
                continue
            seen.add(cur)
            order.append(cur)
            queue.extend(t for _, t in self.nodes[cur].links())
        order += [nid for nid in self.nodes if nid not in seen]

        for nid in order:
            if nid in pos:
                continue
            n = self.nodes[nid]
            w, h = n.size
            parent = parents.get(nid)
            if parent and parent[0] in pos:
                pn = self.nodes[parent[0]]
                px, py = pos[parent[0]]
                pw, ph = pn.size
                cx = px + pw / 2
                if parent[1] == "true":
                    cx -= 190
                elif parent[1] == "false":
                    cx += 190
                y = py + ph + 50
            elif nid == self.start:
                cx, y = START_CENTER_X, START_BOTTOM + 30
            else:
                cx = START_CENTER_X + 400
                y = max([r[1] + r[3] for r in rects.values()], default=START_BOTTOM) + 50
            x = max(5.0, cx - w / 2)
            while overlaps(x, y, w, h):
                y += 70
            pos[nid] = (x, y)
            rects[nid] = (x, y, w, h)
            n.pos = (x, y)
        return pos

    # ---------- rendering ----------
    def render(self) -> bytes:
        for uri, pref in ((NS_X, "x"), (NS_SAP, "sap"), (NS_SAP2010, "sap2010"), (NS_AV, "av"),
                          (NS_MC, "mc"), (NS_SCG_MSCORLIB, "scg")):
            self.ensure_ns(uri, pref)
        px = self.prefix_for(NS_X)

        root = etree.Element(f"{{{NS_WF}}}Flowchart", nsmap=self.nsmap)
        for k, v in self.root_attrs.items():
            root.set(k, v)
        mc_ignorable = f"{{{NS_MC}}}Ignorable"
        ignorable = [self.prefix_for(u) for u in (NS_SAP, NS_SAP2010, NS_SADS) if self.prefix_for(u)]
        root.set(mc_ignorable, " ".join(ignorable))
        root.set(IDREF, "Flowchart_1")

        for el in self.preamble:
            root.append(copy.deepcopy(el))
        if self.variables:
            vars_el = etree.SubElement(root, f"{{{NS_WF}}}Flowchart.Variables")
            for v in self.variables:
                vars_el.append(copy.deepcopy(v))
        for el in self.extra:
            root.append(copy.deepcopy(el))

        def ref(parent: etree._Element, prop: str, target: str | None) -> None:
            if not target:
                return
            p = etree.SubElement(parent, prop)
            r = etree.SubElement(p, f"{{{NS_X}}}Reference")
            r.text = target

        start = etree.SubElement(root, f"{{{NS_WF}}}Flowchart.StartNode")
        if self.start:
            etree.SubElement(start, f"{{{NS_X}}}Reference").text = self.start
        else:
            etree.SubElement(start, f"{{{NS_X}}}Null")

        positions = self._layout()
        idrefs: dict[str, str] = {}
        step_n = dec_n = 0
        for nid, n in self.nodes.items():
            if n.kind == "step":
                step_n += 1
                idrefs[nid] = f"FlowStep_{step_n}"
                el = etree.SubElement(root, f"{{{NS_WF}}}FlowStep")
                el.set(X_NAME, nid)
                el.set(IDREF, idrefs[nid])
                if n.activity is not None:
                    el.append(copy.deepcopy(n.activity))
                ref(el, f"{{{NS_WF}}}FlowStep.Next", n.next)
            else:
                dec_n += 1
                idrefs[nid] = f"FlowDecision_{dec_n}"
                el = etree.SubElement(root, f"{{{NS_WF}}}FlowDecision")
                el.set(X_NAME, nid)
                if n.condition is not None:
                    el.set("Condition", n.condition)
                for k, v in n.attrs.items():
                    el.set(k, v)
                el.set(IDREF, idrefs[nid])
                if n.condition_elem is not None:
                    el.append(copy.deepcopy(n.condition_elem))
                ref(el, f"{{{NS_WF}}}FlowDecision.True", n.true)
                ref(el, f"{{{NS_WF}}}FlowDecision.False", n.false)

        # Layout for the Designer. Connector routes are left out; the Designer draws them itself.
        vsm_prop = etree.SubElement(root, f"{{{NS_SAP2010}}}WorkflowViewState.ViewStateManager")
        vsm = etree.SubElement(vsm_prop, f"{{{NS_SAP2010}}}ViewStateManager")

        def view_state(id_: str, items: list[tuple[str, str, str, str]], hint: str | None = None) -> None:
            vsd = etree.SubElement(vsm, f"{{{NS_SAP2010}}}ViewStateData", Id=id_)
            if hint:
                vsd.set(f"{{{NS_SAP}}}VirtualizedContainerService.HintSize", hint)
            vs = etree.SubElement(vsd, f"{{{NS_SAP}}}WorkflowViewStateService.ViewState")
            d = etree.SubElement(vs, f"{{{NS_SCG_MSCORLIB}}}Dictionary")
            d.set(X_TYPEARGS, f"{px}:String, {px}:Object")
            for tag_ns, tag, key, text in items:
                e = etree.SubElement(d, f"{{{tag_ns}}}{tag}")
                e.set(X_KEY, key)
                e.text = text

        max_x = max_y = 0.0
        for nid, n in self.nodes.items():
            x, y = positions[nid]
            w, h = n.size
            max_x, max_y = max(max_x, x + w), max(max_y, y + h)
            view_state(idrefs[nid], [
                (NS_AV, "Point", "ShapeLocation", f"{x:g},{y:g}"),
                (NS_AV, "Size", "ShapeSize", f"{w:g},{h:g}"),
            ])
        view_state("Flowchart_1", [
            (NS_X, "Boolean", "IsExpanded", "False"),
            (NS_AV, "Point", "ShapeLocation", "270,2.5"),
            (NS_AV, "Size", "ShapeSize", "60,75"),
        ], hint=f"{max(614, max_x + 60):g},{max(636, max_y + 80):g}")

        etree.cleanup_namespaces(root, top_nsmap=self.nsmap, keep_ns_prefixes=list(k for k in self.nsmap if k))
        return BOM + etree.tostring(root, encoding="utf-8", pretty_print=True)


def _load_xml(data: bytes) -> etree._Element:
    if data.startswith(BOM):
        data = data[len(BOM):]
    parser = etree.XMLParser(remove_blank_text=True)
    return etree.fromstring(data, parser)


class Scenario:
    def __init__(self, path: Path, files: dict[str, bytes], order: list[str]):
        self.path = path
        self.files = files
        self.order = order
        self.flows: dict[str, Flow] = {}
        for key, fname in FLOW_FILES.items():
            if fname in files:
                self.flows[key] = Flow(_load_xml(files[fname]))
        if "main" not in self.flows:
            raise ScenarioError(f"{path} has no {FLOW_FILES['main']}; is it a Wizlink scenario?")
        self.data = _load_xml(files[DATA_FILE]) if DATA_FILE in files else None

    @classmethod
    def load(cls, path: str | os.PathLike) -> "Scenario":
        p = Path(path)
        if not p.exists():
            raise ScenarioError(f"{p} does not exist. Use create_scenario first.")
        try:
            with zipfile.ZipFile(p) as z:
                order = z.namelist()
                files = {n: z.read(n) for n in order}
        except zipfile.BadZipFile as e:
            raise ScenarioError(f"{p} is not a Wizlink scenario (.wlns is a ZIP archive).") from e
        except PermissionError as e:
            raise ScenarioError(f"{p} is locked. Close the scenario in Wizlink Designer and retry.") from e
        return cls(p, files, order)

    @classmethod
    def create(cls, path: str | os.PathLike) -> "Scenario":
        p = Path(path)
        files: dict[str, bytes] = {}
        for key in ("pre", "post", "alt"):
            files[FLOW_FILES[key]] = (TEMPLATE_DIR / FLOW_FILES[key]).read_bytes()
        main = _load_xml(files[FLOW_FILES["pre"]])
        main.set("DisplayName", "Main Scenario Flowchart")
        files[FLOW_FILES["main"]] = BOM + etree.tostring(main, encoding="utf-8")
        files[DATA_FILE] = _new_scenario_data().encode("utf-8")
        order = [FLOW_FILES["alt"], FLOW_FILES["main"], FLOW_FILES["post"], FLOW_FILES["pre"], DATA_FILE]
        return cls(p, files, order)

    def flow(self, name: str = "main") -> Flow:
        if name not in self.flows:
            raise ScenarioError(f"Unknown flow '{name}'. Available: {', '.join(self.flows)}")
        return self.flows[name]

    def save(self, path: str | os.PathLike | None = None) -> Path:
        target = Path(path) if path else self.path
        for key, flow in self.flows.items():
            self.files[FLOW_FILES[key]] = flow.render()
        if self.data is not None:
            self.files[DATA_FILE] = etree.tostring(self.data, encoding="utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".wlns", dir=target.parent)
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                for name in self.order + [n for n in self.files if n not in self.order]:
                    z.writestr(name, self.files[name])
            os.replace(tmp, target)
        except PermissionError as e:
            raise ScenarioError(f"{target} is locked. Close the scenario in Wizlink Designer and retry.") from e
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        self.path = target
        return target


def _new_scenario_data() -> str:
    ver = platform.version()  # e.g. 10.0.26200
    wizlink = catalog.wizlink_version() or "2.5.4.5"
    date = datetime.now().strftime("%#m/%#d/%Y, %#I:%M %p") if os.name == "nt" else datetime.now().strftime("%m/%d/%Y, %I:%M %p")
    return (
        '<WizlinkScenario xmlns="http://schemas.datacontract.org/2004/07/ConnectaLibrary.Scenario" '
        'xmlns:i="http://www.w3.org/2001/XMLSchema-instance">'
        '<Controls xmlns:a="http://schemas.datacontract.org/2004/07/ConnectaLibrary.GuiControls.Groups">'
        "<a:App/><a:Graphic/><a:Terminal/><a:Web/></Controls>"
        f"<Id>{uuid.uuid4()}</Id>"
        '<Parameters xmlns:a="http://schemas.datacontract.org/2004/07/ConnectaLibrary.Scenario.Parameters"/>'
        f"<ScenarioInfo><CompileDate>{date}</CompileDate>"
        "<MinRequiredWizlinkVersion>2.5.2.22</MinRequiredWizlinkVersion>"
        '<OsVersion xmlns:a="http://schemas.datacontract.org/2004/07/ConnectaLibrary">'
        f"<a:Is64Bit>true</a:Is64Bit><a:Version>{ver}.0</a:Version>"
        f"<a:VersionString>Microsoft Windows NT {ver}.0</a:VersionString></OsVersion>"
        f"<WizlinkVersion>{wizlink}</WizlinkVersion></ScenarioInfo>"
        "<Settings><AllowEditingControls>false</AllowEditingControls><CaptureWindows>false</CaptureWindows>"
        "<CloseBrowserWindowsOnEnd>true</CloseBrowserWindowsOnEnd><DefaultWebSelector>CssSelector</DefaultWebSelector>"
        "<FirefoxDriverPort>0</FirefoxDriverPort><LogWizlinkActivities>false</LogWizlinkActivities>"
        "<MultiThreading>true</MultiThreading><PrePostScenariosEnabled>false</PrePostScenariosEnabled></Settings>"
        '<TestParamsLists xmlns:a="http://schemas.datacontract.org/2004/07/ConnectaLibrary.Scenario.Parameters"/>'
        "</WizlinkScenario>"
    )


# ---------- activities ----------
PREFERRED_PREFIX = {
    "WorkflowActivities.Automation": "wa",
    "WorkflowActivities.Interactive": "wi",
    "WorkflowActivities": "w",
}


def _preferred_prefix(namespace: str) -> str:
    if namespace in PREFERRED_PREFIX:
        return PREFERRED_PREFIX[namespace]
    parts = namespace.split(".")
    head = "w" if parts[0] == "WorkflowActivities" else parts[0][0].lower()
    return head + "".join(p[0].lower() for p in parts[1:])


def format_value(prop: dict, value) -> str:
    direction = prop["direction"]
    if isinstance(value, bool):
        return "True" if value else "False"
    if prop.get("enum"):
        s = str(value)
        enum = prop["enum"]
        if s in enum:
            return s
        squashed = {e.replace(" ", "").lower(): e for e in enum}
        if s.replace(" ", "").lower() in squashed:
            return squashed[s.replace(" ", "").lower()]
        raise ScenarioError(f"Invalid value '{s}' for {prop['name']}. Allowed: {', '.join(enum)}")
    s = str(value)
    if direction in ("out", "inout") and not s.startswith("["):
        s = f"[{s}]"
    return s


def build_activity(flow: Flow, activity: str, properties: dict | None, display_name: str | None) -> etree._Element:
    entry = catalog.find(activity)
    props = catalog.properties(entry)
    uri = f"clr-namespace:{entry['namespace']};assembly={entry['assembly']}"
    flow.ensure_ns(uri, _preferred_prefix(entry["namespace"]))
    el = etree.Element(f"{{{uri}}}{entry['name']}")
    if "DisplayName" in props:
        el.set("DisplayName", display_name or entry.get("display_name") or entry["name"])
    for k, v in ACTIVITY_DEFAULTS.items():
        if k in props:
            el.set(k, v)
    if "UniqueId" in props:
        el.set("UniqueId", str(uuid.uuid4()))
    apply_properties(el, entry, properties or {})
    return el


def apply_properties(el: etree._Element, entry: dict, properties: dict) -> None:
    props = catalog.properties(entry)
    for name, value in properties.items():
        if name not in props:
            visible = [p for p, d in props.items() if not d.get("hidden")]
            raise ScenarioError(
                f"{entry['name']} has no property '{name}'. Properties: {', '.join(sorted(visible))}"
            )
        if props[name].get("complex"):
            raise ScenarioError(
                f"'{name}' is a complex property ({props[name]['complex']}); "
                "use add_ui_activity for GUI controls or add_raw_step for hand-written XAML."
            )
        if value is None:
            el.attrib.pop(name, None)
        else:
            el.set(name, format_value(props[name], value))


def catalog_entry_for(el: etree._Element) -> dict | None:
    clr = parse_clr_namespace(_ns(el.tag))
    if not clr:
        return None
    return catalog.find_by_xml(clr[0], _local(el.tag))
