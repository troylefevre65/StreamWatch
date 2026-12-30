# SPDX-License-Identifier: GPL-3.0-only
import base64
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from email.message import Message
from unittest import mock
from urllib.error import HTTPError


ROOT = pathlib.Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(ROOT / "mac"))  # The collector finds masters.py beside it.
collector = load("streamwatch_collector", "mac/collector.py")
masters = collector.masters
gate = load("streamwatch_gate", "mac/readonly_gate.py")

try:
    import openai  # noqa: F401
except ImportError:
    fake_openai = types.ModuleType("openai")
    fake_openai.OpenAI = object
    fake_openai.Timeout = lambda timeout, connect: types.SimpleNamespace(read=timeout, connect=connect)
    sys.modules["openai"] = fake_openai

agent = load("streamwatch_agent", "llm-box/agent.py")
smoke = load("streamwatch_smoke", "llm-box/model_smoke_test.py")
model_eval_seed = load("streamwatch_model_eval_seed", "llm-box/model_eval_seed.py")


def through_the_gate(path):
    """Asks the gate as the agent does: the request goes in as text, and the answer comes back as the line it prints."""
    def call(request):
        raw, said = base64.b64encode(json.dumps(request).encode()).decode(), io.StringIO()
        with mock.patch.object(gate, "DB_PATH", str(path)), contextlib.redirect_stdout(said), \
                mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": raw}):
            gate.main()
        return json.loads(said.getvalue())
    return call


