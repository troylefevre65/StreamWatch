#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Forced-command SSH gate for the StreamWatch agent.

The LLM box's SSH key is installed with command="... readonly_gate.py",restrict so it can only
run the read-only operations below. Requests arrive as base64-encoded JSON in SSH_ORIGINAL_COMMAND:
  {"op": "sql", "query": "SELECT ..."}       read-only query against the collector database
  {"op": "cmd", "argv": ["system_profiler", "SPAudioDataType"]}   allowlisted diagnostic command
Every response is one JSON object on stdout.
"""
import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime

DB_PATH = os.environ.get("STREAMWATCH_DB", os.path.expanduser("~/streamwatch/streamwatch.db"))
MAX_OUTPUT = 20000
MAX_ROWS = 200
CMD_TIMEOUT = 90
SQL_TIMEOUT = 20
MAX_LOG_WINDOW_S = 3 * 3600

BINARIES = {
    "log": "/usr/bin/log",
    "system_profiler": "/usr/sbin/system_profiler",
    "sw_vers": "/usr/bin/sw_vers",
    "pmset": "/usr/bin/pmset",
}
OPTIONAL_BINARIES = {
    # install.sh links ~/streamwatch/ratecue to the RateCue CLI when it finds or is given one.
    "ratecue": ["~/streamwatch/ratecue", "/Applications/RateCue.app/Contents/MacOS/RateCue",
                "~/Applications/RateCue.app/Contents/MacOS/RateCue", "~/RateCue/dist/RateCue.app/Contents/MacOS/RateCue"],
}
# RateCue CLI subcommands that only return format diagnostics without preferences or device identifiers.
RATECUE_READONLY = [["--version"], ["version"], ["--help"], ["menu-status"], ["log-format"],
                    ["decoder-status"], ["first-track-trace", "export"]]
LOG_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S.%f")
SENSITIVE_COLUMNS = {
    "name", "artist", "album", "persistent_id", "raw_json",
    "from_persistent_id", "to_persistent_id", "predicted_persistent_id",
}
PRIVATE_TABLES = {"prediction_events", "track_format_cache", "track_transitions"}
PRIVATE_SQL_FUNCTIONS = {"load_extension", "readfile", "writefile"}


# Music logs the track title inside its mediaFormatinfo record. macOS writes <private> there unless a
# log-privacy profile is installed; with one, the title is in the log. It is the only track metadata in
# the records StreamWatch reads, and it never needs to leave the collector.
TITLE_RE = re.compile(r"(mediaFormatinfo ')(.*?)(' , (?=[A-Za-z]+[,:])|$)", re.S)


def redact_titles(text):
    """Replaces the track title in Music's mediaFormatinfo records with a placeholder."""
    if not isinstance(text, str) or "mediaFormatinfo '" not in text:
        return text
    return TITLE_RE.sub(lambda m: m.group(1) + "<title>" + m.group(3), text)



def _duration_seconds(text):
    m = re.fullmatch(r"(\d+)([smhd]?)", text or "")
    if not m:
        return None
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _log_time(text):
    for fmt in LOG_TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except (TypeError, ValueError):
            continue
    return None


def _option(args, name):
    i = args.index(name)
    return args[i + 1] if i + 1 < len(args) else ""


LOG_VALUE_OPTIONS = {"--last", "--start", "--end", "--predicate", "--style", "--color", "--timezone", "--type", "--process"}


def validate_log_show(args):
    if "--archive" in args or "--file" in args:
        return False, "log archives are not allowed"
    i = 1
    while i < len(args):
        if not args[i].startswith("-"):
            return False, (f"unexpected argument {args[i]!r} (archives/files are not allowed; options taking a value: "
                           f"{', '.join(sorted(LOG_VALUE_OPTIONS))})")
        # `--option=value` is one argument, so the checks below, which look for an option and its value
        # as two, would not see it: a second predicate, a longer window or an archive could ride along.
        if "=" in args[i]:
            return False, f"write {args[i].split('=')[0]!r} and its value as two arguments"
        i += 2 if args[i] in LOG_VALUE_OPTIONS else 1
    if "--last" in args:
        if "--start" in args or "--end" in args:
            return False, "use either --last or --start/--end"
        secs = _duration_seconds(_option(args, "--last"))
        if secs is None or secs > MAX_LOG_WINDOW_S:
            return False, "--last must be at most 3h"
    elif "--start" in args and "--end" in args:
        start, end = _log_time(_option(args, "--start")), _log_time(_option(args, "--end"))
        if start is None or end is None or (start.tzinfo is None) != (end.tzinfo is None):
            return False, "--start/--end must be 'YYYY-MM-DD HH:MM:SS' (same form, optional +zzzz offset)"
        span = (end - start).total_seconds()
        if not 0 < span <= MAX_LOG_WINDOW_S:
            return False, "--start/--end window must be positive and at most 3h"
    else:
        return False, "'log show' requires --last <N>[s|m|h] (max 3h) or --start and --end (max 3h apart)"
    predicates = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--predicate"]
    if len(predicates) != 1 or predicates[0].strip() != 'process == "Music"':
        return False, 'log show requires --predicate \'process == "Music"\''
    return True, ""


