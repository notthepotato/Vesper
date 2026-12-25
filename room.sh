#!/usr/bin/env bash
# Lets VESPER know when someone's in the room, using a CYD Human Detector on the same Wi-Fi.
#   bash room.sh            finds it at humandetector.local and sets it up
#   bash room.sh ADDRESS    or at this name or IP address (it's on the detector's screen, top right)
#   bash room.sh off        turns it off
# The deck asks the detector directly. Who comes and goes isn't saved and never leaves your network.
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '%s\n' "$*"; }
ask() {
  local ans
  read -r -p "$1 " ans || ans=""
  [[ "${ans:-$2}" =~ ^[yY] ]]
}
env_value() { sed -n "s/^$1=//p" .env | tail -n 1 | tr -d '"'"'"; }
set_env() {     # any text is safe as the value
  local tmp
  tmp="$(mktemp .env.XXXXXX)"
  chmod --reference=.env "$tmp"
  { grep -v "^$1=" .env || true; printf '%s=%s\n' "$1" "$2"; } > "$tmp"
  mv "$tmp" .env
}
restart() {
  if systemctl is-active --quiet vesper 2>/dev/null; then
    sudo systemctl restart vesper && say "VESPER restarted."
  else
    say "Start VESPER with: sudo systemctl enable --now vesper"
  fi
}

if [ ! -f .env ]; then
  say "Run install.sh first."
  exit 1
fi
if [ "${1:-}" = "off" ]; then
  set_env VESPER_SENSOR ""
  restart
  say "The room sensor is off."
  exit 0
fi

URL="${1:-$(env_value VESPER_SENSOR)}"
URL="${URL:-humandetector.local}"
case "$URL" in http://*|https://*) ;; *) URL="http://$URL" ;; esac
URL="${URL%/}"
case "$URL" in *[[:space:]\"\'\\]*) say "That doesn't look like an address."; exit 1 ;; esac
PASS="$(sed -n 's/^VESPER_SENSOR_PASSWORD=//p' .env | tail -n 1)"      # as it is: it may have quotes in it

# prints: ok, password, name, radar, other or none. The password goes in on stdin, so it's in no process list.
try() {
  printf '%s' "$PASS" | python3 -c '
import base64, json, sys, urllib.error, urllib.request
req = urllib.request.Request(sys.argv[1] + "/api/status")
pw = sys.stdin.read()
if pw:
    req.add_header("Authorization", "Basic " + base64.b64encode(("admin:" + pw).encode()).decode())
try:
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=8) as r:
        st = json.loads(r.read(32000))
    st["present"], st["history"]
    print("ok" if st["radar"]["ok"] else "radar")
except urllib.error.HTTPError as e:
    print({401: "password", 403: "name"}.get(e.code, "other"))
except OSError:
    print("none")
except (ValueError, KeyError, TypeError):
    print("other")
' "$URL"
}

say "==> Looking for the detector at $URL"
GOT="$(try)"
if [ "$GOT" = "password" ]; then
  say "    It needs its password: on its screen, tap the gear, Wi-Fi, Open on your phone. If you set your own, use that."
  read -r -s -p "    Password: " PASS || PASS=""
  say ""
  GOT="$(try)"
fi
case "$GOT" in
  ok) say "    Found it." ;;
  radar) say "    Found it, but its radar isn't answering. Check the radar's wires; VESPER will use it once that works." ;;
  password)
    say "    It didn't take that. After a few wrong ones the detector refuses every password for 30 seconds,"
    say "    so wait a moment, then run this again."
    exit 1 ;;
  name) say "    It only answers to its own name or IP address. Use the one at the top right of its screen: bash room.sh 192.168.1.50"; exit 1 ;;
  other) say "    Something answered there, but it isn't a Human Detector."; exit 1 ;;
  *)
    say "    Nothing answered. The detector has to be on your home Wi-Fi (Settings > Wi-Fi > Home on its screen)."
    say "    If it is, run this again with the address from the top right of its screen: bash room.sh 192.168.1.50"
    exit 1 ;;
esac
set_env VESPER_SENSOR "$URL"
set_env VESPER_SENSOR_PASSWORD "$PASS"
if [ "$(env_value VESPER_VOICE)" = "on" ]; then
  say ""
  say "Alerts that go off while the room is empty are now said again when someone comes in, between 8 AM and 10 PM."
  if ask "Should VESPER also say \"Welcome back\"? [y/N]" n; then
    set_env VESPER_GREET on
  else
    set_env VESPER_GREET off
  fi
else
  say "Set up voice with voice.sh too, and it repeats alerts you missed when you come back."
fi
restart
say "Done. Try: \"Is anyone in the room?\""
