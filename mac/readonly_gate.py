#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Forced-command SSH gate for the StreamWatch agent.

The LLM box's SSH key is installed with command="... readonly_gate.py",restrict so it can only
run the read-only operations below. Requests arrive as base64-encoded JSON in SSH_ORIGINAL_COMMAND:
  {"op": "sql", "query": "SELECT ..."}       read-only query against a copy of what the agent may read of the
                                             collector database (see PERMITTED)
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
import urllib.parse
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
# What the agent may read of the collector's database: these tables with these columns, and the rows that four of
# its views give. A question is never asked of the database itself. It is asked of a copy in memory that is made for
# that question and holds these and nothing else. A track's title, artist, album and persistent ID, a snapshot's raw
# JSON, a device's name and the three tables of the predictor (prediction_events, track_format_cache,
# track_transitions) are not in it, so no way of asking finds them. The agent's own description of the database,
# PLAYBACK_SCHEMA in llm-box/agent.py, names the same tables and columns, and a test holds the two together.
PERMITTED = {
    "raw_log": ("id", "ts", "subsystem", "category", "message"),
    "format_events": ("id", "ts", "source", "priority", "sample_rate_hz", "bit_depth", "codec_hint", "raw_message",
                      "lifecycle"),
    "lifecycle_events": ("id", "ts", "lifecycle", "kind", "start_ts", "sample_rate_hz", "bit_depth", "audio_format",
                         "rendition", "raw_message"),
    "ratecue_status": ("id", "ts", "snapshot_ts", "menu_title", "display_rate_hz", "display_depth", "certainty",
                       "publication_status", "correlated_depth", "most_likely_depth", "posterior24",
                       "evidence_available", "conflict", "log_evidence_status", "playback_state", "rate_detection_ms",
                       "depth_detection_ms", "provenance", "sound_check_level", "bits_kept", "master_loudness",
                       "master_loudest_passage", "master_true_peak"),
    "playback_events": ("id", "ts", "kind", "state", "duration", "position", "track_class"),
    "queue_predictions": ("id", "ts", "lifecycle", "stage", "sample_rate_hz", "bit_depth"),
    "device_state": ("id", "ts", "sample_rate_hz", "transport", "output_channels", "seen_until"),
    "dac_checks": ("id", "ts", "previous_rate_hz", "rate_hz", "outcome", "light_rate_hz", "light_confidence",
                   "light_delay_s", "click_offset_s"),
    "collector_health": ("ts", "component", "message"),
    # The views. The copy has the rows they give at that moment, as tables of the same names.
    "track_formats": ("playback_id", "started", "started_local", "est_start", "duration", "track_class",
                      "stream_sample_rate_hz", "stream_bit_depth", "format_sources", "codec_hints", "decoder_rate_hz",
                      "decoder_bit_depth", "decoder_audio_format", "decoder_lifecycle", "decoder_start_offset_s",
                      "decoder_report_delay_s", "decoder_competing", "decoder_competing_depths", "ls_rate_hz",
                      "ls_bit_depth", "ls_codec_hint", "ratecue_title", "ratecue_rate_hz", "ratecue_depth",
                      "ratecue_publication", "ratecue_posterior24", "ratecue_log_status", "ratecue_depth_ms",
                      "ratecue_vs_decoder", "ls_vs_decoder", "ratecue_rate_vs_decoder", "ls_rate_vs_decoder",
                      "ratecue_format_reported", "device_sample_rate_hz", "device_transport", "device_sample_age_s"),
    "track_masters": ("playback_id", "started", "started_local", "duration", "loudness", "loudest_passage",
                      "true_peak", "peaks_above_average", "peaks_above_passage", "kind", "level", "bits_kept",
                      "track_depth"),
    "prediction_metrics": ("metric_date", "horizon", "prediction_count", "pending_count", "sequence_hits",
                           "sequence_misses", "rate_hits", "rate_misses", "depth_hits", "depth_misses",
                           "mean_sequence_confidence", "mean_observed_after_s"),
    "queue_prediction_metrics": ("metric_date", "stage", "prediction_count", "unresolved_count", "format_hits",
                                 "format_misses", "rate_misses", "depth_misses", "played_lossy", "lead_under_1s",
                                 "mean_lead_s", "min_lead_s"),
}
# The collector's indexes on those tables, for a question that joins them or asks for a span of time.
COPY_INDEXES = {
    "raw_log": (("ts",),), "format_events": (("ts",),),
    "lifecycle_events": (("ts",), ("start_ts",), ("lifecycle", "ts")),
    "ratecue_status": (("ts",),), "playback_events": (("ts",),), "queue_predictions": (("lifecycle", "ts"),),
    "device_state": (("ts",),), "dac_checks": (("ts",),),
    "track_formats": (("playback_id",),), "track_masters": (("playback_id",),),
}
COPY_CLEANER = "streamwatch_clean"
PRIVATE_SQL_FUNCTIONS = {"load_extension", "readfile", "writefile", COPY_CLEANER}
# What a question may do: select, read the copy's tables, call functions and use a recursive table expression.
# Anything else is refused, whatever it is called: a pragma, a transaction, a write, another database.
READING = (sqlite3.SQLITE_SELECT, getattr(sqlite3, "SQLITE_RECURSIVE", 33))
HOME = os.path.expanduser("~")
OTHER_HOMES = re.compile(r"/(Users|home)/(?!Shared/)[^/\s'\":;,)]+")
# A file's address names the file, and a track's file is named after the track.
FILE_ADDRESS = re.compile(r"file://[^\s'\"<>]*")


