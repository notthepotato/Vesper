#!/usr/bin/env bash
# Everything VESPER knows about you, in one file: notes, reminders, lists, calendar and settings.
#   bash backup.sh                    writes ~/vesper-backup-<date>.tgz (copy it off the deck)
#   bash backup.sh FILE.tgz           writes it there instead
#   bash backup.sh --restore FILE.tgz puts it back, e.g. on a fresh SD card after install.sh
# The file holds your settings, passwords and links included, so keep it somewhere private.
# Not in it: the voice and language models, which voice.sh and local.sh download again.
set -euo pipefail
cd "$(dirname "$0")"
umask 077

say() { printf '%s\n' "$*"; }
data_dir() {
  local d
  d="$(sed -n 's/^VESPER_DATA_DIR=//p' "$1" | tail -n 1 | tr -d "\"'")"
  d="${d:-$HOME/.vesper}"
  printf '%s' "${d/#\~/$HOME}"
}

if [ ! -f .env ]; then
  say "Run install.sh first."
  exit 1
fi
NOW="$(date +%Y-%m-%d-%H%M%S)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

if [ "${1:-}" != "--restore" ]; then
  OUT="${1:-$HOME/vesper-backup-$NOW.tgz}"
  DATA="$(data_dir .env)"
  mkdir "$WORK/vesper-backup" "$WORK/vesper-backup/data"
  cp .env "$WORK/vesper-backup/settings.env"
  found=0
  for f in "$DATA"/*.json "$DATA"/*.json.bak; do
    [ -f "$f" ] || continue
    cp "$f" "$WORK/vesper-backup/data/"
    found=$((found + 1))
  done
  tar -czf "$WORK/out.tgz" -C "$WORK" vesper-backup
  mv "$WORK/out.tgz" "$OUT"
  say "Backed up your settings and $found data files to $OUT"
  say "Copy it somewhere that isn't this SD card, and keep it private: it has your passwords and calendar links."
  exit 0
fi

FILE="${2:-}"
if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
  say "Which file? bash backup.sh --restore ~/vesper-backup-....tgz"
  exit 1
fi
if ! tar -xzf "$FILE" -C "$WORK" --no-same-owner vesper-backup 2>/dev/null || [ ! -f "$WORK/vesper-backup/settings.env" ]; then
  say "$FILE isn't a VESPER backup, or it's damaged. Nothing was changed."
  exit 1
fi
running=0
if systemctl is-active --quiet vesper 2>/dev/null; then
  running=1
  sudo systemctl stop vesper          # or it would write its own copy back
fi
cp -p .env ".env.before-$NOW"
cp "$WORK/vesper-backup/settings.env" .env
DATA="$(data_dir .env)"
mkdir -p "$DATA"
for f in "$DATA"/*.json "$DATA"/*.json.bak; do
  [ -f "$f" ] || continue
  mkdir -p "$DATA/before-$NOW"
  mv "$f" "$DATA/before-$NOW/"
done
for f in "$WORK"/vesper-backup/data/*.json "$WORK"/vesper-backup/data/*.json.bak; do
  [ -f "$f" ] && [ ! -L "$f" ] && cp "$f" "$DATA/"
done
say "Restored. What was here before is in .env.before-$NOW and $DATA/before-$NOW"
grep -q '^VESPER_LOCAL_MODEL=.' .env && say "If this is a new install, run: bash local.sh"
grep -qi '^VESPER_VOICE=\(on\|1\|true\|yes\)' .env && say "If this is a new install, run: bash voice.sh"
if [ "$running" = 1 ]; then
  sudo systemctl start vesper && say "VESPER restarted."
else
  say "Start VESPER with: sudo systemctl enable --now vesper"
fi
