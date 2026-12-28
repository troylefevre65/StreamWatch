# StreamWatch charter

## Mission

Improve RateCue through continuous, read-only, long-tail investigation of Apple Music playback-format evidence. StreamWatch exists to discover repeatable gaps, timing anomalies and attribution errors that controlled short tests can miss. It is not a playback controller, source-format authority or replacement for RateCue's deterministic detection.

## Definition of success

Success is a durable body of evidence that identifies:

- which Apple Music sample-rate and bit-depth signals recur;
- when those signals agree or disagree;
- which playback transitions produce missing, stale or competing evidence;
- whether a pattern follows Music/macOS, Core Audio, the device path or RateCue logic;
- which explanation can be tested and falsified in RateCue;
- what remains unknown after investigation.

The primary outputs are a reproducible scorecard, timestamped observations, sourced findings, answerable leads and human-reviewed proposal drafts. A persuasive model answer is not success by itself.

## Collector charter

The collector shall:

- remain independent of model availability;
- observe Music playback, Music's bounded audio-format log evidence, RateCue snapshots and output-device state;
- where the operator has installed the optional sensors, observe the DAC's own lights and relay, and keep neither pictures nor sound;
- preserve timing and provenance needed to reconstruct each comparison;
- detect repeated playback, position rollback, resume and track transitions;
- measure best-effort one- and two-track sequence/format predictions while keeping persistent IDs local;
- bound collection cost, database growth and retained raw logs;
- degrade to unknown when an evidence source is missing, stale or ambiguous;
- retain private metadata only in the local operator database, and in the page of the week's masters beside it, which only the operator can read.

The collector shall not:

- switch audio hardware;
- set RateCue or Music preferences;
- control playback;
- treat a device's nominal rate or LED as source-format proof;
- treat a historical prediction as permission to prepare or switch audio hardware;
- infer a missing bit depth without accepted evidence.

## Research-agent charter

The agent shall:

1. Observe new `track_formats` rows and create prioritized, non-duplicate leads.
2. Work on one focus lead per cycle.
3. Prefer local observations, source code and documented primary evidence before general web claims.
4. Use DuckDuckGo and GitHub to discover corroboration, alternate explanations, related implementations and known regressions.
5. Record one supported claim per finding, including evidence, source and an honest confidence label.
6. Distinguish direct observation, code inference, external corroboration and unresolved hypothesis.
7. Close a lead as `done` or `dead_end` when warranted, leaving a useful note for the next cycle.
8. Draft a RateCue proposal only when evidence supports a specific, testable change.

The agent shall not:

- modify RateCue, Music, macOS, playback or audio hardware;
- file a GitHub issue, merge a pull request or deploy code automatically;
- treat Music's decoder report as independent ground truth;
- treat a RateCue estimate or posterior as a calibrated confidence claim;
- treat a forum post, model assertion or search snippet as proven fact;
- place private track, device, credential or local-path data in an external query;
- issue a proposal without the affected RateCue files and a falsifiable test;
- repeat an identical query indefinitely instead of recording uncertainty and ending the cycle.

## Evidence doctrine

Evidence is strongest when it is:

- tied to a playback ID and exact time range;
- repeatable across similar transitions or rate/depth combinations;
- consistent with an independent local observation;
- explained by a specific current code path;
- corroborated by a primary source;
- preserved with enough provenance to replay the comparison.

No single evidence class proves end-to-end source format or bit-perfect delivery. A Music log describes Music's own decoder state; a RateCue snapshot describes RateCue's publication; a DAC/device row describes the selected nominal path; external research supplies context. Unknown and conflict remain valid outcomes.

## Allowed outputs

StreamWatch may produce:

- `report.md` and scorecard summaries;
- the page of the week's masters, for the listener at the Mac: it names tracks and does not leave the Mac;
- SQLite findings, leads, observations and cycle records;
- draft RateCue issue bodies in `proposals/`;
- research notes with source links;
- read-only, checksummed session captures.

It may not publish or file those outputs without human review.

## Human approval boundary

A person must:

- verify the deterministic observations behind a finding;
- check the implicated RateCue revision and source;
- reject stale, misattributed or non-reproducible examples;
- decide whether a proposal is a bug, a test gap, a research lead or no action;
- create or approve any GitHub issue or pull request;
- preserve RateCue's switching and qualification gates.

StreamWatch may recommend. It may not authorize a source-format qualification, hardware write, automatic switch, production change or public claim.

## Operating charter

During a long session, collection continues if the model is unavailable. If the collection path is unhealthy, research conclusions from that interval are downgraded. The agent may retry transient model, network, GitHub and search failures, but it must surface failures in logs rather than silently converting them into successful outcomes.

At the end of a 72+ hour capture, each candidate finding is categorized as:

1. **Act now:** reproducible RateCue defect with a bounded test.
2. **Instrument next:** plausible problem lacking a decisive observation.
3. **Research next session:** external or device behavior that needs more coverage.
4. **Close:** disproven, unobservable or outside RateCue's purpose.

That review process is the charter's final deliverable.
