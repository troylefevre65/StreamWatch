# StreamWatch

<p align="center"><strong>A patient listener for Apple Music: it watches every track, compares what each method says it is, and researches the disagreements.</strong></p>

<p align="center">
  <a href="https://github.com/troylefevre65/StreamWatch/actions/workflows/check.yml"><img src="https://github.com/troylefevre65/StreamWatch/actions/workflows/check.yml/badge.svg" alt="checks"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--only-blue.svg" alt="License: GPL-3.0-only"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-lightgrey.svg" alt="Python 3.9 or later">
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/version-0.6.1-informational.svg" alt="Version 0.6.1"></a>
</p>

<p align="center">
  <img src="docs/ratecue-developer-mode.png" alt="RateCue's Developer Mode menu showing StreamWatch. The collector is running and the agent is stopped. Below are the model in use, the report's age, and counts of observed tracks, cycles and findings, then commands to start, stop and restart each one. A submenu lists a model on the local network and a hosted one.">
</p>

<p align="center"><em>StreamWatch has no window of its own. This is its status, and its controls, in RateCue's <a href="https://github.com/troylefevre65/RateCue/blob/main/DEVELOPER-ENGINEER.md#developer-mode">Developer Mode</a>.</em></p>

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
  DAC sensors (optional) -> dac_checks             repo_grep, repo_history (local git)
  -> ~/streamwatch/streamwatch.db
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

For every track start, StreamWatch puts three answers to "what format is this?" side by side: what Music's decoder reported, which is RateCue's method; what Music's `audioCapabilities` lines said, which is LosslessSwitcher's method; and what the RateCue menu app actually displayed. Each play is classified, and each mismatch, each unknown depth that had decoder evidence and each missing decoder report becomes a research lead.

**The decoder report is Music's own statement, not independent ground truth.** The agent treats it as the reference because it is the most direct evidence available. It is not the bit depth leaving the DAC.

The collector also measures how well the next track's format could have been predicted, both from its own playback history and from what Music logs about a queue item before it plays. These are measurements only. A hit is historical evidence, never permission to change audio hardware.

