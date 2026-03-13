"""
Centralized file logger for the bot. All self.print() calls write to a log file
so the bot can run in tmux and logs can be loaded later.
"""
import datetime
import inspect
import os
import sys

_log_file = None
_log_path: str | None = None
_print_to_console = False


def init_log(log_path: str | None = None, print_to_console: bool = False) -> str:
    """Initialize the log file. Returns the path used."""
    global _log_file, _log_path, _print_to_console
    if _log_file is not None:
        _log_file.close()
    _print_to_console = print_to_console
    if log_path:
        _log_path = os.path.abspath(log_path)
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        _log_path = os.path.join(base, f"bot_log_{ts}.txt")
    _log_file = open(_log_path, "a", encoding="utf-8")
    return _log_path


def get_log_path() -> str | None:
    return _log_path


def close_log():
    """Close the log file. Call on shutdown."""
    global _log_file
    if _log_file:
        _log_file.close()
        _log_file = None


def _timestamp() -> str:
    s = str(datetime.datetime.now())
    if "2026-" in s:
        return s.split("2026-")[1][:-2]
    if "2025-" in s:
        return s.split("2025-")[1][:-2]
    return s[:19]


def write_log(module_name: str, line_number: int, *args, **kwargs):
    """Write a log line to file (and optionally to stdout)."""
    global _log_file, _print_to_console
    if _log_file is None:
        init_log()
    ts = _timestamp()
    sep = kwargs.pop("sep", " ")
    end = kwargs.pop("end", "\n")
    parts = [str(a) for a in args]
    msg = sep.join(parts) if parts else ""
    line = f"{ts} {module_name} {line_number} {msg}{end}"
    if _log_file:
        _log_file.write(line)
        _log_file.flush()
    if _print_to_console:
        print(line.rstrip())
