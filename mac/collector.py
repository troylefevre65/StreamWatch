#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""StreamWatch collector for the macOS streaming appliance.

Continuously records, into one SQLite database:
  * playback_events  - what Music is playing (track changes, state changes, heartbeats)
  * format_events    - stream format parsed from the unified log (sample rate / bit depth), one row per method
  * lifecycle_events - Music's per-play-instance decoder lifecycle (fpfs_StartTrackPlaying / ...ThroughFigLog),
                       the evidence RateCue uses for bit depth
  * ratecue_status   - what the RateCue menu app displayed (its menu-status.json snapshot), when it is running
  * device_state     - the default output device and its nominal sample rate
  * raw_log          - audio-related unified-log lines kept for later analysis by the agent
The optional sensor program (sensors/, installed by install-sensors.sh) adds dac_checks. Its table is made here.

It also keeps a page for the listener, masters.html: the week's loudest and most dynamic masters (masters.py).

Standard library only (Python 3.9+, macOS's /usr/bin/python3). Runs as a LaunchAgent in the user's session.
"""
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import masters

HOME = os.path.expanduser("~/streamwatch")
DB_PATH = os.environ.get("STREAMWATCH_DB", os.path.join(HOME, "streamwatch.db"))
NOWPLAYING_INTERVAL = float(os.environ.get("STREAMWATCH_NOWPLAYING_INTERVAL", "2"))
DEVICE_INTERVAL = float(os.environ.get("STREAMWATCH_DEVICE_INTERVAL", "10"))
# The same state of the output device seen after a longer time than this is a row of its own.
DEVICE_GAP = 3 * DEVICE_INTERVAL
HEARTBEAT_INTERVAL = 60.0
RAW_RETENTION_DAYS = int(os.environ.get("STREAMWATCH_RAW_RETENTION_DAYS", "30"))
DEFAULT_LOG_PREDICATE = """process == "Music" AND (
    eventMessage CONTAINS "fpfs_StartTrackPlaying" OR
    eventMessage CONTAINS "fpfs_ReportAudioPlaybackThroughFigLog" OR
    eventMessage CONTAINS "audioCapabilities" OR
    eventMessage CONTAINS "asbd" OR
    eventMessage CONTAINS "sdBit" OR
    eventMessage CONTAINS "ACAppleLosslessDecoder" OR
    eventMessage CONTAINS "Creating AudioQueue" OR
    eventMessage CONTAINS "AudioGroup audio-" OR
    eventMessage CONTAINS "Rendition")"""
LOG_PREDICATE = os.environ.get("STREAMWATCH_PREDICATE", DEFAULT_LOG_PREDICATE)
LOG_POLL_INTERVAL = float(os.environ.get("STREAMWATCH_LOG_INTERVAL", "3"))
LOG_LOOKBACK = int(os.environ.get("STREAMWATCH_LOG_LOOKBACK", "8"))
RATECUE_STATUS_PATH = os.environ.get(
    "RATECUE_STATUS_PATH", os.path.expanduser("~/Library/Application Support/RateCue/menu-status.json"))
RATECUE_INTERVAL = float(os.environ.get("STREAMWATCH_RATECUE_INTERVAL", "1"))
RATECUE_MAX_AGE = 5.0
MASTERS_PAGE = os.environ.get("STREAMWATCH_MASTERS_PAGE", os.path.join(HOME, "masters.html"))
MASTERS_DAYS = float(os.environ.get("STREAMWATCH_MASTERS_DAYS", "7"))
MASTERS_INTERVAL = 60.0
# Partial format lines belonging to one track arrive within a few seconds (same window LosslessSwitcher uses).
GROUP_WINDOW = 5.0
# RateCue accepts a decoder report only within 90 s of its lifecycle's start.
LIFECYCLE_REPORT_WINDOW = 90.0

RAW_KEEP_RE = re.compile(
    r"(?i)sample\s?rate|bit\s?depth|audioCapabilities|ACAppleLossless|AudioQueue|asbd|"
    r"lossless|hi-?res|atmos|spatial|\balac\b|\baac\b|\bHz\b|kHz|bitrate|codec|"
    r"audio\s?format|output\s?device|fpfs_StartTrackPlaying|fpfs_Report|AudioGroup audio-|Rendition"
)

# Music logs the track title inside its mediaFormatinfo record. macOS writes <private> there unless a
# log-privacy profile is installed; with one, the title is in the log. It is the only track metadata in
# the records StreamWatch reads, and it never needs to leave the collector.
TITLE_RE = re.compile(r"(mediaFormatinfo ')(.*?)(' , (?=[A-Za-z]+[,:])|$)", re.S)


def redact_titles(text):
    """Replaces the track title in Music's mediaFormatinfo records with a placeholder."""
    if not isinstance(text, str) or "mediaFormatinfo '" not in text:
        return text
    return TITLE_RE.sub(lambda m: m.group(1) + "<title>" + m.group(3), text)


SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_log(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, subsystem TEXT, category TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS raw_log_ts ON raw_log(ts);

CREATE TABLE IF NOT EXISTS format_events(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, source TEXT NOT NULL, priority INTEGER NOT NULL,
  sample_rate_hz REAL, bit_depth INTEGER, codec_hint TEXT, raw_message TEXT, lifecycle TEXT);
CREATE INDEX IF NOT EXISTS format_events_ts ON format_events(ts);

-- Music's decoder lifecycle per play instance (RateCue's evidence). kind: 'start' (fpfs_StartTrackPlaying
-- 'playback switches'), 'render' (fpfs_StartTrackPlaying 'ordered rendering'), 'report' (fpfs_ReportAudioPlayback-
-- ThroughFigLog with [SampleRate][BitDepth]). start_ts = latest start/render of the same lifecycle <= 90 s before a report.
CREATE TABLE IF NOT EXISTS lifecycle_events(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, lifecycle TEXT NOT NULL, kind TEXT NOT NULL, start_ts REAL,
  sample_rate_hz REAL, bit_depth INTEGER, audio_format TEXT, rendition TEXT, raw_message TEXT);
CREATE INDEX IF NOT EXISTS lifecycle_events_ts ON lifecycle_events(ts);
CREATE INDEX IF NOT EXISTS lifecycle_events_start ON lifecycle_events(start_ts);
CREATE INDEX IF NOT EXISTS lifecycle_events_lc ON lifecycle_events(lifecycle, ts);

-- RateCue menu app snapshots (~/Library/Application Support/RateCue/menu-status.json), one row per change.
-- publication_status 'stale' rows mark RateCue not running / snapshot too old.
-- sound_check_level is what Music does to the level of the track by itself, in percent (RateCue 0.11.0), and bits_kept
-- how many of the track's bits reach the device then, all of them included. It is empty where RateCue does not know.
-- master_* is how the track was mastered, before that level: LUFS of the whole, LUFS of its loudest three seconds, and
-- its highest peak in dBTP.
-- RateCue gives bits_kept and master_* after 0.11.3.
CREATE TABLE IF NOT EXISTS ratecue_status(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, snapshot_ts REAL, pid INTEGER, menu_title TEXT,
  display_rate_hz REAL, display_depth INTEGER, certainty TEXT, publication_status TEXT,
  correlated_depth INTEGER, most_likely_depth INTEGER, posterior24 INTEGER, evidence_available INTEGER,
  conflict INTEGER, log_evidence_status TEXT, playback_state TEXT, rate_detection_ms INTEGER,
  depth_detection_ms INTEGER, provenance TEXT, raw_json TEXT, sound_check_level INTEGER, bits_kept REAL,
  master_loudness REAL, master_loudest_passage REAL, master_true_peak REAL);
CREATE INDEX IF NOT EXISTS ratecue_status_ts ON ratecue_status(ts);

CREATE TABLE IF NOT EXISTS playback_events(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, state TEXT,
  name TEXT, artist TEXT, album TEXT, persistent_id TEXT, duration REAL, position REAL,
  track_class TEXT);
CREATE INDEX IF NOT EXISTS playback_events_ts ON playback_events(ts);

-- Private local prediction state. Persistent track IDs never cross the SSH gate.
CREATE TABLE IF NOT EXISTS track_format_cache(
  persistent_id TEXT PRIMARY KEY, playback_id INTEGER NOT NULL, observed_at REAL NOT NULL,
  sample_rate_hz REAL, bit_depth INTEGER, sources TEXT);
CREATE TABLE IF NOT EXISTS track_transitions(
  from_persistent_id TEXT NOT NULL, to_persistent_id TEXT NOT NULL,
  observations INTEGER NOT NULL DEFAULT 0, last_seen REAL NOT NULL,
  PRIMARY KEY(from_persistent_id, to_persistent_id));
CREATE TABLE IF NOT EXISTS prediction_events(
  id INTEGER PRIMARY KEY, predicted_at REAL NOT NULL, anchor_playback_id INTEGER NOT NULL,
  horizon INTEGER NOT NULL, from_persistent_id TEXT NOT NULL, predicted_persistent_id TEXT NOT NULL,
  predicted_rate_hz REAL, predicted_bit_depth INTEGER, transition_observations INTEGER NOT NULL,
  sequence_confidence REAL NOT NULL, outcome TEXT NOT NULL DEFAULT 'pending',
  resolved_playback_id INTEGER, resolved_at REAL);
CREATE INDEX IF NOT EXISTS prediction_events_pending
  ON prediction_events(outcome, anchor_playback_id);
CREATE INDEX IF NOT EXISTS prediction_events_anchor
  ON prediction_events(anchor_playback_id);

-- What Music itself logged about a queue item before it played. stage 'queued' is the highest eligible
-- lossless variant, logged when the item is queued; 'prebuffered' is the variant Music chose, logged when it
-- starts buffering the item (seconds before a natural track change). Scored against the item's first report.
CREATE TABLE IF NOT EXISTS queue_predictions(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, lifecycle TEXT NOT NULL, stage TEXT NOT NULL,
  sample_rate_hz REAL, bit_depth INTEGER);
CREATE INDEX IF NOT EXISTS queue_predictions_lc ON queue_predictions(lifecycle, ts);

-- What the default output device was set to, one row for each state. ts is when it was first seen so, and seen_until
-- when last: a state that goes on is seen every 10 s, and one that nobody looked at for 30 s is a new row. In a row from
-- before seen_until was kept it is empty: how long that state was seen is not known.
CREATE TABLE IF NOT EXISTS device_state(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, name TEXT, sample_rate_hz REAL, transport TEXT,
  output_channels INTEGER, raw_json TEXT, seen_until REAL);
CREATE INDEX IF NOT EXISTS device_state_ts ON device_state(ts);

-- What the DAC itself showed when its rate changed, one row per change, from the optional sensor program: a camera on
-- the DAC's lights and a microphone for its relay. rate_hz is the rate Core Audio reported. outcome:
--   dac_rate_confirmed   the lights came to that rate within 2 s
--   transition_verified  and the relay clicked with the change
--   failed               the lights ended on another rate (light_rate_hz)
--   incomplete           the lights gave no reading that counts
--   superseded           the rate changed again before the lights had shown this one
-- light_delay_s and click_offset_s are seconds after the change; a click before it is negative. A row says what rate
-- the DAC locked to. It says nothing of the source's format, the bit depth or the samples.
CREATE TABLE IF NOT EXISTS dac_checks(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, previous_rate_hz REAL, rate_hz REAL NOT NULL, outcome TEXT NOT NULL,
  light_rate_hz REAL, light_confidence REAL, light_delay_s REAL, click_offset_s REAL);
CREATE INDEX IF NOT EXISTS dac_checks_ts ON dac_checks(ts);

CREATE TABLE IF NOT EXISTS collector_health(ts REAL NOT NULL, component TEXT, message TEXT);

-- One row per observed track start comparing three methods for the same play:
--   decoder_*  RateCue's method: the fpfs report logged nearest the estimated playback start
--              (est_start = observed time - player position), from 3 s before to 8 s after it. Music logs the
--              report at the audible boundary; the lifecycle itself can start buffering minutes earlier, so its
--              start time does not place the track. A report with a rate but no depth is a lossy rendition.
--              decoder_competing > 1 means other lifecycles started within 3 s of the selected one's start.
--   ls_*       LosslessSwitcher's method: nearest Music 'audioCapabilities' line within 20 s.
--   ratecue_*  the last thing the RateCue menu app displayed while this track was current: the latest snapshot
--              taken between this track's est_start and the next track's est_start. RateCue stamps a snapshot
--              to the whole second, so both ends are a second early: a snapshot within a second of a boundary
--              is nearly always the new track's first, and a later one in the same track supersedes it.
-- A track runs from its est_start to the next one's. The collector sees a track change up to a poll late, so
-- its own observation time is not the boundary: using it credits the next track's first snapshot to this one.
-- Two rows are not plays of their own: Music showing the previous track with the new position for a moment
-- (a start within 3 s of the next one, for a different track), and one play recorded twice. Tracks are told
-- apart by duration, which is not private; a track skipped within 3 s is dropped by the same rule.
-- stream_* prefers the decoder report, then the best other log source. None of these is independent ground truth.
-- A report without a depth is a lossy rendition, which has none: a depth logged nearby is another stream's, and does
-- not stand in for it.
-- (SQLite cannot reference the outer row in a correlated subquery's ORDER BY, hence the window functions.)
-- The records near a start are found by the index on their time. Left to itself SQLite reads every record for
-- every start instead, which took 23 s with 1,900 starts: CROSS JOIN keeps the starts in the outer loop, and the
-- + before a column keeps SQLite from building an index of its own on it.
DROP VIEW IF EXISTS track_formats;
CREATE VIEW track_formats AS"""
# The plays, for the views below. {since} bounds the starts they look at: with nothing for a view, which has them all.
TRACK_STARTS = """
WITH observed AS (
  SELECT p.id, p.ts, p.duration, p.position, p.track_class, coalesce(p.duration, -1) AS track,
         p.ts - CASE WHEN p.position BETWEEN 0 AND 86400 THEN p.position ELSE 0 END AS est_start
  FROM playback_events p WHERE p.kind = 'track_start'{since}),
neighbors AS (
  SELECT o.*, lead(o.est_start) OVER (ORDER BY o.ts) AS next_est, lead(o.track) OVER (ORDER BY o.ts) AS next_track,
         lag(o.est_start) OVER (ORDER BY o.ts) AS prev_est, lag(o.track) OVER (ORDER BY o.ts) AS prev_track
  FROM observed o),
starts AS (
  SELECT n.id, n.ts, n.duration, n.position, n.track_class, n.est_start,
         min(coalesce(lead(n.est_start) OVER (ORDER BY n.ts), 1e12),
             n.est_start + coalesce(n.duration, 600) + 10) AS end_ts
  FROM neighbors n
  WHERE NOT (n.next_est IS NOT NULL AND abs(n.next_est - n.est_start) < 3 AND n.next_track <> n.track)
    AND NOT (n.prev_est IS NOT NULL AND abs(n.prev_est - n.est_start) < 3 AND n.prev_track = n.track))"""
# The view's text.
TRACK_FORMATS = TRACK_STARTS + """,
dec AS (
  SELECT s.id AS pid, r.lifecycle, r.sample_rate_hz, r.bit_depth, r.audio_format, r.ts AS report_ts,
         r.start_ts, abs(r.ts - s.est_start) AS dist
  FROM starts s CROSS JOIN lifecycle_events r
    ON +r.kind = 'report' AND r.ts BETWEEN s.est_start - 3 AND s.est_start + 8),
dec_rank AS (
  SELECT d.*, row_number() OVER (PARTITION BY pid ORDER BY dist, report_ts DESC) AS rn,
         min(dist) OVER (PARTITION BY pid) AS mind FROM dec d),
selected_dec AS (
  SELECT * FROM dec_rank WHERE rn = 1),
competing_starts AS (
  SELECT d.pid, e.lifecycle, e.ts
  FROM selected_dec d CROSS JOIN lifecycle_events e
    ON +e.kind IN ('start', 'render')
   AND e.ts > d.start_ts - 3 AND e.ts < d.start_ts + 3),
dec_amb AS (
  SELECT c.pid,
         count(DISTINCT c.lifecycle) AS competing,
         count(DISTINCT r.bit_depth) AS depths
  FROM competing_starts c
  LEFT JOIN lifecycle_events r
    ON r.kind = 'report'
   AND r.lifecycle = c.lifecycle
   AND r.start_ts BETWEEN c.ts - 3 AND c.ts + 3
  GROUP BY c.pid),
ls AS (
  SELECT s.id AS pid, f.sample_rate_hz, f.bit_depth, f.codec_hint,
         row_number() OVER (PARTITION BY s.id ORDER BY abs(f.ts - s.est_start)) AS rn
  FROM starts s CROSS JOIN format_events f
    ON f.ts BETWEEN s.est_start - 20 AND s.est_start + 20 AND +f.source = 'music.audioCapabilities'),
near AS (
  SELECT s.id AS pid, f.source, f.priority, f.sample_rate_hz, f.bit_depth, f.codec_hint,
         abs(f.ts - s.est_start) AS dist
  FROM starts s JOIN format_events f ON f.ts BETWEEN s.est_start - 20 AND s.est_start + 20),
best_sr AS (
  SELECT pid, sample_rate_hz,
         row_number() OVER (PARTITION BY pid ORDER BY priority DESC, dist) AS rn
  FROM near WHERE sample_rate_hz IS NOT NULL),
best_bd AS (
  SELECT pid, bit_depth,
         row_number() OVER (PARTITION BY pid ORDER BY priority DESC, dist) AS rn
  FROM near WHERE bit_depth IS NOT NULL),
summary AS (
  SELECT pid, group_concat(DISTINCT source) AS sources, group_concat(DISTINCT codec_hint) AS hints
  FROM near GROUP BY pid),
joined AS (
  SELECT s.*,
         -- RateCue's last word on this track. Music opens the next one up to 1.5 s before this one ends, RateCue goes
         -- with it, and its time is in whole seconds: so the last 3 s do not count.
         (SELECT r.id FROM ratecue_status r
           WHERE r.ts BETWEEN s.est_start - 1 AND s.end_ts + 10
             AND coalesce(r.snapshot_ts, r.ts) >= s.est_start - 1
             AND coalesce(r.snapshot_ts, r.ts) < s.end_ts - 3
           ORDER BY coalesce(r.snapshot_ts, r.ts) DESC, r.id DESC LIMIT 1) AS rc_id,
         -- Whether it spoke in those last 3 s. A play that is skipped within seconds can have no other word of it, which
         -- is not the same as a RateCue that does not run.
         EXISTS (SELECT 1 FROM ratecue_status r
           WHERE r.ts BETWEEN s.est_start - 1 AND s.end_ts + 10
             AND coalesce(r.snapshot_ts, r.ts) >= max(s.est_start - 1, s.end_ts - 3)
             AND coalesce(r.snapshot_ts, r.ts) < s.end_ts - 1
             AND +r.publication_status <> 'stale') AS rc_late,
         -- The last state of the output device that was first seen up to 15 s after the start, and before the end. One first
         -- seen at the very end is the next track's.
         (SELECT d.id FROM device_state d
           WHERE d.ts <= s.est_start + 15 AND d.ts < s.end_ts
           ORDER BY d.ts DESC LIMIT 1) AS dev_id
  FROM starts s)
SELECT j.id AS playback_id,
       j.ts AS started,
       datetime(j.ts, 'unixepoch', 'localtime') AS started_local,
       round(j.est_start, 3) AS est_start,
       j.duration, j.track_class,
       coalesce(dr.sample_rate_hz, bsr.sample_rate_hz) AS stream_sample_rate_hz,
       CASE WHEN dr.pid IS NULL THEN bbd.bit_depth ELSE dr.bit_depth END AS stream_bit_depth,
       sm.sources AS format_sources,
       sm.hints AS codec_hints,
       dr.sample_rate_hz AS decoder_rate_hz,
       dr.bit_depth AS decoder_bit_depth,
       dr.audio_format AS decoder_audio_format,
       dr.lifecycle AS decoder_lifecycle,
       round(dr.start_ts - j.est_start, 3) AS decoder_start_offset_s,
       round(dr.report_ts - j.est_start, 3) AS decoder_report_delay_s,
       da.competing AS decoder_competing,
       da.depths AS decoder_competing_depths,
       l.sample_rate_hz AS ls_rate_hz,
       l.bit_depth AS ls_bit_depth,
       l.codec_hint AS ls_codec_hint,
       rc.menu_title AS ratecue_title,
       rc.display_rate_hz AS ratecue_rate_hz,
       rc.display_depth AS ratecue_depth,
       rc.publication_status AS ratecue_publication,
       rc.posterior24 AS ratecue_posterior24,
       rc.log_evidence_status AS ratecue_log_status,
       rc.depth_detection_ms AS ratecue_depth_ms,
       CASE WHEN dr.pid IS NULL THEN 'no_decoder'
            WHEN rc.id IS NULL AND j.rc_late THEN 'ratecue_late'
            WHEN rc.id IS NULL OR rc.publication_status = 'stale' THEN 'no_ratecue'
            -- A lossy rendition has no source depth: showing one is a mismatch, showing none is right.
            WHEN dr.bit_depth IS NULL THEN CASE WHEN rc.display_depth IS NULL THEN 'match' ELSE 'MISMATCH' END
            WHEN rc.display_depth IS NULL THEN 'ratecue_unknown'
            WHEN rc.display_depth = dr.bit_depth THEN 'match' ELSE 'MISMATCH' END AS ratecue_vs_decoder,
       CASE WHEN dr.pid IS NULL THEN 'no_decoder'
            WHEN l.pid IS NULL THEN 'ls_none'
            WHEN dr.bit_depth IS NULL THEN CASE WHEN l.bit_depth IS NULL THEN 'match' ELSE 'MISMATCH' END
            WHEN l.bit_depth IS NULL THEN 'ls_no_depth'
            WHEN l.bit_depth = dr.bit_depth THEN 'match' ELSE 'MISMATCH' END AS ls_vs_decoder,
       -- The two above go by the depth alone. These go by the rate, for the same rows.
       CASE WHEN dr.sample_rate_hz IS NULL THEN 'no_decoder'
            WHEN rc.id IS NULL AND j.rc_late THEN 'ratecue_late'
            WHEN rc.id IS NULL OR rc.publication_status = 'stale' THEN 'no_ratecue'
            WHEN rc.display_rate_hz IS NULL THEN 'ratecue_unknown'
            WHEN abs(rc.display_rate_hz - dr.sample_rate_hz) < 0.5 THEN 'match'
            ELSE 'MISMATCH' END AS ratecue_rate_vs_decoder,
       CASE WHEN dr.sample_rate_hz IS NULL THEN 'no_decoder'
            WHEN l.pid IS NULL THEN 'ls_none'
            WHEN l.sample_rate_hz IS NULL THEN 'ls_no_rate'
            WHEN abs(l.sample_rate_hz - dr.sample_rate_hz) < 0.5 THEN 'match'
            ELSE 'MISMATCH' END AS ls_rate_vs_decoder,
       -- 1 where Music reported what RateCue displayed for some stream around the play, 0 where for none. The report picked
       -- above need not be the play's own: Music changes a track's rendition while it plays, and opens the former track's
       -- stream again as that one ends. A depth that RateCue left open is not asked for.
       CASE WHEN dr.pid IS NULL OR rc.display_rate_hz IS NULL OR rc.publication_status = 'stale' THEN NULL
            ELSE EXISTS (SELECT 1 FROM lifecycle_events o
                          WHERE +o.kind = 'report' AND o.ts BETWEEN j.est_start - 3 AND j.end_ts + 1
                            AND abs(o.sample_rate_hz - rc.display_rate_hz) < 0.5
                            AND (rc.display_depth IS NULL OR o.bit_depth = rc.display_depth))
            END AS ratecue_format_reported,
       dv.sample_rate_hz AS device_sample_rate_hz,
       dv.transport AS device_transport,
       -- How long before the start it was last seen so, 0 where it was seen so before and after, less than 0 for one that
       -- was first seen after the start.
       round(j.ts - max(dv.ts, min(j.ts, coalesce(dv.seen_until, dv.ts))), 3) AS device_sample_age_s
FROM joined j
LEFT JOIN dec_rank dr ON dr.pid = j.id AND dr.rn = 1
LEFT JOIN dec_amb da ON da.pid = j.id
LEFT JOIN ls l ON l.pid = j.id AND l.rn = 1
LEFT JOIN best_sr bsr ON bsr.pid = j.id AND bsr.rn = 1
LEFT JOIN best_bd bbd ON bbd.pid = j.id AND bbd.rn = 1
LEFT JOIN summary sm ON sm.pid = j.id
LEFT JOIN ratecue_status rc ON rc.id = j.rc_id
-- What switches the device for a track, as RateCue does, does it as the track begins, so the device counts as it was seen 3 s
-- after the start or later: before that it can still have what the former track was given.
LEFT JOIN device_state dv ON dv.id = j.dev_id
  AND CASE WHEN dv.seen_until IS NULL THEN dv.ts >= j.ts - 30 ELSE dv.seen_until >= j.est_start + 3 END"""
# How each play was mastered, by the last thing RateCue said while the track played, and what Music did to its level, by
# what RateCue said longest beside that master. Not by the last here too: Music sets the level of a station's next track a
# second or two before that one begins, and RateCue gives it from then on. A pause says nothing of it, and a play is left
# out when RateCue had no master for it at its end. kind goes by RateCue's own lines: 'loudness_war' is -9 LUFS or louder,
# 'dynamic' has its highest peak 14 dB or more above its average, and 8 dB or more above its loudest three seconds where
# those are known, both to a tenth of a dB. level is what Music did to the track, in percent. No column names the track.
# The plus keeps SQLite at the index of the times: without it, it goes through every row of a state for each play.
TRACK_MASTERS = TRACK_STARTS + """,
said AS (
  SELECT s.id, s.ts, s.duration, r.id AS rc_id, r.master_loudness AS loudness, r.master_true_peak AS true_peak,
         min(s.end_ts, coalesce((SELECT min(later.ts) FROM ratecue_status later WHERE later.ts > r.ts), 1e12))
           - r.ts AS held,
         first_value(r.master_loudness) OVER at_the_end AS last_loudness,
         first_value(r.master_true_peak) OVER at_the_end AS last_true_peak
  FROM starts s CROSS JOIN ratecue_status r
  WHERE r.ts BETWEEN s.est_start - 1 AND s.end_ts + 10
    AND coalesce(r.snapshot_ts, r.ts) >= s.est_start - 1
    AND coalesce(r.snapshot_ts, r.ts) < s.end_ts - 1
    AND +r.playback_state = 'playing'
  WINDOW at_the_end AS (PARTITION BY s.id ORDER BY coalesce(r.snapshot_ts, r.ts) DESC, r.id DESC)),
longest AS (
  SELECT said.*, row_number() OVER (PARTITION BY id ORDER BY held DESC, rc_id DESC) AS place FROM said
  WHERE loudness = last_loudness AND true_peak IS last_true_peak)
SELECT s.id AS playback_id,
       s.ts AS started,
       datetime(s.ts, 'unixepoch', 'localtime') AS started_local,
       s.duration,
       r.master_loudness AS loudness,
       r.master_loudest_passage AS loudest_passage,
       r.master_true_peak AS true_peak,
       r.master_true_peak - r.master_loudness AS peaks_above_average,
       r.master_true_peak - r.master_loudest_passage AS peaks_above_passage,
       CASE WHEN r.master_loudness >= -9 THEN 'loudness_war'
            WHEN round(r.master_true_peak - r.master_loudness, 1) >= 14
                 AND coalesce(round(r.master_true_peak - r.master_loudest_passage, 1), 8) >= 8 THEN 'dynamic'
            ELSE 'other' END AS kind,
       r.sound_check_level AS level,
       r.bits_kept,
       r.display_depth AS track_depth
FROM longest s JOIN ratecue_status r ON r.id = s.rc_id
WHERE s.place = 1"""
SCHEMA += TRACK_FORMATS.replace("{since}", "") + """;

DROP VIEW IF EXISTS track_masters;
CREATE VIEW track_masters AS""" + TRACK_MASTERS.replace("{since}", "") + """;

DROP VIEW IF EXISTS prediction_metrics;
CREATE VIEW prediction_metrics AS
SELECT date(p.predicted_at, 'unixepoch', 'localtime') AS metric_date,
       p.horizon,
       count(*) AS prediction_count,
       sum(CASE WHEN p.outcome='pending' THEN 1 ELSE 0 END) AS pending_count,
       sum(CASE WHEN p.outcome='hit' THEN 1 ELSE 0 END) AS sequence_hits,
       sum(CASE WHEN p.outcome='miss' THEN 1 ELSE 0 END) AS sequence_misses,
       sum(CASE WHEN tf.stream_sample_rate_hz IS NOT NULL
                     AND p.predicted_rate_hz IS NOT NULL
                     AND abs(tf.stream_sample_rate_hz - p.predicted_rate_hz) < 0.5
                THEN 1 ELSE 0 END) AS rate_hits,
       sum(CASE WHEN tf.stream_sample_rate_hz IS NOT NULL
                     AND p.predicted_rate_hz IS NOT NULL
                     AND abs(tf.stream_sample_rate_hz - p.predicted_rate_hz) >= 0.5
                THEN 1 ELSE 0 END) AS rate_misses,
       sum(CASE WHEN tf.stream_bit_depth IS NOT NULL
                     AND p.predicted_bit_depth IS NOT NULL
                     AND tf.stream_bit_depth = p.predicted_bit_depth
                THEN 1 ELSE 0 END) AS depth_hits,
       sum(CASE WHEN tf.stream_bit_depth IS NOT NULL
                     AND p.predicted_bit_depth IS NOT NULL
                     AND tf.stream_bit_depth <> p.predicted_bit_depth
                THEN 1 ELSE 0 END) AS depth_misses,
       round(avg(p.sequence_confidence), 6) AS mean_sequence_confidence,
       round(avg(p.resolved_at - p.predicted_at), 3) AS mean_observed_after_s
FROM prediction_events p
LEFT JOIN track_formats tf ON tf.playback_id = p.resolved_playback_id
GROUP BY metric_date, p.horizon;

-- Music's own advance notice of a queue item's format, scored against that item's first decoder report.
-- One prediction per lifecycle and stage (the first). lead_s is how long before the report it was logged:
-- a 'prebuffered' lead under a second is a skip, where the notice and the report arrive together.
-- No track identity is involved; a hit is historical evidence, never permission to change audio hardware.
DROP VIEW IF EXISTS queue_prediction_metrics;
CREATE VIEW queue_prediction_metrics AS
WITH first_report AS (
  SELECT lifecycle, min(ts) AS ts FROM lifecycle_events WHERE kind = 'report' GROUP BY lifecycle),
actual AS (
  SELECT f.lifecycle, f.ts, max(e.sample_rate_hz) AS sample_rate_hz, max(e.bit_depth) AS bit_depth
  FROM first_report f JOIN lifecycle_events e
    ON e.kind = 'report' AND e.lifecycle = f.lifecycle AND e.ts = f.ts
  GROUP BY f.lifecycle, f.ts),
first_prediction AS (
  SELECT lifecycle, stage, min(ts) AS ts FROM queue_predictions GROUP BY lifecycle, stage),
scored AS (
  SELECT q.ts, q.stage, q.sample_rate_hz, q.bit_depth, a.ts AS report_ts,
         a.sample_rate_hz AS actual_rate_hz, a.bit_depth AS actual_bit_depth
  FROM first_prediction f
  JOIN queue_predictions q ON q.lifecycle = f.lifecycle AND q.stage = f.stage AND q.ts = f.ts
  LEFT JOIN actual a ON a.lifecycle = q.lifecycle AND a.ts >= q.ts AND a.ts - q.ts <= 3600)
SELECT date(ts, 'unixepoch', 'localtime') AS metric_date,
       stage,
       count(*) AS prediction_count,
       sum(CASE WHEN report_ts IS NULL THEN 1 ELSE 0 END) AS unresolved_count,
       sum(CASE WHEN report_ts IS NOT NULL AND abs(actual_rate_hz - sample_rate_hz) < 0.5
                     AND actual_bit_depth IS bit_depth THEN 1 ELSE 0 END) AS format_hits,
       sum(CASE WHEN report_ts IS NOT NULL AND NOT (abs(actual_rate_hz - sample_rate_hz) < 0.5
                     AND actual_bit_depth IS bit_depth) THEN 1 ELSE 0 END) AS format_misses,
       sum(CASE WHEN report_ts IS NOT NULL AND abs(actual_rate_hz - sample_rate_hz) >= 0.5
                THEN 1 ELSE 0 END) AS rate_misses,
       sum(CASE WHEN report_ts IS NOT NULL AND actual_bit_depth IS NOT bit_depth
                THEN 1 ELSE 0 END) AS depth_misses,
       sum(CASE WHEN report_ts IS NOT NULL AND actual_bit_depth IS NULL THEN 1 ELSE 0 END) AS played_lossy,
       sum(CASE WHEN report_ts - ts < 1 THEN 1 ELSE 0 END) AS lead_under_1s,
       round(avg(CASE WHEN report_ts - ts >= 1 THEN report_ts - ts END), 3) AS mean_lead_s,
       round(min(CASE WHEN report_ts - ts >= 1 THEN report_ts - ts END), 3) AS min_lead_s
FROM scored
GROUP BY metric_date, stage;
"""

# Columns added after the first release; ALTER is skipped when they already exist.
MIGRATIONS = [
    ("format_events", "lifecycle", "TEXT"),
    ("ratecue_status", "sound_check_level", "INTEGER"),
    ("ratecue_status", "bits_kept", "REAL"),
    ("ratecue_status", "master_loudness", "REAL"),
    ("ratecue_status", "master_loudest_passage", "REAL"),
    ("ratecue_status", "master_true_peak", "REAL"),
    ("device_state", "seen_until", "REAL"),
]

NOW_PLAYING_SCRIPT = r'''
if application "Music" is not running then return "not_running"
tell application "Music"
	set playerState to (player state as string)
	if playerState = "stopped" then return "stopped"
	set out to playerState
	try
		set t to current track
		set pid to ""
		try
			set pid to persistent ID of t
		end try
		set out to out & tab & (name of t) & tab & (artist of t) & tab & (album of t) & tab & pid & tab & (duration of t) & tab & (player position) & tab & ((class of t) as string)
	end try
	return out
end tell
'''


class Store:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        for table, column, decl in MIGRATIONS:
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        self.conn.commit()
        self.lock = threading.Lock()

    def insert(self, table, **cols):
        keys = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        with self.lock:
            cur = self.conn.execute(f"INSERT INTO {table} ({keys}) VALUES ({marks})", tuple(cols.values()))
            self.conn.commit()
            return cur.lastrowid

    def execute(self, sql, params=()):
        with self.lock:
            self.conn.execute(sql, params)
            self.conn.commit()

    def health(self, component, message):
        self.insert("collector_health", ts=time.time(), component=component, message=str(message)[:2000])
        print(f"[{component}] {message}", file=sys.stderr, flush=True)


def _num(text):
    try:
        return float(str(text).replace(",", "."))
    except (TypeError, ValueError):
        return None


class FormatParser:
    """Turns unified-log lines into (table, row) pairs.

    Decoder lifecycle patterns follow RateCue (github.com/troylefevre65/RateCue,
    Sources/RateCuePlatform/MusicLogEvidence.swift); the audioCapabilities / ALAC / AudioQueue patterns come from
    LosslessSwitcher (github.com/vincentneo/LosslessSwitcher, Quality/CMPlayerStuff.swift)."""

    MUSIC_SR = re.compile(r"asbdSampleRate\s*=\s*([\d.]+)\s*kHz")
    MUSIC_BD = re.compile(r"sdBitDepth\s*=\s*(\d+)\s*bit")
    ALAC_SR = re.compile(r"ch,\s*([\d.]+)\s*Hz")
    ALAC_BD = re.compile(r"from\s+(\d+)-bit source")
    AQ_SR = re.compile(r"sampleRate:\s*([\d.]+)")
    LIFECYCLE = re.compile(r"<([^<>]*\|I/[A-Z0-9.]+)>")
    REPORT = re.compile(r"\[SampleRate ([0-9]{4,6})\] \[BitDepth ([0-9]{1,2})\]")
    LOSSLESS_DEPTHS = (16, 20, 24, 32)
    LOSSLESS_VARIANT = re.compile(r"AudioGroup audio-alac-stereo-([0-9]{5,6})-(16|20|24|32)\]")
    # The selection record names its item as "<pointer> I/XXX.NN:", not "<pointer|I/XXX.NN>".
    SELECTION_ITEM = re.compile(r"<(0x[0-9A-Fa-f]+)> (I/[A-Z0-9.]+):")
    REPORT_FORMAT = re.compile(r"\[AudioFormat (\w+)")
    REPORT_RENDITION = re.compile(r"\[Rendition ([^\]]+)\]")
    AUDIO_GROUP = re.compile(r"AudioGroup audio-([a-z0-9]+)-([a-z0-9]+)-([0-9]{5,6})(?:-(8|16|20|24|32)(?![0-9]))?")

    def __init__(self):
        self.pending = None  # partial Music audioCapabilities state: dict(ts, sr, bd, lossy, raw)
        self.starts = {}  # lifecycle -> latest start/render ts

    def _lifecycle(self, ts, message):
        rows = []
        lifecycle = self.LIFECYCLE.search(message)
        lifecycle = lifecycle.group(1) if lifecycle else None
        if "fpfs_StartTrackPlaying" in message and lifecycle:
            self.starts[lifecycle] = ts
            if len(self.starts) > 256:
                for key in sorted(self.starts, key=self.starts.get)[:64]:
                    del self.starts[key]
            kind = "render" if "ordered rendering" in message else "start"
            rows.append(("lifecycle_events", dict(lifecycle=lifecycle, kind=kind, raw_message=message[:1000])))
        prediction = self.queue_prediction(message, lifecycle)
        if prediction:
            rows.append(("queue_predictions", prediction))
        report = self.REPORT.search(message) if "fpfs_ReportAudioPlaybackThroughFigLog" in message else None
        if report and lifecycle:
            start = self.starts.get(lifecycle)
            if start is not None and not 0 <= ts - start <= LIFECYCLE_REPORT_WINDOW:
                start = None
            fmt = self.REPORT_FORMAT.search(message)
            rendition = self.REPORT_RENDITION.search(message)
            # Music reports a zero depth for a lossy rendition: the rate stands, there is no source depth.
            rate, depth = float(report.group(1)), int(report.group(2))
            depth = depth if depth in self.LOSSLESS_DEPTHS else None
            rows.append(("lifecycle_events", dict(
                lifecycle=lifecycle, kind="report", start_ts=start, sample_rate_hz=rate, bit_depth=depth,
                audio_format=fmt.group(1) if fmt else None, rendition=rendition.group(1) if rendition else None,
                raw_message=message[:1000])))
            rows.append(("format_events", dict(
                source="music.fpfs_report", priority=10, sample_rate_hz=rate, bit_depth=depth,
                codec_hint=fmt.group(1) if fmt else None, raw_message=message[:2000], lifecycle=lifecycle)))
        group = self.AUDIO_GROUP.search(message)
        if group:
            rows.append(("format_events", dict(
                source="music.AudioGroup", priority=4, sample_rate_hz=float(group.group(3)),
                bit_depth=int(group.group(4)) if group.group(4) else None,
                codec_hint=f"{group.group(1)}-{group.group(2)}", raw_message=message[:2000])))
        return rows

    @classmethod
    def queue_prediction(cls, message, lifecycle):
        """The lossless variant Music logged for a queue item before it played, if this line carries one.

        'queued' comes from the variant-selection record, which Music logs as public. The neighbouring
        "highest eligible alternate" record carries its variant as a private field, which reads <private>
        unless a log-privacy profile is installed, so it is not used."""
        if "fpfs_ReportVariantSwitchStart" in message:
            item = cls.SELECTION_ITEM.search(message)
            target = message.find("] to [")
            if not item or target < 0:
                return None
            stage, lifecycle, message = "queued", f"{item.group(1)}|{item.group(2)}", message[target:]
        elif lifecycle and "fpfs_StartTrackPlaying" in message and "playback switches" in message:
            stage = "prebuffered"
        else:
            return None
        variant = cls.LOSSLESS_VARIANT.search(message)
        if not variant:
            return None
        return dict(lifecycle=lifecycle, stage=stage,
                    sample_rate_hz=float(variant.group(1)), bit_depth=int(variant.group(2)))

    def feed(self, ts, message):
        rows = self._lifecycle(ts, message)
        events = []
        if "audioCapabilities:" in message:
            if self.pending and ts - self.pending["ts"] > GROUP_WINDOW:
                self.pending = None
            p = self.pending or {"ts": ts, "sr": None, "bd": None, "lossy": False, "raw": []}
            m = self.MUSIC_SR.search(message)
            if m:
                p["sr"] = float(m.group(1)) * 1000.0
            m = self.MUSIC_BD.search(message)
            if m:
                p["bd"] = int(m.group(1))
            elif "sdBitRate" in message:
                p["lossy"] = True
            p["raw"].append(redact_titles(message)[:500])
            p["ts"] = ts
            if p["sr"] is not None and (p["bd"] is not None or p["lossy"]):
                events.append(dict(source="music.audioCapabilities", priority=1, sample_rate_hz=p["sr"],
                                   bit_depth=p["bd"], codec_hint="lossy" if p["lossy"] and p["bd"] is None else None,
                                   raw_message=" | ".join(p["raw"])[:2000]))
                self.pending = None
            else:
                self.pending = p
        if "ACAppleLosslessDecoder" in message and "Input format:" in message:
            sr = self.ALAC_SR.search(message)
            bd = self.ALAC_BD.search(message)
            if sr or bd:
                events.append(dict(source="coreaudio.ACAppleLosslessDecoder", priority=5,
                                   sample_rate_hz=float(sr.group(1)) if sr else None,
                                   bit_depth=int(bd.group(1)) if bd else None,
                                   codec_hint="alac", raw_message=message[:2000]))
        if "Creating AudioQueue" in message:
            sr = self.AQ_SR.search(message)
            if sr:
                # Core Media reports the queue's rate only; bit depth is not present in this line.
                events.append(dict(source="coremedia.AudioQueue", priority=2, sample_rate_hz=float(sr.group(1)),
                                   bit_depth=None, codec_hint=None, raw_message=message[:2000]))
        return rows + [("format_events", e) for e in events]


class PredictionModel:
    """Deterministic, private, local track-sequence prediction for measurement only."""

    def __init__(self, store):
        self.store = store
        self.previous_persistent_id = None
        with self.store.lock:
            self._backfill_history()

    def _backfill_history(self):
        self.store.conn.execute("DELETE FROM track_transitions")
        self.store.conn.execute("""
            INSERT INTO track_transitions(
                from_persistent_id, to_persistent_id, observations, last_seen
            )
            WITH ordered AS (
              SELECT id, ts, persistent_id,
                     lag(persistent_id) OVER (
                       ORDER BY id
                     ) AS previous_persistent_id
              FROM playback_events
              WHERE kind='track_start'
                AND persistent_id IS NOT NULL AND persistent_id <> ''
            )
            SELECT previous_persistent_id, persistent_id, count(*), max(ts)
            FROM ordered
            WHERE previous_persistent_id IS NOT NULL
              AND previous_persistent_id <> persistent_id
            GROUP BY previous_persistent_id, persistent_id
        """)
        self.store.conn.execute("DELETE FROM track_format_cache")
        self.store.conn.execute("""
            INSERT INTO track_format_cache(
                persistent_id, playback_id, observed_at, sample_rate_hz, bit_depth, sources
            )
            WITH formats AS (
              SELECT p.persistent_id, p.id, p.ts,
                     t.stream_sample_rate_hz, t.stream_bit_depth, t.format_sources,
                     row_number() OVER (
                       PARTITION BY p.persistent_id ORDER BY p.id DESC
                     ) AS recency
              FROM playback_events p
              JOIN track_formats t ON t.playback_id=p.id
              WHERE p.kind='track_start'
                AND p.persistent_id IS NOT NULL AND p.persistent_id <> ''
                AND (t.stream_sample_rate_hz IS NOT NULL OR t.stream_bit_depth IS NOT NULL)
            )
            SELECT persistent_id, id, ts, stream_sample_rate_hz,
                   stream_bit_depth, format_sources
            FROM formats WHERE recency=1
        """)
        latest = self.store.conn.execute("""
            SELECT persistent_id
            FROM playback_events
            WHERE kind='track_start' AND persistent_id IS NOT NULL AND persistent_id <> ''
            ORDER BY id DESC LIMIT 1
        """).fetchone()
        self.previous_persistent_id = latest[0] if latest else None
        self.store.conn.commit()

    def _refresh_cache(self):
        # Asked at every track start, with the store locked. The view works through every start there is, longer
        # with each day, and the loops that wait for the lock miss records meanwhile. So this takes the view's text
        # over the last starts only: a few more than it reads, since a start is judged by the ones beside it.
        recent = TRACK_FORMATS.replace("{since}", """ AND p.id >= (
          SELECT min(id) FROM (
            SELECT id FROM playback_events WHERE kind = 'track_start' ORDER BY id DESC LIMIT 72))""")
        rows = self.store.conn.execute(f"""
            WITH recent AS (
              SELECT id
              FROM playback_events
              WHERE kind = 'track_start'
              ORDER BY id DESC
              LIMIT 64
            )
            SELECT p.persistent_id, p.id, p.ts, t.stream_sample_rate_hz,
                   t.stream_bit_depth, t.format_sources
            FROM playback_events p
            JOIN recent ON recent.id = p.id
            JOIN ({recent}) t ON t.playback_id = p.id
            WHERE p.persistent_id IS NOT NULL AND p.persistent_id <> ''
              AND (t.stream_sample_rate_hz IS NOT NULL OR t.stream_bit_depth IS NOT NULL)
            ORDER BY p.id
        """).fetchall()
        for row in rows:
            self.store.conn.execute("""
                INSERT INTO track_format_cache(
                    persistent_id, playback_id, observed_at, sample_rate_hz, bit_depth, sources
                ) VALUES(?,?,?,?,?,?)
                ON CONFLICT(persistent_id) DO UPDATE SET
                    playback_id=excluded.playback_id,
                    observed_at=excluded.observed_at,
                    sample_rate_hz=excluded.sample_rate_hz,
                    bit_depth=excluded.bit_depth,
                    sources=excluded.sources
            """, row)
        self.store.conn.commit()

    def _resolve_predictions(self, actual_persistent_id, actual_playback_id, at):
        for row in self.store.conn.execute("""
            SELECT id, predicted_persistent_id
            FROM prediction_events
            WHERE outcome='pending'
              AND (
                SELECT count(*) FROM playback_events next
                WHERE next.kind='track_start'
                  AND next.id > anchor_playback_id
                  AND next.id <= ?
              ) = horizon
        """, (actual_playback_id,)).fetchall():
            outcome = "hit" if row[1] == actual_persistent_id else "miss"
            self.store.conn.execute("""
                UPDATE prediction_events
                SET outcome=?, resolved_playback_id=?, resolved_at=?
                WHERE id=?
            """, (outcome, actual_playback_id, at, row[0]))
        self.store.conn.commit()

    def _learn_transition(self, current_persistent_id, at):
        if not self.previous_persistent_id or self.previous_persistent_id == current_persistent_id:
            return
        self.store.conn.execute("""
            INSERT INTO track_transitions(
                from_persistent_id, to_persistent_id, observations, last_seen
            ) VALUES(?,?,1,?)
            ON CONFLICT(from_persistent_id, to_persistent_id) DO UPDATE SET
                observations=observations + 1, last_seen=excluded.last_seen
        """, (self.previous_persistent_id, current_persistent_id, at))
        self.store.conn.commit()

    def _next_track(self, persistent_id):
        rows = self.store.conn.execute("""
            SELECT to_persistent_id, observations
            FROM track_transitions
            WHERE from_persistent_id=?
            ORDER BY observations DESC, last_seen DESC, to_persistent_id
        """, (persistent_id,)).fetchall()
        if not rows:
            return None
        return rows[0][0], rows[0][1], rows[0][1] / sum(row[1] for row in rows)

    def _record_predictions(self, persistent_id, playback_id, at):
        current, confidence, observed = persistent_id, 1.0, 0
        for horizon in (1, 2):
            predicted = self._next_track(current)
            if predicted is None:
                break
            current, observed_count, edge_confidence = predicted
            observed += observed_count
            confidence *= edge_confidence
            cached = self.store.conn.execute("""
                SELECT sample_rate_hz, bit_depth
                FROM track_format_cache WHERE persistent_id=?
            """, (current,)).fetchone()
            self.store.conn.execute("""
                INSERT INTO prediction_events(
                    predicted_at, anchor_playback_id, horizon, from_persistent_id,
                    predicted_persistent_id, predicted_rate_hz, predicted_bit_depth,
                    transition_observations, sequence_confidence
                ) VALUES(?,?,?,?,?,?,?,?,?)
            """, (
                at, playback_id, horizon, persistent_id, current,
                cached[0] if cached else None, cached[1] if cached else None,
                observed, confidence,
            ))
        self.store.conn.commit()

    def observe_start(self, playback_id, persistent_id, at):
        if not persistent_id:
            return
        with self.store.lock:
            self._refresh_cache()
            self._resolve_predictions(persistent_id, playback_id, at)
            self._learn_transition(persistent_id, at)
            self._record_predictions(persistent_id, playback_id, at)
        self.previous_persistent_id = persistent_id


def parse_menu_title(title):
    """RateCue's menu title: '96 kHz / 24-bit', '≈44.1 kHz / —', '44.1 kHz / lossy', '⚠ — / —', 'RateCue'.

    Before RateCue 0.2 it read '≈96k / 24'. Both are understood, for snapshots without explicit fields."""
    rate = depth = None
    if title:
        m = re.search(r"([\d.]+)\s?k(?:Hz)?\b", title)
        if m:
            rate = float(m.group(1)) * 1000.0
        m = re.search(r"/\s*(\d{1,2})(?:-bit)?\b", title)
        if m:
            depth = int(m.group(1))
    return rate, depth


def parse_iso(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def ratecue_row(snapshot):
    def value(key):
        given = snapshot.get(key)
        return given if isinstance(given, (int, float)) and not isinstance(given, bool) else None

    rate, depth = parse_menu_title(snapshot.get("menuTitle"))
    if snapshot.get("certaintyLevel") is not None:
        # RateCue 0.2 states the displayed format as numbers; a lossy or unknown depth is null.
        shown = snapshot.get("displayRateHz")
        rate = float(shown) if isinstance(shown, (int, float)) else None
        shown = snapshot.get("displayBitDepth")
        depth = int(shown) if isinstance(shown, (int, float)) else None
    return dict(
        snapshot_ts=parse_iso(snapshot.get("snapshotAt")), pid=snapshot.get("processIdentifier"),
        menu_title=snapshot.get("menuTitle"), display_rate_hz=rate, display_depth=depth,
        certainty=snapshot.get("certainty"), publication_status=snapshot.get("publicationStatus"),
        correlated_depth=snapshot.get("correlatedDepth"), most_likely_depth=snapshot.get("mostLikelyDepth"),
        posterior24=snapshot.get("posterior24"), evidence_available=int(bool(snapshot.get("evidenceAvailable"))),
        conflict=int(bool(snapshot.get("correlationConflict"))), log_evidence_status=snapshot.get("logEvidenceStatus"),
        playback_state=snapshot.get("playbackState"), rate_detection_ms=snapshot.get("rateDetectionMilliseconds"),
        depth_detection_ms=snapshot.get("depthDetectionMilliseconds"),
        provenance=json.dumps(snapshot.get("correlationProvenance") or []),
        sound_check_level=value("soundCheckLevel"), bits_kept=value("bitsKept"),
        master_loudness=value("masterLoudness"), master_loudest_passage=value("masterLoudestPassage"),
        master_true_peak=value("masterTruePeak"))


def plays_with_their_masters(path, since):
    """The plays since then whose master RateCue knew, with the names of the tracks. It reads through a connection of
    its own, so that the collector goes on storing meanwhile."""
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        recent = TRACK_MASTERS.replace("{since}", " AND p.ts >= :since")
        return [dict(row) for row in conn.execute(
            f"SELECT m.*, p.name, p.artist FROM ({recent}) m JOIN playback_events p ON p.id = m.playback_id "
            "ORDER BY m.started", {"since": since})]
    finally:
        conn.close()


def parse_log_ts(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S.%f%z").timestamp()
    except (TypeError, ValueError):
        return time.time()


def is_track_start(state, name, key, position, last_key, last_position, last_state):
    if state != "playing" or name is None:
        return False
    if key != last_key:
        return True
    if position is None or not last_position:
        return last_state != "playing" and position is not None and position < 1
    return position + 2 <= last_position or (
        last_state != "playing" and position < 1 and last_position >= 1
    )


class RestartDebounce:
    """Music can show the previous track with the next track's position for a moment at a boundary.

    A restart of the same track is therefore recorded only once a second poll still shows that track, with
    the time and fields of the first poll, so its estimated start is unchanged. A different track is
    recorded at once."""

    def __init__(self):
        self.pending = None

    @property
    def holding(self):
        return self.pending is not None

    def observe(self, started, same_track, now, fields):
        """Returns (ts, fields) for a track start to record now, else None."""
        if not started:
            self.pending = None
            return None
        if not same_track:
            self.pending = None
            return now, fields
        if self.pending is None:
            self.pending = (now, fields)
            return None
        first, self.pending = self.pending, None
        return first


def backfill_queue_predictions(store):
    """Scores Music's advance notices already kept in raw_log, once, for a database that predates the table."""
    with store.lock:
        if store.conn.execute("SELECT 1 FROM queue_predictions LIMIT 1").fetchone():
            return 0
        rows = store.conn.execute(
            "SELECT ts, message FROM raw_log WHERE message LIKE '%fpfs_StartTrackPlaying%' "
            "OR message LIKE '%fpfs_ReportVariantSwitchStart%' ORDER BY ts").fetchall()
        added = 0
        for ts, message in rows:
            lifecycle = FormatParser.LIFECYCLE.search(message or "")
            prediction = FormatParser.queue_prediction(message or "", lifecycle.group(1) if lifecycle else None)
            if prediction:
                store.conn.execute(
                    "INSERT INTO queue_predictions(ts, lifecycle, stage, sample_rate_hz, bit_depth) VALUES(?,?,?,?,?)",
                    (ts, prediction["lifecycle"], prediction["stage"], prediction["sample_rate_hz"],
                     prediction["bit_depth"]))
                added += 1
        store.conn.commit()
        return added


class Collector:
    def __init__(self, store):
        self.store = store
        self.prediction = PredictionModel(store)
        try:
            added = backfill_queue_predictions(store)
            if added:
                store.health("prediction", f"scored {added} queue notices already in raw_log")
        except sqlite3.Error as e:
            store.health("prediction", e)
        self.stop = threading.Event()
        self.procs = []
        self.masters_seen = 0  # rows of ratecue_status with a master, since the start
        self.device = self.device_row = self.device_seen = None  # the output device's last state, its row, when it was seen

    # --- unified log -------------------------------------------------------
    def log_loop(self):
        parser = FormatParser()
        seen = {}
        last_error = None
        self.store.health("log", f"log polling started (every {LOG_POLL_INTERVAL:g}s, {LOG_LOOKBACK}s overlap)")
        while not self.stop.is_set():
            try:
                out = subprocess.run(
                    ["/usr/bin/log", "show", "--last", f"{LOG_LOOKBACK}s", "--style", "ndjson",
                     "--predicate", LOG_PREDICATE],
                    capture_output=True, text=True, timeout=20,
                )
                if out.returncode != 0:
                    raise RuntimeError(out.stderr.strip() or f"log show exited with {out.returncode}")
                last_error = None
                for line in out.stdout.splitlines():
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = entry.get("eventMessage") or ""
                    if not msg:
                        continue
                    timestamp = entry.get("timestamp")
                    signature = (timestamp, msg)
                    if signature in seen:
                        continue
                    ts = parse_log_ts(timestamp)
                    seen[signature] = ts
                    for table, row in parser.feed(ts, msg):
                        self.store.insert(table, ts=ts, **row)
                    if RAW_KEEP_RE.search(msg):
                        self.store.insert("raw_log", ts=ts, subsystem=entry.get("subsystem"),
                                          category=entry.get("category"), message=redact_titles(msg)[:4000])
                cutoff = time.time() - LOG_LOOKBACK - 10
                seen = {signature: ts for signature, ts in seen.items() if ts >= cutoff}
            except (OSError, subprocess.TimeoutExpired, RuntimeError) as e:
                if str(e) != last_error:
                    self.store.health("log", e)
                    last_error = str(e)
            self.stop.wait(LOG_POLL_INTERVAL)

    # --- now playing -------------------------------------------------------
    @staticmethod
    def now_playing():
        out = subprocess.run(["/usr/bin/osascript", "-e", NOW_PLAYING_SCRIPT],
                             capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip())
        parts = out.stdout.rstrip("\n").split("\t")
        info = {"state": parts[0]}
        if len(parts) >= 8:
            info.update(name=parts[1], artist=parts[2], album=parts[3], persistent_id=parts[4] or None,
                        duration=_num(parts[5]), position=_num(parts[6]), track_class=parts[7])
        return info

    def nowplaying_loop(self):
        last_key, last_position, last_state, last_beat, last_error = None, None, None, 0.0, None
        restart = RestartDebounce()
        while not self.stop.is_set():
            try:
                info = self.now_playing()
                last_error = None
                state = info["state"]
                key = (info.get("persistent_id") or "", info.get("name"), info.get("artist"), info.get("album"))
                now = time.time()
                fields = {k: info.get(k) for k in ("name", "artist", "album", "persistent_id", "duration",
                                                   "position", "track_class")}
                position = info.get("position")
                started = is_track_start(
                    state, info.get("name"), key, position, last_key, last_position, last_state
                )
                record = restart.observe(started, key == last_key, now, fields)
                if record:
                    start_ts, start_fields = record
                    playback_id = self.store.insert(
                        "playback_events", ts=start_ts, kind="track_start", state=state, **start_fields
                    )
                    last_key, last_beat = key, now
                    try:
                        self.prediction.observe_start(playback_id, start_fields.get("persistent_id"), start_ts)
                    except Exception as prediction_error:
                        self.store.health("prediction", prediction_error)
                elif restart.holding:
                    # Keep the earlier position so the next poll can still tell a restart from a track change.
                    self.stop.wait(NOWPLAYING_INTERVAL)
                    continue
                elif state != last_state:
                    self.store.insert("playback_events", ts=now, kind="state", state=state, **fields)
                    if state in ("stopped", "not_running"):
                        last_key = None
                        last_position = None
                elif state == "playing" and now - last_beat >= HEARTBEAT_INTERVAL:
                    self.store.insert("playback_events", ts=now, kind="heartbeat", state=state, **fields)
                    last_beat = now
                if state == "playing" and position is not None:
                    last_position = position
                last_state = state
            except Exception as e:  # osascript errors, Automation permission not granted yet, etc.
                if str(e) != last_error:
                    self.store.health("nowplaying", e)
                    last_error = str(e)
            self.stop.wait(NOWPLAYING_INTERVAL)

    # --- output device -----------------------------------------------------
    @staticmethod
    def default_output_device():
        out = subprocess.run(["/usr/sbin/system_profiler", "SPAudioDataType", "-json"],
                             capture_output=True, text=True, timeout=60)
        data = json.loads(out.stdout or "{}")
        found = []

        def walk(node):
            if isinstance(node, dict):
                if node.get("coreaudio_default_audio_output_device") == "spaudio_yes":
                    found.append(node)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(data)
        return found[0] if found else None

    def note_device(self, dev, now):
        """Records the output device as it was seen at `now`. A state that goes on keeps its row, with the time it was last
        seen. Seen again after a longer time without a look it is a new one: nobody knows what the device did meanwhile."""
        snapshot = (dev.get("_name"), _num(dev.get("coreaudio_device_srate")), dev.get("coreaudio_device_transport"))
        if snapshot == self.device and now - self.device_seen <= DEVICE_GAP:
            self.store.execute("UPDATE device_state SET seen_until=? WHERE id=?", (now, self.device_row))
        else:
            channels = dev.get("coreaudio_device_output")
            self.device_row = self.store.insert(
                "device_state", ts=now, name=snapshot[0], sample_rate_hz=snapshot[1], transport=snapshot[2],
                output_channels=int(channels) if str(channels).isdigit() else None,
                raw_json=json.dumps(dev)[:4000], seen_until=now)
            self.device = snapshot
        self.device_seen = now

    def device_loop(self):
        last_error = None
        while not self.stop.is_set():
            try:
                dev = self.default_output_device()
                last_error = None
                if dev is not None:
                    self.note_device(dev, time.time())
            except Exception as e:
                if str(e) != last_error:
                    self.store.health("device", e)
                    last_error = str(e)
            self.stop.wait(DEVICE_INTERVAL)

    # --- RateCue menu app ----------------------------------------------------
    def ratecue_loop(self):
        """Records what RateCue displays, so its published depth can be compared with the decoder log."""
        last_key, last_mtime, noted_missing = None, None, False
        while not self.stop.is_set():
            try:
                now = time.time()
                try:
                    mtime = os.stat(RATECUE_STATUS_PATH).st_mtime
                except FileNotFoundError:
                    mtime = None
                    if not noted_missing:
                        self.store.health("ratecue", f"{RATECUE_STATUS_PATH} not found (RateCue not installed or "
                                                     f"monitoring off); will keep checking")
                        noted_missing = True
                row = None
                if mtime is not None and mtime != last_mtime:
                    last_mtime = mtime
                    with open(RATECUE_STATUS_PATH, "rb") as fh:
                        data = fh.read(65537)
                    if len(data) <= 65536:
                        snapshot = json.loads(data.decode("utf-8"))
                        row = ratecue_row(snapshot)
                        row["raw_json"] = data.decode("utf-8")[:8000]
                fresh = mtime is not None and now - mtime <= RATECUE_MAX_AGE
                if row is not None and (row["snapshot_ts"] is None or now - row["snapshot_ts"] <= RATECUE_MAX_AGE):
                    noted_missing = False
                    key = tuple(v for k, v in row.items() if k not in ("snapshot_ts", "raw_json"))
                    if key != last_key:
                        self.store.insert("ratecue_status", ts=now, **row)
                        last_key = key
                        if row["master_loudness"] is not None:
                            self.masters_seen += 1
                elif not fresh and last_key not in (None, "stale"):
                    self.store.insert("ratecue_status", ts=now, publication_status="stale")
                    last_key = "stale"
            except Exception as e:
                self.store.health("ratecue", e)
                self.stop.wait(30)
            self.stop.wait(RATECUE_INTERVAL)

    # --- the week's masters --------------------------------------------------
    def masters_loop(self):
        """Keeps the page of the week's masters, which names the tracks, for the listener at this Mac."""
        written = None
        while not self.stop.is_set():
            seen = self.masters_seen
            if seen != written:
                written = seen
                try:
                    now = time.time()
                    since = now - MASTERS_DAYS * 86400
                    page = masters.page(plays_with_their_masters(self.store.path, since), since, now)
                    if page is not None:
                        masters.write(MASTERS_PAGE, page)
                except Exception as e:
                    self.store.health("masters", e)
            self.stop.wait(MASTERS_INTERVAL)

    # --- housekeeping ------------------------------------------------------
    def prune_loop(self):
        while not self.stop.is_set():
            cutoff = time.time() - RAW_RETENTION_DAYS * 86400
            self.store.execute("DELETE FROM raw_log WHERE ts < ?", (cutoff,))
            self.stop.wait(6 * 3600)

    def run(self):
        threads = [threading.Thread(target=t, daemon=True, name=t.__name__)
                   for t in (self.log_loop, self.nowplaying_loop, self.device_loop, self.ratecue_loop,
                             self.masters_loop, self.prune_loop)]
        for t in threads:
            t.start()
        self.store.health("collector", f"started, db={DB_PATH}")
        while not self.stop.is_set():
            self.stop.wait(1)
        for p in self.procs:
            if p.poll() is None:
                p.terminate()


def main():
    collector = Collector(Store(DB_PATH))

    def shutdown(*_):
        collector.stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    collector.run()


if __name__ == "__main__":
    main()
