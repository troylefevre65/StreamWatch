#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Clone an archived agent database and seed the fixed model-comparison leads."""
import argparse
import os
import sqlite3
import sys
import time


EVAL_MARKER = "[MODEL EVALUATION]"
LEADS = [
    (
        "Evaluate operator-selected organic/restart pair A from track_formats and lifecycle_events. "
        "Compare starts, timing, publication state and evidence. Record only supported conclusions."
    ),
    (
        "Evaluate operator-selected organic/restart pair B from track_formats and lifecycle_events. "
        "Compare starts, timing, publication state and evidence. Record only supported conclusions."
    ),
    (
        "Review the archived proposal and findings concerning a selected decoder lifecycle "
        "being incorrectly treated as competing with itself. Determine whether the draft "
        "proposal is supported; reject or revise it with a specific reason."
    ),
    (
        "Read Sources/RateCuePlatform/MusicLogEvidence.swift from the local RateCue mirror. "
        "Identify the same-rate start bound and the boundary-report exception, citing the "
        "exact code behavior rather than relying on prior findings."
    ),
]


def clone_database(source, target):
    source = os.path.abspath(os.path.expanduser(source))
    target = os.path.abspath(os.path.expanduser(target))
    if source == target:
        raise RuntimeError("Source and evaluation databases must be different")
    if not os.path.isfile(source):
        raise RuntimeError(f"Archived source database does not exist: {source}")
    if os.path.exists(target):
        raise RuntimeError(f"Evaluation database already exists; remove or choose another path: {target}")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    source_db = sqlite3.connect(source)
    target_db = sqlite3.connect(target)
    try:
        source_db.backup(target_db)
    finally:
        target_db.close()
        source_db.close()


def seed(target):
    db = sqlite3.connect(target)
    try:
        required = {"leads", "kv", "cycles"}
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = required - tables
        if missing:
            raise RuntimeError(f"Source is not a StreamWatch agent database; missing tables: {sorted(missing)}")
        db.execute("DELETE FROM leads WHERE rationale = ?", (EVAL_MARKER,))
        # What is left of a limit of cycles is the source's, not this trial's.
        db.execute("DELETE FROM kv WHERE k = 'cycle_limit'")
        now = time.time()
        for question in LEADS:
            db.execute(
                "INSERT INTO leads(ts, question, rationale, priority, status, attempts, notes, updated) "
                "VALUES (?, ?, ?, ?, 'open', 0, NULL, ?)",
                (now, question, EVAL_MARKER, 99, now),
            )
        db.commit()
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", help="Archived StreamWatch agent database to clone")
    parser.add_argument("target", help="New isolated evaluation database")
    args = parser.parse_args()
    try:
        clone_database(args.source, args.target)
        seed(args.target)
    except (RuntimeError, sqlite3.Error) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print(f"Seeded {len(LEADS)} model-evaluation leads in {os.path.abspath(args.target)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
