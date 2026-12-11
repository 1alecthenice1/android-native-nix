# android-native-nix

[![check](https://github.com/1alecthenice1/android-native-nix/actions/workflows/check.yml/badge.svg)](https://github.com/1alecthenice1/android-native-nix/actions/workflows/check.yml)

A real `/nix/store` for one app on a **locked, verified-boot** Android — Nix without
proot. Platform patches + SELinux policy for AOSP/LineageOS-based ROMs, and a
session setup for the [Nix-on-Droid](https://github.com/nix-community/nix-on-droid)
app as the terminal.

Tested on a Pixel 10 Pro Fold (rango) running LineageOS 24 (Android 17), bootloader
relocked with our own key. Built and verified on the phone: glibc programs, Nix
local builds, `home-manager switch`, Python multiprocessing, a normal interactive
bash. The device build this comes from:
[lineage-rango-android-native-nix](https://github.com/1alecthenice1/lineage-rango-android-native-nix).

## In plain terms

Android phones can run a full Linux toolset through an app called Nix-on-Droid, but it normally runs inside a translation layer (proot) that intercepts every system call. That makes it slow and unreliable. This project removes the translation layer: it changes the phone's operating system so that one trusted app can run Linux software natively, while every other app keeps Android's normal security rules.

**Results, measured on a Pixel 10 Pro Fold:**
- Programs start **2–4× faster**; file-heavy work runs **6–21× faster** (table under *How much faster*).
- No root access, no disabled security rules, and the bootloader stays locked.
- Every change is the narrowest one that works, and each one is explained in [docs/findings.md](docs/findings.md).
- An automated acceptance test (`session/native-test.sh`) checks every piece on the phone and names the missing one if something fails.
- In daily use on my own phone, which has taken 32 signed system updates from the pipeline in the device repo.
- Fails safe: if any piece is missing, the login falls back to the old proot method on its own, so a bad change never leaves the phone without a working terminal.

**AI features built on top, in five apps of the device build:**
- **Workstation:** an AI coding assistant (Anthropic's Claude Agent SDK) that runs on the phone without special permissions. Every action that needs approval is shown to the user on screen and only runs if they allow it.
- **Art feed, Read with Claude, Bench:** the phone's TPU finds the text in a picture (or ranks articles), and Claude gets only what it needs. On 40 museum inscriptions, sending Claude close-up crops chosen by the TPU read **111% more characters** than sending one full image (measured with Claude Opus; study in [art-feed-claude.md](https://github.com/1alecthenice1/lineage-rango-android-native-nix/blob/main/docs/art-feed-claude.md)).
- **Messaging:** texts from unknown senders are checked for scams on the TPU. Nothing leaves the phone.

## From native Nix to on-device AI

Native Nix started as a speed fix. What it really changed was **what kind of
software can run on the phone and how Android can work with it**:

```
 native Nix                  the Nix bridge                on-device AI
 ──────────                  ──────────────                ────────────
 real Linux processes   ──▶  a system app that gives   ──▶ Claude Code on the phone
 (Node.js, Python/numpy,     those processes Android's     (Workstation), TPU search,
 LiteRT) + an identity       functions: notifications,     TPU text detection for
 the system can verify       mic, sensors, security        Claude, dictation,
 (the nix_app domain)        chip, share sheet, jobs       overnight indexing
```

1. **Real Linux AI tooling runs on the phone.** Each blocked system call was found
   and allowed for this one app only. Two of them opened the door to AI work:
   Node.js (which Claude Code runs on) needed `io_uring` to fail gracefully instead
   of killing the process, and numpy needed the memory-policy calls OpenBLAS uses.
   Google's LiteRT compiles models for the Tensor TPU **on the phone itself**, and
   the Claude Agent SDK and Python come straight from nixpkgs (Google's prebuilt LiteRT
   release is pinned by hash in the same Nix build).
2. **The system can trust one app.** The extra rights live in an SELinux domain,
   `nix_app`, that only the pinned, signed Nix app gets. That gives the operating
   system a **verifiable identity** to open narrow channels to, and nothing else:
   one rule lets the art feed reach the embedding server inside the Nix app, one
   lets the Nix app reach the bridge.
3. **The Nix bridge** ([docs](https://github.com/1alecthenice1/lineage-rango-android-native-nix/blob/main/docs/nix-bridge.md))
   is a privileged system app that serves Android's functions to those Linux
   programs over one socket, and answers only that app. Command-line tools can post
   notifications, record from the microphone, read sensors and radios, sign with the
   phone's security chip (fingerprint every time), talk to a YubiKey over NFC, and
   take files from the share sheet.
4. **New ways for Android and Linux programs to work together.** Android apps in
   the ROM start Nix programs on demand (the art feed wakes a TPU embedding server;
   the Workstation screen starts its agent), Android's job scheduler runs a nightly
   Nix job when the phone is charging and idle (photo indexing on the TPU), and
   "Share → Nix-on-Droid" hands any file to a Nix tool.

### Five apps, one pattern

Every AI feature follows the same path: an Android app in the ROM → a socket SELinux opens
only to the ROM's apps → a program in the Nix environment → the phone's TPU and/or Claude. The pieces are
shared: one TPU embedding server, one Claude server (one socket and token per app), one
bridge.

| App (since build) | What the AI does | How it reaches the Nix side |
|---|---|---|
| Art feed search (15) | Search works by meaning: EmbeddingGemma on the Tensor TPU | Starts the embedding server itself; sepolicy 0003 lets the ROM's privileged apps connect |
| Workstation (24) | Claude Code on the unfolded phone: chat, diffs, editor, terminals, offline dictation (Whisper) | The privileged screen only **displays**; the agent runs in the unprivileged Nix app, and every action that needs approval is decided on screen |
| Art feed × Claude (26; TPU detector 27) | Explains a work and reads its inscriptions, calligraphy and seals | Starts the Claude server; the TPU picks what Claude reads closely |
| Read with Claude (28) | The same reading for any photo, shared image or screen | Same server, its own socket and token |
| Bench (28) | Ranks engineering articles from what you read; groups the week into themes; Claude explains a piece on tap | TPU embeddings + the same Claude server |
| Messaging (29) | Scores texts from unknown senders for scams | Gets TPU embeddings only. It parses messages from strangers, so it can't run commands: the bridge starts the server for it |

Plus a nightly job (by build 19): Android's job scheduler runs a Nix program while the
phone charges and is idle, which indexes new photos on the TPU for search by meaning.

### One request, end to end: "Read the text"

1. **Tap** in the art feed (a system app). If the Claude server isn't running, the app
   starts it inside the Nix app, through Nix-on-Droid's run-command permission, which the
   ROM pre-grants to its own apps.
2. **Hand-off:** the image and a fresh 32-byte token go over a socket that SELinux
   opens only to the ROM's privileged apps. The token makes it this app's: the server checks it and
   accepts only this app's kind of request.
3. **TPU:** `tpu-detect`, built in Nix against Google's LiteRT (prebuilt release,
   pinned by hash) and compiled for the TPU on the phone (about 2.8 s, once per server
   start), finds the writing in a 960×960 frame in **11.5–13 ms**. The CPU takes 209–244 ms for the same model.
4. **Crops:** Python and Pillow (also from nixpkgs) build an overview plus full-resolution
   crops of the regions, best first, until a 12,000-visual-token budget is used up
   (at most 16).
5. **Claude:** the Agent SDK sends them on the user's own Claude Code login with **no
   tools and one turn**, so a prompt hidden in a picture can only change the answer
   text. The answer streams back line by line. Measured with Opus on 40 works: about
   34 s and 6,500 input tokens per answer.

The privileged app holds no model and no credentials. The Nix side has no Android rights
beyond its own sockets. Native Nix is what makes steps 3–5 possible on a phone: the
Agent SDK runs Claude Code on Node.js, which needed the `io_uring` fix; Python and
Pillow come from nixpkgs, and the pinned LiteRT release builds in the same flake. It
also makes them quick: the embedding server starts in 0.5 s instead of 1.9 s under proot, and each command-line call to the bridge
takes 0.07 s instead of 0.24 s (measurements in the bridge docs).

## What this has to do with data center critical environments

I'm an industrial electrician with a background in medium-voltage power restoration and
AWS data center engineering operations, moving into critical environment engineering.
These tools weren't built for a data center; this is how the practices behind them carry
over:

| In this project | In a critical environment |
|---|---|
| Nix pins every package; any machine builds the same system, and a known-good generation is one step back | Standard configurations without drift across a fleet; a back-out plan for every change |
| Extra rights go to one app by verified identity, over one socket that checks its caller | Segmented building-management, power-monitoring and OT networks; least-privilege vendor access |
| AI runs on the device's own accelerator, next to the data; the coding agent acts only after a person approves | AI beside the equipment that keeps working when the uplink is down, with the technician authorizing under the procedure |
| If any piece is missing, the login falls back to the old method on its own | Fail safe: degrade instead of going down (the same thinking as transfer switches and N+1) |
| An acceptance test names the piece that failed; benchmarks before and after | Commissioning functional tests; baseline readings |
| Test system first, signed updates, install verified on the device | Staged changes under a method of procedure, verified at each step |

Incident reports, root-cause analyses and change procedures from my own infrastructure:
[ops-portfolio](https://github.com/1alecthenice1/ops-portfolio).

The rest of this page is the technical detail for people who want to build it.

---

## Why

Nix-on-Droid runs Nix inside proot, which traces every system call: slow (shell
startups measured in seconds, Emacs in minutes — see nix-on-droid#192), fragile, and
it fakes hard links. Running natively needs things an Android app can't do on its
own: a `/nix` path, system calls the app seccomp filter kills, terminal ioctls the
SELinux policy blocks, hard links, `/dev/shm`. Only the ROM can grant them — and it
can grant them to **one app** without weakening the rest of the system.

## What the ROM does

| Problem natively | Fix | Where |
|---|---|---|
| no `/nix` (read-only, verified root) | empty mountpoint in the root image; zygote bind-mounts the app's own data dir on `/nix` **in that app's mount namespace only** | `frameworks/base` 0001, `native-nix.mk` |
| glibc programs die with SIGSYS ("Unknown signal 31", nix-on-droid#252): the app seccomp filter lacks `set_robust_list`, `rseq`, `faccessat2`, `fchmodat2`, `openat2`; later also set\*id (ssh-agent), `accept` (OpenSSH ControlMaster), `mbind`/`get_mempolicy`/`set_mempolicy` (OpenBLAS: numpy, matplotlib); io_uring stays blocked but returns ENOSYS instead of killing (Node.js/libuv falls back) | a second app filter with those calls, used only for that app (`docs/findings.md` §2) | `bionic` 0001, `frameworks/base` 0002 |
| `#!/usr/bin/env` scripts: no `/usr` | zygote binds `/system/bin` on an empty `/usr/bin` mountpoint (app only) | `frameworks/base` 0003 |
| no `/dev/shm` (`sem_open`, `shm_open`, Python multiprocessing) | private 1 GB tmpfs, app-owned, labelled like the app's data | `frameworks/base` 0004, `nix.rc`, `nix.te` |
| no prompt / line editing, Nix builder "getting pseudoterminal attributes": glibc ≥ 2.42 uses `TCGETS2`…`TCSETSF2`, not in Android's pty ioctl allowlist | allowed on the app's own ptys (`untrusted_app_all_devpts`) | `system/sepolicy` 0001 |
| hard links forbidden for all untrusted apps (and glibc's `sem_open` needs `link()`) | allowed **only within the app's own data** | `system/sepolicy` 0001 |
| phantom process killer kills child processes above 32 (and the shell with them) | off by default | `native-nix.mk` |
| no `/etc/resolv.conf` for glibc/musl resolvers | shipped in `/system/etc` | `native-nix.mk` |

The extra SELinux rights live in a dedicated domain **`nix_app`**, assigned only to the
package named in `ro.nix.package` **and** signed with the key pinned in
`mac_permissions.xml` (Nix-on-Droid's F-Droid key by default). Every other app — and
another build of the same package with a different key — keeps Android's stock rules.

## Security model, honestly

- No root anywhere, no daemon, no neverallow disabled; the bootloader stays locked.
  The Nix store is ordinary app data: encrypted with the user's credentials, removed
  with the app, invisible to other apps.
- What is relaxed, for that one app: a few syscalls in its seccomp filter (see §2 of `docs/findings.md`), terminal
  ioctls on its own ptys, hard links inside its own data, `/dev/shm`. Android forbids
  hard links for untrusted apps partly because installd must be able to delete an
  app's files reliably; links confined to the app's own data dir don't escape it, but
  this is still a deliberate change to AOSP hardening — weigh it.
- Nix runs single-user, without a build sandbox (no user namespaces on Android).
- Whoever controls the pinned signing key controls what runs in `nix_app`. Pin a key
  you trust; to use your own Nix-on-Droid build, put its certificate in
  `sepolicy/certs/` and `keys.conf`.

## Use it

ROM side (AOSP/LineageOS tree, tested on lineage-24.0):

```
git clone <this repo> vendor/native-nix          # into the tree root
vendor/native-nix/apply-patches.sh .             # bionic, frameworks/base, system/sepolicy
# in your device/product makefile:
$(call inherit-product, vendor/native-nix/native-nix.mk)
```

Phone side, after flashing (Nix-on-Droid installed and bootstrapped once as usual):

```
session/native-setup.sh push                                   # computer, phone on adb
bash /sdcard/Download/nix-native/native-setup.sh install       # in the app (proot)
# close and reopen the app: the native login bootstraps /nix once (~1 GB download)
bash /sdcard/Download/nix-native/native-test.sh                # check everything
```

`session/` has the login (falls back to proot if anything is missing), the setup
script, an example home-manager flake, the benchmark, and the test (`ALL PASSED` expected; each FAIL
names the missing piece).

### Workstation agent (optional)

`session/workstation/` is the agent for the **Workstation** screen of the device build's Nix
bridge app (Claude Code on the Fold: chat, Keep / Drop diff cards, editor, terminal tabs —
[docs/workstation.md](https://github.com/1alecthenice1/lineage-rango-android-native-nix/blob/main/docs/workstation.md)).
The screen is a privileged system app that only displays; `ws-agent` (Python, Anthropic's
Claude Agent SDK) runs Claude Code, the shells and the project files here, in the
unprivileged native-Nix app, and every tool use that needs approval is decided on the
screen. It needs that ROM's bridge app (build 24+; terminal tabs 25+).

```
# home.nix
workstation.enable = true;
workstation.hosts = [ "mybox" ];   # optional: ssh host aliases for remote projects/terminals
```

Then `home-manager switch`, sign in once with `claude` in the terminal, set
`allow-external-apps = true` in `~/.termux/termux.properties` (the screen starts
`ws-agent-launch` through RUN_COMMAND with a one-time token), and open Workstation.
`ws-agent-test --socket-only` runs its transport, terminal and relay checks without model
calls. Dictation needs a `dictate --quiet FILE.wav` command that prints the text (e.g. a
whisper.cpp wrapper); without one the mic button reports that.

### Art feed × Claude, with the TPU as preprocessor (optional)

`session/art-ask/` is the Claude side of the device build's **art feed**: "Tell me more"
about an artwork and "Read the text" (transcription and translation of inscriptions,
calligraphy and seals), with follow-up questions. Claude Code runs on your own Claude
login, with no API key and no tools. `session/tpu-detect/` runs PP-OCRv5's text detector
on a Tensor G5 phone's TPU:
- it's compiled on the phone by Google's Apache-2.0 LiteRT plugin; no Tensor SDK sign-up;
- it takes about 12 ms per image;
- art-ask uses it to send Claude full-resolution crops of the writing: +111 % characters
  read on 40 museum inscriptions compared with one 1,568 px image.

The study is in
[docs/art-feed-claude.md](https://github.com/1alecthenice1/lineage-rango-android-native-nix/blob/main/docs/art-feed-claude.md),
and the scripts behind it in `session/art-bench/`.

```
# home.nix
artAsk.enable = true;
tpuDetect.enable = true;   # Tensor G5 phones: find the writing first, send crops
```

It needs that ROM's art feed (build 26+; crops from build 27).

## How much faster

Pixel 10 Pro Fold, LineageOS 24, Nix 2.34.9 and the same nixpkgs pin in both sessions;
median of 5 runs (`session/bench.sh`, run once natively and once inside the proot session):

| Test | native | proot | factor |
|---|---|---|---|
| bash login shell start | 0.044 s | 0.098 s | ×2.2 |
| `python3 -c pass` | 0.050 s | 0.180 s | ×3.6 |
| Emacs start (`-Q --batch`) | 0.079 s | 0.301 s | ×3.8 |
| Emacs loading org-mode | 0.165 s | 1.428 s | ×8.7 |
| `nix eval nixpkgs#hello.version` | 0.217 s | 1.307 s | ×6.0 |
| `find` over the store (stat-heavy) | 0.065 s | 1.353 s | ×20.8 |
| tiny binary (exec latency) | 0.020 s | 0.091 s | ×4.5 |

proot traps every system call, so the gap grows with the number of calls: starting a
program costs 2–4×, anything that opens many files (loading Lisp, evaluating Nix,
walking the store) 6–21×.

## Status and limits

- Device-independent in principle (zygote, bionic, sepolicy are generic); tested on one
  device and one Android version so far. Reports from other devices welcome.
- User 0 only; one package; no build sandbox; `/proc/stat` stays closed (top/htop show
  no CPU totals; set `GC_NPROCS` for Nix's GC).
- `docs/findings.md` lists every obstacle, how it showed up, and why each fix is the
  narrowest one that works — useful even without a custom ROM.

## Related

- [lineage-rango-android-native-nix](https://github.com/1alecthenice1/lineage-rango-android-native-nix)
  — the full device build (signing with own keys, relock, OTA updates) this is
  extracted from; the worked example.
- nix-on-droid#252 (rooted bind mounts → "Unknown signal 31"), #192 (removing proot).

## Licence

Apache-2.0 (like the AOSP code the patches touch).
