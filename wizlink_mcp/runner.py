"""Run a scenario through the Wizlink Designer CLI and collect what it logged.

CLI: WizlinkDesigner.exe scenario -p <file.wlns> [-r] [-o] [--readonly]
Logs: %LOCALAPPDATA%\\Wizlink2\\logs\\Designer\\log-YYYY-MM-DD.log
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from datetime import date
from pathlib import Path

DEFAULT_DESIGNER = r"C:\Program Files (x86)\First Byte\WizlinkDesigner2\WizlinkDesigner.exe"


def user_environment() -> dict[str, str]:
    """The full environment of the current Windows user, overlaid with this process's variables.

    MCP clients may start servers with a reduced environment; the Designer (WPF) fails to start
    without the usual Windows variables, so they are rebuilt with CreateEnvironmentBlock.
    """
    env: dict[str, str] = {}
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        advapi32, kernel32, userenv = ctypes.windll.advapi32, ctypes.windll.kernel32, ctypes.windll.userenv
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        userenv.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL]
        userenv.CreateEnvironmentBlock.restype = wintypes.BOOL
        userenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
        token = wintypes.HANDLE()
        block = ctypes.c_void_p()
        TOKEN_QUERY, TOKEN_DUPLICATE = 0x0008, 0x0002
        if advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY | TOKEN_DUPLICATE,
                                     ctypes.byref(token)):
            try:
                if userenv.CreateEnvironmentBlock(ctypes.byref(block), token, False):
                    try:
                        offset = 0
                        while True:
                            s = ctypes.wstring_at(block.value + offset)
                            if not s:
                                break
                            offset += (len(s) + 1) * ctypes.sizeof(ctypes.c_wchar)
                            k, sep, v = s.partition("=")
                            if sep and k:
                                env[k] = v
                    finally:
                        userenv.DestroyEnvironmentBlock(block)
            finally:
                kernel32.CloseHandle(token)
    upper = {k.upper(): k for k in env}
    for k, v in os.environ.items():
        env[upper.get(k.upper(), k)] = v
    return env


def designer_exe() -> Path:
    p = Path(os.environ.get("WIZLINK_DESIGNER", DEFAULT_DESIGNER))
    if not p.exists():
        raise FileNotFoundError(f"Wizlink Designer not found at {p}. Set WIZLINK_DESIGNER.")
    return p


def log_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA") or user_environment().get("LOCALAPPDATA", "")
    return Path(local) / "Wizlink2" / "logs" / "Designer"


def _log_file(d: date) -> Path:
    return log_dir() / f"log-{d:%Y-%m-%d}.log"


def _read_from(path: Path, offset: int) -> str:
    if not path.exists():
        return ""
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read().decode("utf-8", errors="replace")


def run_scenario(path: str | os.PathLike, timeout_s: int = 300, keep_open: bool = False) -> dict:
    scenario = Path(path).resolve()
    if not scenario.exists():
        raise FileNotFoundError(scenario)
    exe = designer_exe()
    start_day = date.today()
    log_before = _log_file(start_day)
    offset = log_before.stat().st_size if log_before.exists() else 0

    args = [str(exe), "scenario", "-p", str(scenario), "-r" if keep_open else "-o"]
    started = time.time()
    # stdin must not be inherited: under an MCP server it is the protocol pipe, and the Designer
    # crashes on startup when it gets one.
    proc = subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(exe.parent),
        env=user_environment(),
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        out, err = proc.communicate()
    duration = round(time.time() - started, 1)

    log = _read_from(log_before, offset)
    if date.today() != start_day:
        log += _read_from(_log_file(date.today()), 0)
    entries = _entries(log)
    errors = [_trim(e) for e in entries if re.match(r"^\d+\s+\S+ \S+ (ERROR|FATAL) ", e)]
    started_ok = any("Starting scenario" in e for e in entries)
    finished = any("Total duration" in e for e in entries)
    stderr = (err or b"").decode("utf-8", errors="replace")
    if timed_out:
        status = ("timeout: the run was killed. A dialog may have been waiting for a user (e.g. a message box, "
                  "or the alternative scenario's error message box after a failure, see errors)")
    elif errors:
        status = "failed"
    elif started_ok and finished:
        status = "succeeded"
    else:
        status = "unknown (the Designer did not log a scenario run; see stderr)"
    return {
        "status": status,
        "errors": errors[-15:],
        "exit_code": proc.returncode,
        "duration_s": duration,
        "log": "\n".join(_trim(e) for e in entries[-60:]),
        "stderr": _trim(stderr)[-3000:] if stderr.strip() else "",
        "command": " ".join(f'"{a}"' if " " in a else a for a in args),
        "log_file": str(log_before),
    }


def _entries(log: str) -> list[str]:
    """Split a log4net log into entries; an entry starts with '<n>  <date> <time> <LEVEL>'."""
    entries: list[str] = []
    for line in log.splitlines():
        if re.match(r"^\d+\s+\d{4}-\d{2}-\d{2} ", line) or not entries:
            entries.append(line)
        else:
            entries[-1] += "\n" + line
    return [e.strip() for e in entries if e.strip()]


def _trim(entry: str) -> str:
    """Drop .NET stack-trace lines, keep the message."""
    return "\n".join(ln for ln in entry.splitlines() if not ln.lstrip().startswith("at ") and ln.strip())
