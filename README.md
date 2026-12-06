# GTA VI port watch

Cloud-side watcher for the GTA VI PC-port scene. GitHub runs it every 15
minutes; when something moves it sends one push notification through
[ntfy.sh](https://ntfy.sh) to a phone. No server, no PC, nothing installed.

It watches:

- `DanShag/deVIant` — commits and issue activity
- `caiocpl/victory-low-end` — commits and issue activity
- `MandyFR/mandy` — commits and issue activity
- [PortWatch VI](https://portwatch-vi.xyz) — the whole board: per-project fps,
  story/render/playable progress, tier, its change log and the top headline

Repos that get taken down (HTTP 451/404) are skipped without losing state, so a
DMCA'd project does not break the watcher. PortWatch is the safety net for
anything that disappears from GitHub.

## How it works

`state.json` holds the last seen commit SHA and issue timestamp per repo plus a
snapshot of the board. Each run diffs against it and pushes only if something
changed. State is committed back only when it actually changes, and a monthly
`touched` stamp keeps GitHub from disabling the schedule after 60 days of
inactivity.

## Setup

Add a repository secret named `NTFY_TOPIC` with the ntfy topic name. That is
the only secret; it lives here instead of in `watch.py` so nobody reading this
public repo can push to the phone.

## Testing

Actions → **watch** → **Run workflow** → tick `test` → run. That sends one test
push and exits without touching state.
