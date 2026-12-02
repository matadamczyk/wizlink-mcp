# wizlink-mcp

Serwer MCP, który pozwala agentowi (Claude Code itp.) budować i uruchamiać scenariusze **Wizlink Designer**
(`.wlns`) bez klikania w GUI.

## Jak to działa

- `.wlns` to ZIP: `main/pre/post/alt_scenario.xaml` (flowcharty Windows Workflow Foundation z akcjami Wizlinka)
  oraz `scenario_data.xml` (metadane). Serwer parsuje flowchart do grafu (zmienne, węzły, połączenia),
  edytuje go i zapisuje z powrotem razem z layoutem dla Designera.
- Katalog ~170 akcji (`wizlink_mcp/data/activities.json`) jest generowany z DLL-i zainstalowanego Designera.
- Selektory kontrolek desktopowych są budowane z UI Automation działającej aplikacji, w tym samym formacie,
  w jakim zapisuje je „huntowanie” w Designerze.
- Uruchamianie: `WizlinkDesigner.exe scenario -p <plik> -o`. Wynik jest odczytywany z logu
  `%LOCALAPPDATA%\Wizlink2\logs\Designer\`.

## Narzędzia

| Narzędzie | Do czego |
|---|---|
| `list_activities`, `get_activity_schema` | katalog akcji i ich właściwości |
| `create_scenario`, `describe_scenario` | nowy scenariusz / podgląd grafu |
| `add_variable`, `remove_variable` | zmienne flowchartu |
| `add_activity` | dowolna akcja z katalogu |
| `add_ui_activity` | akcja na kontrolce aplikacji desktopowej (sam dodaje `FindWindow`) |
| `add_decision` | if/else (`FlowDecision`) |
| `add_raw_step` | ręczny XAML (np. `Sequence`, `ForEach`, `Assign` z WF) |
| `update_activity`, `connect`, `set_start`, `remove_node` | edycja grafu |
| `list_windows`, `inspect_window` | drzewo UI aplikacji, z którego wybiera się elementy |
| `validate_scenario` | typy, właściwości, enumy, wymagane pola, niezadeklarowane zmienne, graf |
| `run_scenario` | wykonanie przez CLI Designera + błędy z logu |

## Instalacja

```powershell
cd C:\Users\ma\source\wizlink-mcp
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
claude mcp add wizlink --scope user -- C:\Users\ma\source\wizlink-mcp\.venv\Scripts\python.exe -m wizlink_mcp
```

Po aktualizacji Wizlinka odśwież katalog akcji:

```powershell
powershell -ExecutionPolicy Bypass -File tools\generate_catalog.ps1
```

Inna ścieżka Designera: zmienna środowiskowa `WIZLINK_DESIGNER`.

## Testy

```powershell
.\.venv\Scripts\python.exe -m pytest -q                 # format, walidacja, edycja grafu
powershell -ExecutionPolicy Bypass -File tests\fixture_app.ps1   # okno testowe (w osobnym oknie)
.\.venv\Scripts\python.exe tests\e2e_click.py --run      # MCP -> scenariusz -> uruchomienie -> sprawdzenie kliknięcia
```

## Ograniczenia i wskazówki

- Plik `.wlns` nie może być otwarty w Designerze podczas edycji (Designer go blokuje).
- `FindWindow` wymaga jednoznacznego okna: przy dwóch oknach o tym samym tytule scenariusz się nie wykona.
- Scenariusz alternatywny (`alt`) z szablonu pokazuje MessageBox po błędzie. Przy uruchomieniu bez
  nadzoru blokuje on przebieg do timeoutu (błąd i tak trafia do `errors`).
- Pełna walidacja silnikiem WF poza Designerem nie jest możliwa (akcje Wizlinka wymagają jego kontenera DI),
  dlatego ostatecznym testem jest `run_scenario`.
- Nieobsługiwane jeszcze: `FlowSwitch`, akcje web (selektory Selenium) i Excel z gotowym kreatorem;
  do czasu dodania można je zbudować przez `add_raw_step` albo „zahuntować” w Designerze.
