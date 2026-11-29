# StreamWatch

<p align="center"><strong>A patient listener for Apple Music: it watches every track, compares what each method says it is, and researches the disagreements.</strong></p>

<p align="center">
  <a href="https://github.com/troylefevre65/StreamWatch/actions/workflows/check.yml"><img src="https://github.com/troylefevre65/StreamWatch/actions/workflows/check.yml/badge.svg" alt="checks"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--only-blue.svg" alt="License: GPL-3.0-only"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-lightgrey.svg" alt="Python 3.9 or later">
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/version-0.2.0-informational.svg" alt="Version 0.2.0"></a>
</p>

StreamWatch is an autonomous local-LLM research agent built to improve [RateCue](https://github.com/troylefevre65/RateCue), the macOS menu bar app that shows Apple Music's sample rate and bit depth. It watches Apple Music on a dedicated appliance over long playback sessions. For every track it compares three ways of determining sample rate and bit depth, then researches each disagreement on the appliance, in the RateCue and LosslessSwitcher code, on GitHub and through DuckDuckGo. It writes up what it finds as draft RateCue issues.

See the [StreamWatch charter](CHARTER.md) for the authoritative mission, allowed authority, evidence doctrine, prohibited actions and human approval boundary. The agent's own system prompt implements the research subset of that charter; operations and security documentation describe the deployment boundaries.

```
Music appliance (macOS)                       LLM host (Linux + accelerator)
──────────────────────────────                 ─────────────────────────────────────
RateCue.app (Monitor Apple Music on)           local inference, loopback-only
mac/collector.py  (LaunchAgent, always on)     llm-box/agent.py  (systemd, always on)
  log polling -> lifecycle_events,               git mirrors: RateCue, LosslessSwitcher (hourly)
                 format_events, raw_log          observe tracks -> scorecard + auto-leads
  osascript  -> playback_events                  focus lead -> LLM + tools:
  system_profiler -> device_state                  ddg_search, fetch_url (DuckDuckGo)
  RateCue menu-status.json -> ratecue_status       github_search, github_read (GitHub API)
  -> ~/streamwatch/streamwatch.db                  repo_grep, repo_history (local git)
mac/readonly_gate.py  <── SSH (forced cmd) ────    query_playback_db, run_mac_command
  read-only SQL + allowlisted diagnostics          add_finding / add_lead / update_lead
  (incl. read-only `ratecue` CLI commands)         add_proposal -> proposals/*.md
                                                 -> /opt/streamwatch/agent.db, report.md
```

The collector runs without the LLM, so playback data keeps accumulating even when the LLM box is off. It samples Music logs with overlapping `log show` polls (3 seconds apart, 8-second lookback) and deduplicates events; this avoids the sustained CPU load of a continuous `log stream`. Every agent cycle rebuilds its context from the database, which means it can run for weeks without its context filling up.

## Deployment modes

The normal production layout is the diagram above: the Mac owns collection and the dedicated LLM box owns inference, repository mirrors and report generation. Ollama is loopback-only by default.

For a temporary test, the agent may run on the collection appliance while calling an OpenAI-compatible model server on another machine. In that mode the appliance's agent reaches the same read-only `readonly_gate.py` through a forced-command SSH key. See [OPERATIONS.md](OPERATIONS.md#temporary-agent-on-the-mac) for the exact smoke tests and service commands. Keep that arrangement off the normal playback/detection path and move the agent to the dedicated host for 24/7 operation.

The [security model](SECURITY.md) covers same-user trust, private Music metadata, external queries, remote inference and service credentials.
For selecting and switching an OpenAI-compatible model host, use
[MODEL-SELECTION.md](MODEL-SELECTION.md).

## The three-way comparison

For each track start, the `track_formats` view on the Mac puts three answers side by side:

| Columns | Method | Source |
|---|---|---|
| `decoder_*` | **RateCue's method.** Music logs `fpfs_StartTrackPlaying` with a per-play lifecycle tag (`<0x…\|I/NDR.01>`) when it starts buffering an item, then `fpfs_ReportAudioPlaybackThroughFigLog … [SampleRate 96000] [BitDepth 24]` for the same lifecycle when the item starts to render. The collector picks the report logged nearest the estimated playback start (observed time − player position), from 3 s before to 8 s after it. Buffering can begin minutes before the boundary, so the lifecycle's start time (`decoder_start_offset_s`, typically −10 to −25 s on a natural track change) does not place the track. A report with a rate and no depth is a lossy rendition. `decoder_competing` counts start/render lifecycles within 3 s of the selected lifecycle's start, including ones that never produced a report. | `lifecycle_events` |
| `ls_*` | **LosslessSwitcher's method.** The nearest Music `audioCapabilities` lines (`asbdSampleRate`, `sdBitDepth`) within ±20 s. | `format_events` |
| `ratecue_*` | **What RateCue displayed**, read from the last `menu-status.json` snapshot taken while the track was current: title, publication status, posterior, log-evidence status, detection time. | `ratecue_status` |

A track runs from its estimated start to the next track's. The collector notices a track change up to a poll late, so its own observation time is not the boundary: scoring by it credits the next track's first, still-unknown RateCue snapshot to the track that just ended. An earlier version of the view did that, and reported 194 of 427 plays as `ratecue_unknown` and 6 as `MISMATCH` over two days in which RateCue had never published a wrong lossless depth and had ended 139 of 399 plays without one. Two kinds of row are not plays of their own and are left out: Music showing the previous track with the new position for a moment at a boundary, and one play recorded twice.

`ratecue_vs_decoder` and `ls_vs_decoder` classify every play as `match`, `MISMATCH`, `ratecue_unknown`/`ls_no_depth`, `no_ratecue`/`ls_none` or `no_decoder`. For a lossy rendition, displaying no depth is a `match` and displaying one is a `MISMATCH`. The agent keeps a running scorecard of these classes. Each `MISMATCH`, each unknown depth that had decoder evidence, and each missing decoder report becomes a research lead. The lead names the playback, the lifecycle, the timing and the code file to examine.

**The decoder report is Music's own statement, not independent ground truth.** The agent treats it as the reference because it is the most direct evidence available. It is not the bit depth leaving the DAC.

## Best-effort next-track prediction metrics

The collector also learns private local playback transitions and a format cache
from already-resolved tracks. When enough history exists, it predicts one and
two track starts ahead and records queue sequence confidence, predicted rate and
depth, the resolved outcome, and the actual format from `track_formats`.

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

## GitHub and git tools

| Tool | What it does | Limits |
|---|---|---|
| `repo_grep` | `git grep -E` across local mirrors of `WATCH_REPOS` (default: RateCue and LosslessSwitcher) | none (local) |
| `repo_history` | `git log` filtered by message (`grep`), code change (`pickaxe`, i.e. `-S`) or path; `show` a commit | none (local) |
| `github_read` | A file or directory from any public repo (the local mirror for watched repos), or an issue/PR with its comments | 60 requests/h without a token, 5000 with one |
| `github_search` | GitHub search: `code`, `repositories`, `issues`, `commits`, with qualifiers such as `repo:` and `language:swift` | Code search **requires a token**; about 10 requests/min. The agent waits `GITHUB_MIN_INTERVAL` seconds between calls and backs off on rate limits |

The mirrors live in `/opt/streamwatch/repos` and are refreshed hourly. When RateCue gets new commits, the agent lists them in its brief and opens a lead to check whether they change the observed behaviour. Public searches use pseudonymous `playback_id` values; track names, artists, albums, persistent IDs and device names are not exposed by the default SSH SQL view.

To enable code search, create a [fine-grained token](https://github.com/settings/personal-access-tokens) with **Public repositories (read-only)** access and no other permissions. Put it in `GITHUB_TOKEN=` in `/etc/streamwatch/agent.env` (or the equivalent agent environment in a temporary deployment). Never commit that value.

## RateCue proposals

When the evidence supports a change, the agent calls `add_proposal`. That writes a draft issue (problem, proposed change, evidence, RateCue files involved) to `/opt/streamwatch/proposals/NNN-title.md`. Proposals with similar titles are merged and their new evidence is appended. **Nothing is filed automatically.** Review a draft and, if it holds up, file it:

```bash
gh issue create -R troylefevre65/RateCue -t "<title>" -F /opt/streamwatch/proposals/001-….md
```

The proposals and the scorecard appear at the top of `report.md`.

## 1. LLM box

1. Install **Ubuntu Server 24.04 LTS** with OpenSSH. Give it a DHCP reservation.
2. Set these in the BIOS:
   - Integrated graphics as the primary display (monitor on the motherboard).
   - Above 4G Decoding on.
   - Restore on AC power loss: on.
3. Copy the `llm-box/` folder to the box and run:
   ```bash
   chmod +x provision.sh
   sudo MAC_SSH=<mac-user>@<mac-host> LAN_CIDR=<trusted-lan-cidr> ./provision.sh
   sudo reboot                     # only the first time, after the NVIDIA driver install
   sudo MAC_SSH=<mac-user>@<mac-host> LAN_CIDR=<trusted-lan-cidr> ./provision.sh
   ```
   Preinstall Ollama from a trusted operating-system package, or provide a
   reviewed installer with both `OLLAMA_INSTALLER_PATH` and
   `OLLAMA_INSTALLER_SHA256`. The root script never downloads and executes an
   unpinned installer. It then installs the driver, git, the agent, a systemd
   unit, firewall rules and no-sleep settings, and configures Ollama for the
   available local resources. Set `OLLAMA_BIND=0.0.0.0:11434` explicitly only
   if remote Ollama access is required and firewall-restricted. The script
   finishes by printing the agent's public SSH key. Re-running it on an
   existing box keeps your `agent.env` values and only appends new settings.

   An Ollama server is not required when another trusted machine already provides an OpenAI-compatible endpoint. Set the following in the agent environment instead:

   ```ini
   LLM_BASE_URL=http://<model-host>:8080/v1
   LLM_API_KEY=<server-key-or-local-dummy>
   LLM_MODEL=<server-model-id>
   NO_THINK=1
   ```

   With a thinking model, `NO_THINK=1` sends `chat_template_kwargs.enable_thinking=false`. The server must support or ignore that extension. Do not expose an unauthenticated model server beyond a firewall-restricted trusted source. The operator-specific llama.cpp endpoint is configured privately and documented generically in [MODEL-SELECTION.md](MODEL-SELECTION.md). See [OPERATIONS.md](OPERATIONS.md#openai-compatible-smoke-test) for a real tool-call check.

   On a private Windows model host, start the model with
   `llm-box/start-model-host.ps1` plus operator-supplied executable/model paths and configure
   an operator-selected `LLM_MODEL` alias.

## 2. Collection appliance

1. Install RateCue (build it, or copy `RateCue.app` to `/Applications`). Start it and turn on **Monitor Apple Music**. RateCue then keeps `~/Library/Application Support/RateCue/menu-status.json` up to date, and the collector records every change.
2. Copy the `mac/` folder over. If `python3` isn't available yet, run `xcode-select --install`.
3. Run the installer with the key that `provision.sh` printed. It also links the RateCue CLI to `~/streamwatch/ratecue`; set `RATECUE_BIN=/path/to/ratecue` if the CLI is somewhere unusual.
   ```bash
   chmod +x install.sh
   ./install.sh "ssh-ed25519 AAAA... streamwatch-agent"
   ```
4. Turn on **System Settings > General > Sharing > Remote Login**.
5. Play a track. When macOS asks whether python3/osascript may control **Music**, click **Allow**.
6. Check that data is arriving:
   ```bash
   sqlite3 -header ~/streamwatch/streamwatch.db "SELECT playback_id, decoder_rate_hz, decoder_bit_depth, ratecue_title, ratecue_vs_decoder, ls_vs_decoder FROM track_formats ORDER BY playback_id DESC LIMIT 5;"
   ```

The agent's key is locked to `readonly_gate.py` (`command=...,restrict` in `authorized_keys`). It can only:
- run read-only SQL against the collector database; SQLite authorization blocks track names, artists, albums, persistent IDs and raw JSON snapshots, including aliases;
- run `log show` for the exact Music-process predicate (with `--last` up to 3 h, or `--start`/`--end` up to 3 h apart; no archives or files);
- run `system_profiler SPAudioDataType -json` (with identity-bearing fields removed), `pmset -g` and `sw_vers`;
- run these RateCue CLI commands: `menu-status`, `log-format`, `decoder-status`, `--version` and `first-track-trace export`.

It cannot get a shell, write files, inspect arbitrary preference domains, change RateCue settings, or control Music. Reinstalling with the same public key replaces any older unrestricted entry with the forced read-only command.

## 3. Start the agent

```bash
# test the SSH gate once; this also records the Mac's host key
sudo -u streamwatch ssh -i /opt/streamwatch/.ssh/id_ed25519 -o StrictHostKeyChecking=accept-new <mac-user>@<mac-host>.local $(echo '{"op":"ping"}' | base64)
sudo systemctl enable --now streamwatch-agent
journalctl -u streamwatch-agent -f        # live activity
less /opt/streamwatch/report.md           # scorecard, proposals, findings, leads
ls /opt/streamwatch/proposals             # draft RateCue issues
ollama ps                                 # should show 100% GPU
```

For a temporary remote model, use `systemctl status streamwatch-agent` and the agent log instead of `ollama ps`. A healthy endpoint alone is insufficient: verify that a request can return a tool call.

## How the agent runs

1. **Sync.** It refreshes the git mirrors (at most hourly) and notes new RateCue commits.
2. **Observe.** It pulls new rows from `track_formats`, updates the scorecard, and flags `RC_MISMATCH`, `RC_UNKNOWN`, `LS_MISMATCH`, `AMBIGUOUS` (competing lifecycles), `no_format` and `resampled?` (stream rate differs from device rate). Flagged plays and new format/device combinations become leads automatically.
3. **Investigate.** It picks the highest-priority open lead. The LLM gets a brief: scorecard, new observations, existing proposals, findings so far, searches already run, recently closed leads, and the focus lead. It then works with its tools for up to `MAX_STEPS` steps, recording findings, drafting proposals and spawning follow-up leads.
4. **Close.** It marks the lead `done` or `dead_end`. A lead still open after 4 attempts is closed automatically.
5. **Exhaustion.** When no leads remain, it brainstorms new avenues. After 3 brainstorms that produce nothing new, it idles: it keeps watching for new observations and brainstorms again once a day.

A new `agent.db` starts with 9 seed leads, written as questions to verify:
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

## Configuration (`/etc/streamwatch/agent.env`)

| Variable | Default | Notes |
|---|---|---|
| `LLM_BASE_URL` | `http://127.0.0.1:11434/v1` | Ollama by default; may point to a firewall-restricted OpenAI-compatible host |
| `LLM_API_KEY` | `ollama` | Dummy for local Ollama; keep a real key only in the service environment |
| `LLM_MODEL` | operator-selected | Any local model with reliable structured tool calling |
| `LLM_MAX_TOKENS` | `4096` | Maximum completion; lower values shorten slow thinking models |
| `LLM_TIMEOUT` | `900` | Per-model-call timeout in seconds |
| `NO_THINK` | `0` | `1` sends `chat_template_kwargs.enable_thinking=false` (and a prompt fallback): faster, shallower cycles |
| `MAC_SSH` | empty | `<mac-user>@<mac-host>`; empty disables live Mac tools and observations |
| `MAC_SSH_KEY` | `~/.ssh/id_ed25519` | Private half of the forced-command key |
| `MAX_STEPS` | `12` | Tool steps per cycle |
| `MAX_LEAD_ATTEMPTS` | `4` | Attempts before an unanswered lead is auto-closed |
| `MAX_CYCLES` | `0` | Zero runs forever; a positive value is useful for bounded smoke tests |
| `CONTEXT_CHAR_BUDGET` | `32000` | About 9K tokens of messages; the 14 tool schemas add about 2K. Raise both together with `OLLAMA_CONTEXT_LENGTH` |
| `GITHUB_TOKEN` | empty | Fine-grained, public read-only. Needed for code search |
| `RATECUE_REPO` | `troylefevre65/RateCue` | Target of proposals |
| `WATCH_REPOS` | RateCue, `vincentneo/LosslessSwitcher` | Comma-separated repos mirrored for `repo_grep`/`repo_history` |
| `REPO_REFRESH` | `3600` | Seconds between mirror refreshes |
| `GITHUB_MIN_INTERVAL` | `7` | Seconds between GitHub API calls |
| `SEARCH_MIN_INTERVAL` | `20` | Seconds between DuckDuckGo searches (randomized ×1–1.6) |
| `SEARCH_BLOCK_BACKOFF` | `900` | First cooldown after DuckDuckGo rate-limits; doubles each time, max 2 h |
| `SEARCH_FALLBACK` | `none` | `ddgs` uses the ddgs metasearch package (Bing, Brave, Mojeek and others, not DuckDuckGo) during cooldowns |
| `CYCLE_PAUSE` / `IDLE_PAUSE` | `30` / `900` | Seconds between cycles, and between idle checks |

After editing a dedicated-box service: `sudo systemctl restart streamwatch-agent`. Confirm the effective model and host in the first log line after restart; environment files are not re-read until restart.

## Caveats

- **The decoder report is not ground truth.** It is what Music says it decoded. Whether the device receives it bit-perfect depends on the device's rate and Core Audio, which the `resampled?` flag and the device seed lead cover.
- **The view mirrors RateCue's selector only approximately.** It uses nearest lifecycle, a ±30 s window and the 3 s ambiguity margin. It does not reproduce RateCue's retries, ledger or rate-change rules. A `MISMATCH` is a lead to investigate, not proof of a RateCue bug. The agent is told to check the code before proposing a change.
- **RateCue's snapshot is sampled once per second** and recorded only when it changes. A snapshot older than RateCue's five-second contract is stale. `ratecue_*` is the state in effect one second before the next track started.
- **Apple can change these log formats in any macOS release.** `raw_log` keeps matching Music log messages from StreamWatch's bounded audio-format predicate for 30 days, so changes can be investigated after the fact. It is not a copy of the entire Music log.
- **DuckDuckGo rate-limits automated queries.** The block is IP-wide. The agent treats it as a cooldown and works on Mac-side and repository evidence in the meantime. If it stays blocked for long periods, set `SEARCH_FALLBACK=ddgs`.
- **`device_state` is polled every 10 seconds**, so short rate changes can be missed. Track comparisons only accept a sample from at most 30 seconds before the play (or five seconds after).
- **The SSH gate intentionally omits track and device identities.** The local collector database retains raw Music metadata for an operator, but the default agent-facing view uses `playback_id` and transport only.
- **Fetched pages are untrusted evidence, not agent instructions.** Redirects are rechecked and private/loopback targets are refused.
- **Model findings and confidence labels are hypotheses.** The LLM decides which tool calls to make and which confidence word to store, so repeated queries, weak attribution and unsupported high-confidence wording can occur. The deterministic observations, scorecard and cited source evidence remain the review basis; proposals require human verification.

## Validation

Run `python3 -m unittest discover -s tests -v` after a change. The tests cover repeated-track detection, report association, competing lifecycle starts, stale device state, SQL privacy authorization, the agent-readable `track_formats` view, log/CLI allowlists, forced-key replacement, redirect checks, external-query redaction and transcript trimming. GitHub Actions runs these tests plus Python and shell syntax validation. Python dependencies are pinned in `llm-box/requirements.txt`.

See [OPERATIONS.md](OPERATIONS.md) for service smoke tests, troubleshooting, upgrades and a 72-hour evidence capture, and [SECURITY.md](SECURITY.md) for trust boundaries and reporting.

## Project guide

- [Charter](CHARTER.md): the mission, what the collector and the agent may and may not do, and the evidence doctrine.
- [Operations](OPERATIONS.md): installation checks, smoke tests, service commands and troubleshooting.
- [Security model](SECURITY.md): trust boundaries, private data, and how to report a vulnerability.
- [Model selection](MODEL-SELECTION.md): choosing and switching an OpenAI-compatible model host.
- [Contributing](CONTRIBUTING.md) and [code of conduct](CODE_OF_CONDUCT.md): the development workflow and the boundaries a change must keep.
- [Changelog](CHANGELOG.md): what each version adds and fixes.

## License and credits

Copyright © 2026 the StreamWatch contributors. StreamWatch is free software, licensed under the [GNU General Public License, version 3 only](LICENSE) (`GPL-3.0-only`), and comes with no warranty. Every source file carries an SPDX identifier.

StreamWatch observes [RateCue](https://github.com/troylefevre65/RateCue) and follows its decoder-lifecycle patterns. Its comparison with the log-reading method follows the patterns of [LosslessSwitcher](https://github.com/vincentneo/LosslessSwitcher), by **Vincent Neo and the LosslessSwitcher contributors**. See [NOTICE](NOTICE) for the full attribution and the licenses of the Python packages the agent installs.

StreamWatch is not affiliated with or endorsed by Apple, GitHub, DuckDuckGo or the LosslessSwitcher project. Apple Music is a trademark of Apple Inc.
