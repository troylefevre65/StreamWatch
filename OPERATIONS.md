# Operating StreamWatch

StreamWatch has two independent failure domains. The Mac collector should keep recording when the model is unavailable; the agent should fail visibly and retry when storage or the Mac gate is unavailable. Verify both domains separately.

For a repeatable model download, tool-call smoke test, StreamWatch switchover
and rollback, follow [MODEL-SELECTION.md](MODEL-SELECTION.md). It uses the
same fixed evidence across candidates rather than judging whatever Music
happens to play during the test.

## Paths

On a dedicated LLM box:

| Component | Path |
|---|---|
| Service configuration | `/etc/streamwatch/agent.env` |
| Agent database | `/opt/streamwatch/agent.db` |
| Current report | `/opt/streamwatch/report.md` |
| Draft proposals | `/opt/streamwatch/proposals/` |
| Git mirrors | `/opt/streamwatch/repos/` |
| Agent service log | `journalctl -u streamwatch-agent` |

On the Mac:

| Component | Path |
|---|---|
| Collector and read-only gate | `~/streamwatch/` |
| Playback database | `~/streamwatch/streamwatch.db` |
| The page of the week's masters, which names tracks | `~/streamwatch/masters.html` |
| Collector log | `~/streamwatch/collector.err.log` and `collector.out.log` |
| Collector LaunchAgent | `~/Library/LaunchAgents/com.streamwatch.collector.plist` |
| DAC sensors, if installed | `~/streamwatch/StreamWatchSensors.app`, with its log in `sensors.err.log` |
| The DAC's profile | `~/streamwatch/sensors.json` |
| Sensors' LaunchAgent | `~/Library/LaunchAgents/com.streamwatch.sensors.plist` |

## Before a 72-hour session

1. Record RateCue's Git commit, app build, Music/macOS versions, output model, transport and intended nominal rate.
2. Ensure RateCue **Monitor Apple Music** is on and `menu-status.json` is current.
3. Verify that the collector can read Music with Automation permission and that playback is expected to cross the transitions of interest.
4. Confirm the model endpoint and `NO_THINK` behavior with an actual tool call.
5. Start the collector before starting Music so track-start and log evidence are available from the beginning.
6. Keep credentials only in the agent environment. Do not place a GitHub or model-server token in command output, a proposal or the repository.

## Collector smoke test

```bash
launchctl print "gui/$(id -u)/com.streamwatch.collector" | \
  grep -E 'state =|pid =|last exit code'
tail -40 ~/streamwatch/collector.err.log
sqlite3 ~/streamwatch/streamwatch.db \
  "SELECT component,message,datetime(ts,'unixepoch','localtime') FROM collector_health ORDER BY ts DESC LIMIT 10;"
```

The collector should be `running` and the latest component messages should report polling startup, without repeated AppleScript or log-query errors. A stopped Music process is acceptable; errors are not.

After starting playback, check one row:

```bash
sqlite3 -header ~/streamwatch/streamwatch.db \
  "SELECT playback_id, started_local, decoder_rate_hz, decoder_bit_depth,
          ratecue_rate_hz, ratecue_depth, ratecue_rate_vs_decoder, ratecue_vs_decoder
   FROM track_formats ORDER BY playback_id DESC LIMIT 5;"
```

Also confirm that the RateCue row has `published`, `priorOnly`, `withheldForConflict` or another expected state, rather than silently interpreting an absent snapshot as a detector result.

Prediction metrics can be queried without exposing track identity:

```bash
sqlite3 -header ~/streamwatch/streamwatch.db \
  "SELECT metric_date, horizon, prediction_count, pending_count,
          sequence_hits, sequence_misses, rate_hits, rate_misses,
          depth_hits, depth_misses, mean_sequence_confidence
   FROM prediction_metrics ORDER BY metric_date DESC, horizon;"
```

New predictions remain pending until the next or second-next track boundary.
They are useful for measurement and RateCue lead generation only; do not feed
them into a hardware-write path.

## DAC sensors smoke test

