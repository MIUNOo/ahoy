## What this changes

<!-- One or two sentences: what and why. Link the issue if there is one. -->

## How it was tested

<!-- Which suites you ran, and anything you checked by hand (on an iPhone, on the Mac, which provider). -->

- [ ] `python -m pytest -q` passes in `voice_gateway/`
- [ ] `python -m pytest -q` passes in `task_server/`
- [ ] Swift unit tests pass (`xcodebuild test -project apps/Speech2Agent/Speech2Agent.xcodeproj -scheme Speech2Agent -destination 'platform=macOS'`), if the app changed

## Checklist

- [ ] I have read [CONTRIBUTING.md](https://github.com/MIUNOo/ahoy/blob/master/CONTRIBUTING.md) and will sign the [CLA](https://github.com/MIUNOo/ahoy/blob/master/CLA.md) when the bot asks (first pull request only).
- [ ] New source files start with an `SPDX-License-Identifier: AGPL-3.0-only` line.
- [ ] No secrets, tokens, Team IDs, host names, IP addresses or personal paths in the diff, logs or screenshots.
