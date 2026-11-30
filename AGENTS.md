# AGENTS.md — SVC

The README states what the product is; this file states what must never change.

## Invariants

- **CPU only.** No CUDA, no GPU, no vendor runtime, anywhere in the tree. The pinned artifact is
  the cpu-portable prebuild; a GPU path is a new product, not a flag.
- **One pinned prebuild.** `MANIFEST.json` is the single source of the audio.cpp release — tag,
  asset names, sha256 per platform. Changing the pin means updating the manifest and every asset,
  nothing else.
- **Downloads, never builds.** The product downloads and verifies; it does not compile. No torch,
  no ffmpeg, no sox, no build step in the installer.
- **Self-contained tree.** Everything the product touches stands under the clone: `runtime/`
  (gitignored) is installer-made and regenerable. No machine-global installs, no writes outside
  the tree.
- **Loopback is the boundary.** The ASR server binds `127.0.0.1` (TTS has no
  server — it is a local CLI process). The companion is a process on the
  operator's own machine, not a service.
- **The bridge is one-way files.** One file per utterance into a polled dir — no socket, no
  protocol, no shared memory, in either direction.
- **No bundled voice.** The voice is the operator's — a sample they own the rights to, or a
  recording the installer made — or the model's built-in one. Nothing stranger's voice ships in
  the tree.
- **Console output is pure ASCII.** The Windows default console is cp1252; a `UnicodeEncodeError`
  is a product bug, not an environment quirk.
- **A refusal is a word.** Failures state themselves by name — the missing device, the failed
  pull, the refused model, the transcript that did not stand. Silence is not a state.
- **Docs are self-contained.** The README and this file describe the product — never a
  session, a machine, or an internal path. No design diaries: the tree ships
  product docs only.

## The installer is the test

The smoke test (TTS sentence → play it → transcribe it back → compare) is the product's
verification: keep it honest. A change that breaks the loop is a change that breaks the product,
and the installer must say so before the service starts. The loop is verified on both platforms —
Windows and Linux, the Linux leg under WSL2.
