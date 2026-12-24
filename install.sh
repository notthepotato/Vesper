#!/usr/bin/env bash
# VESPER installer for a Raspberry Pi 5 / cyberdeck (64-bit Raspberry Pi OS). Run from the project folder:
#   bash install.sh
# Safe to run again: it updates the Python packages and keeps your .env.
set -euo pipefail
cd "$(dirname "$0")"
DIR="$PWD"
ME="$(id -un)"

case "$(uname -m)" in
  aarch64 | x86_64) ;;
  *)
    echo "VESPER needs a 64-bit system (found $(uname -m))."
    echo "On a Pi, flash the 64-bit Raspberry Pi OS; the Claude Agent SDK has no 32-bit ARM build."
    exit 1
    ;;
esac

echo "==> Installing system packages"
if dpkg -s python3-venv python3-pip >/dev/null 2>&1; then
  echo "    already there"
else
  sudo apt-get update -qq
  sudo apt-get install -y -qq python3-venv python3-pip
fi

echo "==> Creating Python environment (.venv)"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q --upgrade -r requirements.txt

# The SDK ships its own copy of the Claude Code CLI. Link it as .venv/bin/claude
# so you can run `claude setup-token` without installing Node.
CLI_PATH="$(.venv/bin/python -c 'import claude_agent_sdk, pathlib; print(pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")')"
ln -sf "$CLI_PATH" .venv/bin/claude
echo "    Claude Code CLI: $(.venv/bin/claude --version)"

if [ ! -f .env ]; then
  echo "==> Creating .env with a fresh VESPER_TOKEN"
  cp .env.example .env
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  sed -i "s|^VESPER_TOKEN=.*|VESPER_TOKEN=$TOKEN|" .env
  chmod 600 .env
  # reminders and "what time is it" follow this machine's clock, not the example's
  ZONE="$(cat /etc/timezone 2>/dev/null || true)"
  [ -n "$ZONE" ] || ZONE="$(readlink -f /etc/localtime | sed -n 's|.*/zoneinfo/||p')"
  if [ -n "$ZONE" ] && [ -e "/usr/share/zoneinfo/$ZONE" ]; then
    sed -i "s|^VESPER_TIMEZONE=.*|VESPER_TIMEZONE=$ZONE|" .env
    echo "    time zone: $ZONE (change VESPER_TIMEZONE in .env if that's wrong)"
  fi
else
  echo "==> Keeping your existing .env"
fi

# Phase 1 kept its notes in ~/.jarvis; carry them over once.
if [ -d "$HOME/.jarvis" ] && [ ! -e "$HOME/.vesper" ]; then
  echo "==> Copying your old Jarvis notes from ~/.jarvis to ~/.vesper"
  cp -r "$HOME/.jarvis" "$HOME/.vesper"
fi

echo "==> Installing systemd service (not started yet)"
sed "s|__DIR__|$DIR|g; s|__USER__|$ME|g" vesper.service | sudo tee /etc/systemd/system/vesper.service >/dev/null
sudo systemctl daemon-reload

cat <<EOF

Done. Next steps:
  1. Log in with your Claude Pro account (opens a link you can finish on your phone):
       bash login.sh
  2. Check the rest of .env (name, printers, home location):  nano .env
  3. Test it:
       .venv/bin/python -m vesper.cli "what's the weather?"
  4. Start it for good (also starts on boot):
       sudo systemctl enable --now vesper
       journalctl -u vesper -f        # live logs

Your Shortcut password (VESPER_TOKEN) is in .env:
  grep VESPER_TOKEN .env
EOF
