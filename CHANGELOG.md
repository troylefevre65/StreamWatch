# Changelog

Notable changes to StreamWatch. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- **The DAC sensors read a rate that is shown by several lights together,** as a Schiit Yggdrasil does, and need no lock light where the DAC has none.
- **An Android phone on a USB cable can be the camera.** `streamwatch-sensors look <profile>` shows what it sees of the lights. **Seen** on Dec 30, 2026 with macOS 27.3.1 and one DAC: 14 changes of rate between 44.1, 48, 96 and 192 kHz, each confirmed by the lights.

### Changed

- The lights have three seconds to come to a new rate, where they had two. They took up to 1.7.

## [0.6.1] - 2026-12-29

What the agent's model can reach is narrower, in three places. On the Mac, run `mac/install.sh` again: the gate that answers the agent is a file in `~/streamwatch`, and it is the installer that puts the new one there. Then restart the agent.

The 121 tests pass, with Python 3.9. One Mac with macOS 27.3.1 has asked the new gate its usual questions of its own database on Dec 29, 2026. **It has not been in use with an agent yet.**

### Security

- **The agent's SQL questions are asked of a copy.** The gate asked them of the collector's database, and held private things back by rules on what a question read. Some forms of question got around those rules, so update. The gate now makes a copy in memory for each question, with the tables and columns that it lists as permitted and nothing else, and asks the question of that. A track's title, artist, album and persistent ID, a snapshot's raw JSON, a device's name and the predictor's three tables are not in the copy. Its texts have the title in Music's log record replaced, as before, and now at the making of the copy, so that no part of a record comes out. A file's address is left out of them, and the path of a home folder, which has an account's name in it, is shortened. The views are plain tables in the copy, and `sqlite_master` lists what there is. A pragma, another virtual table, a write and another database are refused.
- **`fetch_url` takes an address only as a result gave it:** a search result, a page or a file read before, with the same path and the same query. The model writes the address, and all of an address goes to its server. One that the model put together is refused, and the request is made to the address as the result gave it. What repeats the model's own words gives no address: an error, a row of the database, a command's output, a folder's listing. An agent's database from before has no addresses yet: a search in it gives them again as it is read, and a page in it is read from there.
- **The Anthropic login signs for `https://api.anthropic.com` alone.** With `LLM_AUTH=anthropic-login` and any other `LLM_BASE_URL` the agent stops as it starts, before it asks the Anthropic CLI for a token. RateCue has saved the login for that address alone all along; the agent now holds to it by itself.

### Changed

- **What a question costs.** **Seen** on that Mac, with Python 3.9.6, SQLite 3.54.0 and a database of 82 MB: the agent's own page of 50 plays took 0.3 s where it took 0.6 s, a count of the log's lines 0.1 s where it took 0.02 s, a question that names every table 1.0 s where it took 0.6 s, and the gate's process used 116 MB at the most where it used 56 MB. The time and the memory grow with the tables that a question names.
- **Where the database cannot be read, the gate says that,** and not SQLite's own words, which name the file's place.
- **A page is fetched once.** Without the `trafilatura` package the agent fetched each page twice.
- **`github_read` refuses a path with `.` or `..` in it,** and lists a mirror's folder by the folder's own path.

## [0.6.0] - 2026-12-28

What StreamWatch says of a play is now of that play alone. A record of the track before it, or of the one after it, no longer gives a play its bit depth, its device, its level or RateCue's word. On the Mac, run `mac/install.sh` again: the collector adds what the database lacks when it starts. An agent needs the new `agent.py`, to read what it missed after a longer time away and to know of the new columns.

The 106 tests pass. One Mac with macOS 27.3.1 has had the new page of masters since 12:22 AM on Dec 28, 2026. **The rest has not been in use with a collector or an agent yet.** The numbers below are from that Mac's records, read by the old rules and by the new ones.

### Added

- **`track_formats` compares the sample rates too.** `ratecue_vs_decoder` and `ls_vs_decoder` go by the bit depth alone, and still do. So 44.1 kHz / 24-bit was a `match` for a track that Music's decoder reported at 96 kHz / 24-bit. `ratecue_rate_vs_decoder` and `ls_rate_vs_decoder` say it of the rate. The agent has both in its scorecard, and a rate that RateCue has otherwise than the decoder opens a lead as a depth does.
- **`ratecue_format_reported` says whether Music reported what RateCue displayed for some stream around the play.** The view picks one report for each play, and Music writes more than one for some: it changes a track's rendition while it plays, and opens the former track's stream again as that one ends. So a `MISMATCH` does not say who is right, and the agent's lead now says which of the two cases it is.
- **`ratecue_late` is a play that RateCue spoke of in its last three seconds alone,** where the word can be of the next track. It is mostly one that was skipped within seconds. It was counted as `no_ratecue`, as if RateCue had not been running.