[The three-way comparison](DEVELOPER-ENGINEER.md#the-three-way-comparison) defines each column and class, and [next-track prediction metrics](DEVELOPER-ENGINEER.md#next-track-prediction-metrics) covers the prediction scoring.

## The week's masters

A record can be mastered so loud that its peaks are pressed flat, and no sample rate and no bit depth gives back what that took. RateCue calls such a track out while it plays, since its 0.11.4. StreamWatch keeps what RateCue said and makes a page of the last seven days from it: the loudest masters, the ones with the most dynamics, what Music turned each of them to, and how many of its bits got through.

```bash
open ~/streamwatch/masters.html
```

**The page is for the listener at the Mac, so it names the tracks.** Only its owner can read it, and it is sent nowhere. The agent gets the numbers and no name. [The week's masters](DEVELOPER-ENGINEER.md#the-weeks-masters) in the developer guide has how it is made.

## What the agent does

The agent works in cycles. It refreshes its local mirrors of the RateCue and LosslessSwitcher code, pulls the new plays and flags the disagreements, picks the highest-priority open lead, and investigates it with its tools for a bounded number of steps: read-only queries on the Mac, the mirrors, GitHub and web search. It records findings and may draft a proposal. When no leads remain it brainstorms new ones, and then idles, still watching for new plays.

[The agent](DEVELOPER-ENGINEER.md#the-agent) has the cycle in detail, the tools and their limits, and the seed leads.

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

1. Install RateCue: its release download, which is signed and notarized from 0.9.4, or a build of your own copied to `/Applications`. Start it and turn on **Monitor Apple Music**. RateCue then keeps `~/Library/Application Support/RateCue/menu-status.json` up to date, and the collector records every change.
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
   sqlite3 -header ~/streamwatch/streamwatch.db "SELECT playback_id, decoder_rate_hz, decoder_bit_depth, ratecue_title, ratecue_vs_decoder, ratecue_rate_vs_decoder FROM track_formats ORDER BY playback_id DESC LIMIT 5;"
   ```

The agent's key is locked to `readonly_gate.py` (`command=...,restrict` in `authorized_keys`). It can only:
- run read-only SQL against a copy that the gate makes of the permitted tables and columns of the collector database; track names, artists, albums, persistent IDs, device names and raw JSON snapshots are not in the copy;
- run `log show` for the exact Music-process predicate (with `--last` up to 3 h, or `--start`/`--end` up to 3 h apart; no archives or files);
- run `system_profiler SPAudioDataType -json` (with identity-bearing fields removed), `pmset -g` and `sw_vers`;
- run these RateCue CLI commands: `menu-status`, `log-format`, `decoder-status`, `--version`, `version`, `--help` and `first-track-trace export`. The last answers only from a RateCue that was started with `RATECUE_FIRST_TRACK_TRACE=1`.

It cannot get a shell, write files, inspect arbitrary preference domains, change RateCue settings, or control Music. Reinstalling with the same public key replaces any older unrestricted entry with the forced read-only command.

### Optional: watch the DAC itself

Core Audio's sample rate is what the Mac has set. Many DACs show with a light of their own which rate they have locked to, and click a relay when it changes. With a camera pointed at those lights, and a microphone near the relay if you like, StreamWatch checks each change of the DAC's rate against what the DAC did. The camera can be an Android phone on a USB cable. This came from RateCue.

**A phone as the camera, and a DAC that shows a rate by several lights together, are not in 0.6.1.** Both are in `main`, and come with the next release.

One real DAC has been watched so far, for 14 changes of rate.

It needs a profile of your DAC: where in the camera's picture each light is, and what a click of the relay sounds like. [The DAC sensors](DEVELOPER-ENGINEER.md#the-dac-sensors) describes it.

```bash
./install-sensors.sh devices        # the identifiers to put in the profile
./install-sensors.sh my-dac.json    # checks the profile, installs the sensors and starts them
```

macOS then asks to let **StreamWatch Sensors** use the camera and the microphone. No picture and no sound is saved.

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

## Configuration (`/etc/streamwatch/agent.env`)

| Variable | Default | Notes |
|---|---|---|
| `LLM_BASE_URL` | `http://127.0.0.1:11434/v1` | Ollama by default; may point to a firewall-restricted OpenAI-compatible host |
| `LLM_API_KEY` | `ollama` | Dummy for local Ollama; keep a real key only in the service environment |
| `LLM_MODEL` | `qwen3:14b` | The operator's choice: any local model with reliable structured tool calling. The default is what `provision.sh` pulls |
| `LLM_MAX_TOKENS` | `4096` | Maximum completion; lower values shorten slow thinking models |
| `LLM_TIMEOUT` | `900` | Per-model-call timeout in seconds |
| `LLM_CONNECT_TIMEOUT` | `2` | Seconds to wait for each address of the model's host. A name can lead to several addresses, and every new connection tries them in turn |
| `LLM_SILENCE_LIMIT` | `14400` | Seconds without any answer from the model after which the agent [stops itself](OPERATIONS.md#the-agent-stopped-by-itself). `0` keeps it trying |
| `NO_THINK` | `0` | `1` sends `chat_template_kwargs.enable_thinking=false` (and a prompt fallback): faster, shallower cycles |
| `MAC_SSH` | empty | `<mac-user>@<mac-host>`; empty disables live Mac tools and observations |
| `MAC_SSH_KEY` | `~/.ssh/id_ed25519` | Private half of the forced-command key |
| `MAX_STEPS` | `12` | Tool steps per cycle |
| `MAX_LEAD_ATTEMPTS` | `4` | Attempts before an unanswered lead is auto-closed |
| `MAX_CYCLES` | `0` | For a bounded trial: the agent [stops itself](OPERATIONS.md#the-agent-stopped-by-itself) after so many cycles, counted over restarts, and starting it again allows as many more. Zero sets no limit |
| `CONTEXT_CHAR_BUDGET` | `32000` | About 9K tokens, with the 14 tool schemas counted inside it. Raise it together with `OLLAMA_CONTEXT_LENGTH` |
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

To enable code search, create a [fine-grained token](https://github.com/settings/personal-access-tokens) with **Public repositories (read-only)** access and no other permissions. Put it in `GITHUB_TOKEN=` in `/etc/streamwatch/agent.env` (or the equivalent agent environment in a temporary deployment). Never commit that value.

## Caveats

- **The decoder report is not ground truth.** It is what Music says it decoded. Whether the device receives it bit-perfect depends on the device's rate and Core Audio, which the `resampled?` flag and the device seed lead cover.
- **The view mirrors RateCue's selector only approximately.** It takes the decoder report nearest a track's start, from 3 s before it to 8 s after. It does not reproduce RateCue's lifecycle tracker: the 0.75 s by which the nearest lifecycle must beat a differing one, its retries or its rate-change rules. Nor is the report nearest the start always the play's own: Music changes a track's rendition while it plays, and opens the former track's stream again as that one ends. `ratecue_format_reported` says whether Music reported what RateCue displayed for some stream around the play. A `MISMATCH` is a lead to investigate, not proof of a RateCue bug. The agent is told to check the code before proposing a change.
- **RateCue's snapshot is sampled once per second** and recorded only when it changes. A snapshot older than RateCue's five-second contract is stale. `ratecue_*` is the state in effect three seconds before the next track started: Music opens that one up to 1.5 seconds early, RateCue goes with it, and its snapshot's time is in whole seconds.
- **Apple can change these log formats in any macOS release.** `raw_log` keeps matching Music log messages from StreamWatch's bounded audio-format predicate for 30 days, so changes can be investigated after the fact. It is not a copy of the entire Music log.
- **DuckDuckGo rate-limits automated queries.** The block is IP-wide. The agent treats it as a cooldown and works on Mac-side and repository evidence in the meantime. If it stays blocked for long periods, set `SEARCH_FALLBACK=ddgs`.
- **The output device is looked at every 10 seconds,** so a short change of its rate can be missed. A play has the last state that was seen up to 15 seconds after its start, if it was seen three seconds after the start or later: what switches the device for a track does it as the track begins. A play that ends before anybody looked has none.
- **The SSH gate intentionally omits track and device identities.** The local collector database retains raw Music metadata for an operator, but the default agent-facing view uses `playback_id` and transport only.
- **The DAC sensors are barely tried.** One DAC was watched through a phone for 14 minutes on Dec 30, 2026, and its lights confirmed each of 14 changes of rate. The microphone, a camera that macOS lists, and days of use have not been tried.
- **Fetched pages are untrusted evidence, not agent instructions.** Redirects are rechecked and private/loopback targets are refused.
- **Model findings and confidence labels are hypotheses.** The LLM decides which tool calls to make and which confidence word to store, so repeated queries, weak attribution and unsupported high-confidence wording can occur. The deterministic observations, scorecard and cited source evidence remain the review basis; proposals require human verification.

## Validation

Run `python3 -m unittest discover -s tests -v` after a change. The tests cover repeated-track detection, report association, competing lifecycle starts, stale device state, the copy that SQL questions are asked of, the agent-readable `track_formats` view, log/CLI allowlists, forced-key replacement, the DAC sensors' rule, redirect checks, external-query redaction and transcript trimming. GitHub Actions runs these tests plus Python and shell syntax validation. Python dependencies are pinned in `llm-box/requirements.txt`.

See [OPERATIONS.md](OPERATIONS.md) for service smoke tests, troubleshooting, upgrades and a 72-hour evidence capture, and [SECURITY.md](SECURITY.md) for trust boundaries and reporting.

## Project guide

- [Charter](CHARTER.md): the mission, what the collector and the agent may and may not do, and the evidence doctrine.
- [For developers and engineers](DEVELOPER-ENGINEER.md): the collector's loops and database, the comparison view, the SSH gate's protocol and limits, the agent's cycle and tools, and what is kept from leaving the machine.
- [Operations](OPERATIONS.md): installation checks, smoke tests, service commands and troubleshooting.
- [Security model](SECURITY.md): trust boundaries, private data, and how to report a vulnerability.
- [Model selection](MODEL-SELECTION.md): choosing and switching an OpenAI-compatible model host.
- [Contributing](CONTRIBUTING.md) and [code of conduct](CODE_OF_CONDUCT.md): the development workflow and the boundaries a change must keep.
- [Changelog](CHANGELOG.md): what each version adds and fixes.

## License and credits

Copyright © 2026 the StreamWatch contributors. StreamWatch is free software, licensed under the [GNU General Public License, version 3 only](LICENSE) (`GPL-3.0-only`), and comes with no warranty. Every source file carries an SPDX identifier.

StreamWatch observes [RateCue](https://github.com/troylefevre65/RateCue) and follows its decoder-lifecycle patterns. Its DAC sensors came from RateCue. Its comparison with the log-reading method follows the patterns of [LosslessSwitcher](https://github.com/vincentneo/LosslessSwitcher), by **Vincent Neo and the LosslessSwitcher contributors**. See [NOTICE](NOTICE) for the full attribution and the licenses of the Python packages the agent installs.

StreamWatch is not affiliated with or endorsed by Apple, GitHub, DuckDuckGo or the LosslessSwitcher project. Apple Music is a trademark of Apple Inc.
