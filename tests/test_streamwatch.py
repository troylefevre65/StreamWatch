import importlib.util
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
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


collector = load("streamwatch_collector", "mac/collector.py")
gate = load("streamwatch_gate", "mac/readonly_gate.py")

try:
    import openai  # noqa: F401
except ImportError:
    fake_openai = types.ModuleType("openai")
    fake_openai.OpenAI = object
    sys.modules["openai"] = fake_openai

agent = load("streamwatch_agent", "llm-box/agent.py")
model_eval_seed = load("streamwatch_model_eval_seed", "llm-box/model_eval_seed.py")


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
                    "SELECT playback_id, ratecue_vs_decoder FROM track_formats LIMIT 5"
                )
                self.assertTrue(result["ok"], result.get("error"))
                self.assertEqual(result["rows"], [])
            finally:
                gate.DB_PATH = old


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

    def test_http_connection_uses_prevalidated_pinned_address(self):
        sock = mock.Mock()
        with mock.patch.object(agent.socket, "create_connection", return_value=sock) as create:
            connection = agent.PinnedHTTPConnection(
                "public.example", "93.184.216.34", port=80, timeout=3
            )
            connection.connect()
        create.assert_called_once_with(("93.184.216.34", 80), 3, None)
        self.assertIs(connection.sock, sock)


if __name__ == "__main__":
    unittest.main()
