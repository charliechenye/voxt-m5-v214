# Typeless Part 6

This runner measures time from the configured Typeless stop gesture to the last text change in a dedicated E1 Sink window. It replays the fixed AASR-Bench sample: 150 public clips, 67 English and 83 Mandarin. The existing audio playback, channel handling, 1.5 second lead-in, 0.5 second tail, MachClock timestamps, and score normalization are retained.

Part 6 uses a separate v2 work area at `$W6/v2`. It does not inspect Typeless preferences, history, dictionary, cache, or logs. Parts 1–3 keep their legacy runner.

## Before running

1. Install and sign in to Typeless Pro. Confirm the account plan and enabled languages yourself.
2. In Typeless, manually select one supported shortcut key and its `hold` or `toggle` mode. The example below assumes `fn` held down. The runner will not guess or try alternate shortcuts. Toggle uses one 40 ms press.
3. In macOS Keyboard settings, set the 🌐/Fn key action to **Do Nothing**. In Sound settings, set the system default input to **BlackHole 2ch**. In Typeless, select System Default or BlackHole 2ch as its microphone.
4. Allow the native Terminal app running the command under **System Settings → Privacy & Security → Accessibility**. `prepare` only checks this permission; it does not request or change it. The runner never opens a microphone.
5. Quit other dictation apps yourself. Do not use the Mac during playback. Keep the E1 Sink window in front and use a blank dedicated Sink window.
6. Note the account plan, Typeless languages and input, personal dictionary and writing style state, Wi-Fi or Ethernet, VPN state, and rough region. Unknown values can stay `unknown`.

The runner checks the fixed Typeless app bundle, BlackHole channels/default input, Accessibility post-event access, and compiles a clean local driver before downloading data. It does not launch, quit, or reset Typeless, change system settings, request permissions, or install software. If Typeless needs to be reset, do it by hand.

## Run in order

From a native Terminal window in the checkout:

```bash
cd "$HOME/code/voxt-m5-v214/code/e1" &&
export W6="$HOME/code/typeless-run" &&
python3 -B hardware/typeless.py prepare "$W6" --key fn --trigger hold &&
caffeinate -dimsu python3 -B hardware/typeless.py smoke "$W6" --lang en &&
caffeinate -dimsu python3 -B hardware/typeless.py pilot "$W6" &&
python3 -B hardware/typeless.py llmcheck "$W6"
```

`prepare` downloads the fixed sample and selects 16 deterministic pilot clips from the same pinned dataset revision. It writes the plan and all new protocol files under `$W6/v2`; the public audio cache remains under `$W6/audio`. An existing workspace must be private and owned by you. Do not reuse it after changing the shortcut, app, runner, sample, or protocol; choose a new `$W6` instead.

The command accepts manual declaration flags: `--account-plan`, `--languages`, `--typeless-input`, `--personal-dictionary`, `--writing-style`, `--network-type`, `--vpn`, and `--region`. Set them only from what you checked by hand; their default is `unknown`. In the full source checkout, `hardware/v214.py ACTION W --part 6` dispatches to this same runner. The standalone form above also works in the source-only package.

`smoke` plays one shortest pilot clip for the chosen language once. It is only a wiring check, not a scored result or pilot pass. Each smoke session asks you to confirm that Typeless is idle; after an interrupted or failed session, reset Typeless manually before confirming.

`pilot` measures both languages. Each language session asks you to confirm that Typeless is idle, then uses three independent warm-ups followed by five scored clips, with a 15 second settle window. It stops on a failed warm-up, empty output, timeout, focus loss, routing change, or driver fault. It does not automatically retry. After an interrupted or failed session, reset Typeless manually before confirming again.

Read the `llmcheck` output and compare every pilot transcript with its public reference. The command checks the complete bilingual pilot, required timing fields, focus and contamination flags, and replays 3, 5, and 10 second settle rules against the 15 second event sequence. It applies no arbitrary WER pass threshold. Language hints are prompts for manual review, not proof of transcript quality.

Only after `llmcheck` prints `PASS` and you have reviewed the text, start the full run:

```bash
caffeinate -dimsu python3 -B hardware/typeless.py run "$W6" --confirm-pilot
```

Each language gets three warm-ups before its scored clips. The full settle is 3 seconds; the deadline remains 60 seconds plus the source WAV duration after stop. A product empty/timeout is recorded and the session stops. To continue after any stop, manually reset Typeless and confirm it is idle when prompted, then run:

```bash
caffeinate -dimsu python3 -B hardware/typeless.py run "$W6" --confirm-pilot --resume
```

Resume retains measured empty/timeout outcomes and runs only unattempted IDs plus invalid measurement IDs. It does not retry a product failure for a faster answer. A Ctrl-C or SIGTERM releases only keys the driver itself posted, stops playback, and cleans up its own Sink process. SIGKILL cannot guarantee that cleanup. If a toggle session is interrupted, manually stop any recording before continuing.

After the run has one valid outcome for every fixed ID:

```bash
python3 -B hardware/typeless.py pack "$W6"
```

The local result package is `$W6/v2/other-apps-part6-results.zip`. Inspect the text and archive before sharing it. Product empty/timeout outcomes may be included with honest coverage statistics; incomplete runs and IDs awaiting an invalid-attempt rerun are rejected. The runner does not upload results. Full-run duration depends on audio lengths and Typeless response time; no fixed completion time is promised.

## Data and privacy

The AASR-Bench dataset does not include a license in this checkout. This runner does not redistribute audio. Researchers must verify permission for publication or sharing separately. SHA-256 values are checked against metadata from the same pinned dataset revision; this is not an independent signature verification.

Raw Sink text-change logs stay in the private local attempt directory. The result ZIP is rebuilt from an explicit field allowlist and excludes raw logs, argv, absolute paths, audio, device IDs, app history, environment variables, and unfiltered error strings. A Sink cannot tell whether text in its own text box came from Typeless or a person. Typeless output could also contain unexpected private text, so use a blank dedicated Sink and manually inspect the final text and ZIP. The runner cannot prevent Typeless itself from uploading test audio or context to its service.

Afterward, switch the system input back yourself and decide whether to remove your experiment directory or revoke Terminal Accessibility access. Typeless history is not read or deleted automatically.