# Music logs the track title inside its mediaFormatinfo record. macOS writes <private> there unless a
# log-privacy profile is installed; with one, the title is in the log. It is the only track metadata in
# the records StreamWatch reads, and it never needs to leave the collector.
TITLE_RE = re.compile(r"(mediaFormatinfo ')(.*?)(' , (?=[A-Za-z]+[,:])|$)", re.S)


def redact_titles(text):
    """Replaces the track title in Music's mediaFormatinfo records with a placeholder."""
    if not isinstance(text, str) or "mediaFormatinfo '" not in text:
        return text
    return TITLE_RE.sub(lambda m: m.group(1) + "<title>" + m.group(3), text)


def without_private_text(text):
    """What a text of the copy holds: the track title in Music's mediaFormatinfo record replaced, a file's address
    left out, and the path of a home folder, which has an account's name in it, shortened. The collector's own
    messages name its files. Bytes are read as the text they may be, and come back as they were if nothing is found."""
    if isinstance(text, (bytes, bytearray)):
        read = bytes(text).decode("utf-8", "replace")
        cleaned = without_private_text(read)
        return text if cleaned == read else cleaned
    if not isinstance(text, str):
        return text
    text = FILE_ADDRESS.sub("file://<path>", redact_titles(text))
    if len(HOME) > 1 and HOME in text:
        text = text.replace(HOME, "~")
    return OTHER_HOMES.sub(lambda m: f"/{m.group(1)}/<user>", text)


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


def _reads(query):
    """The permitted tables that a question names. A table it reads is named in its text, so this leaves none out. One
    that is named and not read costs the time to copy it and nothing else."""
    return {table for table in PERMITTED
            if re.search(rf"(?i)(?<![A-Za-z0-9_]){table}(?![A-Za-z0-9_])", query)}


