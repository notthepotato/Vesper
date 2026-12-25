#!/usr/bin/env bash
# Set up VESPER's on-device brain: Ollama plus an abliterated Qwen3.5, so everyday questions are
# answered on this machine and don't count toward your Claude plan. Claude still takes the hard ones.
#   bash local.sh          picks the model size from your RAM (8 GB+ -> 4B, 4 GB -> 2B, less -> 0.8B)
#   bash local.sh 2B       or choose: 0.8B, 2B or 4B (smaller = faster, bigger = smarter)
# Safe to re-run (e.g. to switch sizes). Undo: set VESPER_BRAIN=claude in .env.
set -euo pipefail
cd "$(dirname "$0")"

MODEL_REPO="huihui_ai/qwen3.5-abliterated"
MIN_OLLAMA="0.17.5"   # first Ollama release that runs Qwen3.5

[ -f .env ] || { echo "Run install.sh first."; exit 1; }

set_env() {   # set_env KEY VALUE in .env (in place if the line exists)
  if [ -n "$(tail -c 1 .env)" ]; then echo >> .env; fi     # a last line without its line break
  if grep -q "^$1=" .env; then
    sed -i "s|^$1=.*|$1=$2|" .env
  else
    echo "$1=$2" >> .env
  fi
}

mem_gb="$(awk '/MemTotal/ {printf "%.1f", $2 / 1048576}' /proc/meminfo)"
size="${1:-}"
if [ -z "$size" ]; then
  if awk "BEGIN { exit !($mem_gb >= 7) }"; then size=4B
  elif awk "BEGIN { exit !($mem_gb >= 3.5) }"; then size=2B
  else size=0.8B
  fi
fi
case "$size" in
  0.8B | 2B | 4B) ;;
  *) echo "Size must be 0.8B, 2B or 4B."; exit 1 ;;
esac
MODEL="$MODEL_REPO:$size"
echo "==> ${mem_gb} GB of RAM: using $MODEL"

have="$(ollama --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
if [ -z "$have" ] || [ "$(printf '%s\n%s\n' "$MIN_OLLAMA" "$have" | sort -V | head -n1)" != "$MIN_OLLAMA" ]; then
  echo "==> Installing Ollama${have:+ (updating from $have)} with the official installer from ollama.com"
  curl -fsSL https://ollama.com/install.sh | sh
fi
sudo systemctl enable --now ollama >/dev/null 2>&1 || true
for _ in $(seq 1 30); do
  curl -fsS http://127.0.0.1:11434/api/version >/dev/null 2>&1 && break
  sleep 1
done
if ! curl -fsS http://127.0.0.1:11434/api/version >/dev/null 2>&1; then
  echo "Ollama isn't answering on 127.0.0.1:11434. Check: systemctl status ollama"
  exit 1
fi

echo "==> Downloading $MODEL (a few GB; the first time takes a while)"
ollama pull "$MODEL"

set_env VESPER_LOCAL_MODEL "$MODEL"
mode="$(sed -n 's/^\(VESPER\|JARVIS\)_BRAIN=//p' .env | tail -n1)"
case "$mode" in
  local | auto) ;;
  *) set_env VESPER_BRAIN auto ;;
esac
echo "==> .env: VESPER_LOCAL_MODEL=$MODEL, VESPER_BRAIN=$(sed -n 's/^VESPER_BRAIN=//p' .env | tail -n1)"

echo "==> Quick on-device test (no Claude involved; the first answer is slow while the model loads)"
VESPER_BRAIN=local .venv/bin/python -m vesper.cli "In one short sentence, who are you?" || true

if systemctl is-active --quiet vesper 2>/dev/null; then
  echo "==> Restarting VESPER to use the local model"
  sudo systemctl restart vesper
fi
cat <<EOF

Done. VESPER now answers on this machine first and only asks Claude when it has to.
  * Never use Claude (fully offline, zero plan usage):  set VESPER_BRAIN=local in .env
  * Back to Claude for everything:                      set VESPER_BRAIN=claude in .env
  * Say "ask Claude ..." to send one question straight to Claude.
Restart after editing .env:  sudo systemctl restart vesper
EOF
