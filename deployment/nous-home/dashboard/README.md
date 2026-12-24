# NOUS Mac mini dashboard

The dashboard observes the live `nous-home` deployer. It serves a read-only
page and a JSON snapshot at `/api/status` using the macOS Python 3 standard
library. It has no Docker, GitHub API or database dependency. The listener
is limited to IPv4 loopback. Any local account on the host can access it.
Do not publish it through the application tunnel.

## Open the dashboard

On the Mac mini, visit http://127.0.0.1:8765/. From another trusted Mac
with SSH access, keep the following tunnel open and visit the same address
on that Mac. Substitute the mini's SSH name and account as needed.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 user@mini.local
```

## Run and install

From this directory, preview with `/usr/bin/python3 -I -B server.py --port 18765`.
For fixtures, pass `--root` with a test directory containing `state/` and `logs/`.
Stop a preview with Ctrl-C.

On the Mac mini, run `./install.sh` as the signed-in owner to install or update
only the dashboard. It copies the four runtime files to `~/nous/dashboard`
and registers the separate `com.nous-home.dashboard` login agent.
Updates to the app or the deployer leave this copy alone. To unload it and
disable future launches, run the following as the same user.

```bash
launchctl bootout "gui/$(id -u)/com.nous-home.dashboard"
mv "$HOME/Library/LaunchAgents/com.nous-home.dashboard.plist" "$HOME/nous/dashboard/"
```

## Reading the page

- The page refreshes every 30 seconds while visible. Service health comes from
  `state/nous_home.prom` every two minutes. A failed check, maintenance, pause,
  disconnect or reading over five minutes old makes the displayed states last known.
  Celery beat has no health probe. Its status reflects whether it is running.
- The timeline reads up to 80 monitor events from the last 2 MiB of
  `logs/deployer.log`. Totals cover the lifetime of the metrics file. A request
  alone cannot confirm recovery. The page pairs a later healthy observation
  with the latest request for that service. An intervening release breaks the
  link for app containers.
- The latest deployment duration comes from metrics. Earlier durations use
  matching start and finish timestamps when both remain in the log. The chart
  shows up to six measured attempts. Missing history stays unavailable.
- The current commit, snapshot dates and restore result come from the deployer
  state files. A full backup older than 30 hours is flagged. The disk warning
  uses the deployer's default 15 GiB threshold. Host figures are sampled on
  demand, at most once every 25 seconds. Memory includes filesystem cache.