def copy_for(query, deadline):
    """A database in memory with the permitted tables and columns as the collector's database has them at this moment,
    and nothing else of it. Every permitted table is there. Those the question names have their rows, with every text
    passed through without_private_text. The collector's database is attached for the copying alone and is gone again
    before this returns: the question is never compiled or run while it is there."""
    conn = sqlite3.connect("file::memory:", uri=True, isolation_level=None)
    try:
        conn.create_function(COPY_CLEANER, 1, without_private_text, deterministic=True)
        conn.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
        source = "file:" + urllib.parse.quote(os.path.abspath(DB_PATH)) + "?mode=ro"
        conn.execute("ATTACH DATABASE ? AS collector", (source,))
        needed = _reads(query)
        marks = ["mediaFormatinfo '", "/Users/", "/home/", "file://"] + ([HOME] if len(HOME) > 1 else [])
        conn.execute("BEGIN")
        try:
            for table, permitted in PERMITTED.items():
                there = {row[1]: row for row in conn.execute(f"PRAGMA collector.table_info({table})")}
                columns = [column for column in permitted if column in there]
                if not columns:
                    continue  # A database from before this table: the question gets SQLite's own "no such table".
                keys = [column for column in there if there[column][5]]
                conn.execute(f"CREATE TABLE main.{table} (" + ", ".join(
                    f"{column} {there[column][2]}"
                    + (" PRIMARY KEY" if keys == [column] and there[column][2].upper() == "INTEGER" else "")
                    for column in columns) + ")")
                if table not in needed:
                    continue
                # A number cannot name anything. Any other value is looked at, and changed where it has a mark. What
                # a value is counts here, not what its column is declared to hold: SQLite keeps a text in either.
                marked = " OR ".join("instr({0}, ?)" for _ in marks)
                given = [f"CASE WHEN typeof({{0}}) IN ('text', 'blob') AND ({marked}) THEN {COPY_CLEANER}({{0}}) "
                         f"ELSE {{0}} END".format(column) for column in columns]
                conn.execute(f"INSERT INTO main.{table} ({', '.join(columns)}) SELECT {', '.join(given)} "
                             f"FROM collector.{table}", marks * len(columns))
                for index in COPY_INDEXES.get(table, ()):
                    if all(column in columns for column in index):
                        name = f"{table}_{'_'.join(index)}"
                        conn.execute(f"CREATE INDEX main.{name} ON {table} ({', '.join(index)})")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("DETACH DATABASE collector")
        # Nothing but the copy may be left to ask: one database, in memory, with no file behind it.
        left = [(row[1], row[2]) for row in conn.execute("PRAGMA database_list") if row[1] != "temp" or row[2]]
        if left != [("main", "")]:
            raise sqlite3.OperationalError("the copy is not alone")
        conn.execute("PRAGMA query_only=ON")
    except BaseException:
        conn.close()
        raise
    return conn


def run_sql(query):
    q = (query or "").strip().rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", q) or ";" in q:
        return {"ok": False, "error": "only a single SELECT/WITH statement is allowed"}
    deadline = time.time() + SQL_TIMEOUT
    try:
        conn = copy_for(q, deadline)
    except sqlite3.Error:
        # SQLite's own words are not passed on here: where it cannot open the database it names the file's place.
        if time.time() > deadline:
            return {"ok": False, "error": f"timed out after {SQL_TIMEOUT}s while reading the collector database"}
        return {"ok": False, "error": "the collector database could not be read"}
    readable = set(PERMITTED) | {"sqlite_master", "sqlite_schema"}

    def authorize(action, first, second, database, source):
        del source
        if action in READING:
            return sqlite3.SQLITE_OK
        # SQLite names no database where a table is read and no column of it, as in count(*).
        if action == sqlite3.SQLITE_READ and database in ("main", None) and first in readable:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and str(second or first or "").lower() not in PRIVATE_SQL_FUNCTIONS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    conn.set_authorizer(authorize)
    try:
        cur = conn.execute(q)
        cols = [c[0] for c in cur.description or []]
        rows = cur.fetchmany(MAX_ROWS + 1)
    except sqlite3.Error as e:
        return {"ok": False, "error": f"sqlite: {e}"}
    finally:
        conn.close()
    # The copy's texts were cleaned as it was made. This is the same look once more, at what goes out.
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
