"""Builds the "PDF orders -> report" Wizlink scenario through the wizlink MCP server (stdio protocol).

The robot loops over every file in wejscie/, reads each PDF with GetTextFromPdf, extracts fields with regexes
and validates them. Bad input (not a PDF, empty/damaged PDF, missing amount, negative amount, wrong NIP,
gross != net + 23% VAT) does not stop the loop: the row is marked "DO WERYFIKACJI" with a reason.
Output: wyjscie/<ImieNazwisko><NrIndeksu>.csv always, and .xlsx through Excel when uzyjExcela = True
(Wizlink's Excel activities use COM, so Excel must be installed).

  .venv\\Scripts\\python.exe examples\\zamowienia_pdf\\build_scenario.py [--run] [--excel] [--index 123456]
"""
import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from xml.sax.saxutils import escape

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SCENARIO = HERE / "ZamowieniaPdf.wlns"

LABELS = ["Lp", "Plik", "NrDokumentu", "Data", "Klient", "NIP", "Netto", "Brutto", "Status", "Uwagi"]
INV = "System.Globalization.CultureInfo.InvariantCulture"


def vb_str(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


def rx(pattern: str, source: str = "tekst") -> str:
    """VB expression: first regex group of `pattern` in `source`, trimmed ("" when there is no match)."""
    return f"System.Text.RegularExpressions.Regex.Match({source}, {vb_str(pattern)}).Groups(1).Value.Trim()"


def assign(to: str, xtype: str, value: str) -> str:
    return (f'<Assign DisplayName="{escape(to)} = ..."><Assign.To><OutArgument x:TypeArguments="{xtype}">'
            f'[{escape(to)}]</OutArgument></Assign.To><Assign.Value><InArgument x:TypeArguments="{xtype}">'
            f'{escape("[" + value + "]")}</InArgument></Assign.Value></Assign>')


def sequence(name: str, *steps: str) -> str:
    return f'<Sequence DisplayName="{escape(name)}">' + "".join(steps) + "</Sequence>"


def mark(name: str, status: str, reason: str) -> str:
    return sequence(name, assign("status", "x:String", vb_str(status)), assign("uwagi", "x:String", vb_str(reason)))


async def build(run: bool, excel: bool, index: str) -> int:
    params = StdioServerParameters(command=sys.executable, args=["-m", "wizlink_mcp"], cwd=str(ROOT))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()

            async def call(tool, **args):
                res = await s.call_tool(tool, args)
                text = res.content[0].text
                print(f"--- {tool}: {text[:400]}")
                if text.startswith("ERROR") or res.is_error:
                    raise SystemExit(1)
                return text

            p = str(SCENARIO)

            async def step(after=None, branch=None, **kw):
                kw = {"path": p, **kw}
                if after:
                    kw["after"] = after
                if branch:
                    kw["branch"] = branch
                tool = "add_raw_step" if "xaml" in kw else "add_decision" if "condition" in kw else "add_activity"
                text = await call(tool, **kw)
                return re.search(r"(__ReferenceID\d+)", text).group(1)

            await call("create_scenario", path=p, overwrite=True)
            variables = [
                ("folderWe", "String", str(HERE / "wejscie")),
                ("folderWy", "String", str(HERE / "wyjscie")),
                ("imieNazwisko", "String", "MateuszAdamczyk"),
                ("nrIndeksu", "String", index),
                ("uzyjExcela", "Boolean", "True" if excel else "False"),
                ("pliki", "String[]", None), ("i", "Int32", "0"), ("plik", "String", None),
                ("rows", "String[]", None), ("pdfTresc", "String[][]", None), ("pdfOk", "Boolean", None),
                ("tekst", "String", None), ("nr", "String", None), ("dataDok", "String", None),
                ("klient", "String", None), ("nip", "String", None), ("netto", "String", None),
                ("brutto", "String", None), ("status", "String", None), ("uwagi", "String", None),
                ("wiersze", "List<String[]>", None), ("plikCsv", "String", None), ("plikXlsx", "String", None),
                ("arkusze", "String[]", None),
            ]
            for name, typ, default in variables:
                args = {"path": p, "name": name, "type": typ}
                if default is not None:
                    args["default"] = default
                await call("add_variable", **args)

            header = "New String() {" + ", ".join(vb_str(h) for h in LABELS) + "}"
            init = await step(xaml=sequence(
                "Inicjalizacja",
                assign("wiersze", "scg:List(s:String[])", f"New List(Of String()) From {{{header}}}"),
                assign("plikCsv", "x:String", 'System.IO.Path.Combine(folderWy, imieNazwisko & nrIndeksu & ".csv")'),
                assign("plikXlsx", "x:String", 'System.IO.Path.Combine(folderWy, imieNazwisko & nrIndeksu & ".xlsx")'),
                assign("i", "x:Int32", "0"),
            ))
            mkdir = await step(after=init, activity="FileActionActivity", display_name="Utworz folder wyjsciowy",
                               properties={"ActionType": "Create Directory", "Path": "[folderWy]",
                                           "StopIfFailed": False})
            lst = await step(after=mkdir, activity="GetFileList", display_name="Lista plikow wejsciowych",
                             properties={"TargetPath": "[folderWe]", "SearchPattern": "*.*", "FileList": "pliki"})
            srt = await step(after=lst, xaml=assign("pliki", "s:String[]", "pliki.OrderBy(Function(f) f).ToArray()"))

            # ---- loop over files ----
            loop = await step(after=srt, condition="[i < pliki.Length]", display_name="Sa jeszcze pliki?")
            take = await step(after=loop, branch="true", xaml=sequence(
                "Wez kolejny plik",
                assign("plik", "x:String", "If(System.IO.Path.IsPathRooted(pliki(i)), pliki(i), "
                                           "System.IO.Path.Combine(folderWe, pliki(i)))"),
                *[assign(v, "x:String", '""') for v in ("nr", "dataDok", "klient", "nip", "netto", "brutto")],
            ))
            is_pdf = await step(after=take, condition='[System.IO.Path.GetExtension(plik).ToLower() = ".pdf"]',
                                display_name="Czy plik PDF?")
            not_pdf = await step(after=is_pdf, branch="false",
                                 xaml=mark("Blad: nie PDF", "DO WERYFIKACJI", "Plik nie jest dokumentem PDF"))

            read = await step(after=is_pdf, branch="true", activity="GetTextFromPdf", display_name="Odczytaj PDF",
                              properties={"FileName": "[plik]", "Rows": "rows", "Text": "pdfTresc",
                                          "Result": "pdfOk", "StopIfFailed": False})
            parse = await step(after=read, xaml=sequence(
                "Wyciagnij pola (regex)",
                assign("tekst", "x:String", 'If(rows Is Nothing, "", String.Join(Environment.NewLine, rows))'),
                assign("nr", "x:String", rx(r"Numer dokumentu:[ \t]*(\S+)")),
                assign("dataDok", "x:String", rx(r"Data wystawienia:[ \t]*(\d{4}-\d{2}-\d{2})")),
                assign("klient", "x:String", rx(r"Klient:[ \t]*([^\r\n]+)")),
                assign("nip", "x:String", rx(r"NIP:[ \t]*([\d\- ]+)") + '.Replace("-", "").Replace(" ", "")'),
                assign("netto", "x:String", rx(r"Kwota netto:[ \t]*(-?\d+(?:[.,]\d+)?)") + '.Replace(",", ".")'),
                assign("brutto", "x:String", rx(r"Kwota brutto:[ \t]*(-?\d+(?:[.,]\d+)?)") + '.Replace(",", ".")'),
            ))
            readable = await step(after=parse, condition='[pdfOk AndAlso nr <> ""]', display_name="PDF czytelny?")
            bad_pdf = await step(after=readable, branch="false",
                                 xaml=mark("Blad: PDF pusty", "DO WERYFIKACJI", "PDF pusty, uszkodzony lub bez danych"))
            nip_ok = await step(after=readable, branch="true", display_name="NIP ma 10 cyfr?",
                                condition='[nip.Length = 10 AndAlso nip.All(Function(c) Char.IsDigit(c))]')
            bad_nip = await step(after=nip_ok, branch="false",
                                 xaml=mark("Blad: NIP", "DO WERYFIKACJI", "Niepoprawny NIP"))
            has_amount = await step(after=nip_ok, branch="true", display_name="Sa kwoty?",
                                    condition='[netto <> "" AndAlso brutto <> ""]')
            no_amount = await step(after=has_amount, branch="false",
                                   xaml=mark("Blad: brak kwoty", "DO WERYFIKACJI", "Brak kwoty netto lub brutto"))
            positive = await step(after=has_amount, branch="true", display_name="Kwota dodatnia?",
                                  condition=f"[Decimal.Parse(brutto, {INV}) > 0D AndAlso Decimal.Parse(netto, {INV}) > 0D]")
            negative = await step(after=positive, branch="false",
                                  xaml=mark("Blad: kwota <= 0", "DO WERYFIKACJI", "Kwota ujemna lub zerowa"))
            vat = await step(after=positive, branch="true", display_name="Brutto = netto + 23%?",
                             condition=f"[Math.Abs(Decimal.Parse(netto, {INV}) * 1.23D - Decimal.Parse(brutto, {INV})) <= 0.01D]")
            vat_bad = await step(after=vat, branch="false",
                                 xaml=mark("Blad: VAT", "DO WERYFIKACJI", "Brutto nie zgadza sie z netto + 23% VAT"))
            ok = await step(after=vat, branch="true", xaml=mark("Dokument OK", "OK", ""))

            row = ("New String() {(i + 1).ToString(), System.IO.Path.GetFileName(plik), nr, dataDok, klient, nip, "
                   "netto, brutto, status, uwagi}")
            add = await step(after=ok, xaml=(
                '<InvokeMethod DisplayName="Dodaj wiersz raportu" MethodName="Add">'
                '<InvokeMethod.TargetObject><InArgument x:TypeArguments="scg:List(s:String[])">[wiersze]</InArgument>'
                f'</InvokeMethod.TargetObject><InArgument x:TypeArguments="s:String[]">{escape("[" + row + "]")}'
                '</InArgument></InvokeMethod>'))
            for n in (not_pdf, bad_pdf, bad_nip, no_amount, negative, vat_bad):
                await call("connect", path=p, from_node=n, to_node=add)
            nxt = await step(after=add, xaml=assign("i", "x:Int32", "i + 1"))
            await call("connect", path=p, from_node=nxt, to_node=loop)

            # ---- after the loop: report ----
            csv = await step(after=loop, branch="false", activity="WriteTextFile", display_name="Zapisz raport CSV",
                             properties={"FileName": "[plikCsv]", "Overwrite": True, "EncodingType": "UTF-8",
                                         "Content": '[String.Join(Environment.NewLine, '
                                                    'wiersze.Select(Function(w) String.Join(";", w)))]'})
            use_xl = await step(after=csv, condition="[uzyjExcela]", display_name="Raport w Excelu?")
            exists = await step(after=use_xl, branch="true", condition="[System.IO.File.Exists(plikXlsx)]",
                                display_name="Stary raport istnieje?")
            delete = await step(after=exists, branch="true", activity="FileActionActivity",
                                display_name="Usun stary raport",
                                properties={"ActionType": "Delete", "Path": "[plikXlsx]"})
            create = await step(after=delete, activity="CreateEmptyWorkbook", display_name="Nowy skoroszyt",
                                properties={"FilePath": "[plikXlsx]"})
            await call("connect", path=p, from_node=exists, to_node=create, branch="false")
            opn = await step(after=create, activity="OpenWorkbook", display_name="Otworz skoroszyt",
                             properties={"FileName": "[plikXlsx]", "WorkbookName": "raport",
                                         "DisplayAlerts": False, "Invisible": False})
            sheets = await step(after=opn, activity="GetWorksheetsActivity", display_name="Pobierz arkusze",
                                properties={"WorkbookName": "raport", "WorksheetsList": "arkusze"})
            put = await step(after=sheets, activity="ExcelSetRangeActivity", display_name="Wpisz dane",
                             properties={"WorkbookName": "raport", "WorksheetName": "[arkusze(0)]", "Top": 1, "Left": 1,
                                         "Bottom": "[wiersze.Count]", "Right": len(LABELS),
                                         "Values": "[wiersze.ToArray()]", "Type": "String"})
            save = await step(after=put, activity="SaveWorkbook", display_name="Zapisz skoroszyt",
                              properties={"WorkbookName": "raport"})
            await step(after=save, activity="CloseWorkbook", display_name="Zamknij Excela",
                       properties={"WorkbookName": "raport", "SaveChanges": False})

            v = json.loads(await call("validate_scenario", path=p))
            print(json.dumps(v, ensure_ascii=False, indent=1))
            if not v["ok"]:
                return 1
            if not run:
                return 0
            result = json.loads(await call("run_scenario", path=p, timeout_s=300))
            print("status:", result["status"], result.get("errors"))
            return 0 if result["status"] == "succeeded" else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--excel", action="store_true", help="write the .xlsx report (needs Microsoft Excel)")
    ap.add_argument("--index", default="000000", help="student index number used in the output file name")
    a = ap.parse_args()
    sys.exit(asyncio.run(build(a.run, a.excel, a.index)))
