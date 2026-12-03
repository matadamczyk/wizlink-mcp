import shutil
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from wizlink_mcp.scenario import NS_WF, NS_X, Node, Scenario, ScenarioError, build_activity
from wizlink_mcp.validate import validate

FIXTURE = Path(__file__).parent / "fixture_test.wlns"


@pytest.fixture
def test_copy(tmp_path):
    p = tmp_path / "test.wlns"
    shutil.copy(FIXTURE, p)
    return p


def test_parse_fixture(test_copy):
    sc = Scenario.load(test_copy)
    f = sc.flow("main")
    assert f.variable_names() == ["czyKlikac"]
    start = f.nodes[f.start]
    assert start.kind == "decision" and start.condition == "[czyKlikac]"
    click = f.nodes[start.true]
    msg = f.nodes[start.false]
    assert click.activity.tag.endswith("AppClick")
    assert msg.activity.get("Message") == "[Kupa]"
    assert start.pos == (251.5, 106.5)


def test_validate_finds_undeclared_variable(test_copy):
    r = validate(Scenario.load(test_copy))
    assert not r["ok"]
    assert any("'Kupa'" in e for e in r["errors"]), r
    # the Designer reports this at run time too: App* activities need an application name
    assert any("'AppName'" in e for e in r["errors"]), r


def test_roundtrip_preserves_graph(test_copy, tmp_path):
    sc = Scenario.load(test_copy)
    out = tmp_path / "out.wlns"
    sc.save(out)
    again = Scenario.load(out)
    f1, f2 = sc.flow("main"), again.flow("main")
    assert f1.start == f2.start
    assert {k: (n.kind, n.next, n.true, n.false) for k, n in f1.nodes.items()} == \
           {k: (n.kind, n.next, n.true, n.false) for k, n in f2.nodes.items()}
    with zipfile.ZipFile(out) as z:
        assert set(z.namelist()) == {"main_scenario.xaml", "pre_scenario.xaml", "post_scenario.xaml",
                                     "alt_scenario.xaml", "scenario_data.xml"}
        xaml = z.read("main_scenario.xaml")
    assert xaml.startswith(b"\xef\xbb\xbf")
    root = etree.fromstring(xaml[3:])
    # prefixes used inside attribute values must still be declared at the root
    assert root.nsmap["x"] == NS_X
    assert root.nsmap["cgc"].startswith("clr-namespace:ConnectaLibrary.GuiControls.Controls")
    assert b'x:TypeArguments="cgc:AppControlPathItem"' in xaml


def test_build_new_scenario(tmp_path):
    p = tmp_path / "new.wlns"
    sc = Scenario.create(p)
    f = sc.flow("main")
    f.add_variable("Kupa", "String", "Hello")
    f.add_variable("czyKlikac", "bool", "True")
    dec = Node(id=f.new_id(), kind="decision", condition="[czyKlikac]", attrs={"DisplayName": "Flow Decision"})
    f.insert_node(dec, None, None)
    msg = Node(id=f.new_id(), kind="step",
               activity=build_activity(f, "ShowMessageBox", {"Message": "[Kupa]"}, None))
    f.insert_node(msg, dec.id, "false")
    sc.save()

    r = validate(Scenario.load(p))
    assert r["ok"], r
    f2 = Scenario.load(p).flow("main")
    assert f2.start == dec.id
    assert f2.nodes[dec.id].false == msg.id
    el = f2.nodes[msg.id].activity
    assert el.get("UniqueId") and el.get("IsToBeRunned") == "True"


def test_insert_between_steps(tmp_path):
    sc = Scenario.create(tmp_path / "a.wlns")
    f = sc.flow("main")
    a = Node(id=f.new_id(), kind="step", activity=build_activity(f, "ShowMessageBox", {"Message": "a"}, None))
    f.insert_node(a, None, None)
    c = Node(id=f.new_id(), kind="step", activity=build_activity(f, "ShowMessageBox", {"Message": "c"}, None))
    f.insert_node(c, a.id, None)
    b = Node(id=f.new_id(), kind="step", activity=build_activity(f, "ShowMessageBox", {"Message": "b"}, None))
    f.insert_node(b, a.id, None)
    assert (a.next, b.next, c.next) == (b.id, c.id, None)
    f.remove_node(b.id)
    assert a.next == c.id


def test_errors():
    sc = Scenario.create(Path("unused.wlns"))
    f = sc.flow("main")
    with pytest.raises(ScenarioError):
        build_activity(f, "ShowMessageBox", {"NoSuchProp": 1}, None)
    with pytest.raises(ScenarioError):
        build_activity(f, "AppClick", {"ClickType": "Triple"}, None)
    el = build_activity(f, "AppClick", {"ClickType": "GenericDoubleClick"}, None)
    assert el.get("ClickType") == "Generic Double Click"
    with pytest.raises(ScenarioError):
        f.add_variable("1bad", "String")
    assert f.xaml_type("List<String>") == "scg:List(x:String)"
    assert f.xaml_type("Dictionary<String, Int32>") == "scg:Dictionary(x:String, x:Int32)"
    assert NS_WF


def test_array_types_use_system_namespace(tmp_path):
    # Wizlink's XAML loader rejects x:String[]; arrays must use the CLR type (s:String[]).
    f = Scenario.create(tmp_path / "a.wlns").flow("main")
    assert f.xaml_type("String[]").endswith(":String[]") and not f.xaml_type("String[]").startswith("x:")
    assert not f.xaml_type("String[][]").startswith("x:")
    assert "x:String[]" not in f.xaml_type("List<String[]>")


def test_validate_expression_rules(tmp_path):
    p = tmp_path / "e.wlns"
    sc = Scenario.create(p)
    f = sc.flow("main")
    f.add_variable("rows", "String[]")
    f.add_variable("out", "String")
    w = Node(id=f.new_id(), kind="step", activity=build_activity(
        f, "WriteTextFile", {"FileName": "[out]", "Content": '[String.Join(";", rows.Select(Function(r) r.Trim()))]'},
        None))
    f.insert_node(w, None, None)
    pdf = Node(id=f.new_id(), kind="step", activity=build_activity(
        f, "GetTextFromPdf", {"FileName": "[out & vbCrLf]", "Rows": "rows"}, None))
    f.insert_node(pdf, w.id, None)
    sc.save()
    errors = " ".join(validate(Scenario.load(p))["errors"])
    assert "'r'" not in errors                      # lambda parameter is in scope
    assert "vbCrLf" in errors and "Environment.NewLine" in errors
    assert "'Text'" in errors                       # required at run time by GetTextFromPdf