### Fixed

- **An agent that was away reads what it missed.** It asked for up to 200 plays in one question, and the gate refuses an answer of more than 40,000 characters, which is some 80 plays. So after a longer time away it was refused in every cycle and took in nothing more. It now asks for 50 at a time, and for half of that where the gate still refuses.
- **A trial of another model leaves the drafts of the agent in use alone.** A trial works on a copy of the agent's database, and that names each draft's file. So a draft that the trial revised was written over the original, although the trial had a `PROPOSALS_DIR` of its own. An agent now writes into its own folder alone. QA's review found it, and it is not known to have happened.
- **`MAX_CYCLES` ends the agent.** On a Mac, launchd started it again after the last cycle, and on a dedicated box systemd did, for as many cycles more and without an end. Now the agent stops itself, as it does when its model is away, and stays stopped until somebody starts it. The cycles are counted in its database, so a restart on the way goes on with what is left.
- **A play has the rate of the output device while it played.** The collector writes a row when the device changes, and the view looked for one within half a minute of each start. So a device that stayed at one rate was not known for most plays, and a look just before a change gave a play the rate of the track before it. Now each row says until when its state was seen (`device_state.seen_until`), and the view takes the device as it was seen from three seconds after the start on. On one Mac, of 2,138 plays from Nov 27 to Dec 28, 2026, 321 had both a device and a decoder report by the old rule, and the two rates differed for 42. By the new one it is 481 and 17, with the same records, which have no `seen_until` yet. With that worked out from the changes for the last 217 plays, 212 have the device at the decoder's rate, and 35 had it by the old rule.
- **A lossy play is given no bit depth any more.** Music reports a lossy rendition with a rate and no depth, and `track_formats` put the depth of a record nearby in its place, which is another stream's. The next-track prediction took that depth for the track and was scored by it. On one Mac with 2,132 plays from Nov 27 to Dec 28, 2026, all 28 lossy ones had such a depth. A play without a decoder report keeps the best other source, as before.
- **RateCue is no longer held to what it said of the next track.** Music opens the next track up to 1.5 s before this one ends, and RateCue goes with it. The view took RateCue's last word until 1 s before the end, and now until 3 s before it. On the same Mac, RateCue and the decoder report differed in depth or rate for 66 plays by the old rule and for 47 by the new one, of 1,983 that have both. Music had reported RateCue's format too for 33 of the 47. Of the other 14, 12 were skipped within 16 seconds.
- **The page of the week's masters has the level that Music gave the track, and no longer now and then that of the next one.** Music sets the level of a station's next track a second or two before that one begins, and RateCue gives it from then on. The page took the last level RateCue had given, and the number of bits that goes with it. In the first evening with real numbers, that of Dec 27, 2026 on one Mac, that was wrong for 8 of 36 plays. A dynamic track that Music had left at 100% was on the page with 82% and 15.7 of 16 bits. Now the page has the level that RateCue gave for the longest part of the track. How the tracks were mastered was right, and so were the two lists. `track_masters`, which the agent reads, changes with it.

What is in the database stays as it is: the views read the same records by the new rules, and the page is right from the next master on.

## [0.5.0] - 2026-12-27

StreamWatch keeps how the tracks of the week were mastered, and no longer loses the reports of tracks that follow each other quickly. On the Mac, run `mac/install.sh` again: the collector is all that changes there. It adds what the database lacks when it starts. An agent needs the new `agent.py` to know of the new view.

### Added