def validate_argv(argv):
    """Returns (ok, reason). Only commands that cannot change system state are allowed."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return False, "argv must be a non-empty list of strings"
    if any("\x00" in a or len(a) > 2000 for a in argv):
        return False, "invalid argument"
    name, args = argv[0], argv[1:]
    if name == "log":
        if not args or args[0] != "show":
            return False, "only 'log show' is allowed"
        return validate_log_show(args)
    if name == "system_profiler":
        if args != ["SPAudioDataType", "-json"]:
            return False, "system_profiler is limited to: SPAudioDataType -json"
        return True, ""
    if name == "sw_vers":
        return (not args, "sw_vers accepts no arguments")
    if name == "pmset":
        if not args or args[0] != "-g":
            return False, "only 'pmset -g ...' is allowed"
        return True, ""
    if name == "ratecue":
        if args not in RATECUE_READONLY:
            return False, "allowed ratecue subcommands: " + "; ".join(" ".join(a) for a in RATECUE_READONLY)
        return True, ""
    allowed = sorted(list(BINARIES) + list(OPTIONAL_BINARIES))
    return False, f"command not allowed; allowed: {', '.join(allowed)}"


def resolve_binary(name):
    if name in BINARIES:
        return BINARIES[name]
    for path in OPTIONAL_BINARIES.get(name, []):
        path = os.path.expanduser(path)
        if os.path.exists(path):
            # RateCue reads its version from the app it lies in. Up to 0.10.0 it looks for that app where it was
            # started from, so through install.sh's link --version ends with an error. The real path does for every version.
            return os.path.realpath(path)
    return shutil.which(name) if name != "ratecue" else None


def run_cmd(argv):
    ok, reason = validate_argv(argv)
    if not ok:
        return {"ok": False, "error": reason}
    binary = resolve_binary(argv[0])
    if not binary:
        return {"ok": False, "error": f"{argv[0]} is not installed"}
    try:
        out = subprocess.run([binary] + argv[1:], capture_output=True, text=True, timeout=CMD_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {CMD_TIMEOUT}s; narrow the request"}
    except OSError as e:
        return {"ok": False, "error": f"could not run {argv[0]}: {e}"}
    text = (out.stdout or "") + (("\n[stderr]\n" + out.stderr) if out.stderr else "")
    if argv[0] == "system_profiler" and out.returncode == 0:
        try:
            text = _safe_audio_profile(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {"ok": False, "error": "system_profiler returned an unexpected audio report"}
    text = redact_titles(text)
    truncated = len(text) > MAX_OUTPUT
    return {"ok": out.returncode == 0, "exit_code": out.returncode, "truncated": truncated,
            "output": text[:MAX_OUTPUT]}


def _safe_audio_profile(text):
    allowed = {
        "coreaudio_default_audio_output_device",
        "coreaudio_device_output",
        "coreaudio_device_srate",
        "coreaudio_device_transport",
        "coreaudio_device_type",
    }
    found = []

    def walk(value):
        if isinstance(value, dict):
            safe = {key: item for key, item in value.items() if key in allowed}
            if safe:
                found.append(safe)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(json.loads(text))
    return json.dumps({"audio": found}, sort_keys=True)


def run_sql(query):
    q = (query or "").strip().rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", q) or ";" in q:
        return {"ok": False, "error": "only a single SELECT/WITH statement is allowed"}
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    conn.execute("PRAGMA query_only=ON")
    def authorize(action, table, column, database, source):
        del database
        if action == sqlite3.SQLITE_READ and table in PRIVATE_TABLES and source != "prediction_metrics":
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ and str(column or "").lower() in SENSITIVE_COLUMNS:
            return sqlite3.SQLITE_DENY
        if action in (
            sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
            sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_CREATE_INDEX,
            sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_TEMP_INDEX,
            sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
            sqlite3.SQLITE_CREATE_TEMP_VIEW, sqlite3.SQLITE_CREATE_TRIGGER,
            sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_DROP_INDEX,
            sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_TEMP_INDEX,
            sqlite3.SQLITE_DROP_TEMP_TABLE, sqlite3.SQLITE_DROP_TEMP_TRIGGER,
            sqlite3.SQLITE_DROP_TEMP_VIEW, sqlite3.SQLITE_DROP_TRIGGER,
            sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_ALTER_TABLE,
            sqlite3.SQLITE_REINDEX,
        ):
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and str(table or column or "").lower() in PRIVATE_SQL_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    conn.set_authorizer(authorize)
    deadline = time.time() + SQL_TIMEOUT
    conn.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
    try:
        cur = conn.execute(q)
        cols = [c[0] for c in cur.description or []]
        rows = cur.fetchmany(MAX_ROWS + 1)
    except sqlite3.Error as e:
        return {"ok": False, "error": f"sqlite: {e}"}
    finally:
        conn.close()
    # Rows the collector stored before it redacted titles itself still hold them.
    rows = [tuple(redact_titles(cell) for cell in row) for row in rows[:MAX_ROWS + 1]]
    return {"ok": True, "columns": cols, "rows": rows[:MAX_ROWS], "truncated": len(rows) > MAX_ROWS}


def handle(raw):
    try:
        req = json.loads(base64.b64decode(raw.strip(), validate=True))
    except Exception:
        return {"ok": False, "error": "request must be base64-encoded JSON"}
    op = req.get("op")
    if op == "sql":
        return run_sql(req.get("query"))
    if op == "cmd":
        return run_cmd(req.get("argv"))
    if op == "ping":
        return {"ok": True, "db_exists": os.path.exists(DB_PATH)}
    return {"ok": False, "error": "unknown op; use sql, cmd or ping"}


def main():
    raw = os.environ.get("SSH_ORIGINAL_COMMAND") or (sys.argv[1] if len(sys.argv) > 1 else "")
    result = handle(raw)
    out = json.dumps(result, default=str)
    if len(out) > MAX_OUTPUT * 2:
        out = json.dumps({"ok": False, "error": "response too large; add LIMIT or narrow the query"})
    print(out)


if __name__ == "__main__":
    main()
