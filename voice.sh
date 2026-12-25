#!/usr/bin/env bash
# Voice for VESPER on the deck: push to talk (V on the CYBERDECK page), spoken replies, and "Hey Vesper" if you want it.
#   bash voice.sh         set it up (safe to re-run, e.g. after plugging in a different microphone)
#   bash voice.sh off     turn voice off again (keeps the models)
# Needs a USB microphone and a speaker; a USB speakerphone is easiest. Everything runs on the deck: no audio leaves it.
set -euo pipefail
cd "$(dirname "$0")"

RELEASES="${VESPER_MODELS_URL:-https://github.com/k2-fsa/sherpa-onnx/releases/download}"
VOICE="en_GB-alan-medium"

say() { printf '%s\n' "$*"; }
ask() {
  local ans
  read -r -p "$1 " ans || ans=""
  [[ "${ans:-$2}" =~ ^[yY] ]]
}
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

if [ ! -f .env ] || [ ! -x .venv/bin/python ]; then
  say "Run install.sh first."
  exit 1
fi
if [ "${1:-}" = "off" ]; then
  set_env VESPER_VOICE off
  set_env VESPER_WAKE_WORD off
  say "Voice is off."
  restart
  exit 0
fi

DATA="$(env_value VESPER_DATA_DIR)"
DATA="${DATA:-$HOME/.vesper}"
MODELS="${DATA/#\~/$HOME}/models"
mkdir -p "$MODELS"

mem_gb="$(awk '/MemTotal/ {printf "%.0f", $2 / 1048576}' /proc/meminfo)"
if [ "$mem_gb" -lt 6 ] && [ -n "$(env_value VESPER_LOCAL_MODEL)" ]; then
  say "Voice takes about half a gigabyte of memory. With a local model on this ${mem_gb} GB deck that's a squeeze:"
  say "if answers get slow, switch to the smallest model with: bash local.sh 0.8B"
fi

say "==> Sound tools"
if ! command -v arecord >/dev/null || ! command -v aplay >/dev/null; then
  sudo apt-get install -y -qq alsa-utils
fi
command -v bzip2 >/dev/null || sudo apt-get install -y -qq bzip2
.venv/bin/pip install -q -r requirements-voice.txt

say "==> Models (about 200 MB to download, once)"
fetch() {   # fetch RELEASE/FILE SHA256
  local file="${1##*/}" part="$MODELS/download.part"
  [ -e "$MODELS/$file.ok" ] && { say "    $file is already here"; return; }
  say "    $file"
  if ! curl -fL --retry 3 --progress-bar -o "$part" "$RELEASES/$1"; then
    say "    download failed; check the internet connection and run this again"
    exit 1
  fi
  if ! echo "$2  $part" | sha256sum -c --quiet - >/dev/null 2>&1; then
    say "    $file isn't the file I expected (cut off, or changed at the source); not using it"
    exit 1
  fi
  case "$file" in
    *.tar.bz2) tar xjf "$part" --no-same-owner --exclude='*/test_wavs' -C "$MODELS" ;;
    *) cp "$part" "$MODELS/$file" ;;
  esac
  : > "$part"                     # free the space
  touch "$MODELS/$file.ok"        # only now: an interrupted unpack is done again
}
fetch "asr-models/silero_vad.onnx" 9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6
fetch "asr-models/sherpa-onnx-moonshine-base-en-quantized-2026-02-27.tar.bz2" 43232c1d13013d37317163baec3135bd771a186a4356f28c889bab453bb0e891
fetch "tts-models/vits-piper-$VOICE.tar.bz2" a48d4017da0f77668b27bed63fe6e04dd64c6397e1fadad4f460efb0ef7c9012
fetch "kws-models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01.tar.bz2" f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a

say "==> Microphone and speaker"
in_audio() { "$@"; }
case " $(id -nG) " in *" audio "*) ;; *)
  sudo usermod -aG audio "$(id -un)"
  say "    added you to the 'audio' group (VESPER picks it up when it restarts)"
  # a new group only counts from the next login, so the test below borrows it
  case " $(id -nG "$(id -un)") " in *" audio "*) in_audio() { sg audio -c "$*"; } ;; esac ;;
esac
if ! in_audio .venv/bin/python -m vesper.voice; then
  say "    Plug in a USB microphone (or speakerphone) and run this again."
  say "    To choose devices yourself, set VESPER_MIC and VESPER_SPEAKER in .env; 'arecord -L' lists the names."
  ask "    Turn voice on anyway? [y/N]" n || exit 1
fi

set_env VESPER_VOICE on
NAME="$(env_value VESPER_NAME)"
say ""
say "Push to talk always works: V on the VESPER page. VESPER can also listen for \"Hey ${NAME:-Vesper}\"."
say "That keeps the microphone open all the time. The sound is checked on the deck and thrown away."
if ask "Listen for \"Hey ${NAME:-Vesper}\"? [y/N]" n; then
  set_env VESPER_WAKE_WORD on
else
  set_env VESPER_WAKE_WORD off
fi
restart
say "Done. Press V on the VESPER page and talk."
