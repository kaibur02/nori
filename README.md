<p align="center">
  <img src="docs/media/banner.png" alt="Nori, a friendly little ninja companion for your PC" width="100%">
</p>

<p align="center">
  <b>Nori is a friendly assistant that lives on your Linux desktop.</b><br>
  Chat with it, ask it to do things, and let it help manage your PC. It always asks before it acts.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT">
  <img src="https://img.shields.io/badge/desktop-Hyprland%20%2F%20Omarchy-1793d1" alt="Desktop: Hyprland and Omarchy">
  <img src="https://img.shields.io/badge/voice-offline-2ea44f" alt="Voice: offline">
  <img src="https://img.shields.io/badge/models-your%20choice-8957e5" alt="Models: your choice">
  <img src="https://img.shields.io/badge/status-in%20active%20development-orange" alt="Status: in active development">
</p>

<p align="center">
  <img src="docs/media/real-session.gif" alt="A real Nori session: a greeting, what it can do, opening the calculator after approval, saving a note after approval, and a web lookup for the weather in Lisbon" width="92%"><br>
  <sub>A real, unedited session at real speed: real model replies, real approvals, a real app launch and a real web
  lookup. <a href="#about-the-demo">How it was recorded</a>.</sub>
</p>

## Meet Nori

Nori is a small companion that sits in the corner of your screen. Tap **F9**, say what you want, and Nori answers in a friendly voice. Ask it to open an app, turn the volume down, jot a note, look something up on the web, or review a file in your project. When there is something to do, Nori shows you exactly what it plans, and nothing happens until you press **Approve**.

- **A companion you can talk to.** Voice (tap or hold F9) or typing. Speech recognition and the spoken replies run on your PC.
- **A helper that does things.** Apps, folders, volume, music, notes, project files, web lookups and bigger jobs for a specialist model.
- **A manager you stay in charge of.** Approve, cancel, pause, stop and undo. Every task is recorded, and Ctrl+Shift+F9 is a global emergency stop.

<p align="center"><img src="docs/media/capabilities.png" alt="What Nori can do: chat, do things with your OK, take notes, look things up, work on projects, keep you in control" width="92%"></p>

## See it in action

<table>
<tr>
<td width="50%"><img src="docs/media/chat.png" alt="Nori's card answering a greeting: Hi there! I'm doing great, thanks for asking."></td>
<td width="50%"><img src="docs/media/approve.png" alt="Nori's card asking: Open your calculator? with Approve and Cancel buttons"></td>
</tr>
<tr>
<td valign="top"><strong>Chat.</strong> Say hi, or ask what it can do. Replies appear in the card and are spoken aloud.</td>
<td valign="top"><strong>Nothing happens without your OK.</strong> Nori says exactly what it will do and waits for
<b>Approve</b>. Apps, folders, volume, music and fullscreen all work this way.</td>
</tr>
<tr>
<td width="50%"><img src="docs/media/note.png" alt="Nori's card asking to create a note with the text pick up oat milk on the way home"></td>
<td width="50%"><img src="docs/media/web-lookup.png" alt="Nori's card answering with today's forecast for Lisbon"></td>
</tr>
<tr>
<td valign="top"><strong>Notes.</strong> Dictate a quick note and Nori saves it as a text file in your workspace, with a
receipt so it can be undone.</td>
<td valign="top"><strong>Look things up while you work.</strong> A background lookup comes back with a short answer and
its sources. <b>Details</b> shows the full answer.</td>
</tr>
</table>

### Nori shows how it feels

Nori's pose follows what it is doing, so you can tell at a glance.

<p align="center"><img src="docs/media/poses.png" alt="Nori's six poses: listening, asking, working, handing off, reporting and paused" width="86%"></p>

## Your models, your voice, your choice

Nori is not tied to anyone's accounts or tastes. The demo above used the author's Claude pair, but every part of
it is yours to pick: Nori works with the AI subscriptions you already have, and the voice runs on your own PC.

