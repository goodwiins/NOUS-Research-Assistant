#!/bin/bash
# Only the dashboard. Never run the deployment or backup installers here.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
dest="$HOME/nous/dashboard"
agent=com.nous-home.dashboard
plist="$HOME/Library/LaunchAgents/$agent.plist"
domain="gui/$(id -u)"

mkdir -p "$dest" "$HOME/Library/LaunchAgents"
for file in server.py index.html dashboard.css dashboard.js; do
    install -m 600 "$file" "$dest/$file"
done
/usr/bin/python3 -I - "$dest/server.py" "$agent" "$plist" <<'PY'
import pathlib, plistlib, sys
script, label, path = sys.argv[1:]
plist = pathlib.Path(path)
config = {
    "Label": label,
    "ProgramArguments": ["/usr/bin/python3", "-I", "-B", script],
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
    "ThrottleInterval": 30,
    "ProcessType": "Background",
}
tmp = plist.with_suffix(".tmp")
tmp.write_bytes(plistlib.dumps(config))
tmp.replace(plist)
PY
plutil -lint "$plist"
if launchctl print "$domain/$agent" >/dev/null 2>&1; then
    launchctl bootout "$domain/$agent"
    for _ in {1..25}; do
        launchctl print "$domain/$agent" >/dev/null 2>&1 || break
        sleep 0.2
    done
fi
launchctl bootstrap "$domain" "$plist"
for _ in {1..15}; do
    if curl -fsS --noproxy '*' --max-time 2 http://127.0.0.1:8765/ 2>/dev/null | grep -q '<title>NOUS Mac mini</title>'; then
        echo "Dashboard ready at http://127.0.0.1:8765/"
        exit 0
    fi
    sleep 1
done
echo "Dashboard did not start. Check launchctl print $domain/$agent" >&2
exit 1
