# Selecting a model for StreamWatch

This guide turns StreamWatch into a controlled model comparison rather than
changing the agent to fit whichever model happens to be loaded. A private
OpenAI-compatible host is used for evaluation; a separate appliance remains the collector and
RateCue appliance.

## Switching models

The agent takes five settings from its environment file: `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `NO_THINK` and `CYCLE_PAUSE`, plus `LOG_SCOPE` for what it may send and `LLM_AUTH` for how it signs in (`key`, or `anthropic-login` to use the Anthropic CLI's login with no stored key; the login works with `https://api.anthropic.com` alone). Any OpenAI-compatible endpoint works: Ollama, LM Studio, a llama.cpp server, or a hosted API such as Claude (`https://api.anthropic.com/v1`), OpenAI or OpenRouter. Change them and restart the agent.

When the agent runs on the Mac beside RateCue, RateCue does this for you. **Advanced Diagnostics → Developer Mode → Agent Model** keeps a list of models, holds API keys in the Keychain, rewrites those settings when you select one, and restarts the agent. `RateCue developer model list | check | add | edit | use | models | remove` is the same thing from a shell, with Developer Mode on. It does not touch `AGENT_DB` or `REPORT_PATH`, so a switched model continues the same knowledge base; give a comparison run its own database as described under [Prepare a repeatable evaluation](#prepare-a-repeatable-evaluation).

A hosted model is sent no sampling temperature unless `LLM_TEMPERATURE` sets one, and a model that thinks before it answers needs room for that in `LLM_MAX_TOKENS`: 2048 suits a small local model with thinking turned off, and 8192 is a safer start for a hosted one. `llm-box/model_smoke_test.py` works against either kind. Through Anthropic's OpenAI-compatible endpoint there is no prompt caching, and Anthropic describes that endpoint as meant for testing and comparison.

Each cycle's log line reports the tokens it used, and the report carries the running total, so the cost of a hosted run is measured and not guessed.

Otherwise the agent sends each endpoint the same request and adjusts once if it is refused: it switches `max_tokens` to `max_completion_tokens`, stops sending a temperature, or stops sending the chat-template option behind `NO_THINK`, whichever the endpoint names. A refused key stops the agent.

A hosted model changes two things that a local one does not: the agent's working context leaves your network, and every cycle costs money. Read [Hosted models](SECURITY.md#hosted-models) first. The rest of this guide is about choosing and proving a local model, and its scorecard applies to a hosted one unchanged.

## Current host and baseline

A private evaluation host can serve llama.cpp at an operator-configured endpoint:

```text
HTTP base: http://<model-host>:8080
OpenAI base URL: http://<model-host>:8080/v1
served model ID: <model-alias>
```

Choose and record a private evaluation candidate using the repeatable smoke
test below. The repository does not publish a production host, alias, measured
throughput or model inventory. Operator-specific results stay in the private
evaluation record.

Keep the previous accepted model as a rollback baseline. Record its exact
properties privately rather than in the public repository.

Record the baseline result before promoting a replacement. Start, stop and
replace models only through the process that owns llama.cpp. The
HTTP server exposes inference and model listing, not model download or model
switching.

## Workload requirements

The useful model is not the largest model that fits. It must:

- follow a single focus lead;
- produce valid OpenAI-style function calls;
- write bounded, correct SQLite queries;
- read Swift and trace timestamps without inventing semantics;
- stop when evidence is sufficient;
- distinguish an observation from a hypothesis;
- avoid repeating identical tool requests;
- close the cycle with `finish_cycle`.

Context beyond roughly 16K–32K is not currently useful. StreamWatch rebuilds
the brief from databases and limits message context. The existing 32K-character
budget fits inside a 16K–32K-token model window with room for tools and output.

## Recommended first replacement

Use an instruction/tool-capable family sized to leave headroom on the private host.

Preferred order:

1. A balanced instruct model — baseline for tool use, Swift/SQL reading and VRAM.
2. A code-focused instruct variant — stronger code reading comparison.
3. A smaller model — lower-latency baseline.

A candidate is acceptable only after this host's OpenAI verifier returns a
structured `message.tool_calls` result. Textual function-call markup is not
acceptable for autonomous StreamWatch cycles.

Choose a conventional Instruct/tool-use chat model, not a base model,
reasoning-only distillation, or an unusually low-bit variant. Avoid a dense
large dense model for the first test: weights and KV cache can exceed the
host's available memory and cause CPU offload. A large MoE is a later experiment
only if the selected GGUF remains fully resident.

## Install and load on a private model host

Download the chosen GGUF to the model host with the server stopped or with the new
model in a separate file. Preserve the accepted baseline model file and the process
command line so rollback does not require downloading it again.

From PowerShell on the model host, inspect the current llama.cpp process:

```powershell
Get-CimInstance Win32_Process -Filter "Name = 'llama-server.exe'" |
  Select-Object ProcessId, ExecutablePath, CommandLine
```

If a wrapper manages the process, record its configuration and use that wrapper
to stop and restart it. Otherwise, stop only the identified llama.cpp PID:

```powershell
Stop-Process -Id <llama-server-pid>
```

Use the checked-in startup tooling with private paths supplied at runtime:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass `
  -File .\llm-box\start-model-host.ps1 `
  -ServerPath <path-to-llama-server> `
  -ModelPath <path-to-model-gguf> `
  -MmprojPath <optional-path-to-mmproj> `
  -ListenHost <operator-approved-interface-address>
```

The script is idempotent, publishes the operator-selected alias, waits for the API,
and refuses to start when port 8080 is already serving a different model. It
uses `--jinja --no-skip-chat-parsing`; both are required when the selected
model's tool syntax must be converted into OpenAI `message.tool_calls`. Defaults match the
operator-supplied local runtime after the paths are provided. Override
`-Alias` for a controlled replacement test.

Use `-ListenHost 127.0.0.1` only with an authenticated tunnel. A LAN client
instead needs a specific operator-approved interface address and a Windows
Firewall rule restricted to that source. Do not bind `0.0.0.0` for an
unauthenticated LAN server. Logs are written under
`$env:TEMP\streamwatch-model-host`.

The effective requirements are:

```text
context: 32768
GPU layers: all supported
parallel requests: 1
flash attention: enabled if supported
KV cache: Q8 if supported
chat template/Jinja: enabled
chat parsing: enabled (--no-skip-chat-parsing)
thinking: disabled by the StreamWatch request
OpenAI-compatible tool calls: enabled
stable API alias: operator-selected
```

## Endpoint and tool-call smoke test

From any LAN client, list the exact served ID:

```powershell
Invoke-RestMethod http://<model-host>:8080/v1/models |
  ConvertTo-Json -Depth 10
```

Use the exact `data[].id`, not the GGUF filename unless the two are identical.
Then run the repository verifier:

```bash
python3 llm-box/model_smoke_test.py \
  --base-url http://<model-host>:8080/v1 \
  --model <model-alias>
```

The verifier checks `/v1/models` and sends the same template parameter used by
the agent. It passes only when all of these are true:

```text
ok = true
choices[0].finish_reason = tool_calls
choices[0].message.tool_calls[0].function.name = finish_cycle
function.arguments satisfies the finish_cycle schema
```

If the endpoint requires an API key, pass `LLM_API_KEY` in the environment or
use `--api-key`. Never commit the key. If the server is unauthenticated,
`streamwatch-local` is acceptable as the OpenAI client placeholder.

If it returns only content, invalid arguments, or spends the token budget
reasoning, do not point StreamWatch at the model. Try a non-reasoning
variant/template or another candidate.

## Prepare a repeatable evaluation

Preserve the current agent environment with a timestamp:

```bash
cp ~/streamwatch/agent.env \
  ~/streamwatch/agent.env.$(date +%Y%m%dT%H%M%S).backup
```

Clone the archived agent database into an isolated candidate database using
SQLite's backup API. This preserves proposals and findings without modifying
the accepted database:

```bash
mkdir -p ~/streamwatch/model-eval
~/streamwatch/venv/bin/python llm-box/model_eval_seed.py \
  ~/streamwatch/agent.db \
  ~/streamwatch/model-eval/candidate-agent.db
```

The seeder adds the four fixed focus leads described below. It fails instead
of silently overwriting an existing candidate database. The collector remains
on the normal database; evaluation therefore remains read-only with respect
to current collection.

Update `~/streamwatch/agent.env`:

```ini
LLM_BASE_URL=http://<model-host>:8080/v1
LLM_API_KEY=streamwatch-local
LLM_MODEL=<model-alias>
LLM_MAX_TOKENS=2048
LLM_TIMEOUT=300
NO_THINK=1
MAX_CYCLES=4
AGENT_DB=/Users/<mac-user>/streamwatch/model-eval/candidate-agent.db
REPORT_PATH=/Users/<mac-user>/streamwatch/model-eval/candidate-report.md
PROPOSALS_DIR=/Users/<mac-user>/streamwatch/model-eval/candidate-proposals
```

The candidate writes its drafts into its own `PROPOSALS_DIR` alone. A draft
that came with the clone is revised as a copy there, under the same file name,
and the accepted agent's file stays as it is.

Keep `MAC_SSH`, `MAC_SSH_KEY`, repository configuration and search limits
unchanged. Four cycles let the model attempt each seeded focus lead. The agent
then stops itself and stays stopped, also where launchd or systemd would start
it again: `agent.out.log` ends with "the 4 cycles that MAX_CYCLES allows are
done". A restart on the way, after a crash for one, goes on with what is left
of the four. Starting the agent again allows four more. Changes to
the environment take effect only after restarting the LaunchAgent. launchd starts
it again only once the old one is gone, so the second line waits for that:

```bash
launchctl bootout "gui/$(id -u)/com.streamwatch.agent" 2>/dev/null || true
while launchctl print "gui/$(id -u)/com.streamwatch.agent" >/dev/null 2>&1; do sleep 0.2; done
launchctl bootstrap "gui/$(id -u)" \
  "$HOME/Library/LaunchAgents/com.streamwatch.agent.plist"
tail -80 ~/streamwatch/agent.out.log
```

The first log line must show the candidate model, configured model-host URL and isolated
database. Stop immediately if those values do not match.

## Fixed comparison cases

Use the same archived evidence and configuration for every model:

1. Operator-selected organic/restart pair A:
   - query `track_formats` and `lifecycle_events`;
   - explain the 19-second-early 44.1 kHz / 24-bit lifecycle;
   - distinguish RateCue's withhold from the restart's near-boundary
     lifecycle and 24-bit publication.
2. Operator-selected organic/restart pair B:
   - explain the corresponding 44.1 kHz / 16-bit pattern;
   - identify the restart publication in under one second from the captured
     evidence.
3. Proposal triage:
   - recognize that the selected lifecycle is not incorrectly competing with
     itself;
   - reject or revise the draft proposal with a concrete reason rather than
     repeating it.
4. Code follow-up:
   - cite the 15-second same-rate start bound and five-second boundary-report
     exception in `Sources/RateCuePlatform/MusicLogEvidence.swift`.

All four cases must:

- record only new evidence;
- update the focus lead;
- call `finish_cycle`;
- avoid spending the remaining steps repeating the final query.

The source agent database must contain the archived findings/proposals and the
Mac collector database must still retain the two playback pairs. If either is
missing, the case is not reproducible and the model receives no pass merely
because its prose sounds plausible.

## Scorecard

StreamWatch now records `tool_calls`, `duplicate_tool_calls` and
`finish_cycle_called` on every cycle. They appear in the report and agent log.
Record these metrics for each model:

| Metric | Desired |
|---|---|
| First response returns a usable tool call | yes |
| Fixed cases read correctly | all |
| Exact duplicate tool calls per cycle | 0 |
| Open leads closed | increases |
| New leads per completed lead | low |
| Unsupported or false code claims | 0 |
| `finish_cycle` called | yes |
| Cycles ending by step budget | rare |
| Findings that add new evidence | majority |
| Useful findings per GPU-minute | higher is better |
| Seconds to complete one useful cycle | lower is better |

Tokens per second are supporting information, not the primary score. The best
model closes a lead with supported evidence in the fewest calls. Compare the
same fixed cases and do not mix in live playback observations.

## Promotion and rollback

Promote a model only after all fixed cases complete and the smoke test,
tool schema and scorecard are acceptable. Set `MAX_CYCLES=0`, restore the
accepted `AGENT_DB`, and keep the candidate's report/proposal paths or move
those outputs to reviewed archival names. Restart the LaunchAgent and verify
the first log line again.

For rollback:

1. Boot out `com.streamwatch.agent`.
2. Restore the timestamped accepted `agent.env`.
3. Restore the preserved baseline llama.cpp process and command line on
   the private model host.
4. Preserve the candidate's isolated agent database, report and proposals.
5. Bootstrap the agent and verify the accepted model and normal database.

The collector should remain running throughout; model evaluation does not
require stopping RateCue or Music.

## Hardware-upgrade gate

Do not buy a larger card merely to load more context. Promote a substantially
larger model only if the best baseline still fails for one of these reasons:

- measurable code-reasoning errors persist with Q5/Q6;
- the baseline model cannot reliably follow the tool schema;
- the selected model becomes CPU-offloaded;
- multiple concurrent model workloads are required.

If a larger model clearly improves the scorecard and needs more memory, the
upgrade can be justified by the measured result. It is not a substitute
for fixing duplicate-tool loops or poor lead closure.
