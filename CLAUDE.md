# Sterna

KDE Plasma 6 applet and Tern plugin showing AI provider usage and coding-agent sessions. Tests: `python tests/run.py`.

Test `tern/` changes on a scratch daemon: `tern --control <sock> <dir>` with `TERN_DAEMON_SOCKET` and `XDG_STATE_HOME` pointed at scratch paths, driven by `tern ctl --control <sock>`. On the user's daemon, `ctl` input reaches their focused pane.

Before changing a subsystem, read its section in `docs/invariants.md`: the rules a change breaks silently, with the test or function that shows each. When a rule moves, update it there in the same change.
