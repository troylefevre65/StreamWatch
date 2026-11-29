# Changelog

Notable changes to StreamWatch. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-11-29

Works with RateCue 0.2.0 and earlier.

### Added

- `queue_prediction_metrics`: Music's own advance notice of a queue item's format, when it queues the item and when it starts buffering it, scored against the item's first decoder report. A database that predates the table is scored once from the log lines it already holds.
- The gate allows RateCue's read-only `decoder-status` command.
- The collector reads the displayed format from the explicit fields RateCue 0.2 publishes, and understands both the new (`96 kHz / 24-bit`) and the earlier (`96k / 24`) menu title.
- A license (GPL-3.0-only), a notice with attribution and dependency licenses, contribution guidelines, a code of conduct, issue and pull request templates, SPDX identifiers in every source file, and this changelog.

### Changed

- `track_formats` selects the decoder report by when it was logged, which is the audible boundary, instead of by when Music began buffering the item.
- `ratecue_*` is the last snapshot taken while the track was current.
- A decoder report with a rate and no depth is recorded as a lossy rendition. For such a play, displaying no depth is a `match` and displaying one is a `MISMATCH`.

### Fixed

- `track_formats` credited the next track's first RateCue snapshot to the track that had just ended, because it took the collector's late observation of a track change for the boundary. Over two days it reported 194 of 427 plays as unknown and 6 as mismatches, where RateCue had ended 139 of 399 plays without a depth and had published no wrong lossless depth.
- Two track starts recorded for one play: Music showing the previous track with the new position for a moment at a boundary, and a play recorded again after a collector restart.
- A same-track restart is recorded once a second poll confirms it, with the time of the first.

## [0.1.0] - 2026-11-27

First public release: the collector, the read-only SSH gate, the research agent, the three-way comparison, and best-effort sequence prediction metrics.

[0.2.0]: https://github.com/troylefevre65/StreamWatch/compare/df856e0...main
[0.1.0]: https://github.com/troylefevre65/StreamWatch/commits/df856e0