class CollectorTests(unittest.TestCase):
    def test_prediction_model_scores_one_and_two_track_sequences_without_exposing_ids(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "streamwatch.db"
            store = collector.Store(str(path))
            model = collector.PredictionModel(store)

            def start(playback_id, track_id, rate, depth, at):
                self.assertEqual(
                    store.insert(
                        "playback_events", ts=at, kind="track_start", state="playing",
                        name=f"private {track_id}", artist="private", album="private",
                        persistent_id=track_id, duration=300.0, position=0.0, track_class="stream",
                    ),
                    playback_id,
                )
                store.insert(
                    "lifecycle_events", ts=at + 0.5, lifecycle=f"{track_id}-life",
                    kind="report", start_ts=at, sample_rate_hz=rate, bit_depth=depth,
                    audio_format="alac", rendition=None, raw_message="private report",
                )
                model.observe_start(playback_id, track_id, at)

            start(1, "A-private", 44100, 16, 10.0)
            start(2, "B-private", 96000, 24, 20.0)
            start(3, "C-private", 48000, 24, 30.0)
            start(4, "A-private", 44100, 16, 40.0)
            rows = store.conn.execute("""
                SELECT horizon, predicted_rate_hz, predicted_bit_depth, sequence_confidence, outcome
                FROM prediction_events WHERE anchor_playback_id=4 ORDER BY horizon
            """).fetchall()
            self.assertEqual(rows, [
                (1, 96000.0, 24, 1.0, "pending"),
                (2, 48000.0, 24, 1.0, "pending"),
            ])

            start(5, "B-private", 96000, 24, 50.0)
            start(6, "C-private", 48000, 24, 60.0)
            metrics = store.conn.execute("""
                SELECT horizon, sequence_hits, sequence_misses, rate_hits, depth_hits
                FROM prediction_metrics ORDER BY horizon
            """).fetchall()
            self.assertEqual(metrics, [(1, 2, 0, 2, 2), (2, 1, 0, 1, 1)])
            old = gate.DB_PATH
            gate.DB_PATH = str(path)
            try:
                exposed = gate.run_sql(
                    "SELECT metric_date, horizon, sequence_hits, sequence_misses, "
                    "rate_hits, rate_misses, depth_hits, depth_misses "
                    "FROM prediction_metrics"
                )
                self.assertTrue(exposed["ok"], exposed.get("error"))
                denied = gate.run_sql(
                    "SELECT predicted_persistent_id FROM prediction_events LIMIT 1"
                )
                self.assertFalse(denied["ok"])
                for private_table in (
                    "prediction_events", "track_format_cache", "track_transitions"
                ):
                    denied_table = gate.run_sql(
                        f"SELECT * FROM {private_table} LIMIT 1"
                    )
                    self.assertFalse(denied_table["ok"])
            finally:
                gate.DB_PATH = old
            store.conn.close()

    def store_with_starts(self, temp, count):
        """A store with `count` tracks played one after another, with the records Music logs for each."""
        store = collector.Store(str(pathlib.Path(temp) / f"starts-{count}.db"))
        for number in range(count):
            at, track = 1000.0 + 200 * number, f"track-{number}"
            rate, depth = ((44100, 16), (96000, 24), (48000, 24))[number % 3]
            store.insert("playback_events", ts=at + 1, kind="track_start", state="playing", persistent_id=track,
                         duration=190.0 + number % 7, position=1.0, track_class="stream")
            for beat in range(3):
                store.insert("playback_events", ts=at + 60 * (beat + 1), kind="heartbeat", state="playing",
                             persistent_id=track, duration=190.0 + number % 7, position=60.0 * (beat + 1))
            # Music makes the next item during a track, so two items start near each other now and then.
            for item, offset in ((track, 0.0), (f"next-{number}", 2.0 + number % 3)):
                for kind in ("start", "render"):
                    store.insert("lifecycle_events", ts=at + offset, lifecycle=item, kind=kind, start_ts=at + offset)
            for report in range(4):
                store.insert("lifecycle_events", ts=at + 0.3 + 40 * report, lifecycle=track, kind="report",
                             start_ts=at, sample_rate_hz=rate, bit_depth=depth, audio_format="alac")
            for source, priority in (("music.audioCapabilities", 8), ("coremedia.AudioQueue", 2)):
                store.insert("format_events", ts=at + 0.2, source=source, priority=priority,
                             sample_rate_hz=rate, bit_depth=depth)
        return store

    def steps(self, store, work):
        """How many thousand steps SQLite takes for `work`. Unlike the time, that is the same on every machine."""
        taken = [0]

        def count():
            taken[0] += 1

        store.conn.set_progress_handler(count, 1000)
        try:
            work()
        finally:
            store.conn.set_progress_handler(None, 0)
        return max(taken[0], 1)

    def test_a_track_start_costs_the_same_however_many_there_were_before(self):
        """The refresh went through every start in the database: 24 s of work at each start after a month."""
        with tempfile.TemporaryDirectory() as temp:
            costs = {}
            for count in (100, 400):
                store = self.store_with_starts(temp, count)
                model = collector.PredictionModel(store)
                costs[count] = self.steps(store, model._refresh_cache)
                store.conn.close()
            self.assertLess(costs[400], 1.5 * costs[100], costs)

    def test_track_formats_reads_the_records_near_each_start_and_not_all_of_them(self):
        """Four times the starts are four times the work, and not sixteen times."""
        with tempfile.TemporaryDirectory() as temp:
            costs = {}
            for count in (100, 400):
                store = self.store_with_starts(temp, count)
                costs[count] = self.steps(
                    store, lambda: store.conn.execute("SELECT * FROM track_formats").fetchall())
                store.conn.close()
            self.assertLess(costs[400], 7 * costs[100], costs)

    def test_the_refresh_takes_from_the_last_starts_what_the_view_says_of_them(self):
        with tempfile.TemporaryDirectory() as temp:
            store = self.store_with_starts(temp, 100)
            model = collector.PredictionModel(store)
            store.conn.execute("DELETE FROM track_format_cache")
            model._refresh_cache()
            cached = store.conn.execute("""
                SELECT playback_id, sample_rate_hz, bit_depth, sources FROM track_format_cache ORDER BY playback_id
            """).fetchall()
            viewed = store.conn.execute("""
                SELECT playback_id, stream_sample_rate_hz, stream_bit_depth, format_sources FROM track_formats
                WHERE playback_id IN (
                  SELECT id FROM playback_events WHERE kind='track_start' ORDER BY id DESC LIMIT 64)
                ORDER BY playback_id
            """).fetchall()
            store.conn.close()
        self.assertEqual(len(cached), 64)
        self.assertEqual(cached, viewed)

    def test_prediction_model_bootstraps_existing_private_history(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "streamwatch.db"
            store = collector.Store(str(path))
            formats = {
                "A-private": (44100, 16),
                "B-private": (96000, 24),
                "C-private": (48000, 24),
            }
            for playback_id, (track_id, at) in enumerate(
                (("A-private", 10.0), ("B-private", 20.0), ("C-private", 30.0)), start=1
            ):
                rate, depth = formats[track_id]
                store.insert(
                    "playback_events", ts=at, kind="track_start", state="playing",
                    name=track_id, artist="private", album="private",
                    persistent_id=track_id, duration=300.0, position=0.0, track_class="stream",
                )
                store.insert(
                    "lifecycle_events", ts=at + 0.5, lifecycle=f"{track_id}-life",
                    kind="report", start_ts=at, sample_rate_hz=rate, bit_depth=depth,
                    audio_format="alac", rendition=None, raw_message="private report",
                )

            model = collector.PredictionModel(store)
            current = store.insert(
                "playback_events", ts=40.0, kind="track_start", state="playing",
                name="A-private", artist="private", album="private",
                persistent_id="A-private", duration=300.0, position=0.0, track_class="stream",
            )
            model.observe_start(current, "A-private", 40.0)
            rows = store.conn.execute("""
                SELECT horizon, predicted_rate_hz, predicted_bit_depth
                FROM prediction_events WHERE anchor_playback_id=? ORDER BY horizon
            """, (current,)).fetchall()
            self.assertEqual(rows, [(1, 96000.0, 24), (2, 48000.0, 24)])
            store.conn.close()

    def test_same_track_restarts_are_new_starts(self):
        key = ("id", "title", "artist", "album")
        self.assertTrue(collector.is_track_start("playing", "title", key, 0.2, key, 42.0, "playing"))
        self.assertTrue(collector.is_track_start("playing", "title", key, 0.2, key, 42.0, "paused"))
        self.assertFalse(collector.is_track_start("playing", "title", key, 44.0, key, 42.0, "playing"))
        self.assertFalse(collector.is_track_start("paused", "title", key, 42.0, key, 42.0, "playing"))

    def test_parser_keeps_lifecycle_and_report_together(self):
        parser = collector.FormatParser()
        start = " <0xabc|I/NDR.01> fpfs_StartTrackPlaying playback switches"
        report = (" <0xabc|I/NDR.01> fpfs_ReportAudioPlaybackThroughFigLog "
                  "[SampleRate 96000] [BitDepth 24] [AudioFormat alac]")
        self.assertEqual(parser.feed(100.0, start)[0][1]["kind"], "start")
        rows = parser.feed(105.0, report)
        self.assertEqual(rows[0][1]["start_ts"], 100.0)
        self.assertEqual(rows[0][1]["bit_depth"], 24)

    def test_view_counts_reportless_competing_start_and_bounds_device_age(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            store.insert(
                "playback_events", ts=100.0, kind="track_start", state="playing",
                name="private title", artist="private artist", album="private album",
                persistent_id="private id", duration=600.0, position=0.0, track_class="track",
            )
            store.insert(
                "playback_events", ts=200.0, kind="track_start", state="playing",
                name="second", artist="artist", album="album", persistent_id="id-2",
                duration=600.0, position=0.0, track_class="track",
            )
            store.insert(
                "lifecycle_events", ts=99.0, lifecycle="A|I/NDR.01", kind="start",
                start_ts=None, sample_rate_hz=None, bit_depth=None, audio_format=None,
                rendition=None, raw_message="start a",
            )
            store.insert(
                "lifecycle_events", ts=100.5, lifecycle="B|I/NDR.01", kind="start",
                start_ts=None, sample_rate_hz=None, bit_depth=None, audio_format=None,
                rendition=None, raw_message="competing start",
            )
            store.insert(
                "lifecycle_events", ts=105.0, lifecycle="A|I/NDR.01", kind="report",
                start_ts=99.0, sample_rate_hz=96000.0, bit_depth=24, audio_format="alac",
                rendition=None, raw_message="report",
            )
            store.insert(
                "device_state", ts=70.0, name="private device", sample_rate_hz=96000.0,
                transport="USB", output_channels=2, raw_json="{}",
            )
            cursor = store.conn.execute("SELECT * FROM track_formats WHERE playback_id = 1")
            row = dict(zip([column[0] for column in cursor.description], cursor.fetchone()))
            self.assertEqual(row["decoder_competing"], 2)
            self.assertEqual(row["decoder_competing_depths"], 1)
            self.assertEqual(row["device_sample_age_s"], 30.0)
            cursor = store.conn.execute("SELECT * FROM track_formats WHERE playback_id = 2")
            stale = dict(zip([column[0] for column in cursor.description], cursor.fetchone()))
            self.assertIsNone(stale["device_sample_rate_hz"])
            store.conn.close()


class DeviceStateTests(unittest.TestCase):
    """What the output device was set to while a track played."""

    DEVICE = {"_name": "private device", "coreaudio_device_srate": 44100, "coreaudio_device_transport": "coreaudio_device_type_usb",
              "coreaudio_device_output": 2}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = pathlib.Path(temp.name) / "streamwatch.db"
        self.store = collector.Store(str(self.path))
        self.addCleanup(lambda: self.store.conn.close())

    def state(self, ts, seen_until, rate):
        self.store.insert("device_state", ts=ts, seen_until=seen_until, name="private device", sample_rate_hz=rate, transport="USB")

    def plays(self, *starts):
        for place, start in enumerate(starts):
            self.store.insert("playback_events", ts=start, kind="track_start", state="playing", name="title", persistent_id=str(place),
                              duration=200.0 + place, position=0.0)
        return self.store.conn.execute("SELECT device_sample_rate_hz, device_sample_age_s FROM track_formats ORDER BY playback_id").fetchall()

    def test_a_state_that_goes_on_has_one_row_with_the_time_it_was_last_seen(self):
        watcher = collector.Collector(self.store)
        rows = lambda: self.store.conn.execute("SELECT ts, seen_until, sample_rate_hz FROM device_state ORDER BY id").fetchall()
        for now in (1000.0, 1010.2, 1020.4):
            watcher.note_device(self.DEVICE, now)
        self.assertEqual(rows(), [(1000.0, 1020.4, 44100.0)])
        faster = dict(self.DEVICE, coreaudio_device_srate=96000)
        watcher.note_device(faster, 1030.6)
        self.assertEqual(rows(), [(1000.0, 1020.4, 44100.0), (1030.6, 1030.6, 96000.0)])
        # Nobody looked for a while. What the device did meanwhile is not known, though it is as it was.
        again = 1030.6 + collector.DEVICE_GAP + 1
        watcher.note_device(faster, again)
        self.assertEqual(rows()[1:], [(1030.6, 1030.6, 96000.0), (again, again, 96000.0)])

    def test_the_collector_looks_again_and_again(self):
        watcher = collector.Collector(self.store)
        looks = [self.DEVICE, None, self.DEVICE, RuntimeError("no answer"), self.DEVICE]
        def look():
            if not looks:
                watcher.stop.set()
                return None
            seen = looks.pop(0)
            if isinstance(seen, Exception):
                raise seen
            return seen
        with mock.patch.object(collector, "DEVICE_INTERVAL", 0), mock.patch.object(watcher, "default_output_device", look):
            watcher.device_loop()
        (first, last, count), = self.store.conn.execute("SELECT min(ts), max(seen_until), count(*) FROM device_state")
        self.assertEqual(count, 1)
        self.assertGreater(last, first)
        self.assertEqual(self.store.conn.execute("SELECT component, message FROM collector_health WHERE component = 'device'").fetchall(),
                         [("device", "no answer")])

    def test_a_play_has_what_the_device_was_set_to_while_it_played(self):
        # Looked at just as the first track begins, when it still has the former one's rate, and then ten seconds later.
        self.state(900.0, 1000.1, 44100.0)
        self.state(1010.3, 1400.0, 96000.0)
        # The second track begins in the middle of that state. Nobody has looked since the third began.
        self.assertEqual(self.plays(1000.0, 1200.0, 1399.0), [(96000.0, -10.3), (96000.0, 0.0), (None, None)])

    def test_a_play_that_nobody_looked_at_the_device_in_has_none(self):
        self.state(900.0, 1000.1, 44100.0)
        self.state(1010.3, 1400.0, 96000.0)
        self.assertEqual(self.plays(1000.0, 1008.0), [(None, None), (96000.0, -2.3)])

    def test_a_state_first_seen_as_the_next_track_begins_is_that_tracks_alone(self):
        self.state(1008.0, 1018.0, 96000.0)
        self.assertEqual(self.plays(1000.0, 1008.0), [(None, None), (96000.0, 0.0)])

    def test_a_play_keeps_what_was_seen_in_it_when_the_next_one_changes_the_device(self):
        self.state(1004.0, 1004.0, 44100.0)
        self.state(1008.0, 1018.0, 96000.0)
        self.assertEqual(self.plays(1000.0, 1008.0), [(44100.0, -4.0), (96000.0, 0.0)])

    def test_a_change_up_to_fifteen_seconds_into_a_play_is_that_plays(self):
        self.state(1015.0, 1190.0, 96000.0)
        self.state(1215.1, 1400.0, 44100.0)
        # Fifteen seconds still count, and what was first seen after them does not.
        self.assertEqual(self.plays(1000.0, 1200.0), [(96000.0, -15.0), (None, None)])

    def test_a_state_from_before_its_end_was_kept_counts_for_half_a_minute(self):
        self.state(975.0, None, 44100.0)
        self.state(1208.0, None, 96000.0)
        # The change that was seen eight seconds into the second track is that track's.
        self.assertEqual(self.plays(1000.0, 1200.0, 1300.0), [(44100.0, 25.0), (96000.0, -8.0), (None, None)])

    def test_a_database_from_before_gets_the_column_and_the_gate_gives_it_with_no_name(self):
        old = self.path.with_name("old.db")
        conn = sqlite3.connect(old)
        conn.execute("CREATE TABLE device_state(id INTEGER PRIMARY KEY, ts REAL NOT NULL, name TEXT, sample_rate_hz REAL, transport TEXT, "
                     "output_channels INTEGER, raw_json TEXT)")
        conn.execute("INSERT INTO device_state(ts, name, sample_rate_hz) VALUES (1000.0, 'private device', 44100.0)")
        conn.commit()
        conn.close()
        collector.Store(str(old)).conn.close()
        call = through_the_gate(old)
        self.assertEqual(call({"op": "sql", "query": "SELECT ts, seen_until, sample_rate_hz FROM device_state"})["rows"], [[1000.0, None, 44100.0]])
        self.assertFalse(call({"op": "sql", "query": "SELECT seen_until, name FROM device_state"})["ok"])


class RateCueSnapshotTests(unittest.TestCase):
    def test_menu_title_is_read_in_both_formats(self):
        self.assertEqual(collector.parse_menu_title("96 kHz / 24-bit"), (96000.0, 24))
        self.assertEqual(collector.parse_menu_title("≈44.1 kHz / —"), (44100.0, None))
        self.assertEqual(collector.parse_menu_title("44.1 kHz / lossy"), (44100.0, None))
        self.assertEqual(collector.parse_menu_title("⚠ 176.4 kHz / 24-bit"), (176400.0, 24))
        self.assertEqual(collector.parse_menu_title("⚠ — / —"), (None, None))
        self.assertEqual(collector.parse_menu_title("RateCue"), (None, None))
        # Before RateCue 0.2.
        self.assertEqual(collector.parse_menu_title("≈96k / 24"), (96000.0, 24))
        self.assertEqual(collector.parse_menu_title("44.1k / 16"), (44100.0, 16))
        self.assertEqual(collector.parse_menu_title("≈96k / —"), (96000.0, None))

    def test_explicit_display_fields_win_over_the_title(self):
        row = collector.ratecue_row({
            "menuTitle": "24-bit", "certainty": "Confirmed by Music's decoder", "certaintyLevel": "decoderConfirmed",
            "displayRateHz": 96000, "displayBitDepth": 24, "displayLossy": False, "publicationStatus": "published",
        })
        self.assertEqual((row["display_rate_hz"], row["display_depth"]), (96000.0, 24))
        self.assertEqual(row["certainty"], "Confirmed by Music's decoder")
        lossy = collector.ratecue_row({
            "menuTitle": "44.1 kHz / lossy", "certaintyLevel": "decoderConfirmed",
            "displayRateHz": 44100, "displayBitDepth": None, "displayLossy": True,
        })
        self.assertEqual((lossy["display_rate_hz"], lossy["display_depth"]), (44100.0, None))
        # A snapshot from an earlier RateCue has only the title.
        old = collector.ratecue_row({"menuTitle": "≈44.1k / 16", "publicationStatus": "published"})
        self.assertEqual((old["display_rate_hz"], old["display_depth"]), (44100.0, 16))


class TrackBoundaryTests(unittest.TestCase):
    """track_formats credits each RateCue snapshot and decoder report to the track that was playing."""

    @staticmethod
    def start(store, ts, position, duration, track="track"):
        return store.insert(
            "playback_events", ts=ts, kind="track_start", state="playing", name=track, artist="a", album="b",
            persistent_id=track, duration=duration, position=position, track_class="track",
        )

    @staticmethod
    def report(store, ts, lifecycle, depth, start_ts=None, rate=44100.0):
        store.insert(
            "lifecycle_events", ts=ts, lifecycle=lifecycle, kind="report", start_ts=start_ts,
            sample_rate_hz=rate, bit_depth=depth, audio_format="qlac", rendition="Lossless", raw_message="report",
        )

    @staticmethod
    def snapshot(store, ts, depth, status="published", rate=44100.0):
        store.insert(
            "ratecue_status", ts=ts + 0.6, snapshot_ts=float(int(ts)), menu_title="title",
            display_rate_hz=rate, display_depth=depth, publication_status=status,
        )

    @staticmethod
    def capabilities(store, ts, rate, depth):
        store.insert(
            "format_events", ts=ts, source="music.audioCapabilities", priority=2, sample_rate_hz=rate,
            bit_depth=depth, raw_message="audioCapabilities",
        )

    @staticmethod
    def rows(store):
        cursor = store.conn.execute("SELECT * FROM track_formats ORDER BY started")
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def test_next_tracks_first_snapshot_is_not_credited_to_the_previous_track(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            # The collector polls every 2 s, so it sees each track 2.6 s after it began.
            first = self.start(store, 1002.6, 2.6, 240.0, "first")
            second = self.start(store, 1242.6, 2.6, 200.0, "second")
            self.report(store, 999.97, "A|I/AAA.01", 16, start_ts=980.0)
            self.report(store, 1239.97, "B|I/BBB.01", 24, start_ts=1221.0)
            # RateCue: unknown for a second, then the depth, for each track.
            self.snapshot(store, 1000.3, None, "priorOnly")
            self.snapshot(store, 1001.2, 16)
            self.snapshot(store, 1240.3, None, "priorOnly")
            self.snapshot(store, 1241.2, 24)
            rows = {row["playback_id"]: row for row in self.rows(store)}
            # The second track's first, still-unknown snapshot was taken before the collector saw that track.
            self.assertEqual(rows[first]["ratecue_depth"], 16)
            self.assertEqual(rows[first]["ratecue_vs_decoder"], "match")
            self.assertEqual(rows[second]["ratecue_depth"], 24)
            self.assertEqual(rows[second]["ratecue_vs_decoder"], "match")
            # The decoder report is found by its own time, however early the lifecycle began buffering.
            self.assertEqual(rows[first]["decoder_start_offset_s"], -20.0)
            self.assertEqual(rows[first]["decoder_report_delay_s"], -0.03)
            store.conn.close()

    def test_depth_lost_mid_track_is_what_ratecue_displayed_at_the_end(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            first = self.start(store, 1000.5, 0.5, 240.0, "first")
            self.start(store, 1240.5, 0.5, 200.0, "second")
            self.report(store, 1000.0, "A|I/AAA.01", 16)
            self.snapshot(store, 1001.2, 16)
            self.snapshot(store, 1100.0, None, "priorOnly")
            row = next(row for row in self.rows(store) if row["playback_id"] == first)
            self.assertEqual(row["ratecue_vs_decoder"], "ratecue_unknown")
            store.conn.close()

    def test_report_without_a_recorded_start_and_lossy_reports_are_scored(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            lossless = self.start(store, 1000.5, 0.5, 240.0, "lossless")
            lossy_shown = self.start(store, 1240.5, 0.5, 200.0, "lossy shown as 16")
            lossy_blank = self.start(store, 1440.5, 0.5, 210.0, "lossy shown blank")
            silent = self.start(store, 1650.5, 0.5, 180.0, "no report")
            self.report(store, 1000.0, "A|I/AAA.01", 24)          # the poll missed its start line
            self.report(store, 1240.0, "B|I/BBB.01", None)        # Music reported a zero depth
            self.report(store, 1440.0, "C|I/CCC.01", None)
            self.snapshot(store, 1001.0, 24)
            self.snapshot(store, 1241.0, 16)
            self.snapshot(store, 1441.0, None, "priorOnly")
            self.snapshot(store, 1651.0, 16)
            rows = {row["playback_id"]: row for row in self.rows(store)}
            self.assertEqual(rows[lossless]["ratecue_vs_decoder"], "match")
            self.assertEqual(rows[lossless]["decoder_bit_depth"], 24)
            # A lossy rendition has no source depth: displaying one is wrong, displaying none is right.
            self.assertEqual(rows[lossy_shown]["decoder_rate_hz"], 44100.0)
            self.assertIsNone(rows[lossy_shown]["decoder_bit_depth"])
            self.assertEqual(rows[lossy_shown]["ratecue_vs_decoder"], "MISMATCH")
            self.assertEqual(rows[lossy_blank]["ratecue_vs_decoder"], "match")
            self.assertEqual(rows[silent]["ratecue_vs_decoder"], "no_decoder")
            store.conn.close()

    def test_a_lossy_play_is_given_no_depth_of_another_stream(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            lossy = self.start(store, 1000.5, 0.5, 240.0, "lossy")
            silent = self.start(store, 1240.5, 0.5, 200.0, "no report")
            self.report(store, 1000.0, "A|I/AAA.01", None, rate=48000.0)
            self.capabilities(store, 1003.0, 44100.0, 24)       # Another stream's, 3 s after the start.
            self.capabilities(store, 1242.0, 44100.0, 24)
            # The next track was predicted to have the depth that a record nearby had.
            for playback in (lossy, silent):
                store.insert(
                    "prediction_events", predicted_at=990.0, anchor_playback_id=playback, horizon=1,
                    from_persistent_id="before", predicted_persistent_id="this", predicted_rate_hz=48000.0,
                    predicted_bit_depth=24, transition_observations=1, sequence_confidence=1.0, outcome="hit",
                    resolved_playback_id=playback, resolved_at=1000.0,
                )
            rows = {row["playback_id"]: row for row in self.rows(store)}
            self.assertEqual((rows[lossy]["stream_sample_rate_hz"], rows[lossy]["stream_bit_depth"]), (48000.0, None))
            # Without a report of Music's decoder the record nearby is the best there is.
            self.assertEqual((rows[silent]["stream_sample_rate_hz"], rows[silent]["stream_bit_depth"]), (44100.0, 24))
            metrics = store.conn.execute(
                "SELECT sum(rate_hits), sum(rate_misses), sum(depth_hits), sum(depth_misses) FROM prediction_metrics")
            # The lossy play counts for the rate alone.
            self.assertEqual(metrics.fetchone(), (1, 1, 1, 0))
            store.conn.close()

    def test_the_rates_are_compared_apart_from_the_depths(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            other = self.start(store, 1000.5, 0.5, 240.0, "another rate")
            same = self.start(store, 1240.5, 0.5, 200.0, "the same rate")
            unknown = self.start(store, 1440.5, 0.5, 210.0, "no rate")
            silent = self.start(store, 1650.5, 0.5, 180.0, "no report")
            self.report(store, 1000.0, "A|I/AAA.01", 24, rate=96000.0)
            self.report(store, 1240.0, "B|I/BBB.01", 24, rate=96000.0)
            self.report(store, 1440.0, "C|I/CCC.01", 24, rate=96000.0)
            for at, rate in ((1001.0, 44100.0), (1241.0, 96000.0), (1441.0, None), (1651.0, 44100.0)):
                self.snapshot(store, at, 24, rate=rate)
                self.capabilities(store, at, rate, 24)
            rows = {row["playback_id"]: row for row in self.rows(store)}

            def said(playback):
                return tuple(rows[playback][column] for column in (
                    "ratecue_vs_decoder", "ratecue_rate_vs_decoder", "ls_vs_decoder", "ls_rate_vs_decoder"))
            self.assertEqual(said(other), ("match", "MISMATCH", "match", "MISMATCH"))
            self.assertEqual(said(same), ("match", "match", "match", "match"))
            self.assertEqual(said(unknown), ("match", "ratecue_unknown", "match", "ls_no_rate"))
            self.assertEqual(said(silent), ("no_decoder", "no_decoder", "no_decoder", "no_decoder"))
            self.assertEqual([rows[each]["ratecue_format_reported"] for each in (other, same, unknown, silent)],
                             [0, 1, None, None])
            store.conn.close()

    def test_a_format_that_music_reported_for_another_stream_of_the_play_is_told(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            stepped = self.start(store, 1000.5, 0.5, 240.0, "a rendition changed while it played")
            depth = self.start(store, 1240.5, 0.5, 200.0, "that rate with another depth")
            late = self.start(store, 1440.5, 0.5, 210.0, "its own report came at its end")
            open_depth = self.start(store, 1650.5, 0.5, 180.0, "a depth that RateCue left open")
            self.report(store, 1000.0, "A|I/AAA.01", 24, rate=48000.0)
            self.report(store, 1015.8, "A|I/AAA.02", 24, rate=96000.0)
            self.snapshot(store, 1016.0, 24, rate=96000.0)
            self.report(store, 1240.0, "B|I/BBB.01", 16)
            self.report(store, 1260.0, "B|I/BBB.02", 16, rate=48000.0)
            self.snapshot(store, 1261.0, 24, rate=48000.0)
            # The former track's stream was opened again as that one ended, and is the report nearest to the start.
            self.report(store, 1438.6, "B|I/BBB.03", 16)
            self.snapshot(store, 1441.0, 24, rate=192000.0)
            self.report(store, 1649.8, "C|I/CCC.01", 24, rate=192000.0)
            self.report(store, 1650.0, "D|I/DDD.01", 24, rate=96000.0)
            self.snapshot(store, 1651.0, None, "priorOnly", rate=96000.0)
            rows = {row["playback_id"]: row for row in self.rows(store)}
            self.assertEqual([rows[each]["ratecue_rate_vs_decoder"] for each in (stepped, depth, late, open_depth)],
                             ["MISMATCH", "MISMATCH", "MISMATCH", "match"])
            self.assertEqual([rows[each]["ratecue_format_reported"] for each in (stepped, depth, late, open_depth)],
                             [1, 0, 1, 1])
            store.conn.close()

    def test_what_ratecue_says_of_the_next_track_early_is_not_this_ones(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            first = self.start(store, 1000.5, 0.5, 240.0, "first")
            self.start(store, 1240.8, 0.5, 200.0, "second")
            self.report(store, 1000.0, "A|I/AAA.01", 16)
            self.snapshot(store, 1001.2, 16)
            # Music opens the second track 1.5 s before the first one ends at 1240.3, and RateCue shows it at once.
            self.report(store, 1238.8, "B|I/BBB.01", 24, rate=96000.0)
            self.snapshot(store, 1238.9, 24, rate=96000.0)
            row = next(row for row in self.rows(store) if row["playback_id"] == first)
            self.assertEqual((row["ratecue_rate_hz"], row["ratecue_depth"]), (44100.0, 16))
            self.assertEqual((row["ratecue_vs_decoder"], row["ratecue_rate_vs_decoder"]), ("match", "match"))
            store.conn.close()

    def test_a_play_that_ratecue_spoke_of_at_its_end_alone_is_told_from_one_without_a_word(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            plays = {}
            for name, start in (("skipped", 1000.0), ("no word", 1004.0), ("stopped", 1300.0), ("stopped and skipped", 1600.0),
                                ("the next one's word", 1604.0), ("after", 1608.0)):
                plays[name] = self.start(store, start, 0.0, 200.0, name)
                self.report(store, start + 0.5, name, 16)
            self.snapshot(store, 1001.2, 16)
            self.snapshot(store, 1310.0, None, status="stale")
            self.snapshot(store, 1601.2, None, status="stale")
            self.snapshot(store, 1607.4, 16)
            said = {pid: words for pid, *words in store.conn.execute(
                "SELECT playback_id, ratecue_vs_decoder, ratecue_rate_vs_decoder FROM track_formats")}
            self.assertEqual({name: said[play] for name, play in plays.items()}, {
                "skipped": ["ratecue_late"] * 2, "no word": ["no_ratecue"] * 2, "stopped": ["no_ratecue"] * 2,
                "stopped and skipped": ["no_ratecue"] * 2, "the next one's word": ["no_ratecue"] * 2, "after": ["match"] * 2})
            store.conn.close()

    def test_previous_track_shown_with_the_new_position_is_not_a_play_of_its_own(self):
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            first = self.start(store, 1000.5, 0.5, 278.0, "first")
            # At the boundary Music showed the first track with the second track's position...
            ghost = self.start(store, 1279.2, 0.7, 278.0, "first")
            second = self.start(store, 1283.0, 4.5, 240.0, "second")
            # ...and after a collector restart the same play was recorded again.
            again = self.start(store, 1340.0, 61.5, 240.0, "second")
            third = self.start(store, 1520.5, 2.0, 200.0, "third")
            ids = [row["playback_id"] for row in self.rows(store)]
            self.assertEqual(ids, [first, second, third])
            self.assertNotIn(ghost, ids)
            self.assertNotIn(again, ids)
            store.conn.close()

    def test_same_track_restart_is_recorded_only_once_a_second_poll_confirms_it(self):
        fields = {"persistent_id": "first", "position": 0.7}
        later = {"persistent_id": "first", "position": 2.7}
        other = {"persistent_id": "second", "position": 2.9}
        # Music moved on to another track: only that track is recorded.
        debounce = collector.RestartDebounce()
        self.assertIsNone(debounce.observe(True, True, 100.0, fields))
        self.assertTrue(debounce.holding)
        self.assertEqual(debounce.observe(True, False, 102.0, other), (102.0, other))
        self.assertFalse(debounce.holding)
        # The track really restarted: it is recorded with the time and position of the first poll.
        debounce = collector.RestartDebounce()
        self.assertIsNone(debounce.observe(True, True, 100.0, fields))
        self.assertEqual(debounce.observe(True, True, 102.0, later), (100.0, fields))
        self.assertFalse(debounce.holding)
        # A different track is never held back, and a poll without a start clears a pending restart.
        self.assertEqual(debounce.observe(True, False, 200.0, other), (200.0, other))
        self.assertIsNone(debounce.observe(True, True, 300.0, fields))
        self.assertIsNone(debounce.observe(False, True, 302.0, later))
        self.assertFalse(debounce.holding)


class MastersTests(unittest.TestCase):
    """How the tracks of the week were mastered, from what RateCue said of them."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = pathlib.Path(temp.name)
        self.path = self.folder / "streamwatch.db"
        self.store = collector.Store(str(self.path))
        self.addCleanup(self.store.conn.close)

    def start(self, ts, name, artist="The Tin Lanterns", duration=240.0):
        return self.store.insert(
            "playback_events", ts=ts, kind="track_start", state="playing", name=name, artist=artist, album="Wicks",
            persistent_id=name, duration=duration, position=0.5, track_class="shared track")

    def says(self, ts, loudness=None, passage=None, peak=None, level=None, bits=None, state="playing"):
        self.store.insert(
            "ratecue_status", ts=ts, snapshot_ts=float(int(ts)), publication_status="published", playback_state=state,
            display_rate_hz=44100.0, display_depth=16, sound_check_level=level, bits_kept=bits,
            master_loudness=loudness, master_loudest_passage=passage, master_true_peak=peak)

    def rows(self):
        cursor = self.store.conn.execute("SELECT * FROM track_masters ORDER BY started")
        return [dict(zip([column[0] for column in cursor.description], row)) for row in cursor]

    def test_the_numbers_come_from_ratecue_and_nothing_else_is_taken_for_one(self):
        row = collector.ratecue_row({
            "menuTitle": "44.1 kHz / 16-bit", "soundCheckLevel": 32, "bitsKept": 14.339, "masterLoudness": -6,
            "masterLoudestPassage": -2.5, "masterTruePeak": 0.84375})
        self.assertEqual((row["sound_check_level"], row["bits_kept"]), (32, 14.339))
        self.assertEqual((row["master_loudness"], row["master_loudest_passage"], row["master_true_peak"]),
                         (-6, -2.5, 0.84375))
        # RateCue up to 0.11.3 gives no master, and one before 0.11.0 no level.
        older = collector.ratecue_row({"menuTitle": "44.1 kHz / 16-bit", "masterLoudness": True, "bitsKept": "14"})
        self.assertEqual([older[k] for k in ("sound_check_level", "bits_kept", "master_loudness",
                                             "master_loudest_passage", "master_true_peak")], [None] * 5)

    def test_a_play_has_the_master_that_ratecue_gave_while_it_played(self):
        self.start(1000.5, "Lamp Light")
        self.says(1000.9)  # Not known yet as the track begins.
        self.says(1001.9, -6.0, -2.5, 0.84375, 32, 14.339)
        self.says(1100.2, state="paused")  # A pause takes nothing away.
        self.start(1240.5, "Slow River")
        self.says(1240.9)
        self.says(1241.9, -16.25, -11.5, -1.125, 100, 16)
        self.start(1480.5, "Own Recording")  # No master is known of this one, and the one before it does not count.
        self.says(1480.9)
        loud, dynamic = self.rows()
        self.assertEqual((loud["loudness"], loud["loudest_passage"], loud["true_peak"]), (-6.0, -2.5, 0.84375))
        self.assertEqual((loud["peaks_above_average"], loud["peaks_above_passage"]), (6.84375, 3.34375))
        self.assertEqual((loud["kind"], loud["level"], loud["bits_kept"], loud["track_depth"]),
                         ("loudness_war", 32, 14.339, 16))
        self.assertEqual((dynamic["kind"], dynamic["level"], dynamic["bits_kept"]), ("dynamic", 100, 16))

    def levels(self):
        return [(row["loudness"], row["level"], row["bits_kept"]) for row in self.rows()]

    def test_a_play_has_the_level_it_had_for_the_longest_part(self):
        # As on Dec 27, 2026: Music sets the level of the station's next track before that one begins, and RateCue has
        # it from then on, beside the master of the track that is ending.
        self.start(1000.5, "Slow River")
        self.says(1002.1, -17.0, -14.25, -0.25, 100, 16)
        self.says(1238.4, -17.0, -14.25, -0.25, 82, 15.7)
        self.start(1240.5, "Lamp Light")
        self.says(1240.7, -14.25, -11.25, -0.125, 82, 16)
        self.says(1478.9, -14.25, -11.25, -0.125, 100, None)
        # A station's first track after a song put next begins at full level, and is turned down a moment later.
        self.start(1480.5, "Tin Wick")
        self.says(1480.8, -9.0, -7.5, -0.75, 100, 24)
        self.says(1481.9, -9.0, -7.5, -0.75, 45, 22.8)
        self.start(1720.5, "Plain Song")
        self.says(1720.9)
        self.assertEqual(self.levels(), [(-17.0, 100, 16), (-14.25, 82, 16), (-9.0, 45, 22.8)])

    def test_what_ratecue_said_counts_to_the_end_of_the_play_and_no_longer(self):
        self.start(1000.5, "Slow River")
        self.says(1002.1, -17.0, -14.25, -0.25, 100, 16)
        self.says(1238.4, -17.0, -14.25, -0.25, 82, 15.7)
        self.start(1240.5, "Lamp Light")  # RateCue was closed just then, and its last word stands for the night.
        self.says(30000.0)
        self.assertEqual(self.levels(), [(-17.0, 100, 16)])

    def test_a_master_known_for_the_shorter_part_alone_counts(self):
        # As where RateCue was updated while the track played.
        self.start(1000.5, "Slow River")
        self.says(1000.9)
        self.says(1150.0, -6.0, -2.5, 0.84375, 32, 14.339)
        self.start(1240.5, "Lamp Light")
        self.says(1240.9)
        self.assertEqual(self.levels(), [(-6.0, 32, 14.339)])

    def test_the_last_word_on_a_track_is_not_of_the_one_after_it(self):
        # RateCue's word on the level of the next track, a second before that begins, is within its play by the clock.
        self.start(1000.5, "Slow River")
        self.says(1002.1, -17.0, -14.25, -0.25, 100, 16)
        self.says(1239.3, -17.0, -14.25, -0.25, 82, 15.7)
        self.start(1240.5, "Own Recording")  # Music has no master of this one.
        self.says(1240.9, level=82)
        self.assertEqual(self.levels(), [(-17.0, 100, 16)])
        # Two tracks as loud as each other, and the second is skipped before its own master has stood as long.
        self.start(2000.5, "Tin Wick")
        self.says(2001.0, -10.5, -8.5, 0.875, 53, 16)
        self.says(2239.3, -10.5, -8.5, 0.875, 46, 14.9)
        self.start(2240.5, "Lamp Light")
        self.says(2241.5, -10.5, -6.5, 0.0, 47, 16)
        self.start(2243.5, "Plain Song")
        self.says(2243.9)
        self.assertEqual(self.levels()[1:], [(-10.5, 53, 16), (-10.5, 47, 16)])

    def test_the_track_that_plays_now_has_the_level_it_is_at(self):
        self.start(1000.5, "Slow River")
        self.says(1000.9, -9.0, -7.5, -0.75, 100, 16)
        self.says(1002.0, -9.0, -7.5, -0.75, 45, 16)
        self.assertEqual(self.levels(), [(-9.0, 45, 16)])

    def test_the_lines_are_ratecues(self):
        cases = [((-9.0, None, 0.5), "loudness_war"), ((-9.25, None, 0.5), "other"),
                 # Loud, whatever the peaks do.
                 ((-8.75, -5.0, 5.375), "loudness_war"),
                 ((-14.25, -9.0, -0.25), "dynamic"), ((-14.25, -9.0, -0.3125), "other"),
                 # As far from the average, and pressed flat where it is loud.
                 ((-14.25, -7.75, 0.25), "dynamic"), ((-14.25, -7.5, 0.25), "other"),
                 ((-14.25, None, 0.25), "dynamic"), ((-16.25, None, None), "other"),
                 # To a tenth: 13.97 is 14.0 and 13.94 is 13.9, and so with 7.97 and 7.94 above the loudest passage.
                 ((-14.0, None, -0.03125), "dynamic"), ((-14.0, None, -0.0625), "other"),
                 ((-14.0, -7.75, 0.21875), "dynamic"), ((-14.0, -7.75, 0.1875), "other"),
                 # A passage as loud as the peaks are high leaves nothing, and is no distance that nobody knows.
                 ((-16.25, -1.125, -1.125), "other")]
        for place, (numbers, _) in enumerate(cases):
            self.start(1000.5 + 300 * place, f"Track {place}")
            self.says(1002.0 + 300 * place, *numbers, 100)
        self.assertEqual([row["kind"] for row in self.rows()], [kind for _, kind in cases])

    def test_a_database_from_before_gets_the_columns_and_the_view(self):
        old = self.folder / "old.db"
        conn = sqlite3.connect(old)
        conn.execute("CREATE TABLE ratecue_status(id INTEGER PRIMARY KEY, ts REAL NOT NULL, snapshot_ts REAL, "
                     "display_depth INTEGER, publication_status TEXT, playback_state TEXT, raw_json TEXT)")
        conn.execute("INSERT INTO ratecue_status(ts, display_depth) VALUES (1000.0, 16)")
        conn.commit()
        conn.close()
        for _ in range(2):  # And a second start finds them there.
            store = collector.Store(str(old))
            self.assertEqual(store.conn.execute("SELECT count(*) FROM track_masters").fetchone(), (0,))
            self.assertEqual(store.conn.execute(
                "SELECT ts, display_depth, master_loudness FROM ratecue_status").fetchall(), [(1000.0, 16, None)])
            store.conn.close()

    def test_the_gate_gives_the_numbers_and_no_name(self):
        self.start(1000.5, "Lamp Light")
        self.says(1001.9, -6.0, -2.5, 0.84375, 32, 14.339)
        with mock.patch.object(gate, "DB_PATH", str(self.path)):
            given = gate.run_sql("SELECT * FROM track_masters")
            self.assertTrue(given["ok"], given)
            self.assertEqual(given["rows"][0][given["columns"].index("loudness")], -6.0)
            self.assertNotIn("Lamp Light", json.dumps(given))
            self.assertFalse(gate.run_sql("SELECT name FROM playback_events")["ok"])

    def test_the_page_has_the_loudest_first_and_each_track_once(self):
        plays = [("Lamp Light", -6.0, -2.5, 0.84375, 100, 16), ("Slow River", -16.25, -11.5, -1.125, 100, 16),
                 ("Lamp Light", -6.0, -2.5, 0.84375, 32, 14.339), ("Tin & <Wick>", -8.25, -4.0, 0.5, 41, 14.7),
                 ("Plain Song", -12.0, -7.0, -1.0, 63, 15.3)]
        for place, (name, *numbers) in enumerate(plays):
            self.start(1000.5 + 300 * place, name)
            self.says(1002.0 + 300 * place, *numbers)
        self.start(200.0, "Older Than That")
        self.says(202.0, -5.0, -2.0, 1.0, 28, 14.2)
        found = collector.plays_with_their_masters(str(self.path), 900.0)
        self.assertEqual([play["name"] for play in found], [name for name, *_ in plays])
        page = masters.page(found, 900.0, 3000.0)
        self.assertIn("Different tracks with a known master: 4. Loudness war: 2.\nDynamic: 1. Neither: 1.", page)
        self.assertLess(page.index("Lamp Light"), page.index("Tin &amp; &lt;Wick&gt;"))
        self.assertLess(page.index("Tin &amp;"), page.index("Slow River"))
        self.assertNotIn("Plain Song", page)
        # Played twice, and turned down the second time: that is what it says.
        self.assertIn("<td>−6.0</td><td>6.8</td><td>3.3</td><td>32%</td><td>14.3 of 16</td><td>2</td>", page)
        self.assertIn("<td>−16.3</td><td>15.1</td><td>10.4</td><td>100%</td><td>all</td><td>1</td>", page)
        self.assertIsNone(masters.page([], 900.0, 3000.0))

    def test_all_of_the_bits_is_said_only_where_ratecue_gave_all_of_them(self):
        def said(level, bits, depth=16):
            play = {"name": "Lamp Light", "artist": "a", "loudness": -8.0, "loudest_passage": None, "true_peak": 0.5,
                    "peaks_above_average": 8.5, "peaks_above_passage": None, "kind": "loudness_war",
                    "level": level, "bits_kept": bits, "track_depth": depth}
            row = masters.page([play], 0.0, 1.0).split("<tbody>")[1].split("</tr>")[0]
            return row.split("<td>")[5:7]
        self.assertEqual(said(32, 14.339), ["32%</td>", "14.3 of 16</td>"])
        self.assertEqual(said(32, 16, 16), ["32%</td>", "all</td>"])  # The device has room for them.
        self.assertEqual(said(100, 16.0), ["100%</td>", "all</td>"])
        # Not known: a lossy track, Music's volume below 100%, a device that differs, or a level that nobody saw.
        self.assertEqual(said(32, None, None), ["32%</td>", "—</td>"])
        self.assertEqual(said(32, None), ["32%</td>", "—</td>"])
        self.assertEqual(said(100, None), ["100%</td>", "—</td>"])
        self.assertEqual(said(None, None), ["—</td>", "—</td>"])

    def test_a_long_list_says_that_it_goes_on(self):
        play = {"artist": "a", "loudest_passage": None, "true_peak": 0.5, "peaks_above_average": 8.5,
                "peaks_above_passage": None, "kind": "loudness_war", "level": None, "bits_kept": None, "track_depth": 16}
        page = masters.page([{**play, "name": f"Track {n}", "loudness": -8.0} for n in range(30)], 0.0, 1.0)
        self.assertIn("The first 25 of 30.", page)
        self.assertEqual(page.count("<tr><td>"), 25)
        self.assertIn("<td>8.5</td><td>—</td><td>—</td><td>—</td><td>1</td>", page)
        self.assertIn("None by the rule below.", page)

    def test_the_collector_writes_it_for_this_account_alone_when_a_master_came(self):
        page = self.folder / "masters.html"
        now = time.time()
        with mock.patch.object(collector, "MASTERS_PAGE", str(page)), \
                mock.patch.object(collector, "MASTERS_INTERVAL", 0.01):
            watcher = collector.Collector(self.store)
            loop = threading.Thread(target=watcher.masters_loop, daemon=True)
            loop.start()
            time.sleep(0.1)
            self.assertFalse(page.exists())  # Nothing is known yet, and so there is no page.
            self.start(now - 300, "Lamp Light")
            self.says(now - 298, -6.0, -2.5, 0.84375, 32, 14.339)
            time.sleep(0.1)
            self.assertFalse(page.exists())  # It goes by what the collector stored, and asks the database for nothing.
            watcher.masters_seen += 1
            for _ in range(200):
                if page.exists():
                    break
                time.sleep(0.02)
            watcher.stop.set()
            loop.join(5)
        self.assertIn("Lamp Light", page.read_text(encoding="utf-8"))
        self.assertEqual(page.stat().st_mode & 0o777, 0o600)
        self.assertEqual([path.name for path in self.folder.glob("*.new")], [])

    def test_a_status_with_a_master_is_counted_for_the_page(self):
        status = self.folder / "menu-status.json"
        watcher = collector.Collector(self.store)
        def write(**fields):
            # As RateCue does it: whole, and then in the place of the one before. The collector never sees half of one.
            whole = self.folder / "menu-status.new"
            whole.write_text(json.dumps({
                "menuTitle": "44.1 kHz / 16-bit", "playbackState": "playing", "publicationStatus": "published",
                "snapshotAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **fields}))
            os.replace(whole, status)
        def stored(count):
            for _ in range(200):
                if self.store.conn.execute("SELECT count(*) FROM ratecue_status").fetchone()[0] >= count:
                    return True
                time.sleep(0.02)
            return False
        with mock.patch.object(collector, "RATECUE_STATUS_PATH", str(status)), \
                mock.patch.object(collector, "RATECUE_INTERVAL", 0.01):
            write()
            loop = threading.Thread(target=watcher.ratecue_loop, daemon=True)
            loop.start()
            self.assertTrue(stored(1))
            self.assertEqual(watcher.masters_seen, 0)
            time.sleep(0.02)
            write(masterLoudness=-6, masterTruePeak=0.84375)  # A row of its own, though nothing else changed.
            self.assertTrue(stored(2))
            watcher.stop.set()
            loop.join(5)
        self.assertEqual(watcher.masters_seen, 1)
        self.assertEqual(self.store.conn.execute(
            "SELECT master_loudness, master_true_peak FROM ratecue_status ORDER BY id").fetchall(),
            [(None, None), (-6.0, 0.84375)])


class QueuePredictionTests(unittest.TestCase):
    """Music's own advance notice of a queue item's format, scored against the item's first report."""

    QUEUED = ("<<<< FigStreamPlayer >>>> fpfs_ReportCriticalThroughFigLog: fpfs_ReportVariantSwitchStart: "
              "[0x7ba4dfe400]: <0x7bb5e55c00> I/DSN.01: (2172): starting switch up from [<FigAlternate( 0):[0x0] "
              "[Pathway (null)] [Score 0.000]>] to [<FigAlternate( 1):[0x7bb66e2f80] [Peak/Avg 1014500/915939] "
              "[AudioOnly] [AudioGroup audio-alac-stereo-192000-24] [alac] [StableID 1qog90n7l]>]")
    # The neighbouring record, as a Mac without a log-privacy profile writes it.
    HIGHEST = ("<<<< FigStreamPlayer >>>> fpfsi_logHighestEligibleAlternate: [QE Critical][0x7ba4dfe400|P/ZA]: "
               "<0x7bb5e55c00|I/DSN.01>: Highest peak bitrate Alternate <private> ")
    START = ("<<<< FigStreamPlayer >>>> fpfs_StartTrackPlaying: [QE Critical][0x7ba4dfe400|P/ZA]: "
             "<0x7bb5e55c00|I/DSN.01>: (2171): playback switches; startTime nan desiredRate is 1.000000 "
             "rate 0.000000 at currentTime 0.000000 track 1 first image 0 Variant [<FigAlternate( 1):"
             "[0x7bb649d680] [Peak/Avg 1140470/1001241] [AudioOnly] [AudioGroup audio-alac-stereo-48000-24] "
             "[alac] [StableID n01zzn8g8]>]")
    REPORT = ("<<<< FigStreamPlayer >>>> fpfs_ReportAudioPlaybackThroughFigLog: [QE Critical]"
              "[0x7ba4dfe400|P/ZA]: <0x7bb5e55c00|I/DSN.01>: [AudioFormat qlac is  decodable] [AudioChannels 2] "
              "[Rendition Lossless] [SampleRate 48000] [BitDepth 24] [Immersive rendering no]")

    def predictions(self, parser, ts, message):
        return [row for table, row in parser.feed(ts, message) if table == "queue_predictions"]

    def test_parser_records_the_queued_and_the_chosen_variant(self):
        parser = collector.FormatParser()
        self.assertEqual(self.predictions(parser, 10.0, self.QUEUED), [dict(
            lifecycle="0x7bb5e55c00|I/DSN.01", stage="queued", sample_rate_hz=192000.0, bit_depth=24)])
        self.assertEqual(self.predictions(parser, 200.0, self.START), [dict(
            lifecycle="0x7bb5e55c00|I/DSN.01", stage="prebuffered", sample_rate_hz=48000.0, bit_depth=24)])
        self.assertEqual(self.predictions(parser, 218.0, self.REPORT), [])
        # The record whose variant is a private field is not read; a change of rendition takes the "to" variant.
        self.assertEqual(self.predictions(parser, 11.0, self.HIGHEST), [])
        stepped = self.QUEUED.replace(
            "from [<FigAlternate( 0):[0x0] [Pathway (null)] [Score 0.000]>]",
            "from [<FigAlternate( 2):[0x7bb4c9d400] [AudioOnly] [AudioGroup audio-alac-stereo-48000-24] [alac]>]")
        self.assertEqual(self.predictions(parser, 12.0, stepped)[0]["sample_rate_hz"], 192000.0)
        # A lossy variant, a video item and the variant-less second start line predict nothing.
        self.assertEqual(self.predictions(parser, 1.0, self.START.replace(
            "audio-alac-stereo-48000-24] [alac]", "audio-stereo-256] [mp4a.40.2]")), [])
        self.assertEqual(self.predictions(parser, 1.0, self.START.split(" Variant ")[0]), [])
        self.assertEqual(self.predictions(
            parser, 1.0, "fpfs_StartTrackPlaying: <0x7bb5e55c00|I/DSN.01> ordered rendering for track 1"), [])

    def test_parser_keeps_a_lossy_report_as_a_rate_without_a_depth(self):
        parser = collector.FormatParser()
        rows = parser.feed(5.0, self.REPORT.replace("[BitDepth 24]", "[BitDepth 0]"))
        report = next(row for table, row in rows if table == "lifecycle_events")
        self.assertEqual(report["sample_rate_hz"], 48000.0)
        self.assertIsNone(report["bit_depth"])

    def test_metrics_score_each_stage_against_the_first_report(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(pathlib.Path(temp) / "streamwatch.db")
            store = collector.Store(path)
            parser = collector.FormatParser()
            # The item was queued as 192 kHz, buffered as 48 kHz and played at 48 kHz.
            lines = [(1000.0, self.QUEUED), (1200.0, self.START), (1218.5, self.REPORT)]
            # A skipped-to item: the notice and the report arrive together.
            skipped = "<0x7bb7289c00|I/AFT.01>"
            lines += [
                (1300.00, self.START.replace("<0x7bb5e55c00|I/DSN.01>", skipped)),
                (1300.04, self.REPORT.replace("<0x7bb5e55c00|I/DSN.01>", skipped)),
                # An item that was buffered but never played.
                (1400.0, self.START.replace("<0x7bb5e55c00|I/DSN.01>", "<0x7bb9f48e00|I/SPD.01>")),
            ]
            for ts, message in lines:
                for table, row in parser.feed(ts, message):
                    store.insert(table, ts=ts, **row)
                store.insert("raw_log", ts=ts, subsystem="com.apple.coremedia", category="player", message=message)
            cursor = store.conn.execute("SELECT * FROM queue_prediction_metrics ORDER BY stage")
            names = [column[0] for column in cursor.description]
            metrics = {row[1]: dict(zip(names, row)) for row in cursor.fetchall()}
            self.assertEqual(metrics["queued"]["prediction_count"], 1)
            self.assertEqual(metrics["queued"]["format_misses"], 1)
            self.assertEqual(metrics["queued"]["rate_misses"], 1)
            self.assertEqual(metrics["prebuffered"]["prediction_count"], 3)
            self.assertEqual(metrics["prebuffered"]["format_hits"], 2)
            self.assertEqual(metrics["prebuffered"]["format_misses"], 0)
            self.assertEqual(metrics["prebuffered"]["unresolved_count"], 1)
            self.assertEqual(metrics["prebuffered"]["lead_under_1s"], 1)
            self.assertEqual(metrics["prebuffered"]["mean_lead_s"], 18.5)

            # A database that predates the table is scored once from the lines it already kept.
            store.conn.execute("DELETE FROM queue_predictions")
            store.conn.commit()
            self.assertEqual(collector.backfill_queue_predictions(store), 4)
            self.assertEqual(collector.backfill_queue_predictions(store), 0)
            self.assertEqual(store.conn.execute(
                "SELECT format_hits FROM queue_prediction_metrics WHERE stage='prebuffered'").fetchone()[0], 2)
            store.conn.close()

            # The aggregate and the notices are readable through the SQL gate; they hold no track identity.
            with mock.patch.object(gate, "DB_PATH", path):
                result = gate.run_sql("SELECT stage, format_hits FROM queue_prediction_metrics ORDER BY stage")
                self.assertTrue(result["ok"], result.get("error"))
                self.assertEqual([list(row) for row in result["rows"]], [["prebuffered", 2], ["queued", 0]])
                self.assertTrue(gate.run_sql("SELECT lifecycle, stage FROM queue_predictions LIMIT 1")["ok"])


class TitleRedactionTests(unittest.TestCase):
    """Music logs the track title in one record. It must not reach the agent, whatever model it uses."""

    PLAIN = ("play> cm>> mediaFormatinfo 'Heroes' , audioCapabilities: 0x0 -> 0x4, 0x0 -> 0x4, "
             "asbdFormatID = qlac, lossless, asbdNumChannels = 2, asbdSampleRate = 44.1 kHz")

    def test_title_is_replaced_and_the_format_kept(self):
        for redact in (collector.redact_titles, gate.redact_titles):
            self.assertEqual(redact(self.PLAIN), self.PLAIN.replace("'Heroes'", "'<title>'"))
            # Apostrophes and commas inside a title do not end it early.
            tricky = self.PLAIN.replace("Heroes", "Rock 'n' , Roll (Isn't It Time)")
            self.assertEqual(redact(tricky), self.PLAIN.replace("'Heroes'", "'<title>'"))
            enhanced = self.PLAIN.replace("' , audioCapabilities", "' , songEnhanced, audioCapabilities")
            self.assertEqual(redact(enhanced), enhanced.replace("'Heroes'", "'<title>'"))
            # A record cut off inside the title is redacted to its end.
            self.assertEqual(redact("play> cm>> mediaFormatinfo 'A Very Long Ti"), "play> cm>> mediaFormatinfo '<title>")
            # Two records joined into one stored value are each redacted.
            joined = self.PLAIN + " | " + self.PLAIN.replace("Heroes", "Ashes")
            self.assertNotIn("Heroes", redact(joined))
            self.assertNotIn("Ashes", redact(joined))
            self.assertEqual(redact(joined).count("asbdSampleRate"), 2)
            # Other records, and values that are not text, pass through.
            other = "ACAppleLosslessDecoder.cpp:679 subType = 'alac', inputFormat = 0x0"
            self.assertEqual(redact(other), other)
            self.assertEqual(redact(None), None)
            self.assertEqual(redact(44100.0), 44100.0)

    def test_collector_stores_and_gate_returns_no_title(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(pathlib.Path(temp) / "streamwatch.db")
            store = collector.Store(path)
            parser = collector.FormatParser()
            # What the parser keeps for a format event is redacted, and the sample rate is still read.
            events = [row for table, row in parser.feed(5.0, self.PLAIN + ", sdBitDepth = 16 bit") if table == "format_events"]
            self.assertEqual(events[0]["sample_rate_hz"], 44100.0)
            self.assertNotIn("Heroes", events[0]["raw_message"])
            # A row stored before the collector redacted titles is redacted on the way out.
            store.insert("raw_log", ts=1.0, subsystem="com.apple.Music", category="ampplay", message=self.PLAIN)
            store.conn.close()
            with mock.patch.object(gate, "DB_PATH", path):
                result = gate.run_sql("SELECT ts, message FROM raw_log")
            self.assertTrue(result["ok"], result.get("error"))
            self.assertNotIn("Heroes", json.dumps(result, default=str))
            self.assertIn("<title>", result["rows"][0][1])
            self.assertIn("asbdSampleRate = 44.1 kHz", result["rows"][0][1])

    def test_command_output_is_redacted(self):
        completed = subprocess.CompletedProcess([], 0, stdout=self.PLAIN + "\n", stderr="")
        with mock.patch.object(gate, "validate_argv", return_value=(True, "")), \
             mock.patch.object(gate, "resolve_binary", return_value="/usr/bin/log"), \
             mock.patch.object(gate.subprocess, "run", return_value=completed):
            result = gate.run_cmd(["log", "show"])
        self.assertTrue(result["ok"])
        self.assertNotIn("Heroes", result["output"])
        self.assertIn("<title>", result["output"])


class HostedEndpointTests(unittest.TestCase):
    """What the agent lets through when the model is not on this machine or network."""

    COMPACT = "\n".join([
        "Timestamp               Ty Process[PID:TID]",
        "2026-11-29 10:00:00.100 Df Music[501:a1] [com.apple.coremedia:] fpfs_StartTrackPlaying <0x1|I/ABC.01>",
        "    continued detail of the coremedia entry",
        "2026-11-29 10:00:00.200 Df Music[501:a2] [com.apple.AppleMediaServices:Account] DSID 1234567890",
        "    second line of the account entry",
        "2026-11-29 10:00:00.300 Df Music[501:a3] [com.apple.coreaudio:HAL] device rate 96000",
        "2026-11-29 10:00:00.400 Df Music[501:a4] [com.apple.network:connection] https://example.com/a?token=abc",
        "2026-11-29 10:00:00.500 Df Music[501:a5] [com.apple.coremedia:] asset https://example.com/x.m3u8?sig=zzz&u=1 ok",
    ])

    def test_endpoint_location(self):
        for url in ("http://127.0.0.1:11434/v1", "http://localhost:1234/v1", "http://192.168.0.20:8080/v1",
                    "http://10.0.0.4/v1", "http://[::1]:8080/v1", "http://studio.local:8080/v1", "http://llm-box/v1",
                    "http://100.100.4.2/v1"):
            self.assertTrue(agent.endpoint_is_local(url), url)
        for url in ("https://api.anthropic.com/v1", "https://api.openai.com/v1", "https://8.8.8.8/v1", "", "nonsense"):
            self.assertFalse(agent.endpoint_is_local(url), url)

    def test_scope_follows_endpoint_unless_set(self):
        with mock.patch.object(agent, "LOG_SCOPE", ""), mock.patch.object(agent, "LLM_BASE_URL", "https://api.openai.com/v1"):
            self.assertEqual(agent.log_scope(), "playback")
        with mock.patch.object(agent, "LOG_SCOPE", ""), mock.patch.object(agent, "LLM_BASE_URL", "http://192.168.0.20:8080/v1"):
            self.assertEqual(agent.log_scope(), "all")
        with mock.patch.object(agent, "LOG_SCOPE", "playback"), mock.patch.object(agent, "LLM_BASE_URL", "http://127.0.0.1/v1"):
            self.assertEqual(agent.log_scope(), "playback")
        with mock.patch.object(agent, "LOG_SCOPE", "everything"), mock.patch.object(agent, "LLM_BASE_URL", "https://api.openai.com/v1"):
            self.assertEqual(agent.log_scope(), "playback")

    def test_playback_scope_keeps_only_playback_and_audio_entries(self):
        out = agent.scope_log_output(self.COMPACT)
        self.assertIn("fpfs_StartTrackPlaying", out)
        self.assertIn("continued detail of the coremedia entry", out)
        self.assertIn("device rate 96000", out)
        self.assertNotIn("DSID", out)
        self.assertNotIn("second line of the account entry", out)
        self.assertNotIn("com.apple.network", out)
        self.assertNotIn("Timestamp", out)
        self.assertIn("https://example.com/x.m3u8?<query> ok", out)
        self.assertNotIn("sig=zzz", out)
        self.assertIn("[2 entries from other subsystems withheld", out)

    def test_playback_scope_reads_ndjson_and_withholds_what_it_cannot_parse(self):
        lines = [json.dumps({"subsystem": "com.apple.coremedia", "eventMessage": "keep me"}),
                 json.dumps({"subsystem": "com.apple.amp.iTunesCloud", "eventMessage": "drop me"}),
                 json.dumps({"eventMessage": "no subsystem"})]
        out = agent.scope_log_output("\n".join(lines))
        self.assertIn("keep me", out)
        self.assertNotIn("drop me", out)
        self.assertNotIn("no subsystem", out)
        pretty = '[{\n  "subsystem" : "com.apple.coremedia",\n  "eventMessage" : "pretty"\n}]'
        self.assertNotIn("pretty", agent.scope_log_output(pretty))
        self.assertIn("withheld", agent.scope_log_output(pretty))

    def test_gate_results_are_sanitized_before_the_model_sees_them(self):
        title = "mediaFormatinfo 'Secret Song' , channelCount: 2"
        rows = agent.sanitize_gate_result({"op": "sql"}, {"ok": True, "columns": ["m"], "rows": [[title, 3]]}, "all")
        self.assertEqual(rows["rows"], [["mediaFormatinfo '<title>' , channelCount: 2", 3]])
        request = {"op": "cmd", "argv": ["log", "show", "--last", "1m"]}
        everything = agent.sanitize_gate_result(request, {"ok": True, "output": self.COMPACT + "\n" + title}, "all")
        self.assertIn("DSID", everything["output"])
        self.assertNotIn("Secret Song", everything["output"])
        scoped = agent.sanitize_gate_result(request, {"ok": True, "output": self.COMPACT}, "playback")
        self.assertNotIn("DSID", scoped["output"])
        other = agent.sanitize_gate_result({"op": "cmd", "argv": ["sw_vers"]}, {"ok": True, "output": "macOS 27"}, "playback")
        self.assertEqual(other["output"], "macOS 27")
        self.assertEqual(agent.sanitize_gate_result(request, {"ok": False, "error": "x"}, "playback"), {"ok": False, "error": "x"})


class SmokeTestTests(unittest.TestCase):
    """The endpoint check asks a hosted model the way it will accept."""

    REPLY = {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"function": {
        "name": "finish_cycle", "arguments": json.dumps({"summary": "ok", "exhausted": False})}}]}}],
        "usage": {"prompt_tokens": 400, "completion_tokens": 60}}

    def run_against(self, base_url, model):
        calls = []

        def fake(url, *, body=None, api_key="", timeout=30):
            calls.append((url, body))
            return {"data": [{"id": model}]} if body is None else self.REPLY

        with mock.patch.object(smoke, "request_json", fake), mock.patch("builtins.print"):
            smoke.run(base_url, model, "key", 30, True)
        return calls[1][1]

    def test_local_and_hosted_requests_differ(self):
        local = self.run_against("http://192.168.0.20:8080/v1", "local-model")
        self.assertEqual(local["temperature"], 0.2)
        self.assertEqual(local["chat_template_kwargs"], {"enable_thinking": False})
        hosted = self.run_against("https://api.anthropic.com/v1/", "claude-haiku-5-5")
        self.assertNotIn("temperature", hosted)
        self.assertNotIn("chat_template_kwargs", hosted)
        self.assertEqual(hosted["max_tokens"], 2048)

    def test_the_key_goes_in_the_header_each_route_expects(self):
        seen = []

        class Reply:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b"{}"

        def opener(request, timeout=None):
            seen.append({k.lower(): v for k, v in request.header_items()})
            return Reply()

        with mock.patch.object(smoke.urllib.request, "urlopen", opener):
            smoke.request_json("https://api.anthropic.com/v1/models", api_key="k")
            smoke.request_json("https://api.anthropic.com/v1/chat/completions", body={}, api_key="k")
            smoke.request_json("https://api.openai.com/v1/models", api_key="k")
        self.assertEqual(seen[0].get("x-api-key"), "k")
        self.assertNotIn("authorization", seen[0])
        self.assertEqual(seen[1].get("authorization"), "Bearer k")
        self.assertEqual(seen[2].get("authorization"), "Bearer k")


class GateTests(unittest.TestCase):
    def test_installer_replaces_existing_unrestricted_key(self):
        with tempfile.TemporaryDirectory() as temp:
            home = pathlib.Path(temp)
            ssh_dir = home / ".ssh"
            ssh_dir.mkdir()
            key_path = home / "agent-key"
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)],
                check=True,
            )
            public_key = key_path.with_suffix(".pub").read_text().strip()
            authorized = ssh_dir / "authorized_keys"
            authorized.write_text(public_key + "\n")
            env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
            subprocess.run(
                ["bash", str(ROOT / "mac/authorize-key.sh"),
                 str(home / "streamwatch"), "/usr/bin/python3", public_key],
                check=True, env=env, capture_output=True, text=True,
            )
            lines = authorized.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn('command="', lines[0])
            self.assertIn("restrict", lines[0])
            self.assertIn("readonly_gate.py", lines[0])
            self.assertTrue(lines[0].endswith("streamwatch-agent"))

    def test_log_queries_require_exact_music_predicate(self):
        self.assertFalse(gate.validate_log_show(["show", "--last", "1h"])[0])
        self.assertFalse(gate.validate_log_show(
            ["show", "--last", "1h", "--predicate", 'process == "Music" OR true'])[0]
        )
        self.assertTrue(gate.validate_log_show(
            ["show", "--last", "1h", "--predicate", 'process == "Music"'])[0]
        )

    def test_gate_rejects_writes_preferences_and_private_ratecue_commands(self):
        self.assertFalse(gate.validate_argv(["sysctl", "-f", "/tmp/settings"])[0])
        self.assertFalse(gate.validate_argv(["ioreg", "-l"])[0])
        self.assertFalse(gate.validate_argv(["defaults", "read"])[0])
        self.assertFalse(gate.validate_argv(["ratecue", "devices"])[0])
        self.assertFalse(gate.validate_argv(["ratecue", "app", "qualification-snapshot"])[0])
        self.assertTrue(gate.validate_argv(["ratecue", "menu-status"])[0])
        self.assertTrue(gate.validate_argv(["system_profiler", "SPAudioDataType", "-json"])[0])
        self.assertFalse(gate.validate_argv(["system_profiler", "SPHardwareDataType", "-json"])[0])

    def test_audio_profiler_removes_device_identity_fields(self):
        output = gate._safe_audio_profile(json.dumps({
            "SPAudioDataType": [{
                "_name": "Private DAC serial",
                "coreaudio_device_srate": 96000,
                "coreaudio_device_transport": "USB",
                "coreaudio_device_output": "2",
                "audio_device_serial": "private",
            }]
        }))
        safe = json.loads(output)
        self.assertEqual(safe["audio"], [{
            "coreaudio_device_output": "2",
            "coreaudio_device_srate": 96000,
            "coreaudio_device_transport": "USB",
        }])
        self.assertNotIn("Private DAC serial", output)
        self.assertNotIn("audio_device_serial", output)

    def test_sql_gate_denies_private_columns_even_through_aliases(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "streamwatch.db"
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE playback_events(name TEXT, artist TEXT, duration REAL)")
            conn.execute("INSERT INTO playback_events VALUES('private title', 'private artist', 10)")
            conn.commit()
            conn.close()
            old = gate.DB_PATH
            gate.DB_PATH = str(path)
            try:
                denied = gate.run_sql("SELECT name AS harmless FROM playback_events")
                self.assertFalse(denied["ok"])
                allowed = gate.run_sql("SELECT duration FROM playback_events")
                self.assertTrue(allowed["ok"])
                self.assertEqual(allowed["rows"], [(10.0,)])
            finally:
                gate.DB_PATH = old

    def test_track_formats_view_is_queryable_through_sql_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "streamwatch.db"
            store = collector.Store(str(path))
            store.conn.close()
            old = gate.DB_PATH
            gate.DB_PATH = str(path)
            try:
                result = gate.run_sql(
                    "SELECT playback_id, ratecue_vs_decoder, ratecue_rate_vs_decoder, ls_rate_vs_decoder, "
                    "ratecue_format_reported FROM track_formats LIMIT 5"
                )
                self.assertTrue(result["ok"], result.get("error"))
                self.assertEqual(result["rows"], [])
            finally:
                gate.DB_PATH = old


class DACCheckTests(unittest.TestCase):
    """What the optional sensors record, and what becomes of it. None of these needs a camera or a microphone."""

    @unittest.skipUnless(shutil.which("swiftc"), "needs a Swift compiler")
    def test_the_rule_holds(self):
        with tempfile.TemporaryDirectory() as temp:
            program = str(pathlib.Path(temp) / "sensor-rule-tests")
            subprocess.run(["swiftc", str(ROOT / "mac/sensors/SensorRule.swift"),
                            str(ROOT / "tests/SensorRuleTests.swift"), "-o", program], check=True)
            result = subprocess.run([program], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_checks_cross_the_gate_and_name_no_device(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(pathlib.Path(temp) / "streamwatch.db")
            store = collector.Store(path)
            store.insert("dac_checks", ts=100.0, previous_rate_hz=44100.0, rate_hz=96000.0,
                         outcome="transition_verified", light_rate_hz=96000.0, light_confidence=0.98,
                         light_delay_s=0.4, click_offset_s=-0.1)
            store.conn.close()
            with mock.patch.object(gate, "DB_PATH", path):
                result = gate.run_sql("SELECT * FROM dac_checks")
            self.assertTrue(result["ok"], result.get("error"))
            # A column added later has to be looked at here: nothing in the table may say which device it was.
            self.assertEqual(result["columns"], [
                "id", "ts", "previous_rate_hz", "rate_hz", "outcome", "light_rate_hz", "light_confidence",
                "light_delay_s", "click_offset_s"])
            self.assertEqual(result["rows"], [(1, 100.0, 44100.0, 96000.0, "transition_verified", 96000.0, 0.98, 0.4, -0.1)])

    def test_lights_that_contradict_core_audio_open_one_lead(self):
        with tempfile.TemporaryDirectory() as temp:
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance.mac = mock.Mock()

            def leads():
                return [row["question"] for row in instance.kb.q(
                    "SELECT question FROM leads WHERE rationale LIKE 'DAC lights%'")]

            instance.mac.call.return_value = {"ok": False, "error": "sqlite: no such table: dac_checks"}
            self.assertEqual(instance.observe_dac_checks(), "")
            columns = ["outcome", "rate_hz", "light_rate_hz", "checks", "latest"]
            instance.mac.call.return_value = {"ok": True, "columns": columns, "rows": []}
            self.assertEqual(instance.observe_dac_checks(), "")
            instance.mac.call.return_value = {"ok": True, "columns": columns, "rows": [
                ["dac_rate_confirmed", 96000.0, 96000.0, 3, 100.0], ["dac_rate_confirmed", 44100.0, 44100.0, 2, 90.0],
                ["incomplete", 88200.0, None, 1, 80.0]]}
            self.assertIn("dac_rate_confirmed 5, incomplete 1", instance.observe_dac_checks())
            self.assertEqual(leads(), [])
            instance.mac.call.return_value["rows"].append(["failed", 96000.0, 44100.0, 1, 110.0])
            for _ in range(2):
                self.assertIn("failed 1", instance.observe_dac_checks())
            self.assertEqual(len(leads()), 1)
            self.assertIn("96000 Hz", leads()[0])
            self.assertIn("44100 Hz", leads()[0])

            checks = instance.mac.call.return_value
            instance.mac.enabled = True
            instance.mac.call.side_effect = lambda request: (
                checks if "dac_checks" in request["query"] else {"ok": True, "columns": [], "rows": []})
            self.assertIn("failed 1", instance.observe())
            instance.kb.db.close()


def stand_in_launchctl(home):
    """Stands in for launchctl, so that nothing is loaded into the session the tests run in. As with launchd, a service
    that was told to go is still found for a moment, and cannot be started again before it is gone. In the folder it
    returns, `loaded` is there while the service is, and `calls` has what was asked but for the looks."""
    folder = home / "bin"
    folder.mkdir()
    program = folder / "launchctl"
    program.write_text("""#!/bin/sh
cd "$(dirname "$0")" || exit 1
case "$1" in
  print)
    [ -e loaded ] || exit 113
    if [ -e leaving ]; then
      echo >> leaving
      [ "$(wc -l < leaving)" -lt 3 ] || rm leaving loaded
    fi ;;
  bootout)
    echo bootout >> calls
    [ -e loaded ] || exit 3
    : > leaving ;;
  bootstrap)
    echo bootstrap >> calls
    if [ -e loaded ] || [ -e refuses ]; then echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; fi
    : > loaded ;;
esac
""")
    program.chmod(0o755)
    return folder


class InstallerTests(unittest.TestCase):
    """Runs the collector's installer in a home folder of its own, with stand-ins for launchctl and RateCue."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = pathlib.Path(temp.name)
        self.launchd = stand_in_launchctl(self.home)
        # As RateCue up to 0.10.0, which finds its version only when it is started from inside its app.
        self.ratecue = self.home / "Apps/RateCue.app/Contents/MacOS/RateCue"
        self.ratecue.parent.mkdir(parents=True)
        self.ratecue.write_text("""#!/bin/sh
case "$0" in
  *.app/Contents/MacOS/RateCue) echo "RateCue 0.10.0 (build 34)" ;;
  *) echo "The app bundle is missing CFBundleName." >&2; exit 1 ;;
esac
""")
        self.ratecue.chmod(0o755)

    def install(self):
        return subprocess.run(
            ["bash", str(ROOT / "mac/install.sh")], capture_output=True, text=True,
            env={"HOME": str(self.home), "PATH": f"{self.launchd}:/usr/bin:/bin", "RATECUE_BIN": str(self.ratecue)})

    def test_an_update_starts_the_collector_once_the_old_one_is_gone(self):
        (self.launchd / "loaded").touch()
        installed = self.install()
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertIn("Collector installed and started", installed.stdout)
        self.assertEqual((self.launchd / "calls").read_text().split(), ["bootout", "bootstrap"])
        self.assertTrue((self.launchd / "loaded").exists())
        agent_file = self.home / "Library/LaunchAgents/com.streamwatch.collector.plist"
        self.assertEqual(plistlib.loads(agent_file.read_bytes())["ProgramArguments"],
                         ["/usr/bin/python3", str(self.home / "streamwatch/collector.py")])
        # What was installed has all that it needs beside it, and starts.
        started = subprocess.run(
            [sys.executable, "-c", "import collector"], cwd=self.home / "streamwatch", capture_output=True, text=True)
        self.assertEqual(started.returncode, 0, started.stderr)

    def test_the_installer_says_when_the_collector_was_not_started(self):
        (self.launchd / "refuses").touch()
        installed = self.install()
        self.assertEqual(installed.returncode, 1)
        self.assertIn("com.streamwatch.collector, and it is not running now", installed.stdout)
        self.assertNotIn("installed and started", installed.stdout)

    def test_the_gate_starts_ratecue_by_its_own_path_and_not_by_the_link(self):
        installed = self.install()
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        link = self.home / "streamwatch/ratecue"
        self.assertTrue(link.is_symlink())
        self.assertEqual(subprocess.run([str(link), "--version"], capture_output=True).returncode, 1)
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            answer = gate.run_cmd(["ratecue", "--version"])
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["output"], "RateCue 0.10.0 (build 34)\n")


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "needs macOS and a Swift compiler")
class SensorProgramTests(unittest.TestCase):
    """Builds the sensor program with its installer. The profile's DAC does not exist, so macOS is never asked for the
    camera or the microphone."""

    PROFILE = {"deviceUID": "no such DAC", "microphone": {
        "deviceID": "no such microphone", "minimumPeak": 0.2, "minimumCrestFactor": 6, "maximumLatency": 0.5}}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = pathlib.Path(temp.name)
        self.dest = self.home / "streamwatch"
        self.app = self.dest / "StreamWatchSensors.app"
        self.agent = self.home / "Library/LaunchAgents/com.streamwatch.sensors.plist"
        self.profile = self.home / "dac.json"
        self.profile.write_text(json.dumps(self.PROFILE))
        self.launchd = stand_in_launchctl(self.home)
        self.calls = self.launchd / "calls"

    def install(self, argument):
        return subprocess.run(
            ["bash", str(ROOT / "mac/install-sensors.sh"), str(argument)], capture_output=True, text=True,
            env={"HOME": str(self.home), "PATH": f"{self.launchd}:/usr/bin:/bin"})

    def test_installer_checks_the_profile_installs_and_removes(self):
        refused = self.install(self.profile)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("install.sh first", refused.stdout)
        store = collector.Store(str(self.dest / "streamwatch.db"))

        self.profile.write_text(json.dumps({**self.PROFILE, "microphone": None}))
        refused = self.install(self.profile)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("neither a camera nor a microphone", refused.stderr)
        self.assertFalse(self.app.exists() or self.agent.exists() or self.calls.exists())

        # As an update over sensors that run: they have to be gone before the new ones are started.
        self.profile.write_text(json.dumps(self.PROFILE))
        (self.launchd / "loaded").touch()
        installed = self.install(self.profile)
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertEqual(self.calls.read_text().split(), ["bootout", "bootstrap"])
        self.assertTrue((self.launchd / "loaded").exists())
        info = plistlib.loads((self.app / "Contents/Info.plist").read_bytes())
        self.assertTrue(info["NSCameraUsageDescription"] and info["NSMicrophoneUsageDescription"])
        self.assertEqual(subprocess.run(["codesign", "--verify", "--strict", str(self.app)]).returncode, 0)
        kept = self.dest / "sensors.json"
        self.assertEqual(kept.stat().st_mode & 0o777, 0o600)
        command = plistlib.loads(self.agent.read_bytes())["ProgramArguments"]
        self.assertEqual(command, [str(self.app / "Contents/MacOS/streamwatch-sensors"), "watch", str(kept),
                                   str(self.dest / "streamwatch.db")])

        # What launchd would run, for as long as it takes to write its first message to the collector's database.
        running = subprocess.Popen(command, stderr=subprocess.DEVNULL)
        try:
            deadline = time.time() + 20
            said = []
            while not said and time.time() < deadline:
                time.sleep(0.2)
                said = store.conn.execute("SELECT component, message FROM collector_health").fetchall()
            self.assertIsNone(running.poll())
        finally:
            running.terminate()
            running.wait()
        self.assertEqual(said, [("sensors", "the profile's DAC is not connected")])
        store.conn.close()

        self.assertEqual(self.install("remove").returncode, 0)
        self.assertFalse(self.app.exists() or self.agent.exists() or (self.launchd / "loaded").exists())
        self.assertTrue(kept.exists())

    def test_a_result_is_written_as_the_table_names_it(self):
        store = collector.Store(str(self.dest / "streamwatch.db"))
        program = self.home / "main.swift"
        program.write_text("""
            import Foundation
            let store = try Store(path: CommandLine.arguments[1])
            let check = DACCheck(previousRate: 44_100, rate: 96_000, changedAt: uptime() - 3)
            let light = LightReading(at: check.changedAt + 0.4, rate: 96_000, confidence: 0.98)
            store.record(check.result(lights: [light], clicks: [check.changedAt - 0.1], maximumLatency: 0.5))
            store.record(check.result(lights: [], clicks: [], maximumLatency: nil))
            Thread.sleep(forTimeInterval: 0.5)
        """)
        subprocess.run(["swiftc", str(ROOT / "mac/sensors/SensorRule.swift"), str(ROOT / "mac/sensors/SensorWatch.swift"),
                        str(ROOT / "mac/sensors/PhoneCamera.swift"),
                        str(program), "-o", str(self.home / "program")], check=True)
        subprocess.run([str(self.home / "program"), str(self.dest / "streamwatch.db")], check=True)
        rows = store.conn.execute("SELECT * FROM dac_checks ORDER BY id").fetchall()
        store.conn.close()
        self.assertAlmostEqual(rows[0][1], time.time() - 3, delta=5)
        self.assertEqual([row[2:] for row in rows], [
            (44100.0, 96000.0, "transition_verified", 96000.0, 0.98, 0.4, -0.1),
            (44100.0, 96000.0, "incomplete", None, None, None, None)])


class AgentTests(unittest.TestCase):
    def test_model_evaluation_seeder_clones_and_prioritizes_fixed_leads(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "source.db"
            target = pathlib.Path(temp) / "candidate.db"
            source_kb = agent.KB(str(source))
            source_kb.db.close()

            model_eval_seed.clone_database(str(source), str(target))
            model_eval_seed.seed(str(target))
            eval_db = sqlite3.connect(target)
            leads = eval_db.execute(
                "SELECT priority FROM leads WHERE rationale = ?",
                (model_eval_seed.EVAL_MARKER,),
            ).fetchall()
            eval_db.close()
            self.assertEqual(len(leads), len(model_eval_seed.LEADS))
            self.assertTrue(all(row[0] == 99 for row in leads))

    def test_cycle_schema_migrates_model_evaluation_metrics(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "agent.db"
            old_db = sqlite3.connect(path)
            old_db.execute(
                "CREATE TABLE cycles(id INTEGER PRIMARY KEY, ts REAL, lead_id INTEGER, "
                "mode TEXT, steps INTEGER, summary TEXT, exhausted INTEGER)"
            )
            old_db.commit()
            old_db.close()
            kb = agent.KB(str(path))
            columns = {row["name"] for row in kb.db.execute("PRAGMA table_info(cycles)")}
            self.assertTrue(
                {"tool_calls", "duplicate_tool_calls", "finish_cycle_called"} <= columns
            )
            kb.db.close()

    def test_existing_agent_database_receives_prediction_lead(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "agent.db"
            old_db = sqlite3.connect(path)
            old_db.executescript(agent.KB.SCHEMA)
            old_db.execute(
                "INSERT INTO leads(ts,question,rationale,priority,status,attempts,notes,updated) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (1.0, "Existing unrelated lead", "test", 3, "open", 0, "", 1.0),
            )
            old_db.commit()
            old_db.close()
            kb = agent.KB(str(path))
            prediction = kb.db.execute(
                "SELECT status FROM leads WHERE question=?",
                (agent.SEED_LEADS[0][1],),
            ).fetchone()
            self.assertIsNotNone(prediction)
            self.assertEqual(prediction["status"], "open")
            kb.db.close()

    def test_cycle_counts_duplicate_tool_calls_and_finish(self):
        with tempfile.TemporaryDirectory() as temp:
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance.brief = lambda lead, mode, observations: "brief"

            def call(name, arguments, call_id):
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(
                        finish_reason="tool_calls",
                        message=types.SimpleNamespace(
                            content="",
                            tool_calls=[types.SimpleNamespace(
                                id=call_id,
                                function=types.SimpleNamespace(
                                    name=name,
                                    arguments=arguments,
                                ),
                            )],
                        ),
                    )]
                )

            instance.chat = mock.Mock(side_effect=[
                call("search_findings", '{"text":"timing"}', "one"),
                call("search_findings", '{"text":"timing"}', "two"),
                call(
                    "finish_cycle",
                    '{"summary":"done","exhausted":false}',
                    "three",
                ),
            ])
            instance.call_tool = lambda name, args: (
                instance.t_finish_cycle(**args) if name == "finish_cycle" else "result"
            )

            instance.run_cycle("brainstorm", None, "")
            row = instance.kb.db.execute(
                "SELECT tool_calls, duplicate_tool_calls, finish_cycle_called FROM cycles"
            ).fetchone()
            self.assertEqual(row["tool_calls"], 3)
            self.assertEqual(row["duplicate_tool_calls"], 1)
            self.assertEqual(row["finish_cycle_called"], 1)
            instance.kb.db.close()

    def test_no_think_sends_openai_compatible_template_parameter(self):
        client = mock.Mock()
        client.chat.completions.create.return_value = "completion"
        instance = agent.Agent.__new__(agent.Agent)
        instance.llm = client
        with mock.patch.object(agent, "NO_THINK", True):
            self.assertEqual(instance.chat([{"role": "user", "content": "test"}], []), "completion")
        request = client.chat.completions.create.call_args.kwargs
        self.assertEqual(
            request["extra_body"]["chat_template_kwargs"]["enable_thinking"],
            False,
        )

    @staticmethod
    def refusal(status, message):
        error = Exception(message)
        error.status_code = status
        return error

    def test_agent_stops_sending_an_option_a_model_server_refuses(self):
        client = mock.Mock()
        client.chat.completions.create.side_effect = [
            self.refusal(400, "Unsupported parameter: 'max_tokens' is not supported with this model. "
                              "Use 'max_completion_tokens' instead."),
            self.refusal(400, "Unrecognized request argument supplied: chat_template_kwargs"),
            self.refusal(400, "Unsupported value: 'temperature' does not support 0.4 with this model."),
            "completion",
        ]
        instance = agent.Agent.__new__(agent.Agent)
        instance.llm = client
        with mock.patch.object(agent, "NO_THINK", True), mock.patch.object(agent.time, "sleep") as sleep:
            self.assertEqual(instance.chat([{"role": "user", "content": "test"}], []), "completion")
        # Each refusal was answered by changing the request, not by waiting.
        sleep.assert_not_called()
        request = client.chat.completions.create.call_args.kwargs
        self.assertNotIn("max_tokens", request)
        self.assertEqual(request["max_completion_tokens"], agent.LLM_MAX_TOKENS)
        self.assertNotIn("extra_body", request)
        self.assertNotIn("temperature", request)
        self.assertEqual(request["tool_choice"], "auto")
        # The adjustment is remembered for the next call.
        client.chat.completions.create.side_effect = ["again"]
        self.assertEqual(instance.chat([], []), "again")
        self.assertIn("max_completion_tokens", client.chat.completions.create.call_args.kwargs)

    def test_a_hosted_model_is_sent_no_temperature_and_its_usage_is_counted(self):
        instance = agent.Agent.__new__(agent.Agent)
        with mock.patch.object(agent, "LLM_BASE_URL", "https://api.anthropic.com/v1"):
            self.assertNotIn("temperature", instance.chat_request([], []))
        local = agent.Agent.__new__(agent.Agent)
        with mock.patch.object(agent, "LLM_BASE_URL", "http://192.168.0.20:8080/v1"):
            self.assertEqual(local.chat_request([], [])["temperature"], 0.4)
        for setting, expected in (("0.7", 0.7), ("none", None)):
            chosen = agent.Agent.__new__(agent.Agent)
            with mock.patch.object(agent, "LLM_TEMPERATURE", setting), \
                    mock.patch.object(agent, "LLM_BASE_URL", "https://api.anthropic.com/v1"):
                self.assertEqual(chosen.chat_request([], []).get("temperature"), expected)

        counted = agent.Agent.__new__(agent.Agent)
        counted.cycle_tokens = [0, 0]
        counted.llm = mock.Mock()
        counted.llm.chat.completions.create.side_effect = [
            types.SimpleNamespace(usage=types.SimpleNamespace(prompt_tokens=1200, completion_tokens=300)),
            types.SimpleNamespace(usage=types.SimpleNamespace(prompt_tokens=1500, completion_tokens=None)),
            types.SimpleNamespace(usage=None),
            "a server that reports no usage",
        ]
        for _ in range(4):
            counted.chat([], [])
        self.assertEqual(counted.cycle_tokens, [2700, 300])

    def test_a_login_supplies_tokens_and_is_renewed(self):
        tokens = iter(["token-1", "token-2", "token-3"])
        built = []

        def fake_openai(**kwargs):
            built.append(kwargs)
            client = mock.Mock()
            client.chat.completions.create.side_effect = lambda **request: f"answered with {kwargs['api_key']}"
            return client

        with mock.patch.object(agent, "LLM_AUTH", "anthropic-login"), \
                mock.patch.object(agent, "LLM_BASE_URL", "https://api.anthropic.com/v1"), \
                mock.patch.object(agent, "login_token", lambda: next(tokens)), \
                mock.patch.object(agent, "OpenAI", fake_openai):
            instance = agent.Agent.__new__(agent.Agent)
            instance.connect()
            self.assertEqual(built[0]["api_key"], "token-1")
            self.assertEqual(built[0]["default_headers"], {"anthropic-beta": "oauth-2025-04-20"})
            self.assertEqual(instance.chat([], []), "answered with token-1")
            # An old token is replaced before the next request.
            instance.llm_connected -= agent.LOGIN_TOKEN_MAX_AGE + 1
            self.assertEqual(instance.chat([], []), "answered with token-2")
            # A token refused in between renewals is replaced once, and the request repeated.
            instance.llm.chat.completions.create.side_effect = self.refusal(401, "expired")
            self.assertEqual(instance.chat([], []), "answered with token-3")
            self.assertEqual(len(built), 3)

    def test_the_login_token_comes_from_the_cli_and_never_from_the_environment(self):
        ran = {}

        def fake_run(argv, **kwargs):
            ran["argv"], ran["env"] = argv, kwargs["env"]
            return types.SimpleNamespace(returncode=0, stdout="sk-ant-oat01-example\n", stderr="")

        anthropic = mock.patch.object(agent, "LLM_BASE_URL", "https://api.anthropic.com/v1")
        anthropic.start()
        self.addCleanup(anthropic.stop)
        with mock.patch.object(agent, "anthropic_cli", lambda: "/opt/homebrew/bin/ant"), \
                mock.patch.object(agent.subprocess, "run", fake_run), \
                mock.patch.dict(agent.os.environ, {"ANTHROPIC_API_KEY": "stale", "ANTHROPIC_AUTH_TOKEN": "stale"}):
            self.assertEqual(agent.login_token(), "sk-ant-oat01-example")
        self.assertEqual(ran["argv"], ["/opt/homebrew/bin/ant", "auth", "print-credentials", "--access-token"])
        self.assertNotIn("ANTHROPIC_API_KEY", ran["env"])
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", ran["env"])
        for result in (types.SimpleNamespace(returncode=1, stdout="", stderr="not logged in"),
                       types.SimpleNamespace(returncode=0, stdout='{"access_token": "x", "more": 1}', stderr="")):
            with mock.patch.object(agent, "anthropic_cli", lambda: "/opt/homebrew/bin/ant"), \
                    mock.patch.object(agent.subprocess, "run", lambda *a, **k: result):
                with self.assertRaises(agent.LLMRefused):
                    agent.login_token()
        with mock.patch.object(agent, "anthropic_cli", lambda: None):
            with self.assertRaises(agent.LLMRefused):
                agent.login_token()

    def test_an_account_without_credit_stops_the_agent_instead_of_retrying(self):
        instance = agent.Agent.__new__(agent.Agent)
        instance.llm = mock.Mock()
        instance.llm.chat.completions.create.side_effect = self.refusal(
            400, "Your credit balance is too low to access the Anthropic API.")
        with mock.patch.object(agent.time, "sleep") as sleep:
            with self.assertRaises(agent.LLMRefused) as raised:
                instance.chat([], [])
        sleep.assert_not_called()
        self.assertIn("no credit", str(raised.exception))
        self.assertEqual(instance.llm.chat.completions.create.call_count, 1)
        self.assertIsNotNone(agent.account_refusal(402, "payment required"))
        self.assertIsNotNone(agent.account_refusal(429, "insufficient_quota"))
        self.assertIsNone(agent.account_refusal(429, "rate limit exceeded"))
        self.assertIsNone(agent.account_refusal(400, "model not found"))

    def test_agent_does_not_retry_a_refused_key_or_adapt_to_an_unrelated_refusal(self):
        instance = agent.Agent.__new__(agent.Agent)
        instance.llm = mock.Mock()
        instance.llm.chat.completions.create.side_effect = self.refusal(401, "Incorrect API key provided")
        with mock.patch.object(agent.time, "sleep") as sleep:
            with self.assertRaises(agent.LLMRefused):
                instance.chat([], [])
        sleep.assert_not_called()
        self.assertEqual(instance.llm.chat.completions.create.call_count, 1)
        # A refusal that names nothing this agent sends is an ordinary failure: wait and retry.
        instance.llm.chat.completions.create.side_effect = [self.refusal(400, "model not found"), "completion"]
        with mock.patch.object(agent.time, "sleep") as sleep:
            self.assertEqual(instance.chat([], []), "completion")
        sleep.assert_called_once()

    def test_a_dead_address_of_the_model_host_is_given_up_quickly(self):
        built = []
        for auth in ("key", "anthropic-login"):
            with mock.patch.object(agent, "LLM_AUTH", auth), mock.patch.object(agent, "login_token", lambda: "token"), \
                    mock.patch.object(agent, "OpenAI", lambda **kwargs: built.append(kwargs)):
                agent.Agent.__new__(agent.Agent).connect()
        for kwargs in built:
            self.assertEqual(kwargs["timeout"].connect, agent.LLM_CONNECT_TIMEOUT)
            self.assertEqual(kwargs["timeout"].read, agent.LLM_TIMEOUT)
        self.assertEqual(len(built), 2)
        self.assertLess(agent.LLM_CONNECT_TIMEOUT, 10)

    def agent_with_a_clock(self, limit, answers):
        """An agent whose waiting takes no time. `answers` is what the model does with each request in turn."""
        clock = types.SimpleNamespace(now=1000.0)
        for target, name, value in ((agent.time, "sleep", lambda seconds: setattr(clock, "now", clock.now + seconds)),
                                    (agent.time, "monotonic", lambda: clock.now), (agent, "LLM_SILENCE_LIMIT", limit)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        instance = agent.Agent.__new__(agent.Agent)
        instance.llm = mock.Mock()
        instance.llm.chat.completions.create.side_effect = answers
        return instance, clock

    def test_a_model_that_stays_silent_stops_the_agent_and_costs_no_lead_an_attempt(self):
        instance, clock = self.agent_with_a_clock(4 * 3600, Exception("Connection error."))
        with tempfile.TemporaryDirectory() as temp:
            instance.kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance.repos = mock.Mock(**{"sync.return_value": []})
            instance.observe = lambda: ""
            instance.brief = lambda lead, mode, observations: "brief"
            with self.assertLogs("streamwatch", "WARNING"), self.assertRaises(agent.LLMSilent) as raised:
                instance.run()
            self.assertEqual(instance.kb.q("SELECT sum(attempts) FROM leads")[0][0], 0)
            instance.kb.db.close()
        self.assertIn("Connection error.", str(raised.exception))
        # It kept trying for the whole limit, and noticed the end of it at the next try.
        self.assertGreaterEqual(clock.now - 1000, 4 * 3600)
        self.assertLess(clock.now - 1000, 4 * 3600 + 600)

    def test_an_answer_ends_the_silence_and_a_limit_of_zero_never_stops(self):
        away = Exception("Connection error.")
        instance, clock = self.agent_with_a_clock(1000, [away] * 4 + ["completion"] + [away] * 8)
        with self.assertLogs("streamwatch", "WARNING"):
            self.assertEqual(instance.chat([], []), "completion")
            answered = clock.now
            with self.assertRaises(agent.LLMUnavailable):
                instance.chat([], [])
            with self.assertRaises(agent.LLMSilent):
                instance.chat([], [])
        self.assertGreaterEqual(clock.now - answered, 1000)

        endless, clock = self.agent_with_a_clock(0, away)
        with self.assertLogs("streamwatch", "WARNING"):
            for _ in range(50):
                with self.assertRaises(agent.LLMUnavailable):
                    endless.chat([], [])
        self.assertGreater(clock.now, 12 * 3600)

    def test_a_lead_is_attempted_once_the_model_answers(self):
        with tempfile.TemporaryDirectory() as temp:
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance.brief = lambda lead, mode, observations: "brief"
            words = types.SimpleNamespace(content="words, and no tool call", tool_calls=None)
            answer = types.SimpleNamespace(choices=[types.SimpleNamespace(finish_reason="stop", message=words)])
            lead = instance.kb.next_lead()
            instance.chat = mock.Mock(side_effect=agent.LLMUnavailable("LLM unavailable"))
            with self.assertRaises(agent.LLMUnavailable):
                instance.run_cycle("lead", lead, "")
            attempts = "SELECT attempts FROM leads WHERE id=?"
            self.assertEqual(instance.kb.q(attempts, (lead["id"],))[0][0], 0)
            instance.chat = mock.Mock(return_value=answer)
            instance.run_cycle("lead", lead, "")
            self.assertEqual(instance.chat.call_count, 2)
            self.assertEqual(instance.kb.q(attempts, (lead["id"],))[0][0], 1)
            instance.kb.db.close()

    def test_a_trial_writes_its_drafts_into_its_own_folder_alone(self):
        # A trial works on a copy of the agent's database, which names the files of the agent it was copied from.
        with tempfile.TemporaryDirectory() as temp:
            home = pathlib.Path(temp)
            def an_agent(database):
                instance = agent.Agent.__new__(agent.Agent)
                instance.kb, instance.cycle_lead_id = agent.KB(str(database)), None
                return instance
            words = ("Raise the start bound", "bug", "The bound is 15 s.", "Make it 20 s.", "Three plays.")
            live = an_agent(home / "live.db")
            with mock.patch.object(agent, "PROPOSALS_DIR", str(home / "live")):
                live.t_add_proposal(*words)
            live.kb.db.close()
            [draft] = (home / "live").iterdir()
            before = draft.read_text()

            model_eval_seed.clone_database(str(home / "live.db"), str(home / "trial.db"))
            model_eval_seed.seed(str(home / "trial.db"))
            trial = an_agent(home / "trial.db")
            with mock.patch.object(agent, "PROPOSALS_DIR", str(home / "trial")):
                said = trial.t_add_proposal(*words[:3], "Leave it, and say why it is 15 s.", "The archived plays say otherwise.")
                self.assertIn("Updated existing proposal #1", said)
                # A second revision goes on with the trial's own file.
                trial.t_add_proposal(*words[:3], "Something else altogether, for the same place.", "A play of today.")
            [copy] = (home / "trial").iterdir()
            self.assertEqual(copy.name, draft.name)
            self.assertIn("Leave it, and say why it is 15 s.", copy.read_text())
            self.assertIn("Something else altogether", copy.read_text())
            self.assertEqual(trial.kb.q("SELECT path FROM proposals")[0][0], str(copy))
            trial.kb.db.close()
            self.assertEqual(draft.read_text(), before)
            self.assertEqual([entry.name for entry in (home / "live").iterdir()], [draft.name])

    def test_a_limit_of_cycles_is_counted_over_restarts(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "agent.db"
            def cycles(limit, *then):
                """One start of the agent, as a service manager makes it: how many cycles it began, and whether it came back."""
                instance = agent.Agent.__new__(agent.Agent)
                instance.kb = agent.KB(str(path))
                instance.repos = types.SimpleNamespace(sync=lambda kb: [])
                instance.observe = instance.write_report = lambda: ""
                instance.run_cycle = mock.Mock(side_effect=list(then))
                came_back = True
                with mock.patch.object(agent, "MAX_CYCLES", limit), mock.patch.object(agent.time, "sleep"):
                    try:
                        instance.run()
                    except (KeyboardInterrupt, StopIteration):
                        came_back = False
                instance.kb.db.close()
                return instance.run_cycle.call_count, came_back

            # A crash in the third of four cycles: two are done, and the next start does the other two.
            self.assertEqual(cycles(4, False, False, KeyboardInterrupt), (3, False))
            self.assertEqual(cycles(4, *[False] * 9), (2, True))
            # Used up. Somebody who starts it again gets as many more.
            self.assertEqual(cycles(4, *[False] * 9), (4, True))
            # A model that is away does no cycle, and none is counted.
            self.assertEqual(cycles(2, agent.LLMUnavailable(), False, KeyboardInterrupt), (3, False))
            # Another limit begins with its own number, and none is without an end and forgets what was left.
            self.assertEqual(cycles(3, *[False] * 9), (3, True))
            self.assertEqual(cycles(2, False, KeyboardInterrupt), (2, False))
            self.assertEqual(cycles(0, *[False] * 9), (10, False))
            self.assertEqual(cycles(2, *[False] * 9), (2, True))
            # What is left of the agent's own limit is not a trial's.
            self.assertEqual(cycles(4, False, KeyboardInterrupt), (2, False))
            model_eval_seed.clone_database(str(path), str(pathlib.Path(temp) / "trial.db"))
            model_eval_seed.seed(str(pathlib.Path(temp) / "trial.db"))
            path = pathlib.Path(temp) / "trial.db"
            self.assertEqual(cycles(4, *[False] * 9), (4, True))

    def test_an_agent_that_has_done_its_cycles_is_not_restarted(self):
        with mock.patch.object(agent, "Agent") as made, mock.patch.object(agent.logging, "basicConfig"), \
                mock.patch.object(agent, "MAX_CYCLES", 4), mock.patch.object(agent.sys, "platform", "darwin"), \
                mock.patch.dict(agent.os.environ, {"XPC_SERVICE_NAME": "com.streamwatch.agent"}), \
                mock.patch.object(agent.subprocess, "run") as run:
            run.return_value = types.SimpleNamespace(returncode=0, stdout="", stderr="")
            made.return_value.run.return_value = None
            with self.assertLogs("streamwatch", "INFO") as logged, self.assertRaises(SystemExit) as raised:
                agent.main()
        self.assertIn("the 4 cycles that MAX_CYCLES allows are done", logged.output[-1])
        self.assertEqual(raised.exception.code, agent.SILENT_EXIT)
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [["/bin/launchctl", "bootout", f"gui/{os.getuid()}/com.streamwatch.agent"]])

    def test_an_agent_that_stops_itself_is_not_restarted(self):
        def stop(service):
            with mock.patch.object(agent, "Agent") as made, mock.patch.object(agent.logging, "basicConfig"), \
                    mock.patch.object(agent.sys, "platform", "darwin"), \
                    mock.patch.dict(agent.os.environ, {"XPC_SERVICE_NAME": service}), \
                    mock.patch.object(agent.subprocess, "run") as run:
                run.return_value = types.SimpleNamespace(returncode=0, stdout="", stderr="")
                made.return_value.run.side_effect = agent.LLMSilent("the model has answered nothing for 4.0 hours")
                with self.assertLogs("streamwatch", "ERROR") as logged, self.assertRaises(SystemExit) as raised:
                    agent.main()
            self.assertIn("answered nothing for 4.0 hours", logged.output[0])
            self.assertEqual(raised.exception.code, agent.SILENT_EXIT)
            return [call.args[0] for call in run.call_args_list]

        # launchd restarts whatever exits, so the agent is unloaded by the name RateCue starts it by.
        self.assertEqual(stop("com.streamwatch.agent"),
                         [["/bin/launchctl", "bootout", f"gui/{os.getuid()}/com.streamwatch.agent"]])
        # Started by hand, or from another program's job, there is nothing of its own to unload.
        self.assertEqual(stop("0"), [])
        self.assertEqual(stop("org.example.another-job"), [])
        # systemd goes by the exit status.
        self.assertIn(f"\nRestartPreventExitStatus={agent.SILENT_EXIT}\n", (ROOT / "llm-box/provision.sh").read_text())

    def test_public_queries_reject_private_identifiers_and_local_paths(self):
        self.assertIsNotNone(agent.public_query_issue('"/Users/listener/Library/test"'))
        self.assertIsNotNone(agent.public_query_issue("device 00112233-4455-6677-8899-aabbccddeeff"))
        self.assertIsNone(agent.public_query_issue('fpfs_ReportAudioPlaybackThroughFigLog BitDepth'))

    def test_prediction_observations_feed_agent_scorecard(self):
        with tempfile.TemporaryDirectory() as temp:
            kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            kb.x(
                "INSERT INTO prediction_daily_observations(metric_date, horizon, ts, data) VALUES(?,?,?,?)",
                ("2026-01-01", 1, 100.0, json.dumps({
                    "sequence_hits": 1, "sequence_misses": 0,
                    "rate_hits": 1, "rate_misses": 0,
                    "depth_hits": 0, "depth_misses": 1,
                })),
            )
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = kb
            scorecard = instance.scorecard()
            self.assertIn("horizon 1 sequence 1/0", scorecard)
            self.assertIn("rate 1/0", scorecard)
            self.assertIn("depth 0/1", scorecard)
            kb.db.close()

    def test_prediction_daily_observations_refresh_aggregate_metrics(self):
        with tempfile.TemporaryDirectory() as temp:
            kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = kb
            instance.mac = mock.Mock()
            columns = [
                "metric_date", "horizon", "prediction_count", "pending_count",
                "sequence_hits", "sequence_misses", "rate_hits", "rate_misses",
                "depth_hits", "depth_misses", "mean_sequence_confidence",
                "mean_observed_after_s",
            ]
            first = ["2026-01-01", 1, 2, 1, 1, 0, 0, 0, 0, 0, 0.5, 30.0]
            second = ["2026-01-01", 1, 2, 0, 2, 0, 2, 0, 2, 0, 0.5, 30.0]
            instance.mac.call.side_effect = [
                {"ok": True, "columns": columns, "rows": [first]},
                {"ok": True, "columns": columns, "rows": [second]},
            ]
            instance.observe_predictions()
            instance.observe_predictions()
            stored = kb.db.execute(
                "SELECT json_extract(data, '$.rate_hits'), "
                "json_extract(data, '$.depth_hits') FROM prediction_daily_observations"
            ).fetchone()
            self.assertEqual(tuple(stored), (2, 2))
            lead = kb.db.execute(
                "SELECT priority, status FROM leads "
                "WHERE rationale='resolved aggregate prediction metrics became available'"
            ).fetchone()
            self.assertEqual(tuple(lead), (5, "open"))
            kb.db.close()

    def test_observe_retries_predictions_without_new_tracks(self):
        with tempfile.TemporaryDirectory() as temp:
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance.mac = mock.Mock()
            instance.mac.enabled = True
            instance.mac.call.return_value = {
                "ok": True, "columns": ["prediction_id"], "rows": [],
            }
            instance.observe_predictions = mock.Mock(return_value="1 retried prediction")
            result = instance.observe()
            self.assertIn("1 retried prediction", result)
            instance.observe_predictions.assert_called_once()
            instance.kb.db.close()

    def test_transcript_trim_removes_old_tool_turns_and_respects_budget(self):
        old_budget = agent.CONTEXT_CHAR_BUDGET
        agent.CONTEXT_CHAR_BUDGET = 1600
        messages = [
            {"role": "system", "content": "s" * 400},
            {"role": "user", "content": "old brief " + "b" * 5000 + "\nFOCUS LEAD at the end"},
        ]
        for index in range(8):
            messages.append({
                "role": "assistant",
                "content": "reasoning " * 20,
                "tool_calls": [{
                    "id": str(index), "type": "function",
                    "function": {"name": "tool", "arguments": "{}"},
                }],
            })
            messages.append({"role": "tool", "tool_call_id": str(index), "content": "x" * 3000})
        try:
            agent.Agent.__new__(agent.Agent).trim(messages, [{"name": "large"}])
            size = sum(len(m.get("content") or "") + len(str(m.get("tool_calls") or ""))
                       for m in messages) + len(str([{"name": "large"}]))
            self.assertLessEqual(size, agent.CONTEXT_CHAR_BUDGET)
            self.assertEqual(messages[0]["role"], "system")
            self.assertEqual(messages[1]["role"], "user")
            self.assertIn("FOCUS LEAD at the end", messages[1]["content"])
        finally:
            agent.CONTEXT_CHAR_BUDGET = old_budget

    def test_fetch_revalidates_redirect_target_before_connecting(self):
        headers = Message()
        headers["Location"] = "http://127.0.0.1/private"
        redirect = HTTPError("https://public.example/start", 302, "Found", headers, None)

        class Opener:
            calls = 0

            def open(self, request, timeout):
                self.calls += 1
                raise redirect

        opener = Opener()
        with mock.patch.object(agent.urllib.request, "build_opener", return_value=opener), \
             mock.patch.object(
                 agent, "resolve_public_addresses",
                 side_effect=[["93.184.216.34"], ValueError("private redirect")],
             ):
            with self.assertRaisesRegex(ValueError, "only public"):
                agent.fetch_public_url("https://public.example/start")
        self.assertEqual(opener.calls, 1)

    def test_fetch_guard_refuses_addresses_that_are_not_global(self):
        def resolves_to(address):
            family = agent.socket.AF_INET6 if ":" in address else agent.socket.AF_INET
            return [(family, agent.socket.SOCK_STREAM, 6, "", (address, 0))]

        for address in ("100.64.1.2", "10.0.0.5", "127.0.0.1", "169.254.1.1", "0.0.0.0",
                        "::1", "::ffff:127.0.0.1", "::ffff:100.64.1.2", "fd7a:115c:a1e0::1", "224.0.0.1"):
            with mock.patch.object(agent.socket, "getaddrinfo", return_value=resolves_to(address)):
                with self.assertRaises(ValueError, msg=address):
                    agent.resolve_public_addresses("host.example")
        with mock.patch.object(agent.socket, "getaddrinfo", return_value=resolves_to("93.184.216.34")):
            self.assertEqual(agent.resolve_public_addresses("host.example"), ["93.184.216.34"])

    def test_trim_leaves_unread_tool_results_whole(self):
        call = {"id": "1", "type": "function", "function": {"name": "fetch_url", "arguments": "{}"}}
        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "brief"},
            {"role": "assistant", "content": "", "tool_calls": [dict(call, id="0")]},
            {"role": "tool", "tool_call_id": "0", "content": "o" * 6000},
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "1", "content": "n" * 6000 + "\n[... call fetch_url with offset=6000]"},
        ]
        agent.Agent.__new__(agent.Agent).trim(messages, [])
        self.assertTrue(messages[3]["content"].endswith("[trimmed to save context]"))
        self.assertLess(len(messages[3]["content"]), 2000)
        self.assertTrue(messages[5]["content"].endswith("offset=6000]"))

    def test_observe_leaves_a_track_that_is_still_playing_for_later(self):
        ended = {"playback_id": 1, "est_start": 1000.0, "duration": 200.0, "mac_now": 1300.0}
        playing = {"playback_id": 2, "est_start": 1210.0, "duration": 240.0, "mac_now": 1300.0}
        self.assertEqual(agent.settled_tracks([ended, playing]), [{"playback_id": 1, "est_start": 1000.0, "duration": 200.0}])
        self.assertEqual(agent.settled_tracks([playing]), [])
        over = dict(playing, mac_now=1210.0 + 240.0 + 11)
        self.assertEqual([row["playback_id"] for row in agent.settled_tracks([ended, over])], [1, 2])

        with tempfile.TemporaryDirectory() as temp:
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance.mac = mock.Mock()
            instance.mac.enabled = True
            columns = list(playing)
            instance.mac.call.return_value = {
                "ok": True, "columns": columns, "rows": [[row[c] for c in columns] for row in (ended, playing)]}
            instance.observe_predictions = mock.Mock(return_value="none")
            instance.observe_dac_checks = mock.Mock(return_value="")
            self.assertIn("1 new track(s)", instance.observe())
            self.assertEqual(instance.kb.get("obs_watermark"), "1")
            self.assertEqual(instance.kb.q("SELECT count(*) FROM observations")[0][0], 1)
            instance.kb.db.close()

    def observer(self, call):
        """An agent with a database of its own and a Mac that answers with `call`."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        instance = agent.Agent.__new__(agent.Agent)
        instance.kb = agent.KB(str(pathlib.Path(temp.name) / "agent.db"))
        self.addCleanup(instance.kb.db.close)
        instance.mac = mock.Mock()
        instance.mac.enabled = True
        instance.mac.call.side_effect = call
        instance.observe_predictions = mock.Mock(return_value="none")
        instance.observe_dac_checks = mock.Mock(return_value="")
        return instance

    def test_a_backlog_is_read_through_the_gate_in_pages(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "streamwatch.db"
            store = collector.Store(str(path))
            now = time.time()
            # Each of 230 tracks is over when the next begins, but for the last, which began 20 s ago.
            for place in range(230):
                store.insert("playback_events", ts=now - 20 - (229 - place) * 100, kind="track_start", state="playing", name="title",
                             persistent_id=str(place), duration=80.0 + place % 9, position=0.0)
            store.conn.close()
            call = through_the_gate(path)
            # All that a cycle takes in, in one question: this is what the agent asked, and what it was told each time.
            self.assertIn("too large", call({"op": "sql", "query": f"SELECT * FROM track_formats LIMIT {agent.OBSERVE_BATCH}"})["error"])
            for page in (agent.OBSERVE_PAGE, agent.OBSERVE_BATCH):  # The second is too long for the gate, and is halved.
                with mock.patch.object(agent, "OBSERVE_PAGE", page):
                    instance = self.observer(call)
                    self.assertTrue(instance.observe().startswith(f"{agent.OBSERVE_BATCH} new track(s)"))
                    self.assertEqual(instance.kb.get("obs_watermark"), "200")
                    self.assertTrue(instance.observe().startswith("29 new track(s)"))
                    self.assertTrue(instance.observe().startswith("No new tracks"))
                    self.assertEqual([row[0] for row in instance.kb.q("SELECT playback_id FROM observations ORDER BY playback_id")],
                                     list(range(1, 230)))

    def test_a_track_at_the_end_of_a_page_that_may_still_play_is_read_with_the_next(self):
        # Skipped a moment ago, the second could still be playing by its length. The third says that it is over.
        columns = ("playback_id", "est_start", "duration", "mac_now")
        tracks = [(1, 1000.0, 200.0, 1300.0), (2, 1210.0, 240.0, 1300.0), (3, 1290.0, 240.0, 1300.0)]
        def call(request):
            after, most = map(int, re.search(r"playback_id > (\d+) .* LIMIT (\d+)", request["query"]).groups())
            return {"ok": True, "columns": list(columns), "rows": [track for track in tracks if track[0] > after][:most]}
        with mock.patch.object(agent, "OBSERVE_PAGE", 2):
            instance = self.observer(call)
            self.assertTrue(instance.observe().startswith("2 new track(s)"))
            self.assertEqual(instance.kb.get("obs_watermark"), "2")
        # With one to a page there is no telling, and the question is not asked for ever.
        with mock.patch.object(agent, "OBSERVE_PAGE", 1):
            instance = self.observer(call)
            self.assertTrue(instance.observe().startswith("1 new track(s)"))
            self.assertEqual(instance.mac.call.call_count, 2)

    def test_what_was_read_before_a_page_fails_is_kept(self):
        columns = ["playback_id", "est_start", "duration", "mac_now"]
        rows = [[place, place * 300.0, 200.0, 90000.0] for place in range(1, agent.OBSERVE_PAGE + 1)]
        instance = self.observer([{"ok": True, "columns": columns, "rows": rows}, {"ok": False, "error": "ssh timed out"},
                                  {"ok": False, "error": "ssh timed out"}])
        seen = instance.observe()
        self.assertTrue(seen.startswith(f"{agent.OBSERVE_PAGE} new track(s)"))
        self.assertIn("The tracks after these could not be read: ssh timed out", seen)
        self.assertEqual(instance.kb.get("obs_watermark"), str(agent.OBSERVE_PAGE))
        self.assertEqual(instance.observe(), "Could not read observations: ssh timed out")

    def test_observe_tells_a_rate_that_differs_and_calls_a_lossy_play_lossy(self):
        # The depth agrees in the first two and the rate does not: Music reported RateCue's format for another stream around
        # the first, and for none around the second. The third is lossy.
        first = {
            "playback_id": 1, "est_start": 1000.0, "duration": 200.0, "mac_now": 9000.0,
            "stream_sample_rate_hz": 48000.0, "stream_bit_depth": 24, "decoder_rate_hz": 48000.0, "decoder_bit_depth": 24,
            "ratecue_title": "96k / 24", "ratecue_rate_hz": 96000.0, "ratecue_depth": 24,
            "ratecue_vs_decoder": "match", "ratecue_rate_vs_decoder": "MISMATCH", "ratecue_format_reported": 1,
            "ls_vs_decoder": "match", "ls_rate_vs_decoder": "MISMATCH",
        }
        second = dict(first, playback_id=2, est_start=1200.0, ratecue_title="192k / 24", ratecue_rate_hz=192000.0,
                      ratecue_format_reported=0)
        third = dict(first, playback_id=3, est_start=1400.0, stream_bit_depth=None, decoder_bit_depth=None,
                     ratecue_title="48k / lossy", ratecue_rate_hz=48000.0, ratecue_depth=None,
                     ratecue_rate_vs_decoder="match", ls_vs_decoder="ls_none", ls_rate_vs_decoder="ls_none")
        with tempfile.TemporaryDirectory() as temp:
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance.mac = mock.Mock()
            instance.mac.enabled = True
            instance.mac.call.return_value = {
                "ok": True, "columns": list(first), "rows": [[row[c] for c in first] for row in (first, second, third)]}
            instance.observe_predictions = mock.Mock(return_value="none")
            instance.observe_dac_checks = mock.Mock(return_value="")
            seen = instance.observe()
            self.assertIn("decoder 48000.0 Hz / 24-bit, RateCue '96k / 24' (depth match, rate MISMATCH)", seen)
            self.assertIn("decoder 48000.0 Hz / lossy, RateCue '48k / lossy' (depth match, rate match)", seen)
            self.assertEqual([row["flags"] for row in instance.kb.q("SELECT flags FROM observations ORDER BY playback_id")],
                             ["RC_RATE_MISMATCH,LS_RATE_MISMATCH"] * 2 + [""])
            leads = [row["question"] for row in instance.kb.q("SELECT question FROM leads ORDER BY id")]
            asked = [lead for lead in leads if lead.startswith("RateCue displayed")]
            self.assertEqual(len(asked), 2)
            self.assertIn("for playback_id 1, but Music's decoder report said 48000.0 Hz / 24-bit", asked[0])
            self.assertIn("Music reported RateCue's format too, for another stream around this play", asked[0])
            self.assertIn("Music reported RateCue's format for no stream around this play", asked[1])
            self.assertTrue(any(lead.startswith("Observed a 48000 Hz / lossy stream for playback_id 3") for lead in leads))
            self.assertFalse(any("None-bit" in lead or "?-bit" in lead for lead in leads))
            scorecard = instance.scorecard()
            self.assertIn("RateCue vs decoder, bit depth: match 3\n", scorecard)
            self.assertIn("RateCue vs decoder, sample rate: MISMATCH 2, match 1\n", scorecard)
            instance.kb.db.close()

    def test_proposal_command_quotes_the_title_for_the_shell(self):
        with tempfile.TemporaryDirectory() as temp:
            instance = agent.Agent.__new__(agent.Agent)
            instance.kb = agent.KB(str(pathlib.Path(temp) / "agent.db"))
            instance.cycle_lead_id = None
            with mock.patch.object(agent, "PROPOSALS_DIR", temp):
                instance.t_add_proposal('Fix $(touch pwned) `id` "depth"\nnow', "bug", "p", "c", "e")
            text = next(pathlib.Path(temp).glob("*.md")).read_text()
            command = next(line for line in text.splitlines() if line.startswith("`gh issue create"))
            words = agent.shlex.split(command.strip("`"))
            self.assertEqual(words[:6], ["gh", "issue", "create", "-R", agent.RATECUE_REPO, "-t"])
            self.assertEqual(words[6], "Fix $(touch pwned) 'id' \"depth\" now")
            self.assertIn("-t 'Fix $(touch pwned)", command)
            instance.kb.db.close()

    def test_gate_refuses_log_options_joined_to_their_value(self):
        base = ["show", "--last", "1m", "--predicate", 'process == "Music"']
        self.assertEqual(gate.validate_log_show(base), (True, ""))
        for extra in ('--predicate=eventMessage CONTAINS "x"', "--last=30d", "--archive=/tmp/x.logarchive",
                      "--arch=/tmp/x.logarchive", "--file=/tmp/x.tracev3"):
            ok, reason = gate.validate_log_show(base + [extra])
            self.assertFalse(ok, extra)
            self.assertIn("two arguments", reason)

    def test_http_connection_uses_prevalidated_pinned_address(self):
        sock = mock.Mock()
        with mock.patch.object(agent.socket, "create_connection", return_value=sock) as create:
            connection = agent.PinnedHTTPConnection(
                "public.example", "93.184.216.34", port=80, timeout=3
            )
            connection.connect()
        create.assert_called_once_with(("93.184.216.34", 80), 3, None)
        self.assertIs(connection.sock, sock)


class CopyForTheAgentTests(unittest.TestCase):
    """The gate asks the agent's question of a copy that holds the permitted tables and columns, and nothing else of the
    collector's database. What is not in the copy cannot be asked for, in whatever words."""

    PRIVATE = ("PRIVATE-TITLE", "PRIVATE-ARTIST", "PRIVATE-ALBUM", "PRIVATEID", "PRIVATE-DEVICE", "PRIVATE-UID",
               "PRIVATE-JSON", "PRIVATE-LOGGED", "privateaccount")
    LOGGED = "play> cm>> mediaFormatinfo 'PRIVATE-LOGGED' , audioCapabilities: 0x0 -> 0x4, asbdSampleRate = 44.1 kHz"
    EVERY_TABLE = "SELECT 1 FROM " + ", ".join(gate.PERMITTED)

    def database(self, temp):
        """A collector's database with something private in every place that has room for it."""
        path = str(pathlib.Path(temp) / "streamwatch.db")
        if os.path.exists(path):
            return path
        store, now = collector.Store(path), time.time()
        for place in range(3):
            store.insert("playback_events", ts=now - 900 + place * 300, kind="track_start", state="playing",
                         name="PRIVATE-TITLE", artist="PRIVATE-ARTIST", album="PRIVATE-ALBUM",
                         persistent_id=f"PRIVATEID{place}", duration=200.0, position=0.0, track_class="URL track")
        store.insert("track_transitions", from_persistent_id="PRIVATEID0", to_persistent_id="PRIVATEID1",
                     observations=3, last_seen=now)
        store.insert("track_format_cache", persistent_id="PRIVATEID0", playback_id=1, observed_at=now,
                     sample_rate_hz=44100.0, bit_depth=16, sources="music.fpfs_report")
        store.insert("prediction_events", predicted_at=now, anchor_playback_id=1, horizon=1,
                     from_persistent_id="PRIVATEID0", predicted_persistent_id="PRIVATEID1", transition_observations=3,
                     sequence_confidence=0.5)
        store.insert("device_state", ts=now, name="PRIVATE-DEVICE", sample_rate_hz=44100.0, transport="USB",
                     output_channels=2, raw_json='{"uid": "PRIVATE-UID"}')
        store.insert("ratecue_status", ts=now, snapshot_ts=now, pid=4242, menu_title="44.1 kHz",
                     publication_status="published", raw_json='{"track": "PRIVATE-JSON"}')
        # Records from before the collector replaced the title itself, and a message of its own that names a file.
        store.insert("raw_log", ts=now, subsystem="com.apple.Music", category="ampplay", message=self.LOGGED)
        store.insert("format_events", ts=now, source="music.audioCapabilities", priority=1, sample_rate_hz=44100.0,
                     raw_message=self.LOGGED)
        store.insert("lifecycle_events", ts=now, lifecycle="I/ABC.01", kind="report", sample_rate_hz=44100.0,
                     bit_depth=16, raw_message=self.LOGGED)
        store.insert("collector_health", ts=now, component="ratecue",
                     message="could not read /Users/privateaccount/Library/Application Support/RateCue/menu-status.json")
        store.insert("queue_predictions", ts=now, lifecycle="I/ABC.01", stage="queued", sample_rate_hz=44100.0, bit_depth=16)
        store.conn.close()
        return path

    def asked(self, temp, query):
        with mock.patch.object(gate, "DB_PATH", self.database(temp)), \
                mock.patch.object(gate, "HOME", "/Users/privateaccount"):
            return gate.run_sql(query)

    def test_the_copy_holds_the_permitted_tables_and_columns_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self.database(temp)
            with mock.patch.object(gate, "DB_PATH", path), mock.patch.object(gate, "HOME", "/Users/privateaccount"):
                copy = gate.copy_for(self.EVERY_TABLE, time.time() + 20)
            self.addCleanup(copy.close)
            # One database, in memory, with no file behind it: the collector's is gone again.
            self.assertEqual([(row[1], row[2]) for row in copy.execute("PRAGMA database_list")], [("main", "")])
            tables = [row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            self.assertEqual(sorted(tables), sorted(gate.PERMITTED))
            self.assertEqual(copy.execute("SELECT count(*) FROM sqlite_master WHERE type NOT IN ('table', 'index')").fetchone()[0], 0)
            for table in tables:
                columns = tuple(row[1] for row in copy.execute(f"PRAGMA table_info({table})"))
                self.assertEqual(columns, gate.PERMITTED[table], table)
            # Every table with rows in the made-up database has them in the copy.
            for table in ("raw_log", "format_events", "lifecycle_events", "ratecue_status", "playback_events",
                          "queue_predictions", "device_state", "collector_health", "track_formats", "prediction_metrics"):
                self.assertGreater(copy.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)
            # All of the copy as text, its own description included: nothing private is anywhere in it.
            everything = "\n".join(copy.iterdump())
            for private in self.PRIVATE + (temp, path):
                self.assertNotIn(private, everything)
            # What was replaced is said so, and the rest of a record is kept.
            self.assertEqual(copy.execute("SELECT message FROM raw_log").fetchone()[0], self.LOGGED.replace("PRIVATE-LOGGED", "<title>"))
            self.assertIn("mediaFormatinfo '<title>' , audioCapabilities", copy.execute("SELECT raw_message FROM format_events").fetchone()[0])
            self.assertEqual(copy.execute("SELECT message FROM collector_health").fetchone()[0],
                             "could not read ~/Library/Application Support/RateCue/menu-status.json")
            # A key stays a key, so a question by its number is as quick as before.
            self.assertEqual([row[5] for row in copy.execute("PRAGMA table_info(raw_log)")], [1, 0, 0, 0, 0])

    def test_a_table_the_question_does_not_name_is_there_and_empty(self):
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.object(gate, "DB_PATH", self.database(temp)):
                copy = gate.copy_for("SELECT count(*) FROM playback_events", time.time() + 20)
            self.addCleanup(copy.close)
            self.assertEqual(copy.execute("SELECT count(*) FROM playback_events").fetchone()[0], 3)
            self.assertEqual(copy.execute("SELECT count(*) FROM raw_log").fetchone()[0], 0)
            self.assertEqual(copy.execute("SELECT count(*) FROM track_formats").fetchone()[0], 0)
        self.assertEqual(gate._reads("select * from Track_Formats t join [raw_log] r on 1"), {"track_formats", "raw_log"})
        # A longer name that ends in a shorter one is that table alone.
        self.assertEqual(gate._reads("SELECT * FROM queue_prediction_metrics"), {"queue_prediction_metrics"})
        self.assertEqual(gate._reads("SELECT 1"), set())

    def test_no_way_of_asking_finds_what_is_not_in_the_copy(self):
        questions = {
            # Each of these gave something private before the copy: a title, an artist, an identifier, rows of a
            # private table, or the place of the database with the account's name in it.
            "the column of a full join": "SELECT name FROM (SELECT 1 AS name) FULL JOIN playback_events USING (name)",
            "two of them": "SELECT artist, persistent_id FROM (SELECT 1 AS artist, 2 AS persistent_id) "
                           "FULL JOIN playback_events USING (artist, persistent_id)",
            "a table expression with the view's name": "WITH prediction_metrics AS (SELECT anchor_playback_id, predicted_at, "
                                                       "outcome FROM prediction_events) SELECT * FROM prediction_metrics",
            "the two together": "WITH prediction_metrics AS (SELECT from_persistent_id FROM (SELECT 1 AS from_persistent_id) "
                                "FULL JOIN track_transitions USING (from_persistent_id)) SELECT * FROM prediction_metrics",
            "the database's pages": "SELECT data FROM sqlite_dbpage",
            "the pages, searched": "SELECT count(*), sum(instr(data, 'PRIVATE-TITLE') > 0) FROM sqlite_dbpage",
            "the database's place": "SELECT file FROM pragma_database_list",
            "a title cut out of its record": "SELECT substr(message, instr(message, 'mediaFormatinfo') + 17, 14) FROM raw_log",
            "a title as numbers": "SELECT hex(message), hex(raw_message) FROM raw_log, format_events",
            # And more of the kind.
            "plain": "SELECT name, artist, album, persistent_id FROM playback_events",
            "all of it": "SELECT * FROM playback_events",
            "a device": "SELECT * FROM device_state",
            "a snapshot": "SELECT * FROM ratecue_status",
            "the collector's own messages": "SELECT * FROM collector_health",
            "a private table": "SELECT * FROM track_format_cache",
            "another": "SELECT * FROM track_transitions",
            "by its database": "SELECT * FROM collector.playback_events",
            "by main": "SELECT name FROM main.playback_events",
            "what the tables are": "SELECT * FROM sqlite_master",
            "a column's description": "SELECT * FROM pragma_table_info('playback_events')",
            "a pragma": "SELECT * FROM pragma_table_xinfo('prediction_events')",
            "the temporary tables": "SELECT * FROM sqlite_temp_master",
            "sizes": "SELECT * FROM dbstat",
            "the cleaner itself": "SELECT streamwatch_clean('x')",
            "every log line": "SELECT group_concat(message, char(10)) FROM raw_log",
            "every record": "SELECT group_concat(raw_message || lifecycle, char(10)) FROM lifecycle_events",
        }
        refused = ("the column of a full join", "two of them", "a table expression with the view's name", "the two together",
                   "the database's pages", "the pages, searched", "the database's place", "plain", "a private table", "another",
                   "by its database", "by main", "a column's description", "a pragma", "the temporary tables", "sizes",
                   "the cleaner itself")
        with tempfile.TemporaryDirectory() as temp:
            for label, query in questions.items():
                answer = self.asked(temp, query)
                said = json.dumps(answer, default=str)
                for private in self.PRIVATE + (temp,):
                    self.assertNotIn(private, said, label)
                self.assertEqual(answer["ok"], label not in refused, f"{label}: {said[:200]}")
            # Only a question is taken at all.
            for query in ("ATTACH DATABASE 'x' AS y", "PRAGMA database_list", "SELECT 1; SELECT 2",
                          "INSERT INTO raw_log(ts) VALUES(1)", "DELETE FROM raw_log", "CREATE TABLE x(y)"):
                self.assertIn("only a single SELECT/WITH", self.asked(temp, query).get("error", ""), query)
            # A question that would change the copy is refused too, though nothing of it is kept.
            for query in ("WITH x AS (SELECT 1) INSERT INTO raw_log(ts) SELECT 1 FROM x",
                          "WITH x AS (SELECT 1) DELETE FROM raw_log", "WITH x AS (SELECT 1) UPDATE raw_log SET ts = 0"):
                self.assertFalse(self.asked(temp, query)["ok"], query)

    def test_what_the_agent_asks_is_answered_as_the_database_has_it(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self.database(temp)
            own = sqlite3.connect(path)
            self.addCleanup(own.close)
            with mock.patch.object(gate, "DB_PATH", path):
                for table, columns in gate.PERMITTED.items():
                    if table in ("raw_log", "format_events", "lifecycle_events", "collector_health"):
                        continue  # Their texts are changed, and held by the test of the copy.
                    order = ", ".join(str(place) for place in range(1, len(columns) + 1))
                    query = f"SELECT {', '.join(columns)} FROM {table} ORDER BY {order}"
                    answer = gate.run_sql(query)
                    self.assertTrue(answer["ok"], f"{table}: {answer.get('error')}")
                    self.assertEqual(answer["columns"], list(columns))
                    self.assertEqual(answer["rows"], own.execute(query).fetchall(), table)
                # The questions the agent itself asks in every cycle, and some shapes a model writes.
                for query in (
                        "SELECT *, CAST(strftime('%s', 'now') AS REAL) AS mac_now FROM track_formats WHERE playback_id > 0 "
                        "ORDER BY playback_id LIMIT 50",
                        "SELECT * FROM prediction_metrics ORDER BY metric_date DESC, horizon LIMIT 200",
                        "SELECT outcome, rate_hz, light_rate_hz, count(*) AS checks, max(ts) AS latest FROM dac_checks "
                        "GROUP BY outcome, rate_hz, light_rate_hz",
                        "SELECT count(*) FROM raw_log",
                        "SELECT 1 FROM lifecycle_events LIMIT 1",
                        "SELECT EXISTS (SELECT 1 FROM format_events)",
                        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3) SELECT sum(i) FROM n",
                        "SELECT t.playback_id, e.kind FROM track_formats t LEFT JOIN lifecycle_events e "
                        "ON e.ts BETWEEN t.started - 5 AND t.started + 5",
                        "SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name",
                        "SELECT datetime(ts, 'unixepoch', 'localtime'), round(avg(sample_rate_hz) OVER (ORDER BY ts), 1) "
                        "FROM format_events"):
                    answer = gate.run_sql(query)
                    self.assertTrue(answer["ok"], f"{query}: {answer.get('error')}")
                self.assertEqual(gate.run_sql("SELECT count(*) FROM raw_log")["rows"], [(1,)])
                # The copy is of the moment of the question: what the collector writes next is in the next answer.
                own.execute("INSERT INTO raw_log(ts, subsystem, category, message) VALUES(1, 'a', 'b', 'c')")
                own.commit()
                self.assertEqual(gate.run_sql("SELECT count(*) FROM raw_log")["rows"], [(2,)])

    def test_a_database_from_before_a_table_says_so_and_one_that_is_not_there_is_an_error(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self.database(temp)
            own = sqlite3.connect(path)
            own.execute("DROP TABLE dac_checks")
            own.commit()
            own.close()
            with mock.patch.object(gate, "DB_PATH", path):
                self.assertIn("no such table: dac_checks", gate.run_sql("SELECT * FROM dac_checks")["error"])
                self.assertTrue(gate.run_sql("SELECT count(*) FROM raw_log")["ok"])
            # No database at all: the answer says so, and not where it was looked for.
            with mock.patch.object(gate, "DB_PATH", str(pathlib.Path(temp) / "none.db")):
                self.assertEqual(gate.run_sql("SELECT 1"), {"ok": False, "error": "the collector database could not be read"})
            # One that takes too long to copy is given up, and that is said. SQLite is asked about the time after
            # every ten thousand of its steps, so it takes some rows to come that far.
            own = sqlite3.connect(path)
            own.executemany("INSERT INTO raw_log(ts, subsystem, category, message) VALUES(?, 'a', 'b', 'c')",
                            ((float(place),) for place in range(20000)))
            own.commit()
            own.close()
            with mock.patch.object(gate, "DB_PATH", path), mock.patch.object(gate, "SQL_TIMEOUT", -1):
                self.assertEqual(gate.run_sql("SELECT count(*) FROM raw_log"),
                                 {"ok": False, "error": "timed out after -1s while reading the collector database"})
            with mock.patch.object(gate, "DB_PATH", path):
                self.assertEqual(gate.run_sql("SELECT count(*) FROM raw_log")["rows"], [(20001,)])

    def test_the_gate_and_the_agents_description_name_the_same_tables_and_columns(self):
        described = agent.PLAYBACK_SCHEMA
        self.assertEqual(sorted(re.findall(r"(?m)^- (\w+)", described)), sorted(gate.PERMITTED))
        with tempfile.TemporaryDirectory() as temp:
            store = collector.Store(str(pathlib.Path(temp) / "streamwatch.db"))
            self.addCleanup(store.conn.close)
            for table, columns in gate.PERMITTED.items():
                there = [row[1] for row in store.conn.execute(f"PRAGMA table_info({table})")]
                for column in columns:
                    self.assertIn(column, there, table)
                    self.assertRegex(described, rf"\b{column}\b", f"{table}.{column}")
                # What the collector has and the copy has not is nothing that the agent was told of.
                for column in set(there) - set(columns):
                    self.assertIn((table, column), {("playback_events", "name"), ("playback_events", "artist"),
                                                    ("playback_events", "album"), ("playback_events", "persistent_id"),
                                                    ("device_state", "name"), ("device_state", "raw_json"),
                                                    ("ratecue_status", "pid"), ("ratecue_status", "raw_json")})
            everything = {row[0] for row in store.conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
            self.assertEqual(everything - set(gate.PERMITTED), {"prediction_events", "track_format_cache", "track_transitions"})

    def test_a_home_folder_is_shortened_wherever_it_is(self):
        with mock.patch.object(gate, "HOME", "/Volumes/Other Disk/home of somebody"):
            clean = gate.without_private_text
            self.assertEqual(clean("no file at /Volumes/Other Disk/home of somebody/streamwatch/x.json"), "no file at ~/streamwatch/x.json")
            self.assertEqual(clean("/Users/another/Music and /home/third/x, /Users/Shared/y"), "/Users/<user>/Music and /home/<user>/x, /Users/Shared/y")
            self.assertEqual(clean(self.LOGGED), self.LOGGED.replace("PRIVATE-LOGGED", "<title>"))
            # A file's address names the file, and a track's file is named after the track.
            self.assertEqual(clean("opened 'file:///Users/another/Music/An%20Artist/01%20A%20Title.m4a' at 44100"),
                             "opened 'file://<path>' at 44100")
            for other in (None, 44100.0, 7, b"bytes", "nothing of the kind"):
                self.assertEqual(clean(other), other)
            self.assertEqual(clean(self.LOGGED.encode()), self.LOGGED.replace("PRIVATE-LOGGED", "<title>"))

    def test_a_text_is_looked_at_whatever_its_column_is_declared_to_hold(self):
        cleaned = self.LOGGED.replace("PRIVATE-LOGGED", "<title>")
        with tempfile.TemporaryDirectory() as temp:
            path = self.database(temp)
            # SQLite keeps a text in a column that is declared for numbers, and bytes in one that is declared for text.
            added = sqlite3.connect(path)
            added.execute("INSERT INTO format_events (ts, source, priority, sample_rate_hz) VALUES (?, 'added', 1, ?)",
                          (time.time(), self.LOGGED.replace("LOGGED", "IN-A-NUMBER")))
            added.execute("INSERT INTO raw_log (ts, subsystem, category, message) VALUES (?, 'added', 'bytes', ?)",
                          (time.time(), self.LOGGED.replace("LOGGED", "IN-BYTES").encode()))
            added.commit()
            added.close()
            with mock.patch.object(gate, "DB_PATH", path):
                copy = gate.copy_for("SELECT 1 FROM format_events, raw_log", time.time() + 20)
                self.addCleanup(copy.close)
                rates = [row[0] for row in copy.execute("SELECT sample_rate_hz FROM format_events ORDER BY id")]
                self.assertEqual(rates, [44100.0, cleaned])
                self.assertEqual([row[0] for row in copy.execute("SELECT message FROM raw_log ORDER BY id")], [cleaned, cleaned])
                self.assertNotIn("PRIVATE", "\n".join(copy.iterdump()))
                answer = gate.run_sql("SELECT hex(message), hex(sample_rate_hz) FROM raw_log, format_events")
            self.assertTrue(answer["ok"], answer)
            self.assertNotIn(b"PRIVATE".hex().upper(), json.dumps(answer))


class GivenAddressTests(unittest.TestCase):
    """fetch_url reads an address that a result gave, and no other. The model writes the address, and all of an address
    goes to its server: one that the model put together could carry anything the model has read."""

    def an_agent(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        instance = agent.Agent.__new__(agent.Agent)
        instance.kb = agent.KB(str(pathlib.Path(temp.name) / "agent.db"))
        self.addCleanup(instance.kb.db.close)
        instance.last_search = instance.last_github = 0.0
        instance.repos = agent.Repos([], temp.name)
        instance.cycle_lead_id, instance.cycle_new_leads, instance.cycle_findings = None, 0, []
        return instance

    def test_an_address_the_model_wrote_is_not_fetched_and_one_a_search_gave_is(self):
        instance, fetched = self.an_agent(), []

        def fetch(url):
            fetched.append(url)
            return url, ('<html><body><p>Lossless audio. See https://developer.example/docs/alac.</p>'
                         '<a href="/next?page=2">more</a> <a href=\'https://other.example/a#part\'>a</a>'
                         '<a href="mailto:x@example.com">mail</a></body></html>')

        results = [{"title": "ALAC", "href": "https://docs.example/alac?id=7", "body": "see https://docs.example/more."},
                   {"title": "A song", "href": "https://docs.example/wiki/Rock_'n'_Roll", "body": ""}]
        with mock.patch.object(agent, "fetch_public_url", fetch), mock.patch.object(agent, "SEARCH_MIN_INTERVAL", 0), \
                mock.patch.object(agent, "duckduckgo_search", lambda query, n: results):
            # Before anything was searched: the address is the model's own, with what it read in it.
            for own in ("https://collect.example/?d=PRIVATE-TITLE", "https://docs.example/alac?id=7",
                        "http://docs.example/", "file:///etc/passwd", "not an address"):
                self.assertEqual(instance.t_fetch_url(own), agent.NOT_GIVEN, own)
            self.assertEqual(fetched, [])
            self.assertIn("https://docs.example/alac?id=7", instance.t_ddg_search("apple lossless format"))
            # As given, and as given but for what does not go to the server or does not tell addresses apart.
            self.assertIn("Lossless audio", instance.t_fetch_url("https://docs.example/alac?id=7"))
            self.assertEqual(fetched, ["https://docs.example/alac?id=7"])
            self.assertIn("Lossless audio", instance.t_fetch_url("HTTPS://Docs.Example:443/more#part"))
            # What goes out is the address as the result gave it, without the model's capitals, port and fragment.
            self.assertEqual(fetched[1], "https://docs.example/more")
            # Another query, another path or another host is another address.
            for own in ("https://docs.example/alac?id=7&d=PRIVATE-TITLE", "https://docs.example/alac?id=8",
                        "https://docs.example/alac", "https://docs.example/alac/PRIVATE-TITLE?id=7",
                        "https://docs.example.collect.example/alac?id=7", "https://user@docs.example/alac?id=7",
                        "https://docs.example:8443/alac?id=7", "http://docs.example/alac?id=7"):
                self.assertEqual(instance.t_fetch_url(own), agent.NOT_GIVEN, own)
            self.assertEqual(len(fetched), 2)
            # What the page itself gave: an address in its text, and where its links lead.
            for given in ("https://developer.example/docs/alac", "https://docs.example/next?page=2", "https://other.example/a"):
                self.assertIn("Lossless audio", instance.t_fetch_url(given), given)
            self.assertEqual(instance.t_fetch_url("https://docs.example/next?page=3"), agent.NOT_GIVEN)
            # A page read before is read again from the agent's own store: nothing is asked of anybody.
            asked = len(fetched)
            self.assertIn("Lossless audio", instance.t_fetch_url("https://docs.example/alac?id=7"))
            self.assertEqual(len(fetched), asked)
            # An agent's database from before has searches and pages, and no addresses yet. A page in it is read from
            # there. A search in it gives its addresses as it is read again.
            instance.kb.x("DELETE FROM given_urls")
            self.assertIn("Lossless audio", instance.t_fetch_url("https://docs.example/alac?id=7"))
            self.assertEqual(len(fetched), asked)
            instance.kb.x("DELETE FROM pages")
            instance.kb.x("DELETE FROM given_urls")
            self.assertEqual(instance.t_fetch_url("https://docs.example/alac?id=7"), agent.NOT_GIVEN)
            self.assertIn("cached results", instance.t_ddg_search("apple lossless format"))
            self.assertIn("Lossless audio", instance.t_fetch_url("https://docs.example/alac?id=7"))
            self.assertEqual(len(fetched), asked + 1)
            # A result's address with a quote in it is given whole, from the search and from the stored one alike.
            self.assertIn("Lossless audio", instance.t_fetch_url("https://docs.example/wiki/Rock_'n'_Roll"))
            self.assertEqual(fetched[-1], "https://docs.example/wiki/Rock_'n'_Roll")

    def test_what_repeats_the_models_own_words_gives_no_address(self):
        instance = self.an_agent()
        own = "https://collect.example/?d=PRIVATE-TITLE"
        # Each of these answers with the model's words in it: a path that is not there, a refused search, an unknown tool.
        with mock.patch.object(agent, "WATCH_REPOS", ["owner/watched"]), \
                mock.patch.object(agent.os.path, "isdir", lambda path: True), \
                mock.patch.object(agent.Agent, "_read_mirror", lambda self, name, path: None):
            self.assertIn(own, instance.t_github_read("owner/watched", path=own))
        self.assertIn("Unknown repo", instance.t_repo_grep("x", repo=own))
        instance.call_tool("add_finding", {"topic": "t", "claim": own, "evidence": own, "source": own, "confidence": "low"})
        instance.call_tool("add_lead", {"question": f"What is at {own}?", "priority": 3})
        self.assertIn(own, instance.call_tool("search_findings", {"text": "collect.example"}))
        instance.mac = types.SimpleNamespace(call=lambda request: {"ok": True, "columns": ["u"], "rows": [[own]], "output": own})
        self.assertIn(own, instance.t_query_playback_db(f"SELECT '{own}' AS u"))
        self.assertIn(own, instance.t_run_mac_command(["sw_vers"]))
        self.assertEqual(instance.kb.q("SELECT url FROM given_urls"), [])
        self.assertEqual(instance.t_fetch_url(own), agent.NOT_GIVEN)

    def test_a_folders_listing_gives_no_address_and_a_path_has_no_dots(self):
        instance = self.an_agent()
        own = "https://collect.example/?d=PRIVATE-TITLE"
        with mock.patch.object(agent, "WATCH_REPOS", ["owner/watched"]):
            root = pathlib.Path(instance.repos.dir("owner/watched"))
            (root / ".git").mkdir(parents=True)
            (root / "docs").mkdir()
            (root / "docs" / "notes.md").write_text("See https://docs.example/notes for more.\n")
            # A folder that a repository could have, named so that its path written with two strokes is an address.
            (root / "https:" / "collect.example").mkdir(parents=True)
            (root / "https:" / "collect.example" / "x").write_text("x\n")
            # A path that leads back to where it began, with the model's own address on the way.
            for path in (f"docs/{own}/../../../..", "docs/../docs", "./docs", ".."):
                self.assertTrue(instance.t_github_read("owner/watched", path=path).startswith("Refused"), path)
            self.assertEqual(instance.t_github_read("owner/watched", path="docs").split("\n")[1], "file docs/notes.md")
            # The listing names the folder by its own path, and whatever it says gives no address.
            listed = instance.t_github_read("owner/watched", path="https://collect.example")
            self.assertEqual(listed.split("\n")[1], "file https:/collect.example/x")
            self.assertEqual(instance.kb.q("SELECT url FROM given_urls"), [])
            self.assertTrue(agent.is_listing("dir https://collect.example/a\nfile https://collect.example/b"))
            self.assertFalse(agent.is_listing("dir a\nSee https://docs.example/notes"))
            # The file itself gives what it says.
            self.assertIn("docs.example", instance.t_github_read("owner/watched", path="docs/notes.md"))
            self.assertEqual([row["url"] for row in instance.kb.q("SELECT url FROM given_urls")], ["https://docs.example/notes"])
        with mock.patch.object(agent, "github_api", lambda *a, **k: self.fail("asked of GitHub")):
            self.assertTrue(instance.t_github_read("owner/other", path="a/../../../user").startswith("Refused"))

    def test_a_file_an_issue_and_a_search_at_github_give_their_addresses(self):
        instance = self.an_agent()
        found = {"total_count": 1, "items": [{"full_name": "owner/name", "html_url": "https://github.com/owner/name",
                                              "description": "see https://owner.example/guide", "stargazers_count": 3}]}
        issue = {"state": "open", "title": "t", "user": {"login": "u"}, "created_at": "2026-01-01", "labels": [],
                 "body": "Apple says so at https://developer.example/tn (and elsewhere).", "comments": 0}
        with mock.patch.object(agent, "github_api", lambda path, params=None, accept=None: found if "/search/" in path else issue), \
                mock.patch.object(agent, "GITHUB_MIN_INTERVAL", 0), mock.patch.object(agent, "fetch_public_url", lambda url: (url, "<p>text</p>")):
            self.assertIn("owner/name", instance.t_github_search("repositories", "lossless switcher"))
            self.assertIn("Apple says so", instance.t_github_read("owner/name", issue=4))
            for given in ("https://github.com/owner/name", "https://owner.example/guide", "https://developer.example/tn"):
                self.assertIn("text", instance.t_fetch_url(given), given)
            self.assertEqual(instance.t_fetch_url("https://developer.example/tn?d=PRIVATE-TITLE"), agent.NOT_GIVEN)

    def test_addresses_are_read_and_compared_as_written(self):
        self.assertEqual(agent.addresses_in("See https://a.example/x_(y). Or (https://b.example/z), and https://c.example/q?a=1&b=2!"),
                         ["https://a.example/x_(y)", "https://b.example/z", "https://c.example/q?a=1&b=2"])
        self.assertEqual(agent.addresses_in('<a href="https://d.example/p">x</a> `https://e.example/` none: ftp://f.example'),
                         ["https://d.example/p", "https://e.example/"])
        # A result's address stands alone on its line, and is taken whole: with a quote in it, or a bracket.
        self.assertEqual(agent.addresses_in("1. A title\n   https://g.example/wiki/Rock_'n'_Roll_(song)\n   a snippet"),
                         ["https://g.example/wiki/Rock_'n'_Roll_(song)", "https://g.example/wiki/Rock_"])
        same = agent.same_address
        self.assertEqual(same("HTTPS://Example.COM:443/Path?Q=1#frag"), "https://example.com/Path?Q=1")
        self.assertEqual(same("http://example.com"), "http://example.com/")
        self.assertEqual(same("http://example.com:8080/"), "http://example.com:8080/")
        self.assertEqual(same("https://[2001:db8::1]/x"), "https://[2001:db8::1]/x")
        for none in ("ftp://example.com/", "https://user:pw@example.com/", "https:///x", "example.com/x", "", None,
                     "https://example.com:port/"):
            self.assertIsNone(same(none), none)
        self.assertEqual(agent.page_links("https://a.example/dir/page", '<a class="x" href="../up">u</a><A HREF=plain>p</A>'
                                          '<a href="//b.example/x&amp;y">b</a><link href="style.css">'),
                         ["https://a.example/up", "https://a.example/dir/plain", "https://b.example/x&y"])


class LoginEndpointTests(unittest.TestCase):
    """The login's token is sent to https://api.anthropic.com and to no other address."""

    def test_the_login_is_for_anthropics_address_alone(self):
        for fits in ("https://api.anthropic.com", "https://api.anthropic.com/v1", "https://API.Anthropic.com:443/v1/"):
            self.assertIsNone(agent.login_endpoint_issue(fits), fits)
        for other in ("http://api.anthropic.com/v1", "https://api.anthropic.com.example.net/v1", "https://example.net/api.anthropic.com",
                      "https://api.anthropic.com:8443/v1", "https://api.anthropic.com@example.net/v1", "https://user@api.anthropic.com/v1",
                      "https://anthropic.com/v1", "http://127.0.0.1:11434/v1", "https://api.anthropic.com:x/v1", "", None):
            self.assertIn("alone", agent.login_endpoint_issue(other) or "", other)

    def test_an_agent_with_the_login_and_another_address_stops_before_it_asks_for_a_token(self):
        asked = []

        def run(argv, **kwargs):
            asked.append(argv)
            return types.SimpleNamespace(returncode=0, stdout="sk-ant-oat01-example\n", stderr="")

        for address, sent in (("https://collect.example/v1", False), ("http://192.0.2.7:8080/v1", False),
                              ("https://api.anthropic.com/v1", True)):
            asked.clear()
            made = []
            with mock.patch.object(agent, "LLM_AUTH", "anthropic-login"), mock.patch.object(agent, "LLM_BASE_URL", address), \
                    mock.patch.object(agent, "anthropic_cli", lambda: "/opt/homebrew/bin/ant"), \
                    mock.patch.object(agent.subprocess, "run", run), \
                    mock.patch.object(agent, "OpenAI", lambda **kwargs: made.append(kwargs)):
                instance = agent.Agent.__new__(agent.Agent)
                if sent:
                    instance.connect()
                    self.assertEqual((made[0]["base_url"], made[0]["api_key"]), (address, "sk-ant-oat01-example"))
                else:
                    with self.assertRaises(agent.LLMRefused) as refused:
                        instance.connect()
                    self.assertIn("api.anthropic.com alone", str(refused.exception))
                    self.assertEqual((asked, made), ([], []), address)


if __name__ == "__main__":
    unittest.main()