The sensors are optional and installed on their own, after the collector: see [the README](README.md#optional-watch-the-dac-itself). Play something through the DAC, change to a track of another sample rate, and look:

```bash
launchctl print "gui/$(id -u)/com.streamwatch.sensors" | \
  grep -E 'state =|pid =|last exit code'
sqlite3 -header ~/streamwatch/streamwatch.db \
  "SELECT datetime(ts,'unixepoch','localtime') AS at, previous_rate_hz, rate_hz, outcome,
          light_rate_hz, light_delay_s, click_offset_s
   FROM dac_checks ORDER BY ts DESC LIMIT 10;"
sqlite3 ~/streamwatch/streamwatch.db \
  "SELECT datetime(ts,'unixepoch','localtime'), message FROM collector_health
   WHERE component='sensors' ORDER BY ts DESC LIMIT 10;"
```

No row means no change of rate while the sensors were watching. The messages say when the DAC, the camera or the microphone is missing or not allowed. A sensor that fails is tried again after a minute.

After an update of StreamWatch, run `mac/install-sensors.sh ~/streamwatch/sensors.json`. Each build is a new program to macOS, which can ask for the camera and the microphone again. `mac/install-sensors.sh remove` stops and deletes the sensors, and keeps the profile and the rows.

## Forced SSH gate smoke test

From the LLM box:

```bash
sudo -u streamwatch ssh -i /opt/streamwatch/.ssh/id_ed25519 \
  -o BatchMode=yes -o StrictHostKeyChecking=yes \
  <mac-user>@<mac-host>.local \
  "$(printf '%s' '{"op":"ping"}' | base64)"
```

Expected JSON is `{"ok": true, "db_exists": true}`. Use this single-SELECT request to prove that observations are queryable without track identity:

```bash
sudo -u streamwatch ssh -i /opt/streamwatch/.ssh/id_ed25519 \
  -o BatchMode=yes -o StrictHostKeyChecking=yes \
  <mac-user>@<mac-host>.local \
  "$(printf '%s' '{"op":"sql","query":"SELECT playback_id,ratecue_vs_decoder FROM track_formats LIMIT 5"}' | base64)"
```

Rejects for `name`, `artist`, `album`, `persistent_id` or `raw_json` are expected. A gate error mentioning a private column while querying `track_formats` is not expected; it indicates an internal view/privacy mismatch.

## OpenAI-compatible smoke test

On the private model host, start or verify the configured model:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass `
  -File .\llm-box\start-model-host.ps1 `
  -ServerPath <path-to-llama-server> `
  -ModelPath <path-to-gguf> `
  -ListenHost <operator-approved-interface-address>
```

The startup script is idempotent. Loopback requires an authenticated tunnel for
remote clients; a LAN bind requires a firewall rule limited to the agent host.
Never expose an unauthenticated model endpoint to all local-network clients. The script waits until the
host serves the operator-selected alias, and refuses to replace a different model that is
already using the port, 8080 unless `-Port` gives another. Its logs are in
`$env:TEMP\streamwatch-model-host`. To stop the host, identify the exact
`llama-server.exe` PID and stop only that PID; the HTTP API does not expose a
shutdown route.

List models first:

```bash
curl -fsS http://<model-host>:8080/v1/models
```

Model listing alone is not sufficient. From the repository, run the exact
OpenAI-compatible verifier:

```bash
python3 llm-box/model_smoke_test.py \
  --base-url http://<model-host>:8080/v1 \
  --model <model-alias>
```

It checks the response at `choices[0]`, where OpenAI-compatible servers place
the result. StreamWatch expects:

```text
choices[0].finish_reason = tool_calls
choices[0].message.tool_calls[0].function.name = finish_cycle
```

Model listing plus a textual `<tool_call>` or `<function-calls>` response is
not sufficient. The server must be started with
`--jinja --no-skip-chat-parsing` so the model output is exposed through
OpenAI `message.tool_calls`.

When `NO_THINK=1`, the request must carry:

```json
{"chat_template_kwargs":{"enable_thinking":false}}
```

The exact StreamWatch client is covered by
`test_no_think_sends_openai_compatible_template_parameter`. A server that
replies with 512 completion tokens and no tool call is spending the budget on
reasoning and is not ready for autonomous cycles. The report's recent-cycle
rows include tool-call, duplicate-call and `finish_cycle` metrics for model
comparisons.

## Agent health

Dedicated-box service:

```bash
systemctl status streamwatch-agent --no-pager
journalctl -u streamwatch-agent -n 100 --no-pager
```

Temporary same-Mac deployment:

```bash
launchctl print "gui/$(id -u)/com.streamwatch.agent" | \
  grep -E 'state =|pid =|last exit code'
tail -80 ~/streamwatch/agent.out.log
```

When launchd finds no such service, the agent is stopped. If [it stopped itself](#the-agent-stopped-by-itself), the log's last line says so.

Healthy operation includes:

- model requests returning `HTTP/1.1 200`;
- tool calls succeeding against the Mac;
- cycle rows eventually appearing in `agent.db`;
- `report.md` being refreshed;
- new collector observations after actual playback;
- no credential or track identifiers in external-query logs.

A process being alive is not enough. The agent can be alive while no cycle finishes, so also check:

```bash
sqlite3 -header ~/streamwatch/agent.db \
  "SELECT id,mode,steps,exhausted,summary FROM cycles ORDER BY id DESC LIMIT 5;"
```

## Temporary agent on the Mac

This mode is for a remote-model test while a dedicated LLM box is being built. It adds agent and web-research processes to the music appliance, so do not use it as the permanent 24/7 design.

1. Install RateCue and turn **Monitor Apple Music** on.
2. Turn on **Remote Login** for the forced localhost SSH connection.
3. Create the private key and run the Mac installer:

   ```bash
   mkdir -p ~/streamwatch
   ssh-keygen -q -t ed25519 -N '' -f ~/streamwatch/agent-key
   RATECUE_BIN=<path-to-RateCue> ./mac/install.sh \
     "$(cat ~/streamwatch/agent-key.pub)"
   ```

4. Create and populate a virtual environment:

   ```bash
   python3 -m venv ~/streamwatch/venv
   ~/streamwatch/venv/bin/pip install -r llm-box/requirements.txt
   ```

5. Put `MAC_SSH=<your-user>@localhost`, `MAC_SSH_KEY=~/streamwatch/agent-key`, the remote `LLM_BASE_URL`, `LLM_MODEL` and `NO_THINK=1` in `~/streamwatch/agent.env`. Keep the file owner-readable only:

   ```bash
   chmod 600 ~/streamwatch/agent.env
   ```

   To use a different model later, change those settings and restart the agent, or select one in RateCue under **Developer Mode → Agent Model**. For an endpoint outside your network, read [Hosted models](SECURITY.md#hosted-models) first; the agent then defaults to `LOG_SCOPE=playback`.

6. For a foreground smoke test, source that environment and run the checked-out `llm-box/agent.py` with the venv. For unattended use, wrap those commands in a `~/streamwatch/run-agent.sh` script and a LaunchAgent that logs under `~/streamwatch/`. Name it `com.streamwatch.agent`: RateCue's Developer Mode starts and stops the agent by that name, and so does the agent when it stops itself. Do not put the LaunchAgent plist in the Git repository; it contains local paths.
7. Confirm the forced-key query, OpenAI tool call, collector smoke test and completed agent cycle before leaving it unattended.

Prefer low I/O and CPU priority (`Nice`, `LowPriorityIO`, `ProcessType=Background`) for the temporary LaunchAgent. Never move model weights or the inference service onto the collection appliance.

## End-of-session capture

Do not copy a live SQLite file directly. Use SQLite's backup command:

```bash
mkdir -p ~/streamwatch/captures/72h
sqlite3 "$HOME/streamwatch/streamwatch.db" \
  ".backup '$HOME/streamwatch/captures/72h/streamwatch.db'"
sqlite3 /opt/streamwatch/agent.db \
  ".backup '/tmp/agent.db'"
```

On the dedicated box, copy the backed-up agent database, `report.md`, `proposals/`, and the relevant service log into the same private capture directory. Record:

- start/end timestamps and revision hashes;
- RateCue, StreamWatch, macOS, Music and model version;
- model, quantization, context and host;
- output device, route, transport and intended nominal rate;
- collection gaps or service restarts;
- commands that were run during the session.

Generate checksums:

```bash
find "$HOME/streamwatch/captures/72h" -type f -exec shasum -a 256 {} \;
```

Review the deterministic counts before the prose report. Any collector gap, stale RateCue snapshot or mismatched revision downgrades claims from that interval.

## Upgrades

Dedicated box:

```bash
git pull --ff-only
sudo MAC_SSH=<mac-user>@<mac-host>.local \
  LAN_CIDR=<LAN-CIDR> ./llm-box/provision.sh
sudo systemctl restart streamwatch-agent
```

Mac collector:

```bash
git pull --ff-only
RATECUE_BIN=<path-to-RateCue> ./mac/install.sh "<agent-public-key>"
```

Verify the installed collector and gate match the checked-out source:

```bash
shasum -a 256 mac/collector.py ~/streamwatch/collector.py
shasum -a 256 mac/readonly_gate.py ~/streamwatch/readonly_gate.py
```

Do not replace either project with an unvalidated binary during active listening. If a collector upgrade changes the schema, take a SQLite backup first and run a smoke test before leaving it unattended.

## With and without a log-privacy profile

A log-privacy profile is a configuration profile that makes macOS write the private parts of log messages in full, where it normally writes `<private>`. It is listed under **System Settings → General → Device Management**, and `profiles list` shows it. StreamWatch works either way. What changes is what Music's log holds, and so what the collector reads and what the agent can ask for.

| | Without a profile (the macOS default) | With a profile |
|---|---|---|
| Formats, track boundaries, queue predictions, scoring RateCue | Works | Works the same |
| The track title in Music's `mediaFormatinfo` record | `<private>` in the log | In the log. The collector replaces it before storing the line, and the gate and the agent replace it again in every result |
| `log show` through the gate | Public fields | Everything Music logged. Its store, account and network subsystems then carry account identifiers and web addresses |
| An agent with a local model | Sees what the gate returns | Sees the same, and it stays on your network |
| An agent with a hosted model | Is sent only the playback and audio subsystems | The same filter applies. This is the case it exists for |

Both columns were run on one appliance: the profile was installed for the first three days of collection and then removed. Formats, queue predictions and scoring carried on unchanged across the removal, which took effect within minutes and needed no restart. The LosslessSwitcher-method columns (`ls_*`) have not been compared between the two.

Run without a profile unless another tool on the appliance needs one: less is written to the log, and nothing StreamWatch records depends on it. With a profile installed and a hosted model, read [Hosted models](SECURITY.md#hosted-models) first.

## Troubleshooting

### No `playback_events`

Check that Music is actually playing, Automation is allowed for `/usr/bin/python3`, and:

```bash
tail -40 ~/streamwatch/collector.err.log
/usr/bin/osascript -e 'tell application "Music" to player state'
```

### The agent repeatedly uses the same tool

The process is technically alive, but the model is not making progress. Do not trust the cycle summary. Stop or replace the model, reduce `MAX_STEPS` temporarily, and retain the collector data. Prefer a conventional instruction-following model.

### The agent stopped by itself

The last line of its log says `Stopping: the model at … has answered nothing for 4.0 hours`. The model's server was off or out of reach for all of `LLM_SILENCE_LIMIT`, and the agent does not come back by itself when the server does. Start the server, then the agent.

- **Temporary same-Mac deployment:** choose **Developer Mode → Start Agent** in RateCue, or run the command below. The agent also starts at the next login.

  ```bash
  launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.streamwatch.agent.plist
  ```

- **Dedicated box:** `sudo systemctl start streamwatch-agent`. Until then `systemctl status` shows the service as failed, with `status=69`. The agent also starts at the next boot.

For a server that is often off for longer, raise `LLM_SILENCE_LIMIT`, or set it to `0` and the agent keeps trying.

If the last line says `Stopping: the 4 cycles that MAX_CYCLES allows are done`, nothing is wrong: the agent was told to stop there, as for [a trial of another model](MODEL-SELECTION.md). Started again, it does as many more. For an agent that goes on, set `MAX_CYCLES=0` first.

### No completed cycle

Check model reachability, `NO_THINK`, token budget and `LLM_TIMEOUT`. If cycles are slow though the model is quick, look at where the host's name leads: an address on which nothing answers costs `LLM_CONNECT_TIMEOUT` with every new connection, and the IPv4 address in `LLM_BASE_URL` avoids that. The first cycle is allowed to take longer when it clones repositories. A model endpoint returning chat text is not enough if it never returns a tool call.

### `track_formats` is denied as a private column

Do not bypass the gate. Confirm the installed `collector.py` is from the same revision as `readonly_gate.py`, rebuild the view by restarting the collector, and rerun the SQL smoke query.

### High collector CPU

The expected design is a short-lived `log show` child, not a persistent `log stream`. Inspect:

```bash
launchctl print "gui/$(id -u)/com.streamwatch.collector"
pgrep -P <collector-pid> 
```

If a persistent `log stream` exists, the installed collector is stale.

### No RateCue snapshot

Run RateCue with **Monitor Apple Music** enabled and inspect:

```bash
ls -l ~/Library/Application\ Support/RateCue/menu-status.json
~/streamwatch/ratecue menu-status
```

An old or missing snapshot must remain `stale`, `no_ratecue` or unknown; it must not be reclassified as current evidence.
