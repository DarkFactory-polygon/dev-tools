# bell on a timer (macOS user LaunchAgent)

Runs `bell.py tick` every 5 minutes as the owner
(spec `docs/superpowers/specs/2026-12-19-huly-bell-design.md` §8).
The owner installs it; an agent does not.

## Prerequisites

- `~/.config/darkfactory/bell/bell.toml` (project, label, creators, repos, VMs).
- `~/.config/darkfactory/broker/vms.toml` (broker map; `merge` in `may` of the
  author VM for real merges).
- The host filter installed (`docs/runbooks/agent-vm-host-filter.md`): the broker
  refuses without it.
- The tracker launcher `~/.config/huly/huly-mcp-bell.sh`. It runs huly-mcp 0.57.0
  with a local patch (labels attached in the Huly UI live in `core:space:Workspace`,
  upstream reads only the project space; dearlordylord/huly-mcp#356) in plain
  `stdio` mode. Drop it and pass the ordinary launcher once upstream is fixed.

## Install, update, remove

```sh
sh deploy/bell/install.sh            # renders ~/Library/LaunchAgents/com.darkfactory.bell.plist, starts it
sh deploy/bell/install.sh --remove   # stops and removes it
```

`BELL_PYTHON` and `BELL_TRACKER_CMD` override the interpreter and the launcher.

## Operating

- Log: `~/.local/state/darkfactory/bell/bell.log`; state: `state.json` next to it.
- Pause: `touch ~/.config/darkfactory/bell/STOP`; resume: remove the file.
- The timer runs the devtools checkout the plist points at. A tick does nothing
  unless that checkout is on `master`, has no commit missing from `origin/master`,
  no uncommitted change and no untracked code file (`.py`, `.sh`, `.js`, ...); a
  branch or an edit there pauses the bell instead of running unreviewed code.
  Any git failure also pauses it.
- A tick holds a lock; a long author step (up to 30 min) is not doubled.
- Run once by hand: `launchctl kickstart gui/$(id -u)/com.darkfactory.bell`.
