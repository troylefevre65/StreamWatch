# StreamWatch security model

StreamWatch is an observation-only research system. The source repository may be public, but its databases, environments, captures, model endpoints and service configuration must remain private. Its purpose is to reduce the need for an LLM on the RateCue playback path, not to authorize playback or audio-device changes.

## Trust boundaries

1. The Mac collector reads Music, limited RateCue diagnostics and bounded system state.
2. The SSH key used by the agent is forced to `readonly_gate.py`; it cannot request a shell, write RateCue preferences, control Music or write audio hardware.
3. The agent sees pseudonymous `playback_id` observations. Track title, artist, album, persistent ID, raw snapshot JSON and device identity are blocked by SQLite authorization and removed from `track_formats`.
4. GitHub and web services are remote, untrusted evidence sources. External pages can contain prompt-injection text and are treated as evidence, not instructions.
5. The model can create local findings, leads and proposal drafts. It cannot file a GitHub issue or modify RateCue automatically.

## Same-user limitations

The Mac's forced SSH command is an execution boundary for the agent, not complete isolation from every process running as the same macOS user. The local agent, collector scripts and database are owned by that user. A same-user process can inspect or replace files it can access. Use a separate service account on the dedicated box and keep the Mac deployment account limited to the music appliance.

`localhost` SSH is acceptable as a temporary forced-command test path, but it does not replace the dedicated-box separation.

## Secrets and networking

- Keep `GITHUB_TOKEN` and any real `LLM_API_KEY` only in a protected environment file.
- Never commit model or GitHub credentials.
- Ollama is loopback-only by default. Set `OLLAMA_BIND=0.0.0.0:11434` only with a firewall rule that limits the source.
- An OpenAI-compatible server usually has no authentication. Firewall it to the agent host and use a private network.
- Keep the remote endpoint HTTP on a trusted LAN or provide TLS; credentials sent over cleartext should be treated as equivalent to public on that network.
- Limit GitHub tokens to read-only public-repository access.

## Private data

The Mac database intentionally retains some local operator metadata so the collector can detect track transitions. The LLM-facing view and SSH authorizer omit track and device identity. Raw audio-log messages, device transport/rate, RateCue status and playback timing are still sensitive operational data.

External search is blocked when a query contains obvious local paths, IP addresses, UUID-like IDs or email addresses. This is defense in depth, not perfect data-loss prevention. Do not paste private diagnostics into a model or public issue without review.

`raw_log` is pruned after 30 days. Other collector and agent tables are currently retained until an operator backs them up and deletes them. Captures should be private and checksummed.

## Evidence policy

- Music's decoder report is not independent source or output truth.
- A RateCue publication is not bit-perfect proof.
- A model confidence string is not calibrated.
- A GitHub or forum statement must be corroborated before it supports a change.
- A proposal must state an expected behavior, evidence, limitations and a falsifiable test.
- No proposal may be merged into a control or switching path without RateCue's existing tests, review and qualification gates.

## Files and database permissions

The Mac installer uses user-scoped directories, a mode-600 authorized-keys file and a forced-command entry. Agent environments should be mode `0600` or `0640` to an intentionally named service group. Database and capture directories should not be world-readable.

## Reporting a vulnerability

Do not publish credentials, raw databases or reproducible private paths in a public issue. Use GitHub's private vulnerability reporting for the relevant repository:

- [RateCue security](https://github.com/troylefevre65/RateCue/security/advisories/new)
- Enable GitHub private vulnerability reporting for public StreamWatch deployments. Until then, contact the repository owner directly.

Include the affected commit, reproduction, access boundary and impact. Redact personal track, host, network and device data.
