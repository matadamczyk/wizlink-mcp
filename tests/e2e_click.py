"""End-to-end check over the real MCP protocol (stdio).

Builds the same flow as the hand-made test.wlns (variable -> decision -> click / message box),
validates it and, with --run, executes it with the Wizlink Designer CLI and checks the click happened.

  start the test window:  powershell -ExecutionPolicy Bypass -File tests\\fixture_app.ps1
  then:                   .venv\\Scripts\\python.exe tests\\e2e_click.py [--run]
"""
import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

OUT = Path(__file__).parent / "out" / "e2e_click.wlns"
ROOT = Path(__file__).parent.parent
WINDOW = "Wizlink MCP Test"


def counter() -> str:
    import uiautomation as auto
    win = auto.WindowControl(searchDepth=1, Name=WINDOW)
    return win.Control(AutomationId="counter").Name


async def main(run: bool) -> int:
    params = StdioServerParameters(command=sys.executable, args=["-m", "wizlink_mcp"], cwd=str(ROOT))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()

            async def call(tool, **args):
                res = await s.call_tool(tool, args)
                text = res.content[0].text
                print(f"--- {tool}: {text[:1200]}")
                if text.startswith("ERROR") or res.is_error:
                    raise SystemExit(1)
                return text

            p = str(OUT)
            await call("create_scenario", path=p, overwrite=True)
            await call("add_variable", path=p, name="czyKlikac", type="Boolean", default="True")
            await call("add_variable", path=p, name="Kupa", type="String", default="Kupa")
            await call("add_decision", path=p, condition="[czyKlikac]")
            await call("inspect_window", window=WINDOW)
            await call("add_ui_activity", path=p, activity="AppClick", window=WINDOW,
                       automation_id="clickMe", after="__ReferenceID0", branch="true")
            await call("add_activity", path=p, activity="ShowMessageBox", properties={"Message": "[Kupa]"},
                       after="__ReferenceID0", branch="false")
            await call("describe_scenario", path=p)
            v = json.loads(await call("validate_scenario", path=p))
            assert v["ok"], v
            if not run:
                return 0
            before = counter()
            result = json.loads(await call("run_scenario", path=p, timeout_s=120))
            after = counter()
            print(f"counter: {before} -> {after}; status: {result['status']}")
            return 0 if result["status"] == "succeeded" and int(after) == int(before) + 1 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--run" in sys.argv)))