| Choose | How | Options |
|---|---|---|
| **Which AI talks to you** (companion) and **which does the heavy lifting** (specialist) | `nori model-pair opencode` · `claude` · `codex` | OpenCode Go free models (the default), your Claude Code subscription, or your ChatGPT/Codex subscription |
| **Any single model** in a pair | `nori model-pair PRESET companion\|specialist MODEL` | any model the provider offers; Nori checks it exists (and, for OpenCode Go, that it is still free) before saving |
| **Web lookup models** | `nori web-models quick\|research MODEL` | a fast model for single facts, a stronger one for comparing sources |
| **The voice Nori speaks with** | `voice = "…"` in `config.toml` | any [Piper voice](https://huggingface.co/rhasspy/piper-voices): other accents, languages and speakers |
| **Where you live** | `home_place = "…"` in `config.toml` | assumed for weather, time and local questions; not set by default |

Each provider uses **your own sign-in**: Nori never ships keys or accounts, never switches a model on its own, and
counts usage against limits you set (`nori cap`). Speech recognition (NVIDIA Parakeet) and speech (Piper) run
offline, so your voice never leaves the computer.

## How it works

<p align="center"><img src="docs/media/how-it-works.png" alt="You ask, it is recognised on your PC, Nori understands, you approve, it happens, you can undo it" width="96%"></p>

One supervisor service owns every action. Models can propose, but they never run commands: a request becomes an approval card, and only the approved, validated plan is carried out. Quick things such as opening the calculator are handled by a local command catalog without a model call.

## Why it matters

AI assistants are starting to act on our computers, and most of them ask for trust up front: give the model your
desktop and hope it does the right thing. Nori takes the opposite position. The model can only *propose*; you see
the exact action, approve it, and can undo it, and an emergency stop is always one shortcut away. That makes a
voice assistant usable for people who want the convenience without handing over control, including people who
find a keyboard and mouse tiring and would rather just say what they need.

## Why open source

Software that listens to your voice and can open apps, change settings and edit your files has to be inspectable.
With Nori you can read precisely what reaches a model, what the approval gate allows, and how undo works. Being
open also keeps it independent: it runs on the subscriptions you already pay for instead of a new one, and when a
provider changes its models, anyone can adapt it.

## Install

Nori targets Linux with Hyprland (built on Omarchy). You need `qmake6`, `make`, `systemctl`, `hyprctl`, `python3` and `uv`, plus the Qt 6 and LayerShellQt development packages.

```sh
git clone https://github.com/kaibur02/nori && cd nori
bin/fetch-voice-models   # download and verify the offline speech models
bin/setup-voice          # install them to ~/.local/share/nori/models
bin/install              # build the overlay, install the user service and the F9 shortcuts
```

`bin/install` changes your login: it adds a systemd user service and managed keybindings to `~/.config/hypr/bindings.lua`. `bin/uninstall` removes them. `bin/check-status` checks that the installed release can still start.

### Personal settings

Everything is optional. Create `~/.config/nori/config.toml` with any of:

```toml
home_place = "Lisbon, Portugal"             # assumed for weather, time and local questions
timezone = "Europe/Lisbon"                  # how reset and check times are shown (default: the system's)
projects_dir = "~/Code"                     # where relative workspace names are looked up (default: ~/Projects)
voice = "~/voices/en_GB-alba-medium.onnx"   # any Piper voice; its .onnx.json sits beside it
```

The voice applies when Nori next starts; the rest apply right away.

## Using Nori

### Voice shortcuts

- **Tap F9** to start listening. Tap it again to finish and submit what you said.
- **Hold F9** for more than 400 ms to use push-to-talk. Release it to finish and submit.
- **Ctrl+Shift+F9** stops Nori and its workers. Use **Relaunch Nori** to clear the stop latch.

The first press starts capture immediately. A release at exactly 400 ms counts as a tap. The threshold is `F9_TAP_THRESHOLD_MS` in `nori/supervisor.py`. Use `nori dismiss`, lock the desktop or stop the service to cancel capture. A missing release while the key is down is still guarded by the existing 45-second timeout. A tap-started capture closes by itself after 120 seconds if the second tap never comes. Nori records 0.2 seconds after you let go and pads the audio with silence before recognising it. It repairs a misheard “Nori” after a greeting, and known mishearings of your home place (“Perth” heard as “berth”, for example).

Click Nori’s portrait, message or other non-control area of the tile to hide it. The task, any pending approval, and any listening, transcription or playback continue. If the tile was listening, use the usual F9 gesture to submit. New updates can show a card again. The task report stays available through `nori report ID`, and `nori panel` can reopen a pending approval.

### Model pairs

With Nori running, use `nori model-pair` to show the current pair and both model names. To switch, run one of these commands.

| Command | Companion | Specialist |
| --- | --- | --- |
| `nori model-pair opencode` | `hy4-flash-free` | `beam-free` |
| `nori model-pair claude` | `claude-haiku-5-5` | `claude-sonnet-5-5` |
| `nori model-pair codex` | `gpt-6-luna` | `gpt-6.2-astra` |

To replace one model of a pair, run `nori model-pair PRESET companion|specialist MODEL`, for example `nori model-pair opencode specialist some-model-free`. Nori checks the name against live data before it saves it, and for OpenCode Go it accepts only a model that the catalog lists as free chat for that role. Use `default` as the model to go back to the shipped name. Claude Code and Codex have no read-only model list that Nori can use with its subscription sign-in, so they cannot be verified and only accept `default`.

OpenCode Go is the default when no preference has been saved. The command updates the single `provider` setting in Nori’s local state. The pair applies to new requests immediately and persists across service starts. Existing tasks keep their recorded provider. The approval-based `nori provider` command updates the same setting.

### Model availability watchdog

`nori check-models` checks every model Nori is configured to use: the active companion and specialist pair and the two web lookup models (`--all` also checks the other presets). It asks no model anything and only makes a read-only OpenCode Go catalog request. For OpenCode Go a model is `ok` only when the live catalog lists it and it is still free chat by the same rule that every call uses. Otherwise it is `missing` or `no longer free`. Claude Code and Codex are `unverifiable`, and so is any model when the catalog or Nori's settings cannot be read. An unverifiable model is never marked unavailable. The exit status is 0 when all are ok, 1 when a model is gone or no longer free, and 2 when nothing is gone but some models cannot be verified. The last result is saved in `~/.local/state/nori/model-check.json`.

Nori never switches a model by itself. A model that is gone or no longer free keeps being refused with a plain message. `--notify` sends a desktop notification (once per new problem, `--remind` every time) and tells a running Nori to show a card that names the model and says nothing was switched. The card opens a picker in Nori's panel. It lists only models that the last check verified as free for that role, with their names and a free label from the catalog. Choosing one checks it again and then saves it. `nori model-pair` and `nori web-models` use the same check. Nori runs the check at every service start, and `nori-model-check.timer` runs it every 6 hours (`Persistent=true`). `bin/install` installs and enables the timer and `bin/uninstall` removes it.

### Background web lookup

Ask Nori by voice or text for information that needs the web, such as “What's the weather today?” Nori starts a read-only lookup without an approval card. Click the tile to hide it while the lookup runs or use **Stop** to cancel the lookup. The answer comes back as a card and spoken summary. **Details** and `nori report ID` show the full short answer and its source URLs. Computer actions still require approval.

`nori web-models` shows both lookup models. Use `default` in place of the model ID to reset a tier. `nori web-models quick MODEL` and `nori web-models research MODEL` only save a name that the model check can verify. Claude models cannot be verified read-only, so today they are refused and only `default` is accepted. Quick uses Haiku 5.5 for single facts. Research uses Sonnet 5.5 for comparing or interpreting sources. Claude handles lookups alongside any active companion pair. It receives the current question and can use hosted web search and fetch. Nori’s companion stays tool-free.

Quick has a 30-second deadline and an 18,000-token reservation. Research has a 60-second deadline and a 22,000-token reservation. The lookup task defaults to a 24,000-token ceiling including interpretation. An explicit `nori cap` setting applies, along with the existing rolling limits and included-only subscription gate. If the connection is interrupted before usage comes back, the reservation remains charged to the local ledger. Provider usage may already have been incurred when a lookup is stopped.

### Offline voice models

From the checkout, run these commands to download and install the Parakeet English recognizer and the default Piper voice (Ryan, medium). To speak with a different voice, set `voice` in `config.toml` as above.

```sh
bin/fetch-voice-models
bin/setup-voice
```

The download comes from the pinned [Sherpa ONNX Parakeet release](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemo-parakeet_tdt_ctc_110m-en-36000-int8.tar.bz2) and [Sherpa ONNX Piper Ryan release](https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-en_US-ryan-medium.tar.bz2). The fetch command checks archive and extracted-file SHA-256 hashes and reuses valid files in the Git-ignored `.voice-models/` directory. Run `bin/fetch-voice-models --verify` to check the cache offline. Setup verifies the cache and copies the files to `~/.local/share/nori/models/`.

## Development

```sh
uv run --no-project --python 3.12 --with-requirements requirements-voice.txt python -B -m unittest discover -s tests
```

| Path | What |
|---|---|
| `nori/` | the supervisor, providers, approval gate, voice, intents and CLI |
| `desktop/` | the Qt Quick overlay (`Main.qml`) and its layer-shell host |
| `bin/` | install, uninstall, release packaging, voice model setup |
| `tools/record-demo/` | records real demos in an isolated session |

## What's next

Nori is a work in progress. Coming up:

- **More reliable short greetings.** Recognition of “Hi Nori” on its own is still unreliable; the typing box covers
  those moments for now.
- **Finishing the hands-on checks** of the voice loop, the approval gate, the three backends and their limits, and a
  clean start after a real reboot.
- **Clearer spoken status**, so a voice status update names the task and how long it has been running.
- **A choice of speech-recognition model**, to match the choice of voice.
- **Under consideration:** desktops beyond Hyprland. Fullscreen and the shortcuts are Hyprland-specific today.

Nori is actively developed and regularly updated. Issues, ideas and pull requests are welcome.

## About the demo

The GIF and the four stills above come from one real session, recorded with
[`tools/record-demo/`](tools/record-demo/):

- Nori ran from this repository with its own state and settings, with its real overlay in a separate headless sway
  session, so nothing appeared on (or changed) the recording machine's desktop.
- The requests were typed (`nori text …`) and are captioned at the top. Every reply came live from the Claude pair
  (Claude Haiku 5.5 companion; Claude for the web lookup), and each **Approve** approved a real proposal.
- The calculator really opened: inside the isolated session, apps start through a small stand-in for
  `systemd-run` so they open there instead of on the host desktop.
- Speech was muted for recording, so the GIF is silent. The frames are cropped to the corner where Nori lives.

## License

[MIT](LICENSE). The default voice and recognizer models are downloaded from their publishers and keep their own
licences. The Nori character art was made for this project.
