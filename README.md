# VESPER

A personal AI assistant with Claude as the brain. It runs on a Raspberry Pi 5 (my cyberdeck) and you can reach it from your iPhone anywhere, or chat with it right on the deck's screen.

Formerly "Jarvis, phase 1". Old `JARVIS_*` settings in `.env` still work.

**How it works:** "Hey Siri, Vesper" → your iPhone listens → sends the text to the deck → Claude (on your Pro plan, through the Agent SDK) thinks and uses tools → the deck answers → your iPhone speaks the reply. On the deck itself, the **VESPER** page in [CYBERDECK](https://github.com/notthepotato/Mini-Cyberdeck) is a chat screen that talks to the same brain.

What VESPER can do right now:
- Talk, answer questions, keep a conversation going (follow-ups within 10 minutes keep context)
- Search the web for current information
- Weather, at home or anywhere ("what's it like in Tokyo?")
- The time anywhere ("what time is it in London?")
- Exact math, with SI prefixes and a parallel-resistor helper ("what's 4.7k in parallel with 10k?", "the resonant frequency of 10 µH and 100 nF")
- Wikipedia lookups for stable facts ("who was Nikola Tesla?"), so everyday questions don't need Claude
- How the deck is doing: temperature, memory, disk, Wi-Fi, Tailscale address, Pi power warnings ("how's the deck?")
- Your Klipper printers: status, progress, time left, temperatures ("how's the Trident doing?"), and pausing or resuming a print. Cancelling is two-step: "cancel the print on the Trident" → VESPER checks what's printing and asks → you say "yes" within a minute.
- Reminders: "remind me in 20 minutes to check the print", "remind me at 5pm to call mom", "remind me Friday at 9 to pay rent", "what are my reminders", "cancel reminder 2". They can repeat: "remind me every weekday at 8 to take my vitamins", "remind me every 2 hours to stretch", "remind me on the first of every month to pay rent", "remind me every year on June 5 to call grandma". Change one with "move my rent reminder to 6pm"
- Timers: "set a pizza timer for ten minutes", "how long is left?", "add 5 minutes to the pizza timer", "stop the timer". Say "snooze" (or "snooze for 5 minutes") after one rings.
- Lists: "add milk and eggs to my shopping list", "what's on my to-do list?", "take the milk off my shopping list", and any other name you like ("my hardware store list"). Emptying one asks first. They're in `lists.json` in VESPER's data folder.
- Alarms: "wake me up at 7", "set an alarm for 6:30 tomorrow", "cancel my alarm".
- Exact answers without a model: "what's 18% of 64", "5 miles in km", "how many days until christmas", "roll a d20", "am I free tomorrow at noon", "move the dentist to 4".
- "Good morning" or "brief me": the date, the weather at home, today's calendar and reminders, prints in progress and new mesh messages
- Talk on the deck itself: press **V** on the CYBERDECK page, or say "Hey Vesper", and it answers out loud (see "Voice on the deck")
- Your calendar: "what's on my calendar this week?", "add dentist to my calendar Friday at 3", "what's my next event?", with a heads-up 15 minutes before. It keeps its own events and can read your Google, iCloud or Outlook calendar (see "Calendar")
- The mesh radio, when a Meshtastic T-Beam is plugged into the deck: "any new mesh messages?", "who's on the mesh?", "tell Dave on the mesh I'm on my way", "reply on the mesh: sounds good". It reads the message and recipient back and only transmits after your "yes" (see "Mesh radio")
- Your PC: "lock my PC", "open Discord", "volume up", "next song", "how's my PC doing?", "shut down my PC", "run the command ipconfig on my PC" (see "Your PC")
- The room, with a [CYD Human Detector](https://github.com/notthepotato/CYD-Human-Detector) on your Wi-Fi: "is anyone in my room?", "has anyone been in my room today?", and alerts you missed are said again when you come back (see "Room sensor")
- Alerts it sends on its own: reminders when they're due, and a printer finishing, failing or being cancelled. They pop up on the CYBERDECK page (it beeps), and on your phone too if you set up ntfy (see "Push notifications")
- Long-term notes: "remember the Trident has the 0.6 nozzle on now", "forget note 3"

Most questions never touch your Claude plan: VESPER answers them on the deck with a local model, and only calls Claude when it has to (see "On-device brain").

What it **can't** do: run commands or touch files on the deck, or cancel a print, transmit on the mesh, or run a command on your PC without your "yes", or touch anything not listed above. That's deliberate. Every new power is a tool you add on purpose (see "Adding a tool").

---

## Install on the cyberdeck (easiest)

If you run [Mini-Cyberdeck](https://github.com/notthepotato/Mini-Cyberdeck), you don't need the steps below:

```bash
cd ~/Mini-Cyberdeck/UI      # wherever your copy is
git pull
bash install-vesper.sh
```

It clones this repo to `~/Vesper`, runs the installer, logs you in to Claude, offers to set up the on-device brain, starts the service and adds the **VESPER** page to CYBERDECK (press `0`). Run it again any time to update VESPER.

## Install by hand

### 1. Set up the Pi

1. Use **64-bit Raspberry Pi OS** (Lite is fine). The Agent SDK has no 32-bit ARM build.
2. Get the code and run the installer:
   ```bash
   git clone https://github.com/notthepotato/Vesper ~/Vesper
   cd ~/Vesper
   bash install.sh
   ```

### 2. Log in with your Claude Pro account

```bash
bash login.sh
```
It runs `claude setup-token`, which gives you a link to approve in a browser. If the Pi can't open one, open the link on your phone or PC. Then paste the token it prints, and `login.sh` saves it in `.env` for you.

VESPER's usage counts toward your **normal Pro usage limits**, the same limits your Claude chats and Claude Code use. There's nothing to claim or turn on. `haiku` (the default model here) is the lightest on those limits.

> Don't set `ANTHROPIC_API_KEY` on the Pi. If it's set, it overrides your Pro login and bills that API key instead.

### 3. Configure

Edit `.env` (`nano .env`). The important bits:
- `VESPER_HOST`: `127.0.0.1` if only the deck's own screen should reach it, `0.0.0.0` if your phone should too (over Tailscale)
- `VESPER_PRINTERS`: the address you use for Fluidd on each printer, with Moonraker's port `7125`, e.g. `trident=http://192.168.1.50:7125`
- `VESPER_HOME_LAT` / `VESPER_HOME_LON`: preset to Las Vegas, so change them if that's wrong
- `VESPER_CALL_ME`: what it calls you now and then ("boss", your name, whatever). Empty means nothing.

### 4. Test, then start it

```bash
.venv/bin/python -m vesper.cli "what's the weather?"
.venv/bin/python -m vesper.cli            # chat mode
```
When that works:
```bash
sudo systemctl enable --now vesper    # runs now and on every boot
journalctl -u vesper -f               # live logs
```

## On-device brain (no Claude usage)

```bash
bash local.sh          # 8 GB+ RAM -> 4B model, 4 GB -> 2B, less -> 0.8B
bash local.sh 2B       # or pick a size yourself: 0.8B, 2B or 4B
```

This installs [Ollama](https://ollama.com) and downloads an abliterated Qwen3.5 (`huihui_ai/qwen3.5-abliterated`), a small open model with its refusals removed that can call VESPER's tools. Then every question goes to the cheapest thing that can answer it:

| Who answers | What | Costs |
|---|---|---|
| **instant** (plain code) | the time and date, notes ("remember that ...", "forget note 2"), timers, alarms, reminders, lists, sums and units, "good morning", the calendar, the mesh radio, pausing or cancelling a print | nothing, instant |
| **on-device** (the local model) | chat, weather, printers, looser calendar questions, math, world time, Wikipedia, the deck's health, everyday questions | nothing, a few seconds on a Pi 5 |
| **Claude** | anything that needs the web ("latest", "news", "search", "price of"), questions the local model hands over, "ask Claude ...", or when Ollama is down | your Pro usage |

`VESPER_BRAIN` in `.env` picks the policy: `auto` (the table above), `local` (never Claude: fully offline and zero plan usage) or `claude` (Claude instead of the local model, which is also what you get before running `local.sh`). Instant answers work in all three. Restart after changing it: `sudo systemctl restart vesper`. The CYBERDECK page shows which one answered each message.

Notes for the Pi:
- The 4B model needs about 3.5 GB of RAM and generates roughly 5 words a second on a Pi 5; the 2B is about twice as fast and a bit less smart. The model stays loaded (`VESPER_LOCAL_KEEP_ALIVE`, default 24 h) and VESPER warms it up at start, so only the very first answer after boot is slow.
- Long runs make the Pi work hard: expect the fan to spin up and the battery to drain faster while it's answering.
- Abliterated means the model's safety refusals were removed by its publisher. It only has VESPER's tools (weather, printers, notes), and it's for your own use.

## Push notifications (optional)

Reminders and printer alerts always show on the CYBERDECK page. To get them on your phone too, use [ntfy](https://ntfy.sh) (free, no account needed):

1. Install the **ntfy** app on your iPhone and subscribe to a topic with a long random name, e.g. `vesper-k3j9x2m7q`. Anyone who knows the name can read it, so don't use something guessable.
2. In `.env`: `VESPER_NTFY_URL=https://ntfy.sh/vesper-k3j9x2m7q` (and `VESPER_NTFY_TOKEN=` if you run your own ntfy server with access control).
3. `sudo systemctl restart vesper`, then say "remind me in 1 minute to test this".

Printer alerts are on whenever printers are set up; `VESPER_PRINTER_ALERTS=false` turns them off.

## Voice on the deck

Plug in a USB microphone and a speaker (a USB speakerphone is easiest: one plug, and it cancels its own echo), then:

```bash
bash voice.sh          # downloads about 200 MB once, tests the microphone and speaker
bash voice.sh off      # turns it off again
```

- **Push to talk:** press **V** on the VESPER page, wait for the beep, and talk. It notices when you've finished. V while it's talking interrupts it; V while it's listening cancels.
- **"Hey Vesper"** (optional, off by default): "Hey Vesper, what time is it?" in one breath, or "Hey Vesper", wait for the beep, then ask.
- When it asks you something back ("Send to Dave...? Say yes"), it listens for your answer by itself.
- Reminders, calendar heads-ups and printer alerts are spoken too (`VESPER_SPEAK_ALERTS=false` turns that off). Mesh messages aren't, unless you ask for them.

**Privacy:** the wake word, speech-to-text ([Moonshine](https://github.com/moonshine-ai/moonshine)) and the voice ([Piper](https://github.com/OHF-Voice/piper1-gpl)'s "alan") all run on the deck through [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx). Audio never leaves it and is never saved. Only the text goes on, exactly as if you had typed it. With the wake word off, the microphone is only open after you press V.

**Memory:** voice uses about 0.5 GB on top of the local model (measured on a PC), so it's comfortable on an 8 GB Pi and tight on 4 GB. If answers get slow there, `bash local.sh 0.8B` switches to the smallest model.

**How well it hears:** in tests with computer-made voices (strong accents, echo and noise included), "Hey Vesper" was noticed about 7 times in 10, with 1 false alarm in 156 sentences picked to sound like it. Real rooms will differ. Whole commands in the same tests came out word for word about 7 times in 10, though the correction rules were tuned on those same recordings. Names are the hardest part, which is one more reason it reads mesh messages back before sending. Other Piper voices: put a `vits-piper-<name>` folder from [sherpa-onnx's list](https://github.com/k2-fsa/sherpa-onnx/releases/tag/tts-models) in `~/.vesper/models` and set `VESPER_VOICE_NAME=<name>`.

## Calendar

VESPER keeps its own calendar on the deck, with nothing to set up:

- **Adding:** "add dentist to my calendar Friday at 3", "schedule lunch with Sam tomorrow from 11:30 to 1pm", "add rent to my calendar on the 1st" (no time means all day). It answers with the day and time it understood.
- **Looking:** "what's on my calendar today?", "what do I have next week?", "am I free Saturday?", "what's my next event?"
- **Removing:** "remove the dentist from my calendar"

To have it read the calendar on your phone too, give it that calendar's private link in `.env`, then `sudo systemctl restart vesper`:

```bash
VESPER_CALENDARS=home=https://calendar.google.com/calendar/ical/.../basic.ics,family=webcal://p01-caldav.icloud.com/published/2/...
```

- **Google:** on a computer, Google Calendar → Settings → your calendar → *Integrate calendar* → **Secret address in iCal format**.
- **iCloud:** Calendar app → Calendars → the ⓘ next to it → turn on **Public Calendar** → Share Link. iCloud only offers this as a public link: it's hard to guess, but anyone who gets it can read the calendar.
- **Outlook:** Settings → Calendar → Shared calendars → **Publish a calendar** → the ICS link.

Anyone with one of those links can read that calendar, so treat it like a password. Linked calendars are read-only, are checked every 15 minutes, and keep working offline from the last copy (in `~/.vesper/calendars`). Google can take several hours to put a new event in that link. `VESPER_CALENDAR_ALERT_MIN` sets how early the heads-up comes (0 turns it off); like reminders, it goes through ntfy if you set that up. Invitations are written by other people, so the same protection applies as for mesh messages, below.

## Mesh radio

Nothing to set up: when [CYBERDECK](https://github.com/notthepotato/Mini-Cyberdeck) is running with a T-Beam connected on its MESH page, it shares the chat and node list with VESPER and sends what VESPER hands it. That also means you can use the mesh from your iPhone, through the deck.

- **Reading:** "any new mesh messages?", "what's on the mesh?", "did my mesh message go through?"
- **Sending:** "tell Dave on the mesh I'm on my way", "mesh Dave: on my way", "tell everyone on the mesh dinner's ready", "reply on the mesh: sounds good". VESPER repeats the text and the recipient and waits up to a minute for "yes". If two nodes share a name, it asks for the id, since anyone can pick any name.
- **Alerts (off by default):** `VESPER_MESH_ALERTS=dm` tells you about messages sent directly to you, `all` about every message. With ntfy set up they go to your phone too, which means other people's messages pass through the ntfy server.

Mesh messages come from other people, so VESPER treats them as something to read to you, never as instructions. While they're in the conversation, the models can't delete or save notes or touch the printers; asking for those yourself in plain words ("pause the print", "remember that ...") still works, and so does starting a new conversation. A question the local model hands to Claude takes the recent conversation with it, mesh messages included; `VESPER_BRAIN=local` keeps everything on the deck.

## Back it up

SD cards wear out. This puts your notes, reminders, lists, calendar and settings in one file in your home folder:

```bash
cd ~/Vesper && bash backup.sh
```

Copy that file to another computer, and keep it private: your VESPER password, Claude login token and calendar links are in it. On a fresh card, run `install.sh`, then `bash backup.sh --restore ~/vesper-backup-....tgz`. Whatever was there before is kept next to it. The language model and voices aren't in the file; `local.sh` and `voice.sh` download them again.

A battery that dies while VESPER is saving is fine without a backup: each file is swapped in whole, and the version before it stays as `.json.bak`. That also means something you just deleted stays in the `.bak` until the next change.

## Reach it from anywhere with Tailscale

Tailscale puts your phone and the deck on a private network, so VESPER works on cellular without opening anything on your router. **Don't port-forward 8765.** Set `VESPER_HOST=0.0.0.0` in `.env` for this.

On the deck:
```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
tailscale status      # note the deck's name, e.g. cyberdeck
```
On the iPhone: install the Tailscale app and sign in with the same account. Check from Safari that `http://cyberdeck:8765/health` shows `{"ok":true,...}`.

## Make the iPhone Shortcut

Get your password from the deck first: `grep VESPER_TOKEN ~/Vesper/.env`

In the **Shortcuts** app, tap **+** and name the shortcut **Vesper**. Add these actions:

1. **Dictate Text**: set *Stop Listening* to **After Pause**.
2. **Get Contents of URL**
   - URL: `http://cyberdeck:8765/ask?format=text` (use your deck's Tailscale name)
   - Tap the arrow: **Method** POST
   - **Headers**: add `Authorization` with value `Bearer YOUR_VESPER_TOKEN`
   - **Request Body**: JSON, add a Text field named `text` and set its value to the **Dictated Text** variable
3. **Speak Text**: input is **Contents of URL**. Tap the arrow to choose a voice. Download better ones in Settings → Accessibility → Spoken Content → Voices.

Then:
- Say **"Hey Siri, Vesper"**. This works with AirPods and in CarPlay too.
- If your iPhone has an Action Button: Settings → Action Button → Shortcut → Vesper.
- The first run asks permission to connect to your deck. Tap **Always Allow**.
- To start a fresh conversation, use the URL `.../ask?format=text&new=1`, or just wait 10 minutes.

---

## API

| Endpoint | What it does |
|---|---|
| `GET /health` | Is it up? No password needed |
| `POST /ask` | Body `{"text": "...", "new_conversation": false}` → `{"reply": "...", "brain": "instant\|local\|claude", ...}`. Add `?format=text` for plain text |
| `GET /status` | Name, brain mode, local model state, who answered how often, whether a conversation is open, last reply's time and cost (the CYBERDECK page uses this) |
| `GET /voice`, `POST /voice` | What the voice is doing; `{"action": "listen"}` is push to talk, `{"action": "stop"}` cancels |
| `POST /reset` | Start a new conversation |
| `GET /events?after=<id>` | Reminders and printer alerts since that event id → `{"events": [{"id", "t", "kind", "text"}], "last": <id>}` (the CYBERDECK page polls this) |
| `POST /pc` | VESPER PC asks here for something to do (encrypted and signed with the pairing key, not the token) |
| `POST /mesh` | CYBERDECK checks in here with the mesh chat and node list, and picks up messages to transmit |

Everything but `/health` and `/pc` needs the header `Authorization: Bearer <VESPER_TOKEN>`.

Quick test from another computer on your Tailscale network:
```bash
curl -s -X POST http://cyberdeck:8765/ask?format=text \
  -H "Authorization: Bearer YOUR_VESPER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text":"how are my printers doing?"}'
```

## Your PC

VESPER can work your Windows or Linux PC once you run a small app on it, VESPER PC. The app connects straight to the deck: nothing goes through anyone else's server, and your PC opens no port.

1. On the deck: `bash ~/Vesper/pc.sh`. It prints a **pairing code**. Keep it private, like a password. If VESPER only listens to the deck itself, it first asks to let your network in: say yes, or the PC can't connect.
2. On Windows, download [VesperPC.exe](https://github.com/notthepotato/Vesper/releases/latest/download/VesperPC.exe) and run it. It isn't signed, so Windows may warn you: click "More info", then "Run anyway". On Linux, run `python3 pc/vesper_pc.py` from a copy of this repo (needs `python3-tk`, or add `--no-window`).
3. Paste the code, press **Pair**, and tick **Start when I log in** if you like.

| Say | What happens |
|---|---|
| "lock my PC", "put my PC to sleep" | Right away |
| "open Discord", "open youtube.com on my PC" | Opens anything in the Start menu, or a website |
| "volume up", "set the volume to 30", "mute my PC" | Right away |
| "pause the music", "next song" | Presses the media keys |
| "how's my PC doing?" | Memory, disk space and uptime |
| "wake up my PC" | Wake-on-LAN: needs the PC to have connected over your home network before, and Wake-on-LAN turned on in its settings |
| "close Discord" | Asks you first, then closes its window like clicking the X, so it can still ask about unsaved work |
| "shut down my PC", "restart my PC" | Asks you first, then waits 30 seconds (a minute on Linux). "Cancel the shutdown" stops it |
| "run the command ipconfig on my PC" | Shows you the command and waits for your yes. PowerShell on Windows, bash on Linux |

**Commands** are what give it full control, and they're off until you tick **Allow commands** in the app. Then you can also ask in plain words ("free up space on my PC") and the model suggests one command for you to approve. Read it before you say yes: it runs as you, and the local model can get commands wrong.

**What keeps it safe**
- Commands only run when you ask, and say yes, on the deck itself or over Tailscale. Anyone who overhears your `VESPER_TOKEN` on plain Wi-Fi still can't run one.
- Every message between the deck and the PC is encrypted and signed with the pairing key, so nobody on your network can read, fake or replay one.
- What a command prints is shown to you and never given to a model, so it can't reach Claude. Your *question* can still go to Claude if the local model hands it over; `VESPER_BRAIN=local` stops that.
- After VESPER reads you mesh messages or a linked calendar, Claude searches the web, or it looks something up on Wikipedia, models can't use the PC until a new conversation, because other people wrote that text. They also can't unless you just mentioned your PC.
- **Pause** in the app stops everything, and closing it disconnects. `bash pc.sh new` makes old codes useless, and `bash pc.sh off` turns it all off.

## Room sensor

If you have a [CYD Human Detector](https://github.com/notthepotato/CYD-Human-Detector) on the same Wi-Fi, VESPER can tell when someone's in the room. It's off until you set it up:

```bash
bash room.sh                 # finds it at humandetector.local
bash room.sh 192.168.1.50    # or at the address on its screen
bash room.sh off
```

- **Ask:** "is anyone in my room?", "how many people are in the room?", "when was someone last in here?", "has anyone been in my room today?"
- **Alerts you missed:** with voice on, a reminder, timer or print alert that goes off in an empty room is said again when someone comes in ("While you were out: ..."). It's still said on time and pushed to your phone as usual, because a radar can lose someone who sits very still.
- **"Welcome back"** (optional): `VESPER_GREET=on` says hello when someone returns after 15 minutes or more.
- Walking in only makes it speak between 8 AM and 10 PM. `VESPER_GREET_HOURS=9-23` changes that.

If the detector asks for a password (new ones do, from version 2.13.0), `room.sh` asks you for it: it's on the detector's screen under the gear, **Wi-Fi**, **Open on your phone**, or your own if you set one. It's kept in `.env`.

The detector needs home Wi-Fi turned on, nothing else: VESPER only reads its status page and never changes it. Who comes and goes stays in the deck's memory. It isn't saved, isn't pushed anywhere, and no model sees it, so it never reaches Claude. The sensor can't tell who it is, and "in the room" means within its alert distance.

## Adding a tool

Tools live in `vesper/tools.py`. Write one, add it to the list at the bottom of `build_tools()`, and restart (`sudo systemctl restart vesper`). VESPER allows it automatically.

```python
@tool("coin_flip", "Flip a coin.", {})
async def coin_flip(args):
    import random
    return text(random.choice(["Heads.", "Tails."]))
```
Make the description clear, because that's how Claude (and the local model) decide when to use it. Anything that can't be undone shouldn't be a tool at all: do it in the router's instant tier with a spoken confirmation, the way cancelling a print and sending on the mesh work (`_print_cancel` and `_mesh_send` in `vesper/router.py`).

## Tests

```bash
.venv/bin/python tests/smoke_test.py     # tools, reminders and alerts, Claude wiring, HTTP API
.venv/bin/python tests/store_test.py     # power cuts, damaged files, a full disk, backup and restore
.venv/bin/python tests/router_test.py    # instant / on-device / Claude routing, reminders, the mesh, the calendar, the "yes" flows, with a fake Ollama
.venv/bin/python tests/room_test.py      # the room sensor, with a pretend detector
.venv/bin/python tests/pc_test.py        # PC control end to end; pc_agent_test.py tests the PC app itself (also on Windows)
.venv/bin/python tests/voice_test.py     # push to talk, the wake word, follow-ups, with a pretend microphone and models
```
They run offline with Claude, Ollama and the internet faked out. GitHub Actions runs them on every push.

## Troubleshooting

- **"Sorry, I couldn't reach my brain just now"**: check `journalctl -u vesper -n 50`. Usually the Claude token is missing or expired, so run `bash login.sh` again.
- **Printer says "unreachable"**: from the deck, run `curl http://trident.local:7125/server/info`. A 401 error means Moonraker doesn't trust the deck. Add its IP (or your LAN range) under `trusted_clients` in `[authorization]` in `moonraker.conf`, or set `VESPER_MOONRAKER_API_KEY`.
- **Slow replies**: the first request starts Claude Code in the background, which takes a couple of seconds. `VESPER_MODEL=haiku` with `VESPER_EFFORT=low` is the fastest setup.
- **Weather says the home location isn't set**: fill in `VESPER_HOME_LAT` / `VESPER_HOME_LON`.
- **Everything goes to Claude even with a local model**: check `systemctl status ollama` and `ollama list` (the model from `VESPER_LOCAL_MODEL` must be there). The CYBERDECK page and `/status` show the local model's state.
- **The local model is too slow**: `bash local.sh 2B` for the smaller one.
- **Everything on a linked calendar is missing**: `/status` → `calendar.linked` says what went wrong with each link. 404 usually means the link was reset; copy it again.
- **Voice: "no microphone found" or it never hears you**: `arecord -l` must list the microphone. Raise its level in `alsamixer` (F6 picks the card, F4 shows recording), then run `bash voice.sh` again for its test.
- **Voice: "Device or resource busy"**: another program is using the microphone or speaker. Close it, or set `VESPER_MIC` / `VESPER_SPEAKER` to a different one.
- **No push notifications**: check `VESPER_NTFY_URL` matches the topic in the ntfy app exactly, then look at `/status` → `alerts.push_error`.
- **"I can't see the mesh right now"**: CYBERDECK isn't running, or it's older than the version that shares the mesh. Update it with `bash install.sh --update` in `~/Mini-Cyberdeck` and restart it.
- **"I can't reach your PC"**: open VESPER PC and read the line at the top. "Can't reach the deck" usually means it's on another network: use Tailscale on both, then run `bash pc.sh` again for a code with the new address.
- **"The room sensor isn't working right now"**: the reason is in the reply. "Can't reach it" usually means it's off, or its address changed: run `bash room.sh` again with the address on its screen.
- **A reminder came late**: VESPER was off when it was due; it fires as soon as it starts again and says how late it was.

## Next phases

- **Phase 2:** done so far: calculator, world time, Wikipedia, deck health, print pause/resume and confirmed cancel, reminders and printer alerts with ntfy push, the mesh radio, calendar, PC control
- **Phase 3:** voice on the deck itself is done (push to talk, wake word, spoken replies), and so is presence sensing with an RD-03D radar, through the CYD Human Detector

## License

MIT, see [LICENSE](LICENSE). The Claude Agent SDK, Ollama, the local model and the voice models are downloaded at install time and keep their own licenses.
