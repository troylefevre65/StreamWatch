# Contributing to StreamWatch

The checks need Python 3.9 or later: no Music subscription, model server, SSH access or audio hardware. The DAC sensors' tests also need a Swift compiler, and are skipped without one.

1. Create a topic branch: `git switch -c your-topic`.
2. Add a focused test in [`tests/test_streamwatch.py`](tests/test_streamwatch.py) when you change parsing, the comparison views, the gate, or the agent's tools. Use a captured log line as the fixture when you add or change a pattern.
3. Run the checks from the repository root:

   ```sh
   python3 -m compileall -q llm-box mac tests
   for script in llm-box/*.sh mac/*.sh; do bash -n "$script"; done
   python3 -m unittest discover -s tests -v
   ```

   The agent's tests stub the `openai` package when it is not installed. The [workflow](.github/workflows/check.yml) runs the same commands on every push and pull request. It runs on Ubuntu, where the sensors' rule is tested and the program around it cannot be built, so run them on a Mac after a change in `mac/sensors`.
4. Share the change with its purpose, the test results, and anything you could not exercise on a live system.

## Code map

The [developer and engineer guide](DEVELOPER-ENGINEER.md) describes how these parts work and what crosses between them.

| Path | Responsibility |
| --- | --- |
| [`mac/collector.py`](mac/collector.py) | The always-on collector: log polling, playback observation, RateCue snapshots, device state, and the comparison views. Standard library only. |
| [`mac/masters.py`](mac/masters.py) | The page of the week's masters, which the collector writes for the listener at the Mac. |
| [`mac/readonly_gate.py`](mac/readonly_gate.py) | The forced SSH command: read-only SQL on a copy of the permitted tables and columns, and an allowlist of diagnostics. |
| [`mac/sensors/`](mac/sensors) | The optional DAC sensors, in Swift: the rule in `SensorRule.swift`, the camera, microphone, Core Audio and database around it in `SensorWatch.swift`, and a phone as the camera in `PhoneCamera.swift`. |
| [`llm-box/agent.py`](llm-box/agent.py) | The research agent: observation, leads, tools, findings, and proposal drafts. |
| [`mac/install.sh`](mac/install.sh), [`mac/install-sensors.sh`](mac/install-sensors.sh), [`llm-box/provision.sh`](llm-box/provision.sh) | Installation on the Mac, of the optional sensors, and on the model host. The first two stop and start their LaunchAgent with [`mac/launchd.sh`](mac/launchd.sh). |
| [`tests/`](tests) | Unit tests for all of the above. |

## Boundaries that changes must keep

Read the [charter](CHARTER.md) and the [security model](SECURITY.md) first. In short:

- StreamWatch observes. Nothing in it may control playback, write audio hardware, or set RateCue or Music preferences.
- Track titles, artists, albums, persistent IDs, device names and raw snapshots stay in the local database. The page of the week's masters names tracks too, and stays beside it on the Mac. Anything the agent can read through the gate, and anything sent to a model, GitHub or a search engine, must be free of them. A new table, view or column needs a gate test.
- The camera and the microphone belong to the optional sensors alone. No picture and no sound may be stored or sent.
- A log record, a RateCue snapshot, a device row and a DAC check each describe one thing. Do not present any of them, or a prediction, as ground truth.
- The agent drafts proposals. It does not file issues, open pull requests, or deploy code.

## Reporting

For a bug or a result from a live system, include the macOS version, the StreamWatch and RateCue revisions, and the smallest query or log excerpt that shows it. Redact track metadata, device identifiers, hostnames, addresses, paths and credentials. Do not commit databases, captures, proposals, logs or environment files; [`.gitignore`](.gitignore) excludes them.

Report a vulnerability privately, as [SECURITY.md](SECURITY.md) describes.

## License

StreamWatch contributions use the repository's [GPL-3.0-only license](LICENSE). Submit only work you have the right to license, and keep third-party names and notices with any material you add. See [NOTICE](NOTICE) for the RateCue and LosslessSwitcher attribution and the dependency licenses.
