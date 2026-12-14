#!/usr/bin/env bash
# Log VESPER in to your Claude Pro account and save the token in .env.
#   bash login.sh
# Runs `claude setup-token` (prints a link: open it on your phone, sign in, paste the code back),
# then asks you to paste the token it prints. The token is stored only in .env (mode 600).
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/claude ]; then
  echo "Run install.sh first."
  exit 1
fi
[ -f .env ] || { echo "No .env yet. Run install.sh first."; exit 1; }

echo "==> Starting Claude login. Finish it in the browser, then come back here."
echo
.venv/bin/claude setup-token || echo "(setup-token exited with an error; if it still printed a token, you can paste it below)"
echo

token=""
for _ in 1 2 3; do
  read -r -s -p "Paste the token it printed (starts with sk-ant-), then press Enter: " token
  echo
  token="$(printf '%s' "$token" | tr -d '[:space:]')"
  case "$token" in
    sk-ant-?*) break ;;
    "") echo "Nothing pasted." ;;
    *) echo "That doesn't look like a Claude token (it should start with sk-ant-)." ;;
  esac
  token=""
done
if [ -z "$token" ]; then
  echo "No token saved. Run bash login.sh again when you're ready."
  exit 1
fi

# Rewrite just the CLAUDE_CODE_OAUTH_TOKEN line (or add it), leaving the rest of .env alone.
VESPER_NEW_TOKEN="$token" python3 - <<'PY'
import os
from pathlib import Path

env = Path(".env")
token = os.environ["VESPER_NEW_TOKEN"]
lines = env.read_text().splitlines()
for i, line in enumerate(lines):
    if line.strip().startswith("CLAUDE_CODE_OAUTH_TOKEN="):
        lines[i] = f"CLAUDE_CODE_OAUTH_TOKEN={token}"
        break
else:
    lines.append(f"CLAUDE_CODE_OAUTH_TOKEN={token}")
env.write_text("\n".join(lines) + "\n")
PY
chmod 600 .env
echo "==> Saved to .env"

if grep -q '^ANTHROPIC_API_KEY=.\+' .env 2>/dev/null || [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  echo "Heads up: ANTHROPIC_API_KEY is set. It overrides your Pro login and bills that key instead. Remove it."
fi

if systemctl is-active --quiet vesper 2>/dev/null; then
  echo "==> Restarting VESPER to pick up the new login"
  sudo systemctl restart vesper
fi
