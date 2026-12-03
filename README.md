# wizlink-mcp

  An [MCP](https://modelcontextprotocol.io) server that lets AI agents (Claude Code, Claude Desktop and other
  MCP clients) build, validate and run **Wizlink Designer** RPA scenarios (`.wlns`) without using the Designer GUI.

  > Community project, not affiliated with or endorsed by First Byte / Wizlink.

  ## Features

  - **Read and edit `.wlns` files.** A scenario is a ZIP archive with Windows Workflow Foundation flowcharts
    (`main`, `pre`, `post`, `alt`) and metadata. The server edits the flowchart as a graph of variables,
    steps, decisions and links. Anything it does not model is kept unchanged.
  - **Activity catalog.** ~170 Wizlink activities, with their properties, types, enum values and required
    fields. The catalog is generated from your installed Designer.
  - **Desktop UI selectors without manual "hunting".** Elements are found in a running application through
    Windows UI Automation and saved in Wizlink's own selector format.
  - **Validation.** Checks activity types, properties, enum values, required fields, undeclared variables
    in VB expressions, and the flowchart graph (start node, dangling or unreachable nodes).
  - **Execution.** Runs the scenario through the Designer CLI and returns the status and errors from the
    Designer log, so the agent can fix problems and try again.

  ## Requirements

  - Windows 10/11
  - Wizlink Designer 2.5.x, installed and licensed (tested with 2.5.4.5)
  - Python 3.11+

  ## Installation

  ```powershell
  git clone https://github.com/matadamczyk/wizlink-mcp.git
  cd wizlink-mcp
  python -m venv .venv
  .\.venv\Scripts\python.exe -m pip install -e .
  ```

  Regenerate the activity catalog for your Designer version. Do this again after every Wizlink update:

  ```powershell
  powershell -ExecutionPolicy Bypass -File tools\generate_catalog.ps1
  ```

  If the Designer is not installed in the default location
  (`C:\Program Files (x86)\First Byte\WizlinkDesigner2`), set the `WIZLINK_DESIGNER` environment variable
  to the full path of `WizlinkDesigner.exe`. The catalog script takes a `-WizlinkDir` parameter for the
  same purpose.

  ## Connecting an MCP client

  **Claude Code**

  ```powershell
  claude mcp add wizlink --scope user -- <path-to-repo>\.venv\Scripts\python.exe -m wizlink_mcp
  ```

  **Claude Desktop and other clients** (JSON config)

  ```json
  {
    "mcpServers": {
      "wizlink": {
        "command": "<path-to-repo>\\.venv\\Scripts\\python.exe",
        "args": ["-m", "wizlink_mcp"]
      }
    }
  }
  ```

  Restart the client after adding the server.

  ## Tools

  | Tool | Purpose |
  |---|---|
  | `list_activities`, `get_activity_schema` | Browse the activity catalog and the properties of an activity |
  | `create_scenario`, `describe_scenario` | Create a new scenario, show the flowchart graph |
  | `add_variable`, `remove_variable` | Manage flowchart variables |
  | `add_activity` | Add any catalog activity as a step |
  | `add_ui_activity` | Add a desktop automation step (click, set text, ...) on an element of a running app; adds `FindWindow` automatically |
  | `add_decision` | Add an if/else node (`FlowDecision`) |
  | `add_raw_step` | Add hand-written XAML (e.g. WF `Sequence`, `ForEach`, `Assign`) |
  | `update_activity`, `connect`, `set_start`, `remove_node` | Edit steps and links |
  | `list_windows`, `inspect_window` | Show open windows and their UI tree, to pick target elements |
  | `validate_scenario` | Static checks before running |
  | `run_scenario` | Run once through the Designer CLI and report status and errors |

  ## Example

  Open the target application, then ask the agent something like:

  > Create `C:\robots\invoice.wlns`: open the window "My App", type the invoice number into the
  > "Number" field, click "Search", and if the result is empty show a message box. Validate it and run it.

  A typical agent workflow:

  1. `create_scenario`
  2. `add_variable` for every value used in expressions
  3. `list_windows` and `inspect_window` to find the elements, then `add_ui_activity` / `add_activity` /
     `add_decision`, chaining steps with `after` (and `branch` for decisions)
  4. `validate_scenario`
  5. `run_scenario`, then read the errors, fix and run again

  Expressions are VB.NET in square brackets, e.g. `[counter + 1]`. Any other value is a literal.

  ## Example: PDF orders to a report

  `examples/zamowienia_pdf/build_scenario.py` builds a complete scenario through the MCP protocol. The robot
  loops over every file in `wejscie/`, reads PDFs with `GetTextFromPdf`, extracts fields with regular
  expressions and checks them: a file that is not a PDF, an empty or damaged PDF, a wrong NIP, a missing
  amount, a negative amount, gross not equal to net + 23% VAT. A bad document does not stop the loop: it goes
  into the report as `DO WERYFIKACJI` with the reason. The report is written to
  `wyjscie/<FirstLast><IndexNo>.csv`, and with `--excel` also to `.xlsx`.

  ```powershell
  .\.venv\Scripts\python.exe examples\zamowienia_pdf\build_scenario.py --run --index 123456 [--excel]
  ```

  ## How it works

  - `.wlns` = ZIP with `main_scenario.xaml`, `pre_scenario.xaml`, `post_scenario.xaml`,
    `alt_scenario.xaml` (WF4 Flowcharts) and `scenario_data.xml`.
  - The catalog (`wizlink_mcp/data/activities.json`) is built by reading the Designer assemblies'
    metadata. No activity code is executed.
  - Running uses the Designer CLI: `WizlinkDesigner.exe scenario -p <file.wlns> -o`. The result is read
    from `%LOCALAPPDATA%\Wizlink2\logs\Designer\`.

  ## Limitations

  - The `.wlns` file must not be open in Wizlink Designer while the server edits it (the Designer locks it).
  - `FindWindow` needs an unambiguous window. If several windows share the same title, the run fails.
  - `run_scenario` really executes the scenario: it clicks and types in real applications.
  - The default alternative scenario shows a message box after an error. In unattended runs this blocks
    until the timeout. The error is still reported.
  - Scenarios cannot be fully checked by the WF engine outside the Designer, so `run_scenario` is the
    final test.
  - VB expressions cannot use `Microsoft.VisualBasic`: use `Environment.NewLine` instead of `vbCrLf`
    (the validator reports it). Write `System.IO`, `System.Text.RegularExpressions` and `System.Globalization`
    names in full, e.g. `System.IO.Path.Combine(...)`.
  - Array variables are written as `s:String[]`, because Wizlink rejects `x:String[]`.
  - Excel activities use COM (`Microsoft.Office.Interop.Excel`), so Microsoft Excel must be installed.
    `ExcelSetRangeActivity` and `ExcelGetRangeActivity` need `WorksheetName`; `GetWorksheetsActivity` gives
    the sheet names independent of Excel's language.
  - Not supported yet: `FlowSwitch` and web automation selectors (Selenium). Use `add_raw_step` or create
    them in the Designer.

  ## Development

  ```powershell
  .\.venv\Scripts\python.exe -m pytest -q

  # end-to-end test over MCP: start the test window, then run the scenario against it
  powershell -ExecutionPolicy Bypass -File tests\fixture_app.ps1
  .\.venv\Scripts\python.exe tests\e2e_click.py --run
  ```
