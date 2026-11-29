## Purpose

<!-- What does this change and why? -->

## Validation

- [ ] `python3 -m unittest discover -s tests` passes
- [ ] A focused test covers a changed pattern, view, gate rule or agent tool
- [ ] Nothing the agent can read or send carries track metadata, device identity, paths or credentials
- [ ] StreamWatch still only observes: no playback control, device writes or preference changes

## Not exercised on a live system

<!-- Collector, gate, agent or model-host behavior you could not run. -->
