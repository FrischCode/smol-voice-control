# S ╲╱ C • Smol Voice Control

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
![Compute](https://img.shields.io/badge/Compute-CPU%20only-brightgreen)
[![Engine](https://img.shields.io/badge/Engine-audio.cpp-7057FF)](https://github.com/0xShug0/audio.cpp)

SVC is a **push-to-talk voice loop for your coding agent** on the hardware you already carry: the
headset on your head, and a $10 2.4 GHz presentation clicker in your pocket. Hold the talk button,
speak, release — the companion transcribes the utterance (Parakeet-TDT 0.6B), hands it to the agent
over a file-drop bridge, and speaks the reply back into the headset (tiny-voca 4.5M, one of two
built-in voices). One clone, one pinned 33 MB prebuild, ~900 MB of models: the entire ASR+TTS
stack is a single [audio.cpp](https://github.com/0xShug0/audio.cpp) binary on a plain CPU — no
torch, no ffmpeg, no GPU.

> [!NOTE]
> SVC is a companion for [pi](https://pi.dev/) and [S ╱─╲ H](https://github.com/FrischCode/smol-agentic-harness):
> the pi extension injects the transcript into the live session and speaks the reply back, and a
> small bridge (`svc.sah_voice`) does the same for a SAH run — no changes to either. The installer
> can copy the extension into SAH and or pi for you.

> [!NOTE]
> SVC ships the pin and the path, not the weights: the installer pulls the pinned audio.cpp
> prebuild (sha256-checked) and takes the two models through audio.cpp's own model manager, once.
> Everything then stands inside the clone — move the folder, keep the setup.

## Splash

<a href="assets/svc.png">
  <img src="assets/svc.png" width="600">
</a>

## Contents

- [Quickstart](#quickstart)
- [The front door (`install.bat` / `svc.bat` / `stop.bat`)](#the-front-door-installbat--svcbat--stopbat)
- [The machine's own config (`config.json`)](#the-machines-own-config-configjson)
- [What the companion does](#what-the-companion-does)
- [The models](#the-models)
- [Hardware: the clicker](#hardware-the-clicker)
- [Buttons](#buttons)
- [How it works](#how-it-works)
- [Testing](#testing)
- [Credits](#credits)

## Quickstart

The tree is self-contained: a copy of it is the same product on another machine, `runtime/` being
installer-made and regenerable. It needs Python 3.10+, a headset, and something with buttons:

```bat
rem 1. get the tree, somewhere stable:
git clone https://github.com/FrischCode/smol-voice-control C:\Work\SVC
rem 2. the installer is the whole setup: the venv, the pinned prebuild (sha256-checked),
rem    the two models (~900 MB, once), your mic, your clicker (press its buttons when
rem    asked), the voice — and it ends with a smoke test you can hear:
cd C:\Work\SVC
install.bat
rem 3. the front door from then on:
svc.bat
```

`python svc/companion.py` is the whole companion; the launcher stands up the ASR server it
supervises and then starts the companion (TTS needs no server — it runs through the audio.cpp
CLI, one process per utterance, and the 20 MB model makes that a ~0.3 s cost). `stop.bat` stops exactly what the companion's pidfile
names. Linux: `./install.sh`, `./svc.sh`, `./stop.sh` — the same walk; the loop runs in WSL2 as
well (keys over the WSLg X server, audio over WSLg PulseAudio).

## The front door (`install.bat` / `svc.bat` / `stop.bat`)

- **`install.bat` / `install.sh`** — the one-time walk: the venv, the pinned prebuild, the models,
  the devices, the keys, the voice. `--yes` takes a straight run.
- **`svc.bat` / `svc.sh`** — the companion: the ASR server, then the companion itself.
- **`stop.bat` / `stop.sh`** — stops only what the pidfile names; a recycled pid is never touched.
- **`config.example.json`** — the annotated shape of the machine's own config.

## The machine's own config (`config.json`)

The installer writes `config.json` at the tree root (gitignored); `config.example.json` is the
committed shape. The keys a machine states:

| key | the companion reads it as |
|---|---|
| `input_device` / `output_device` | the mic / the speakers by PortAudio name — what the installer's walk picks |
| `keys.ptt` | the talk key (hold = record, release = send); the default is the clicker's own |
| `keys.stop_audio` / `keys.stop_agent` | instant silence / abort the agent's turn |
| `tts_voice` | the speaking voice: `F2` (female) or `M2` (male) — tiny-voca's two built-ins |
| `asr_language` | the transcript's language (shipped default: en) |
| `tts_text_cap` | how long a reply gets spoken, in characters (shipped default: 1200) |

Ports, paths and the prebuild are installer state; the pinned release stands in `MANIFEST.json`.

## What the companion does

```
clicker ──> svc companion (Python)
             ├ capture          (your mic, chosen at install) ── 16 kHz mono
             ├ ASR server       (audio.cpp, loopback)      → transcript
             ├ file-drop bridge ──> pi / SAH               (sendUserMessage / abort)
             └ TTS CLI          (audio.cpp, per utterance) → reply → your speakers
```

Its acts:

- **listens** — the talk key held: capture on the chosen mic; released: the utterance closes. On
  Windows the listener is bound to the clicker's device id, so the keyboard is invisible; on Linux
  (incl. WSL2) it is a global key listener.
- **transcribes** — the utterance to the ASR server: Parakeet-TDT 0.6B at ~10× real-time, a 10 s
  utterance standing in ~1 s.
- **hands off** — the transcript as a file into the bridge dir, polled: the pi extension reads it
  into the live session; `svc.sah_voice` does the same at the session the operator is sitting in
  on the SAH face.
- **speaks** — the reply, only for voice-initiated turns (typed turns stay silent), synthesized by
  tiny-voca at ~17× real-time and played through the chosen speakers; the stop-audio key kills
  playback instantly.

## The models

Small on purpose, both pulled by audio.cpp's own model manager:

**ASR — [Parakeet-TDT 0.6B v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3)** (NVIDIA, 600M
params, Q8_0 GGUF, 874 MB)
- ~10.4× real-time on a 6-core laptop i7 (audio.cpp benchmark, tuned)
- Absolute WER 13.31% (Q8) / 13.38% (F32); Q8↔F32 transcript agreement 91.7% — the quantization is
  a wash

**TTS — [tiny-voca](https://huggingface.co/n4ze3m/tiny-voca)** (Apache-2.0, 4.5M params,
~21 MB GGUF)
- English, two built-in voices: F2 (female) and M2 (male) — picked at install, `tts_voice` in the
  config; no voice cloning, no sample to record, no stranger ships in the tree
- ~17× real-time on a 16-core desktop CPU (measured: 25 s of audio in 1.5 s) — a 10 s reply
  stands in ~0.6 s; native long form (its own dizione phonemizer, no external dep)
- 5th of 45 English models on the Open TTS Leaderboard by WER (0.74%, F2; 0.76%, M2) behind
  Kokoro-82M and friends — clear, slightly synthetic
- Text is read deterministically — phonemes come from a lexicon, no language model in the loop —
  so file paths, run ids and IPs cannot be hallucinated: every character is read in order,
  separators (backslash, dot, colon) spoken as words
- SVC runs the [audio.cpp](https://github.com/0xShug0/audio.cpp) port — the very same prebuild that
  runs ASR. `tts_family` / `tts_path` / `tts_voice` in the config point at any TTS family this
  prebuild ships (kokoro_tts, …) if you want a different surface

## Hardware: the clicker

All you need is a **2.4 GHz wireless presenter remote** — something with a few buttons to keep in
your pocket. Example: the
[DinoFire 2.4 GHz wireless presenter](https://www.amazon.com/DinoFire-Wireless-Presenter-Presentation-PowerPoint/dp/B0CT53PXYR)
(~$10, USB dongle included):

<a href="assets/presenter-dinofire.png"> DinoFire 2.4 GHz wireless presenter remote (Amazon)<br><br>
  <img src="assets/presenter-dinofire.png" width="300">
</a>

### Why a presenter remote:

- **It's just a HID keyboard.** Every presenter remote is a tiny keyboard that emulates standard
  keys (Tab, arrows, volume rocker, blank-slide, …). The installer identifies the *device* itself —
  it asks you to press the talk button, reads which device the event came from, and from then on
  only that device can trigger the flow; typing on your regular keyboard is invisible to it
  (Windows, via Raw Input device filtering; Linux gets a global key listener instead).
- **2.4 GHz, not Bluetooth** — that's the whole point: real range (tens of meters, through walls)
  and zero pairing. The dongle stays put, the clicker comes with you; that's the design.
- **Any presentation device will do** — identification is per device, and whatever your buttons'
  scan codes are, the installer maps the three you press to talk / stop-audio / stop-agent; the rest
  pass through like normal keypresses.
- **Tape over the laser diode** if you'll carry it daily — a pocket laser is a fine presentation
  accessory and a terrible pocket item; nobody wants to lasere a coworker, a cat, or themselves.

No clicker? Any keyboard works — the keyboard path is a global listener: any device emitting the
configured keys triggers it.

## Buttons

| Button | Default key | Action |
|---|---|---|
| Talk | `Tab` | hold = record (release = transcribe + send); any other *SVC* key while recording cancels |
| Stop audio | `Up` | instant silence (kill playback) |
| Stop agent | `Down` | abort the current agent turn (== Esc) |

Any keys work — reconfigure in `config.json` (`keys.ptt` / `keys.stop_audio` / `keys.stop_agent`)
or re-run the installer. Combos like `ctrl+shift+x` are fine. Only replies to **voice-initiated**
turns are spoken; typed turns stay silent.

### Talking to SAH instead of pi

```
python -m svc.sah_voice --face http://127.0.0.1:8321 --runs-root <sah-tree>/runs
```

Point it at a running [SAHW face](https://github.com/FrischCode/smol-agentic-harness-webui), and
the words go to where the operator is sitting in it — the face's `focus` (which the page reports
on every navigation) decides the routing:

- a **fresh composer** → the transcript *starts* the session (a spawn standing in the composer's
  own workspace);
- a **live run** → the word is *steered* into it at the next turn boundary (SAH's control queue);
- an **ended run** → the word *follows* it — a new objective on the run's own log, the
  conversation carried.

In every case the run's reply comes back over the same file-drop bridge and is spoken, exactly as
a voice-initiated pi turn is. No face running? The legacy mode still steers one named run
directly: `python -m svc.sah_voice --run-dir <sah-run-dir> --sah-repo <path-to-sah>`.

## How it works

- **The clicker is a device, not a key.** On Windows the listener is bound to the clicker's own
  device id (Raw Input) — talk pressed on any other keyboard is invisible. On Linux the listener is
  global, because the events carry no device identity.
- **One pinned prebuild.** `MANIFEST.json` is the single source of the audio.cpp release — tag,
  asset, sha256 per platform — and the installer verifies before anything runs. Nothing is
  compiled: no torch, no ffmpeg, no sox.
- **CPU only, on purpose.** The product targets the laptop in the bag: a 600M ASR at ~10×
  real-time and a 4.5M TTS at ~17× real-time fit that budget with room to spare, and there is no
  CUDA path to maintain.
- **The bridge is one-way files.** One file per utterance into a polled dir — no socket, no
  protocol, no shared memory; the agent side is the only writer of replies.
- **Loopback is the boundary.** The ASR and TTS servers listen on `127.0.0.1` only; the companion
  is a process on the operator's own machine and holds no auth.
- **No cloned voice.** The speaking voice is one of tiny-voca's two built-ins — trained from
  scratch on synthetic speech, no recording of any real speaker involved. Nobody's voice ships in
  the tree.
- **A refusal is a word.** Every failure states itself — the missing device, the failed pull, the
  transcript that did not stand — never a silence the operator has to guess at.

## Testing

There is no separate suite; the loop is the test. The installer's smoke test is the product's
check: it synthesizes a test sentence through the real TTS, plays it through the machine's
speakers, transcribes it back through the real ASR, and compares the words — the operator hears the
sentence and reads the verdict. The loop stands on both platforms: Windows and Linux, the Linux leg
measured under WSL2. Contributor rules and the invariants are in [AGENTS.md](AGENTS.md).

## Credits

Built on [audio.cpp](https://github.com/0xShug0/audio.cpp) (the pinned prebuild, license per
upstream), and created, tested and inspired by using [S ╱─╲ H](https://github.com/FrischCode/smol-agentic-harness),
[pi](https://pi.dev/), [Qwen 3.8 Flash Next](https://huggingface.co/Qwen/Qwen3.8-Flash-Next) &
[Qwen 3.8 27B](https://huggingface.co/Qwen/Qwen3.8-27B)

This tree is MIT ([LICENSE](LICENSE)). Models: [Parakeet-TDT 0.6B v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3)
(CC-BY-4.0 — attribution: the link), [tiny-voca](https://huggingface.co/n4ze3m/tiny-voca)
(Apache-2.0).

<sup>Nov - C. Frischmuth • 2026</sup>
