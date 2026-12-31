# StreamWatch for developers and engineers

This is the technical companion to the [README](README.md). The README says what StreamWatch is and how to install it. This page says how it works: what the collector records and how often, how one play is compared three ways, exactly what can cross the SSH gate, how the agent spends a research cycle, and what is kept from leaving the machine.

The [charter](CHARTER.md) remains the authority on what StreamWatch may do. StreamWatch observes. Nothing in it controls playback, writes audio hardware, or changes a RateCue or Music preference.

**Contents**

- [Architecture](#architecture)
- [The collector](#the-collector)
- [The collector database](#the-collector-database)
- [The three-way comparison](#the-three-way-comparison)
- [Next-track prediction metrics](#next-track-prediction-metrics)
- [The DAC sensors](#the-dac-sensors)
- [The SSH gate](#the-ssh-gate)
- [The agent](#the-agent)
- [What is kept from leaving](#what-is-kept-from-leaving)
- [Tests and checks](#tests-and-checks)
- [Related documents](#related-documents)

## Architecture

StreamWatch is three programs, and an optional fourth. The collector, the gate and the optional sensors run on the Mac that plays the music, the agent runs wherever the model is reachable, and the only connection between the two sides is one SSH key locked to one command.

| Program | Runs on | Started by | What it does |
| --- | --- | --- | --- |
| [`mac/collector.py`](mac/collector.py) | The Mac | The LaunchAgent `com.streamwatch.collector` | Observes Music's log, playback, the output device and RateCue's snapshot, and writes `~/streamwatch/streamwatch.db`. Standard library only. It needs no model. |
| [`mac/readonly_gate.py`](mac/readonly_gate.py) | The Mac | `sshd`, as the forced command of the agent's key | Answers one request per connection: a read-only SQL query on a copy of what the agent may read, or one diagnostic from an allowlist. |
| [`mac/sensors`](mac/sensors), optional | The Mac | The LaunchAgent `com.streamwatch.sensors` | Reads a DAC's lights with a camera, which can be a phone on a USB cable, and its relay with a microphone, and adds rows to the collector's database. See [the DAC sensors](#the-dac-sensors). |
| [`llm-box/agent.py`](llm-box/agent.py) | The model host | The systemd unit `streamwatch-agent` | Runs the research loop against a model, and keeps its own `agent.db`, `report.md` and `proposals/`. |

In the temporary single-Mac arrangement the agent runs on the Mac as the LaunchAgent `com.streamwatch.agent` and still reaches the collector's data through the gate, over SSH to the same machine. See [OPERATIONS.md](OPERATIONS.md#temporary-agent-on-the-mac).

[RateCue](https://github.com/troylefevre65/RateCue) is observed, not driven. The collector reads the `menu-status.json` snapshot RateCue writes, and the gate can run a few of RateCue's read-only commands.

## The collector

The collector is six threads around one SQLite database.

| Loop | Every | Reads | Writes |
| --- | --- | --- | --- |
| `log_loop` | 3 s | `log show --last 8s --style ndjson` with the predicate below | `lifecycle_events`, `format_events`, `queue_predictions`, `raw_log` |
| `nowplaying_loop` | 2 s | Music, through `osascript`: state, name, artist, album, persistent ID, duration, position and class | `playback_events`, and the private prediction tables |
| `device_loop` | 10 s | `system_profiler SPAudioDataType -json` | `device_state` |
| `ratecue_loop` | 1 s | RateCue's `~/Library/Application Support/RateCue/menu-status.json` | `ratecue_status`, one row per change |
| `masters_loop` | 60 s, when RateCue has given a master since | The database, through a connection of its own that only reads | [`~/streamwatch/masters.html`](#the-weeks-masters) |
| `prune_loop` | 6 h | Nothing | Deletes `raw_log` rows older than 30 days |

The intervals, the lookback, the retention and the paths can be changed with `STREAMWATCH_*` environment variables; the names are at the top of the file.

**Overlapping polls, not a stream.** Each log poll reads the last 8 seconds, and a record already seen, by timestamp and message, is skipped. That costs a few seconds of latency and avoids the sustained load of a continuous `log stream`, which suits a collector that only has to be complete. RateCue makes the opposite choice, because it has to be prompt.

**The predicate** is wider than RateCue's, so that the methods can be compared and a change in Music's logging can be investigated afterwards:

```
process == "Music" AND (
    eventMessage CONTAINS "fpfs_StartTrackPlaying" OR
    eventMessage CONTAINS "fpfs_ReportAudioPlaybackThroughFigLog" OR
    eventMessage CONTAINS "audioCapabilities" OR
    eventMessage CONTAINS "asbd" OR
    eventMessage CONTAINS "sdBit" OR
    eventMessage CONTAINS "ACAppleLosslessDecoder" OR
    eventMessage CONTAINS "Creating AudioQueue" OR
    eventMessage CONTAINS "AudioGroup audio-" OR
    eventMessage CONTAINS "Rendition")
```

A matching message is kept in `raw_log` only when it also matches a keep-list of audio-format terms. It is cut to 4,000 characters and its title is redacted first.

**The RateCue snapshot.** The file is read only when its modification time changes, and a file larger than 64 KiB is ignored. A row is written when a field the collector reads, other than the snapshot's own timestamp, differs from the last row. A change only in a field it does not read, such as the device's rate or the next track's format, writes no row. When the file is more than five seconds old, one row with the publication status `stale` marks RateCue as not running.

**Titles.** Music logs a track's title inside its `mediaFormatinfo` record. macOS writes `<private>` there unless a log-privacy profile is installed. It is the only track metadata in the records StreamWatch reads, and the collector replaces it with `<title>` before storing the line.

## The collector database

`~/streamwatch/streamwatch.db` is SQLite. Timestamps are Unix seconds.

| Table | One row per | Private |
| --- | --- | --- |
| `raw_log` | Matching Music log message, kept 30 days | No |
| `lifecycle_events` | Decoder lifecycle record: `start`, `render` or `report`, with the lifecycle tag and, for a report, the rate and depth | No |
| `format_events` | Parsed format line, including the `audioCapabilities` lines LosslessSwitcher's method uses | No |
| `queue_predictions` | Notice from Music about a queue item before it played: `queued` or `prebuffered` | No |
| `playback_events` | Observed playback change | `name`, `artist`, `album`, `persistent_id` |
| `ratecue_status` | Change in what RateCue displayed | `raw_json` |
| `device_state` | State of the default output device, from when it was first seen so (`ts`) to when last (`seen_until`) | `name`, `raw_json` |
| `track_format_cache`, `track_transitions`, `prediction_events` | Private prediction state, keyed by persistent ID | The whole table |
| `dac_checks` | Change of the DAC's rate that the [optional sensors](#the-dac-sensors) watched | No |
| `collector_health` | Message from the collector, or from the sensors, about itself | No |

| View | What it gives |
| --- | --- |
| `track_formats` | One row per play, with the three methods side by side. It is the agent's main source. |
| `track_masters` | One row per play whose master RateCue knew: [how it was mastered](#the-weeks-masters), and what Music did to its level. |
| `prediction_metrics` | Daily aggregates of the private prediction tables. It is the only way their contents cross the gate. |
| `queue_prediction_metrics` | Per day and stage, how often Music's own notice about the next item matched its first decoder report. |

"Private" means the SSH gate refuses to return it. The operator, reading the database on the Mac, can see everything.

## The three-way comparison

For each track start, the `track_formats` view on the Mac puts three answers side by side:

| Columns | Method | Source |
|---|---|---|
| `decoder_*` | **RateCue's method.** Music logs `fpfs_StartTrackPlaying` with a per-play lifecycle tag (`<0x…\|I/NDR.01>`) when it starts buffering an item, then `fpfs_ReportAudioPlaybackThroughFigLog … [SampleRate 96000] [BitDepth 24]` for the same lifecycle when the item starts to render. The collector picks the report logged nearest the estimated playback start (observed time − player position), from 3 s before to 8 s after it. Buffering can begin minutes before the boundary, so the lifecycle's start time (`decoder_start_offset_s`, typically −10 to −25 s on a natural track change) does not place the track. A report with a rate and no depth is a lossy rendition. `decoder_competing` counts start/render lifecycles within 3 s of the selected lifecycle's start, including ones that never produced a report. | `lifecycle_events` |
| `ls_*` | **LosslessSwitcher's method.** The nearest Music `audioCapabilities` lines (`asbdSampleRate`, `sdBitDepth`) within ±20 s. | `format_events` |
| `ratecue_*` | **What RateCue displayed**, read from the last `menu-status.json` snapshot taken while the track was current: title, publication status, posterior, log-evidence status, detection time. | `ratecue_status` |

A track runs from its estimated start to the next track's. The collector notices a track change up to a poll late, so its own observation time is not the boundary: scoring by it credits the next track's first, still-unknown RateCue snapshot to the track that just ended. An earlier version of the view did that, and reported 194 of 427 plays as `ratecue_unknown` and 6 as `MISMATCH` over two days in which RateCue had never published a wrong lossless depth and had ended 139 of 399 plays without one. Two kinds of row are not plays of their own and are left out: Music showing the previous track with the new position for a moment at a boundary, and one play recorded twice.

What RateCue displays in a play's last three seconds is left out. Music opens the next track up to 1.5 s before this one ends, RateCue goes with it, and its snapshot's time is in whole seconds.

`device_sample_rate_hz` is what the output device was set to while the play was on. RateCue and programs like it switch the device as a track begins, so a look at that moment can still find what the former track was given. The view takes the last state seen up to 15 s after the start, and only if it was seen 3 s after the start or later. `device_sample_age_s` is 0 where it was seen so before the start and after it. The collector looks every 10 s and moves `seen_until` on while nothing changes. After 30 s without a look the same state is a new row, so a collector that did not run leaves no device behind for the plays it missed. A row from before `seen_until` was kept says only when a state began, and counts for 30 s.

`stream_sample_rate_hz` and `stream_bit_depth` are the decoder report's, and those of the best other log source for a play without one. A report without a depth leaves the depth empty: a depth logged nearby is another stream's.

Two pairs of columns classify every play as `match`, `MISMATCH`, not known (`ratecue_unknown`, `ls_no_depth`, `ls_no_rate`), `ratecue_late`, `no_ratecue`/`ls_none` or `no_decoder`:

| Compared | RateCue | LosslessSwitcher's method |
|---|---|---|
| The bit depth alone | `ratecue_vs_decoder` | `ls_vs_decoder` |
| The sample rate alone | `ratecue_rate_vs_decoder` | `ls_rate_vs_decoder` |

`ratecue_late` is a play that RateCue spoke of in its last three seconds alone, which do not count. It is mostly one that was skipped within seconds, and it is kept apart from `no_ratecue`, where RateCue said nothing of it or had stopped.

For a lossy rendition, displaying no depth is a `match` and displaying one is a `MISMATCH`. The agent keeps a running scorecard of these classes. Each depth or rate that RateCue has otherwise than the decoder, each unknown depth that had decoder evidence, and each missing decoder report becomes a research lead. The lead names the playback, the lifecycle, the timing and the code file to examine.

**A `MISMATCH` says that the two differ, and not which of them is right.** The view picks one report for a play, the one nearest its start, and Music writes more than one for some plays. It changes a track's rendition while the track plays. It also opens the former track's stream again as that one ends, and that report can be the nearest. So `ratecue_format_reported` is 1 where Music reported what RateCue displayed for some stream from 3 s before the play to its end, and 0 where it did so for none. The lead says which it was. On one Mac with 2,132 plays from Nov 27 to Dec 28, 2026, the two differed in depth or rate for 47 of the 1,983 that have both. For 33 of those Music had reported RateCue's format too.

**The decoder report is Music's own statement, not independent ground truth.** The README's [caveats](README.md#caveats) apply to every number that comes out of this view.

## The week's masters

RateCue reads in Music's log how loud a track was mastered, and gives it in its snapshot since 0.11.4. [RateCue's guide](https://github.com/troylefevre65/RateCue/blob/main/DEVELOPER-ENGINEER.md#how-a-track-was-mastered) says where the numbers come from and why its lines are where they are. The collector stores five more fields of the snapshot for it, and a change of one of them alone is a new row:

| Column of `ratecue_status` | In the snapshot | What it is |
| --- | --- | --- |
| `master_loudness` | `masterLoudness` | How loud the whole track is, in LUFS |
| `master_loudest_passage` | `masterLoudestPassage` | How loud its loudest three seconds are, in LUFS |
| `master_true_peak` | `masterTruePeak` | Its highest peak, in dB from full scale |
| `sound_check_level` | `soundCheckLevel` | What Music does to the track's level by itself, in percent |
| `bits_kept` | `bitsKept` | How many of the track's own bits reach the device then, all of them included. It is RateCue's arithmetic, one bit for every 6 dB down, and no measurement. Empty where RateCue does not know: for a lossy track, with Music's volume below 100%, or with the device at another format than the track. |

**`track_masters`** has one row for each play whose master RateCue knew at its end. The level and the bits are those it gave longest beside that master, and not the last: Music sets the level of a station's next track a second or two before that one begins, and RateCue gives it from then on, beside the master of the track that is ending. A pause has none of these numbers and takes nothing away. `kind` goes by RateCue's lines: `loudness_war` from −9 LUFS on, `dynamic` with the highest peak 14 dB or more above the loudness of the whole and 8 dB or more above that of the loudest passage, both to a tenth, and `other`. The view names no track, so the agent can use it.

**The page,** `masters.html`, is made from the plays of the last seven days ([`mac/masters.py`](mac/masters.py)). It has the 25 loudest masters of the loudness war and the 25 dynamic ones with the most room above their average. A track that played more than once is there once, with the play that Music turned down most. The page takes the names from `playback_events`, so it is written for its owner alone to read (mode 600), and the gate serves no file. It is written anew within a minute of the next master that RateCue gives, and stands as it is while there is none.

Neither gets in the way of the collector. On a copy of a month's database, with 2,021 starts and made-up masters, the page's plays took 0.01 seconds to read and the whole view 0.02.

**Seen on one Mac** with macOS 27.3.1 and Music 1.7.3, since RateCue 0.11.4, the first that gives the numbers, was installed there at 8:59 PM on Dec 27, 2026. The page came a minute and a half later. In the 80 minutes to 10:19 PM there were 36 plays, all but one of them a station's, four of the loudness war and eight dynamic. The masters were those of Music's log, and so were the levels of the longest part, but for the track in which 0.11.4 was installed: of that one it knew the master from then on alone. By the last that RateCue gave, eight of the 36 had the level of the track after them, and so it was on the page of 0.5.0. **Not seen yet:** a whole week of it.

## Next-track prediction metrics

The collector also learns private local playback transitions and a format cache from
already-resolved tracks. It brings the cache up to date at every track start, with the
database locked, so it asks for the last starts alone (`TRACK_FORMATS` with a bound) and
not the `track_formats` view, which has them all. While the database is locked nothing
is stored, and the log is read only 8 seconds back: whatever holds the lock for longer
than that loses records. When enough history exists, it predicts one and two track
starts ahead and records queue sequence confidence, predicted rate and depth, the
resolved outcome, and the actual format from `track_formats`.

Music also announces formats itself, and the collector scores those announcements without any track
identity. About a second into a track Music logs the highest eligible lossless variant of the next queue
item (`queued`); when it starts buffering the item, typically 11–24 seconds before a natural track change,
it logs the variant it chose (`prebuffered`). `queue_prediction_metrics` compares each with the item's first
decoder report, per day and stage: hits, misses, items that played lossy, and how long before the report
the notice was logged. Over the first two days of this deployment the chosen variant matched for all 321
items that reported; the queued variant was wrong for 2 of 386. On a database that predates the table, the
collector scores the lines already in `raw_log` once at startup.

The deterministic engine is best-effort measurement only. Music does not expose
an authoritative "Up Next" format API, so the collector cannot claim it knows a
queued rendition in advance. Persistent IDs remain only in the local collector
database. The agent receives daily aggregate `prediction_metrics`, without
playback IDs, exact times or individual queue entries. A hit is historical
evidence, never permission to change audio hardware.

## The DAC sensors

Core Audio's nominal rate is what the Mac has set. Many DACs show with a light of their own which rate they have locked to, and click a relay when it changes. [`mac/sensors`](mac/sensors) reads both, with a camera pointed at the lights and a microphone near the relay, and holds each change of rate against them. A row says what rate the DAC locked to. It says nothing of the source's format, the bit depth or the samples.

**What has been tried.** The rule, the reading of a picture and of a sound, the installer and the writing of a row are tested with made-up input. **One real DAC has been watched,** on Dec 30, 2026, with macOS 27.3.1: a Schiit Yggdrasil behind a Schiit Eitr 2, through an old Android phone on a USB cable. In 14 minutes its rate changed 14 times while the phone's pictures came, between 44.1, 48, 96 and 192 kHz, and each time the lights came to the rate Core Audio had, 1.0 to 1.7 seconds after the change. The program was run by hand, with a limit of two seconds, which is three now. It used about 5% of one processor core. **Not tried:** 88.2 and 176.4 kHz, a camera that macOS lists, the microphone, macOS's two permissions, and the LaunchAgent over days.

**Why it is a program of its own.** macOS grants the camera and the microphone to a program that says why it wants them. The Python that runs the collector says nothing of the kind. [`mac/install-sensors.sh`](mac/install-sensors.sh) builds `StreamWatchSensors.app` on the Mac with `swiftc`, which comes with the same Apple tools as `/usr/bin/python3`, signs it ad hoc, and runs it as the LaunchAgent `com.streamwatch.sensors`. It needs macOS 15 or later, as RateCue does.

**What it does.** Once a second it looks for the DAC its profile names and asks Core Audio whether anything plays through it. While something does, and for 10 seconds after, the camera and the microphone are on. Core Audio tells it when the DAC's rate changes, whoever changed it, and each change is one row in `dac_checks`. It reads Core Audio and sets nothing there.

| `outcome` | What was seen |
| --- | --- |
| `dac_rate_confirmed` | Within three seconds of the change the lights came to the new rate. |
| `transition_verified` | The same, and the relay clicked with the change. |
| `failed` | The lights ended on another rate, given in `light_rate_hz`. |
| `incomplete` | The lights gave no reading that counts. |
| `superseded` | The rate changed again before the lights had shown this one. |

`light_delay_s` is how long after the change the lights first showed the rate they ended on, a phone's way of about a picture or two included, and `click_offset_s` where the click lay, negative when it came first.

- **A light counts** when the lock light, if the profile has one, and one rate's lights reach `minimumBrightness`, that rate is brighter than every other by `minimumMargin`, and this has held for 0.16 seconds over pictures no more than 0.25 seconds apart. The light's `confidence` in the profile has to be above 0.95.
- **A click** is a stretch of sound whose peak reaches `minimumPeak` and is `minimumCrestFactor` times its mean level (RMS) or more. It belongs to a change when it lies within `maximumLatency` seconds of it, on either side.

**The rule is not quite RateCue's.** RateCue began a check when it had read back a rate it had written itself, asked for a track change as well, and counted a click from the start of its write. StreamWatch sees every change of rate but no write, so it begins at the moment Core Audio reports the change and takes a click from either side of it. RateCue also failed a check on any one reading of another rate. A DAC can go on showing the old rate until it has locked again, so here the rate the lights end on decides.

**The profile** is one JSON file for one DAC. The installer copies it to `~/streamwatch/sensors.json`.

```json
{
  "deviceUID": "<the DAC's identifier>",
  "camera": {
    "deviceID": "<the camera's identifier>",
    "lock": {"x": 0.10, "y": 0.40, "width": 0.05, "height": 0.05},
    "minimumBrightness": 0.5,
    "minimumMargin": 0.2,
    "indicators": [
      {"rate": 44100, "confidence": 0.98, "region": {"x": 0.30, "y": 0.40, "width": 0.05, "height": 0.05}},
      {"rate": 96000, "confidence": 0.98, "region": {"x": 0.50, "y": 0.40, "width": 0.05, "height": 0.05}}
    ]
  },
  "microphone": {
    "deviceID": "<the microphone's identifier>",
    "minimumPeak": 0.2,
    "minimumCrestFactor": 6,
    "maximumLatency": 0.5
  }
}
```

The numbers here only show the form. `mac/install-sensors.sh devices` lists the identifiers. `deviceUID` is the output device as Core Audio knows it: where a converter sits between the Mac and the DAC, that is the converter, and the lights and the relay are still the DAC's. A region is given in fractions of the camera's picture, which is 640 by 480 where the camera allows it, from the top left. Two to sixteen rates can be named. `confidence` is the share of trials, kept apart from the ones used to find the numbers, in which that light was read right. The camera or the microphone can be left out. Without the camera no rate is confirmed, because a click says that something changed and not what. There is no tool yet that finds these numbers.

**The next two are in `main` and not in 0.6.1.**

**A DAC that shows a rate by several lights together** has `regions`, a list of up to four, in place of `region`. The Yggdrasil has one light for 44.1 or 48 and one for the multiple, so 192 kHz is the lights "48" and "x4". The level of a rate is that of its darkest light. `lock` can be left out for a DAC without such a light. Make a region as large as a lit light looks. In a small one a dark light beside a lit one was nearly as bright, by the glow; over the whole light it was 0.6 to 0.9.

**A phone as the camera** has `phone` in place of `deviceID`:

```json
"phone": {"adb": "/path/to/platform-tools/adb", "port": 8080, "path": "/stream"}
```

- The phone needs USB debugging, and an app that serves its pictures as MJPEG, with a length for each picture. `port` and `path` are the app's. Only one phone can be on USB.
- The pictures come over the cable, by `adb forward`, to a port that only this Mac reaches. The app may still serve them to the home network, and its sound with them: that is the app's to set.
- `streamwatch-sensors look <profile>`, from a build by hand (`swiftc mac/sensors/*.swift -o streamwatch-sensors`), prints for ten seconds how bright each light is and which rate is read. It records nothing.
- When no picture comes for five seconds the sensors say so, and try again after a minute.
- **Seen** with LensCast 0.2.3 on Android 6: 10.9 pictures a second of 960 by 720, the longest gap 0.14 seconds. That app ends by itself every 15 minutes there, because it calls something that Android has only since version 8. The phone also used a little more power than the Mac's USB port gave it.

## The SSH gate

The agent's key is installed in `authorized_keys` as `command="…readonly_gate.py",restrict`. Whatever the client asks for, `sshd` runs the gate, and `restrict` turns off forwarding and terminal allocation. Installing the same key again replaces an older, unrestricted entry for it ([`mac/authorize-key.sh`](mac/authorize-key.sh)).

**Protocol.** The request is one base64-encoded JSON object, passed as the SSH command. The answer is one line of JSON.

```sh
ssh -i <key> <mac-user>@<mac-host> "$(echo '{"op":"ping"}' | base64)"
ssh -i <key> <mac-user>@<mac-host> "$(echo '{"op":"sql","query":"SELECT COUNT(*) FROM track_formats"}' | base64)"
ssh -i <key> <mac-user>@<mac-host> "$(echo '{"op":"cmd","argv":["sw_vers"]}' | base64)"
```

**`sql`** accepts a single `SELECT` or `WITH` statement with no semicolon inside it. The question is not asked of the collector's database. The gate makes a copy in memory for each question, and asks it of that:

- **What the copy has.** The tables and columns that `PERMITTED` in the gate lists, and the rows that the four views give at that moment, as tables of the same names. They are the tables and columns that the agent's own description of the database names, and a test holds the two together. A title, an artist, an album, a persistent ID, a snapshot's raw JSON, a device's name and the predictor's three tables (`prediction_events`, `track_format_cache`, `track_transitions`) are not in it.
- **Its rows.** Every permitted table is there, and those that the question names have their rows, as the database has them at that moment. In every text the title of Music's `mediaFormatinfo` record is replaced, a file's address is left out, and the path of a home folder is shortened to `~` or `/Users/<user>`.
- **The database itself** is attached for the copying alone, read-only, and detached before the question is compiled. The gate goes on only if one database is left then, in memory, with no file behind it.
- **What a question may do** on the copy: select, read the copy's tables and `sqlite_master`, call functions and use a recursive table expression. Everything else is refused, whatever it is called: a pragma, also one written as a table, any other virtual table, a write, a transaction, another database, and the functions `load_extension`, `readfile` and `writefile`.

A question is stopped after 20 seconds, the copying included, and returns at most 200 rows. Where the database cannot be read, the answer says that and not SQLite's own words, which name the file's place.

What a copy costs grows with the tables that a question names. **Seen** on one Mac with macOS 27.3.1, Python 3.9.6 and SQLite 3.54.0, on Dec 29, 2026, with a database of 82 MB: the agent's own page of 50 plays took 0.3 s, a question that names every table 1.0 s, and the gate's process used 116 MB at the most.

**`cmd`** runs one of these and nothing else, with a 90-second timeout and output cut to 20,000 characters:

| Command | Accepted form |
| --- | --- |
| `log` | `log show` only, with `--predicate 'process == "Music"'` exactly, and either `--last` of at most 3 hours or `--start` and `--end` at most 3 hours apart. No archive and no file, and no option joined to its value with `=`. |
| `system_profiler` | `SPAudioDataType -json` only. Five fields of the report are returned: whether a device is the default output, its output channels, sample rate, transport and type. |
| `sw_vers` | No arguments. |
| `pmset` | `-g` forms only. |
| `ratecue` | `--version`, `version`, `--help`, `menu-status`, `log-format`, `decoder-status` and `first-track-trace export`. |

The gate cannot give a shell, write a file, read an arbitrary preference domain, change a RateCue setting or control Music. The [security model](SECURITY.md) says what that does and does not protect against: the gate and the collector run as the same user.

## The agent

### How the agent runs

1. **Sync.** It refreshes the git mirrors (at most hourly) and notes new RateCue commits.
2. **Observe.** It pulls new rows from `track_formats`, 50 at a time and 200 in a cycle at most, since the gate refuses an answer of more than 40,000 characters. A page that is refused is asked for again at half its length. A track that may still be playing waits for a later cycle. The agent then updates the scorecard, and flags `RC_MISMATCH`, `RC_UNKNOWN` and `LS_MISMATCH` by the bit depth, `RC_RATE_MISMATCH` and `LS_RATE_MISMATCH` by the sample rate, `AMBIGUOUS` (competing lifecycles), `no_format` and `resampled?` (stream rate differs from device rate). Flagged plays and new format/device combinations become leads automatically, except where only LosslessSwitcher's method has another rate. It also counts the outcomes in `dac_checks`, where there are any, and opens one lead for each pair of rates the DAC's lights and Core Audio disagreed on.
3. **Investigate.** It picks the highest-priority open lead. The LLM gets a brief: scorecard, new observations, existing proposals, findings so far, searches already run, recently closed leads, and the focus lead. It then works with its tools for up to `MAX_STEPS` steps, recording findings, drafting proposals and spawning follow-up leads.
4. **Close.** It marks the lead `done` or `dead_end`. A lead still open after 4 attempts is closed automatically.
5. **Exhaustion.** When no leads remain, it brainstorms new avenues. After 3 brainstorms that produce nothing new, it idles: it keeps watching for new observations and brainstorms again once a day.
6. **A model that does not answer.** The agent tries a request five times over about a quarter of an hour, then gives the cycle up and starts another. A lead counts as attempted only once the model has answered. After `LLM_SILENCE_LIMIT` without any answer (4 hours by default) the agent stops itself, and it stays stopped. On a Mac it unloads its LaunchAgent, because launchd would start it again. On a dedicated box its exit status tells systemd not to. Only requests count: an agent that idles asks the model nothing, and is not stopped for that.

A new `agent.db` starts with 10 seed leads, written as questions to verify:
- how well the next-track format predictor does, from `prediction_metrics`, which is also added again at every start;
- decoder lifecycle coverage and timing on this Mac;
- the cause in RateCue's code of RateCue/decoder disagreements;
- the open questions in RateCue's `MCP-PLAN.md` (the 9.5 s report delay, the 106 s gap, the unattributed-previous-track hazard);
- LosslessSwitcher's method and its GitHub issues;
- other projects that parse these logs;
- device rate switching and resampling;
- AAC, Atmos and Hi-Res cases;
- physical device format;
- long-session anomalies.

An existing `agent.db` keeps its leads. Delete it, or add leads by hand, to switch to the RateCue focus.

### Inside one cycle

- **The conversation is rebuilt every cycle** from the agent's database: the system prompt, then a brief with the scorecard, new observations, existing proposals, findings so far, searches already run, recently closed leads and the focus lead. Nothing is carried over in the model's context, which is why the agent can run for weeks.
- **Steps.** The model gets up to `MAX_STEPS` tool steps (12 by default). Then the research tools are withdrawn for two wrap-up steps, in which it can only record findings, add or update leads, add a proposal and finish.
- **Context budget.** Before each model call, a tool result the model has already acted on, which is one from before its last turn, is cut when it is longer than 2,000 characters, and while the conversation is over `CONTEXT_CHAR_BUDGET` (32,000 characters by default) the oldest exchanges are dropped.
- **Stalls.** A reply with no tool call gets one reminder, and a second one ends the cycle. A reply that hits the output limit before any tool call is asked for a shorter turn. `<think>` blocks are removed from replies.
- **Bookkeeping.** Each cycle is recorded with its steps, tool calls, repeated tool calls and whether the model finished on its own. A lead still open after `MAX_LEAD_ATTEMPTS` (4) is closed as a dead end.

### Tools

The model has 14 tools.

| Group | Tools |
| --- | --- |
| The Mac, through the gate | `query_playback_db`, `run_mac_command` |
| The web | `ddg_search`, `fetch_url` |
| GitHub and local git mirrors | `github_search`, `github_read`, `repo_grep`, `repo_history` |
| Its own knowledge base | `add_finding`, `search_findings`, `add_lead`, `update_lead`, `add_proposal`, `finish_cycle` |

| Tool | What it does | Limits |
|---|---|---|
| `repo_grep` | `git grep -E` across local mirrors of `WATCH_REPOS` (default: RateCue and LosslessSwitcher) | none (local) |
| `repo_history` | `git log` filtered by message (`grep`), code change (`pickaxe`, i.e. `-S`) or path; `show` a commit | none (local) |
| `github_read` | A file or directory from any public repo (the local mirror for watched repos), or an issue/PR with its comments | 60 requests/h without a token, 5000 with one |
| `github_search` | GitHub search: `code`, `repositories`, `issues`, `commits`, with qualifiers such as `repo:` and `language:swift` | Code search **requires a token**; about 10 requests/min. The agent waits `GITHUB_MIN_INTERVAL` seconds between calls and backs off on rate limits |

The mirrors live in `/opt/streamwatch/repos` and are refreshed hourly. When RateCue gets new commits, the agent lists them in its brief and opens a lead to check whether they change the observed behaviour. Public searches use pseudonymous `playback_id` values; track names, artists, albums, persistent IDs and device names are not in the copy that SQL questions are asked of.

### The agent's database

`agent.db` is SQLite and belongs to the agent alone: `findings`, `leads`, `searches` and `pages` (caches of what it has already looked up), `given_urls` (the addresses that results gave, which `fetch_url` takes), `observations` (one row per play it has pulled, with its flags), `prediction_daily_observations`, `cycles`, `proposals` and a small key-value table. `report.md` and the files in `proposals/` are written from it.

## What is kept from leaving

Private data is stopped at each hop, on the assumption that the hop before may be older or misconfigured.

- **At the collector.** Titles are redacted before a log line is stored.
- **At the gate.** A SQL question is asked of a copy that has no track name, artist, album, persistent ID, device name or raw snapshot in it, and in which titles are replaced once more. A command's output has them replaced as well.
- **At the agent, before the model.** Titles are redacted a third time. When the model endpoint is not local, a `log show` result is also reduced to the `com.apple.coremedia`, `com.apple.coreaudio` and `com.apple.audio` subsystems, and URL query strings in it are replaced. Music logs store, account and network activity too, and on a Mac with a log-privacy profile those lines hold account identifiers and addresses. An endpoint counts as local when it is a loopback, private, link-local or carrier-grade NAT address, `localhost`, a `.local` name or a bare host name. `LOG_SCOPE=all` or `LOG_SCOPE=playback` overrides the choice.
- **Search queries.** A DuckDuckGo or GitHub search is refused if the query contains a local file URL, a path under `/Users` or `/home`, a UUID-like identifier, an IP address or an email address.
- **Fetches.** `fetch_url` takes an address only as a result gave it: a search result, a page or a file read before, with the same path and the same query. The model writes the address, and all of an address goes to its server, so one that the model put together is refused. The request is made to the address as the result gave it: capitals in a host's name, a port that need not be said and a fragment are the model's own and do not go out. What repeats the model's own words gives no address: an error that names what was asked for, a row of the database, a command's output, a finding, a folder's listing. `github_read` refuses a path with `.` or `..` in it. A page read before is read again from the agent's own database. Only public `http` and `https` URLs are fetched. The host name is resolved first, and the fetch is refused if any address is private, loopback, link-local, reserved or multicast. The connection is then made to the resolved address, so a second DNS answer cannot redirect it. No proxy is used. A redirect is not followed automatically: each hop is checked the same way, up to five. A page is limited to 3 MB.
- **Credentials.** A model key lives only in the agent's environment. With `LLM_AUTH=anthropic-login` the agent asks the Anthropic CLI for a short-lived token instead, and nothing secret is written to the environment file. It sends that token to `https://api.anthropic.com` alone, and with any other `LLM_BASE_URL` it stops as it starts, before it asks for one.

A fetched page is evidence, not instruction: the agent's system prompt tells the model to treat it that way, and nothing a page says can widen what the gate allows.

## Tests and checks

The checks need Python 3.9 or later: no Music subscription, model server, SSH access or audio hardware. The sensors' tests also need a Swift compiler, and are skipped without one.

```sh
python3 -m compileall -q llm-box mac tests
for script in llm-box/*.sh mac/*.sh; do bash -n "$script"; done
python3 -m unittest discover -s tests -v
```

[`tests/test_streamwatch.py`](tests/test_streamwatch.py) covers repeated-track detection, report association, competing lifecycle starts, stale device state, the copy that SQL questions are asked of, the agent-readable `track_formats` view, the addresses that `fetch_url` takes, the login's one address, the log and CLI allowlists, the start of RateCue by its real path, forced-key replacement, both installers on the Mac with a stand-in for `launchctl`, redirect checks, external-query redaction and transcript trimming. The agent's tests stub the `openai` package when it is not installed.

[`tests/SensorRuleTests.swift`](tests/SensorRuleTests.swift) tests the sensors' rule with made-up pictures, sounds and readings, on macOS and on Ubuntu. On a Mac the suite also builds the sensors with their installer in a temporary home folder, with a stand-in for `launchctl` and a profile for a DAC that does not exist, so macOS is not asked for the camera or the microphone.

The [workflow](.github/workflows/check.yml) runs the same three commands on every push and pull request, on Ubuntu with Python 3.9 and with 3.11, after installing the pinned dependencies in [`llm-box/requirements.txt`](llm-box/requirements.txt).

When you change a parser pattern, use a captured log line as the fixture. A new table, view or column needs a gate test, as [CONTRIBUTING](CONTRIBUTING.md#boundaries-that-changes-must-keep) says.

## Related documents

- [Charter](CHARTER.md): the mission, the allowed authority and the evidence doctrine.
- [Security model](SECURITY.md): trust boundaries, same-user limits, hosted models and private data.
- [Operations](OPERATIONS.md): smoke tests, service commands, upgrades and troubleshooting.
- [Model selection](MODEL-SELECTION.md): choosing and switching an OpenAI-compatible model host.
- [Contributing](CONTRIBUTING.md): the workflow and the boundaries a change must keep.
- [RateCue for developers and engineers](https://github.com/troylefevre65/RateCue/blob/main/DEVELOPER-ENGINEER.md): the app StreamWatch observes, and how it detects and confirms a format.