- **A page of the week's masters,** `~/streamwatch/masters.html`: which tracks were mastered loudest, which have the most dynamics, what Music turned each of them to, and how many of its bits get through by RateCue's arithmetic. It is for the listener at the Mac and names the tracks. Only its owner can read it, and it is sent nowhere. The numbers come from RateCue, which gives them after 0.11.3. [How it is made](DEVELOPER-ENGINEER.md#the-weeks-masters).
- **The view `track_masters`** has the same numbers for each play, without a name, for the agent. `ratecue_status` has five new columns for it.

These had not been used with a real RateCue when 0.5.0 was released. The first that gives the numbers is 0.11.4, of the same day. Seen since, from 9:00 PM that evening on one Mac: the page, both of its lists, and masters that are those of Music's log.

### Fixed

- **A track that begins within half a minute of another no longer loses its decoder report.** At each track start the collector brought its cache of formats up to date from `track_formats`, and that view worked through every start in the database. On one Mac with 1,909 starts, a month of listening, that was 24 seconds of processor time at every start. The database was locked for as long, and the collector reads only the last 8 seconds of the log each time, so what Music logged meanwhile was never kept. A track that came and went in that time was not recorded as a play either. Of the tracks observed within 30 seconds of the one before, 2 of 89 had no decoder report in the first week and 32 of 60 from Dec 25 to 27, 2026. The cache is now brought up to date from the last starts alone, which took 0.02 seconds with the same database, and takes no longer as the database grows.
- **`track_formats` answers about 15 times faster.** Reading all 1,909 rows took 23 seconds of processor time, and 1.6 with the change, with every row the same. SQLite read each of the 49,000 decoder records for each start, where it now goes by the time of the record. The agent asks the view in every cycle, and the gate ends a query after 20 seconds.

Both were measured on a copy of that database, at the low priority the collector runs at. The Mac with that database has had this collector since 2:45 PM on Dec 27, 2026. Reports that were lost do not come back.

## [0.4.0] - 2026-12-25

The agent copes with a model that is away, and an update no longer leaves the collector stopped. The 67 tests pass, and one Mac with macOS 27.3.1 has had all of it in use since Dec 25, 2026: the agent since 11:44 AM, the installer and the gate since 1:22 PM. **Not seen: an agent that stopped itself after the full 4 hours, and a dedicated box with the new service file.** No camera, microphone or DAC has been used with the sensors yet.

On a dedicated box, run `provision.sh` again with this update: the service file has a new line, without which systemd starts an agent again that has stopped itself. On a Mac, run `mac/install.sh` again, which installs the new gate. An agent that runs on the Mac needs the new `agent.py` and a restart as well.

### Added

- **The agent stops itself when its model has answered nothing for 4 hours.** It writes the reason in its log and stays stopped until somebody starts it. Before, it ended after five tries and the service manager started it again, for as long as the model was away; one Mac's log has 348 such runs. `LLM_SILENCE_LIMIT` sets the time, and `0` keeps the agent trying. An agent that idles because its leads are used up asks the model nothing and is not stopped. [What to do then](OPERATIONS.md#the-agent-stopped-by-itself) is in OPERATIONS.md.
  - On a Mac the agent unloads its LaunchAgent, `com.streamwatch.agent`, as **Stop Agent** in RateCue's Developer Mode does. **Start Agent** there starts it again.
  - On a dedicated box it exits with status 69, and the service file tells systemd to leave it stopped then.

### Changed

- While the model is away the agent stays up and starts another cycle after five failed tries, where it used to end with a traceback and be started again.

### Fixed

- **A new connection to the model no longer waits 75 seconds on an address where nothing answers.** The name of the model's host can lead to several addresses, which are tried in turn, and the agent allowed each one as long as it allows an answer. macOS gives up after 75 seconds. Seen on Dec 25, 2026 with a Windows PC by its `.local` name, which gives an IPv6 address first, while the model server answers on IPv4: 2,979 of 17,552 answers over five days had taken 75 seconds or more. `LLM_CONNECT_TIMEOUT` now allows each address 2 seconds. On that Mac the time from the end of a cycle to the next one's first tool call went from 120 to 142 seconds down to 44 to 76: the agent finished 7 cycles in the 32 minutes before the change and 25 in the 69 minutes after it.
- **A lead is counted as attempted only once the model has answered.** A lead still open after `MAX_LEAD_ATTEMPTS` is closed as a dead end, and every run without a model counted as an attempt. On the same Mac four open leads had 16 attempts and not one cycle. Counts already in an agent database stay as they are.
- **An update no longer leaves the collector stopped.** launchd answers a stop while the old program is still ending, and refuses to start it again before it is gone. `mac/install.sh` did not wait for that. On Dec 25, 2026 an update to 0.3.0 ended with `Bootstrap failed: 5: Input/output error`, and nothing was recorded until the script was run again. It now waits until launchd has let go of the old collector, and so does `mac/install-sensors.sh` for the sensors. If macOS still does not start one, the script says that it is not running. The commands in MODEL-SELECTION.md that restart the agent wait as well.
- **The agent can ask for RateCue's version again.** `mac/install.sh` links the RateCue CLI to `~/streamwatch/ratecue`, and the gate started RateCue through that link. RateCue up to 0.10.0 does not find its own app then, so `--version` and `version` ended with `The app bundle is missing CFBundleName.` The other commands the gate lets through were answered. On one Mac the agent had asked for the version 11 times from Dec 6 to 16, 2026, and spent a whole cycle on the error. The gate now starts RateCue by its real path.
- For developers: the check of the shell scripts reads each of them. `bash -n` with several names reads only the first, so GitHub's check had never read the Mac's.

The last three were found or checked on a Mac with macOS 27.3.1. The two installers are tested with a stand-in for `launchctl` that lets a service go only after a moment. On Dec 25, 2026 `mac/install.sh` was run once over a collector at work. The old one was still there at the first look, the new one was started about 0.2 seconds later, and the next playback event was recorded 22 seconds after the last one before the run. Not seen: a collector that takes a second or longer to end, and the sensors' installer over sensors at work.

## [0.3.0] - 2026-12-25

For this release the tests were run, and RateCue 0.10.0, the first without a camera or microphone check of its own, was asked the commands the gate lets through: `--version`, `menu-status`, `log-format` and `decoder-status`. It answered each, with Music stopped. The collector and the agent were not run again for it. **No camera, microphone or DAC has been used with the new sensors.**

### Added

- **Optional DAC sensors.** A camera pointed at a DAC's lights, and a microphone near its relay, check each change of the DAC's rate against what the DAC itself showed. They came from RateCue, where no build could use them: RateCue shipped no DAC's profile, and still had to carry the camera and microphone entitlements ([RateCue #34](https://github.com/troylefevre65/RateCue/issues/34)). `mac/install-sensors.sh` builds the program on the Mac and installs it with a profile; a plain `mac/install.sh` never mentions a camera. Each change is one row in the new table `dac_checks`, which names no device. The agent counts the rows, and opens a lead when the lights contradict Core Audio. No picture and no sound is saved. The rule, the reading of a picture and of a sound, and the installer are tested with made-up input. No camera, microphone or DAC has been used with it.

### Changed

- The agent is told how RateCue now takes a decoder report: the lifecycle whose first report is within 3 seconds of the estimated track start, with depth withheld unless the nearest one beats a differing competitor by 0.75 seconds. It was told of a selector RateCue removed in its 0.2.0, with a 3-second margin between competitors and a ledger. The seed question and the lead opened for a mismatch name `Sources/RateCuePlatform/DecoderLifecycle.swift`, where that logic is, in place of `MusicLogEvidence.swift`, which holds the reader and its patterns.
- The agent is told that the gate lets `ratecue decoder-status` through, which it has since 0.2.0. The command was left out of what the model is offered.

### Fixed

- The documents say what the code does: the view takes the decoder report from 3 seconds before a track's start to 8 after, where the README had a window of 30 seconds either way; a new knowledge base has ten seed leads; only tool results the model has already acted on are shortened; a snapshot writes a row only when a field the collector reads has changed; `LLM_MODEL` has a default; the gate's list in the README has `version` and `--help`; and `RateCue developer model` has `check` and `edit`. The bug report's example names RateCue 0.10.0, whose download is signed and notarized.

## [0.2.1] - 2026-12-23

For this release the tests were run, and a build of RateCue made one change after 0.9.2 was asked the commands the gate lets through: `--version`, `menu-status`, `log-format` and `decoder-status`. It answered each, with Music stopped. The collector and the agent were not run again for it.

### Changed

- RateCue's source file for log evidence is named by its new path, `Sources/RateCuePlatform/MusicLogEvidence.swift`, in the agent's seed question, in the lead it opens for a mismatch, in the evaluation seed, in the collector's note on where its patterns come from, and in MODEL-SELECTION.md. RateCue renamed its folders ([RateCue #44](https://github.com/troylefevre65/RateCue/pull/44)). Leads already in an agent database keep the path they were written with.

### Fixed

- The model now reads a tool result whole. Every result over 2,000 characters was cut to 1,900 before the model saw it, the newest included, so a fetched page, a `git grep` or a query never arrived complete and the note saying how to read on was cut off with it. Results the model has already acted on are still shortened.
- A track that may still be playing is left for the next cycle. Its row was read once, as soon as it appeared, and never again, so the scorecard and the leads could record a track before its decoder report or RateCue's last display.
- The `gh issue create` command in a proposal draft carries the title as one quoted shell word. The model writes the title, and only double quotes were replaced, so a title holding `$(...)` would have run when the command was pasted.
- `fetch_url` refuses every address that is not a global one. Carrier-grade NAT addresses (100.64.0.0/10), where a tailnet's machines live, were fetched; an IPv4 address written as IPv6 is now judged as the IPv4 address.
- The gate refuses a `log show` option joined to its value, as in `--predicate=...`. Its checks look for an option and its value as two arguments and did not see that form.

## [0.2.0] - 2026-11-29

Works with RateCue 0.2.0 and earlier.

### Added

- **Hosted models.** The agent can run against a hosted OpenAI-compatible endpoint as well as a private one. When an endpoint rejects a request option it does not support (`max_tokens`, `temperature`, the chat-template option that turns thinking off), the agent drops or renames that option and retries at once. When an endpoint refuses the API key, the agent stops instead of retrying.
- `LLM_AUTH=anthropic-login`. The agent takes a short-lived token from the Anthropic CLI's login (`ant auth login`) and renews it as it expires, so no key is stored in its settings.
- When a provider reports that the account has no credit, the agent stops as it does for a refused key, instead of retrying.
- `LLM_TEMPERATURE`. Unset, the agent sends a temperature of 0.4 to a model on its machine or network and none to a hosted one, since current hosted models accept only their own default. `none` sends no temperature anywhere.
- Token use. Each cycle's log line carries the input and output tokens the endpoint reported, and the report states the total for its knowledge base. On a hosted model that is the bill.
- `model_smoke_test.py` asks a hosted endpoint the way it accepts: Anthropic's model list with its own key header, no temperature or chat-template option, and room for a model that thinks before it answers.
- `LOG_SCOPE`. With `playback`, a `log show` result reaches the model with only Music's playback and audio subsystems and without URL query strings. Unset, it is `playback` for an endpoint that is not on this machine or a private network, and `all` otherwise.
- Track titles are replaced in Music's `mediaFormatinfo` record: by the collector before it stores a log line, by the gate in every result, and by the agent in everything the Mac returns. macOS only writes the title there when a log-privacy profile is installed.
- `queue_prediction_metrics`: Music's own advance notice of a queue item's format, when it queues the item and when it starts buffering it, scored against the item's first decoder report. A database that predates the table is scored once from the log lines it already holds.
- The gate allows RateCue's read-only `decoder-status` command.
- The collector reads the displayed format from the explicit fields RateCue 0.2 publishes, and understands both the new (`96 kHz / 24-bit`) and the earlier (`96k / 24`) menu title.
- A license (GPL-3.0-only), a notice with attribution and dependency licenses, contribution guidelines, a code of conduct, issue and pull request templates, SPDX identifiers in every source file, and this changelog.

### Changed

- The `queued` stage of `queue_predictions` is read from Music's variant-selection record, whose fields are public, instead of the "highest eligible alternate" record, whose variant needs a log-privacy profile.
- `track_formats` selects the decoder report by when it was logged, which is the audible boundary, instead of by when Music began buffering the item.
- `ratecue_*` is the last snapshot taken while the track was current.
- A decoder report with a rate and no depth is recorded as a lossy rendition. For such a play, displaying no depth is a `match` and displaying one is a `MISMATCH`.

### Fixed

- `track_formats` credited the next track's first RateCue snapshot to the track that had just ended, because it took the collector's late observation of a track change for the boundary. Over two days it reported 194 of 427 plays as unknown and 6 as mismatches, where RateCue had ended 139 of 399 plays without a depth and had published no wrong lossless depth.
- Two track starts recorded for one play: Music showing the previous track with the new position for a moment at a boundary, and a play recorded again after a collector restart.
- A same-track restart is recorded once a second poll confirms it, with the time of the first.

## [0.1.0] - 2026-11-27

First public release: the collector, the read-only SSH gate, the research agent, the three-way comparison, and best-effort sequence prediction metrics.

[0.6.1]: https://github.com/troylefevre65/StreamWatch/releases/tag/v0.6.1
[0.6.0]: https://github.com/troylefevre65/StreamWatch/releases/tag/v0.6.0
[0.5.0]: https://github.com/troylefevre65/StreamWatch/releases/tag/v0.5.0
[0.4.0]: https://github.com/troylefevre65/StreamWatch/releases/tag/v0.4.0
[0.3.0]: https://github.com/troylefevre65/StreamWatch/releases/tag/v0.3.0
[0.2.1]: https://github.com/troylefevre65/StreamWatch/releases/tag/v0.2.1
[0.2.0]: https://github.com/troylefevre65/StreamWatch/releases/tag/v0.2.0
[0.1.0]: https://github.com/troylefevre65/StreamWatch/commits/df856e0
