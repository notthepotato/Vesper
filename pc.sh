#!/usr/bin/env bash
# Lets VESPER control your PC: lock, sleep, open apps, volume, music, and commands you say yes to.
#   bash pc.sh        shows the pairing code for the VESPER PC app (makes a key the first time)
#   bash pc.sh new    makes a new key, so the old code stops working
#   bash pc.sh off    turns PC control off
# The PC connects straight to this deck. Nothing goes through anyone else's server.
set -euo pipefail
cd "$(dirname "$0")"
umask 077

say() { printf '%s\n' "$*"; }
env_value() { sed -n "s/^$1=//p" .env | tail -n 1 | tr -d '"'"'"; }
set_env() {
  if [ -n "$(tail -c 1 .env)" ]; then echo >> .env; fi     # a last line without its line break
  if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi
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
  set_env VESPER_PC_KEY ""
  restart
  say "PC control is off. You can close VESPER PC on your computer too."
  exit 0
fi

changed=0
# The CYBERDECK installer offers to let only the deck itself reach VESPER. The PC couldn't connect then.
case "$(env_value VESPER_HOST)" in
  127.* | localhost | ::1)
    say "VESPER only listens to this deck right now, so your PC can't reach it."
    ans=""
    read -r -p "Let other devices on your network connect? They still need the pairing code or password. [Y/n] " ans || ans=n     # nobody there to ask
    case "${ans:-y}" in
      [yY]*) set_env VESPER_HOST 0.0.0.0; changed=1 ;;
      *) say "Left as it is. Run this again when you want to connect your PC."; exit 1 ;;
    esac ;;
esac
KEY="$(env_value VESPER_PC_KEY)"
if [ -z "$KEY" ] || [ "${1:-}" = "new" ]; then
  KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  set_env VESPER_PC_KEY "$KEY"
  changed=1
fi
if [ "$changed" = 1 ]; then restart; fi
PORT="$(env_value VESPER_PORT)"
# the ways to reach this deck, best first: Tailscale (works anywhere), its name, its address on this network
CODE="$(KEY="$KEY" PORT="${PORT:-8765}" TS="$(tailscale ip -4 2>/dev/null | head -n 1 || true)" \
  IPS="$(hostname -I 2>/dev/null || true)" python3 - <<'PY'
import base64, json, os, socket
hosts = [os.environ["TS"].strip(), socket.gethostname().split(".")[0] + ".local"]
hosts += [ip for ip in os.environ["IPS"].split() if ":" not in ip and not ip.startswith(("172.17.", "127."))]
urls = [f"http://{h}:{os.environ['PORT']}" for h in dict.fromkeys(hosts) if h]
print("VPC1." + base64.urlsafe_b64encode(json.dumps({"u": urls, "k": os.environ["KEY"]}).encode()).decode().rstrip("="))
PY
)"
say ""
say "1. On your PC, get VESPER PC:"
say "   Windows: https://github.com/notthepotato/Vesper/releases/latest/download/VesperPC.exe"
say "   Linux:   python3 pc/vesper_pc.py  (from a copy of this folder)"
say "2. Paste this pairing code into it and press Pair. Keep it private, like a password:"
say ""
say "$CODE"
say ""
say "Then try: \"Vesper, how's my PC doing?\""
