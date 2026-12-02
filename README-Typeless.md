# Typeless Part 6

This runner measures time from the configured Typeless stop gesture to the last text change in a dedicated E1 Sink window. It replays the fixed AASR-Bench sample: 150 public clips, 67 English and 83 Mandarin. Playback uses the existing AVAudioEngine path, channel handling, 1.5 second lead-in, 0.5 second tail, MachClock timestamps, and score normalization.

Part 6 uses a separate v2 work area at `$W6/v2`. It does not inspect Typeless preferences, history, dictionary, cache, or logs. Parts 1–3 keep their legacy runner.

## Before running

1. Install and sign in to Typeless Pro. Confirm the account plan and enabled languages yourself.
2. In Audio MIDI Setup, manually create an Aggregate Device named **Benchmark Input** and include **BlackHole 2ch only**. Do not include a physical microphone or another subdevice. The runner checks the Aggregate Device; it never creates or edits it.
3. In macOS Sound settings, set the default input to **Benchmark Input**. Leave the default output on your normal speakers or dock. The runner routes playback directly to BlackHole 2ch, so silence from the physical speakers during benchmark playback is expected.
4. In Typeless, select **Benchmark Input** as its microphone, or verify that Auto-detect resolves to Benchmark Input. Turn **Mute when dictating** off. Set the **Dictate** shortcut to **Fn** and choose **Toggle** mode.
5. In macOS Keyboard settings, set the 🌐/Fn key action to **Do Nothing**. Allow the native Terminal app running the command under **System Settings → Privacy & Security → Accessibility**. `prepare` only checks this permission; it does not request or change it. The runner never opens a microphone.
6. Quit other dictation apps yourself. Do not use the Mac during playback. Keep the E1 Sink window in front and use a blank dedicated Sink window.
7. Note the account plan, Typeless languages and input, personal dictionary and writing style state, Wi-Fi or Ethernet, VPN state, and rough region. Unknown values can stay `unknown`.

The runner checks the fixed Typeless app bundle, playback output channels, expected input channels and default-input selection, that Benchmark Input contains only BlackHole 2ch, Accessibility post-event access, and compiles a clean local driver before downloading data. It does not launch, quit, or reset Typeless, change system settings, request permissions, or install software. If Typeless needs to be reset, do it by hand.

## Run in order

From a native Terminal window in the checkout:

```bash
cd "$HOME/code/voxt-m5-v214/code/e1" &&
export W6="$HOME/code/typeless-run-v2.2" &&
python3 -B hardware/typeless.py prepare "$W6" &&
caffeinate -dimsu python3 -B hardware/typeless.py smoke "$W6" --lang en
```

The defaults are playback **BlackHole 2ch**, expected input **Benchmark Input**, shortcut **Fn Toggle**, one 40 ms tap to start and another to stop. Playback is fixed to BlackHole 2ch. Use explicit `--key`, `--trigger`, or `--expected-input-device` options to `prepare` only when overriding those settings. The expected input must be BlackHole 2ch itself or an Aggregate Device containing only BlackHole 2ch. The runner does not discover or switch shortcuts automatically.

After `prepare` has built the strict driver, run `build/typeless/e1-driver audio-check` for an audio-only route check. It plays a short tone to BlackHole 2ch, validates the configured system input, and sends no Typeless shortcut. The tone will be silent on the physical speakers.

`prepare` downloads the fixed sample and selects 16 deterministic pilot clips from the same pinned dataset revision. This revision uses protocol `typeless-v2.2` and schema 5. Use a fresh workspace if you have a V2.1 plan; plans and results from different session acceptance policies must not be mixed. Existing public audio can be reused only through the existing SHA-256 checks and private workspace rules. It writes the plan and all new protocol files under `$W6/v2`; the public audio cache remains under `$W6/audio`. An existing workspace must be private and owned by you. Do not reuse it after changing the shortcut, either device, app, runner, sample, or protocol; choose a new `$W6` instead.

The command also accepts manual declaration flags: `--account-plan`, `--languages`, `--typeless-input`, `--personal-dictionary`, `--writing-style`, `--network-type`, `--vpn`, and `--region`. Set them only from what you checked by hand; their default is `unknown`. In the full source checkout, `hardware/v214.py ACTION W --part 6` dispatches to this same runner. The standalone form above also works in the source-only package.

`smoke` plays one shortest pilot clip for the chosen language once. It is only a wiring check, not a scored result or pilot pass. Each smoke session asks you to confirm that Typeless is idle; after an interrupted or failed session, reset Typeless manually before confirming.

`pilot` measures both languages. Each language session asks you to confirm that Typeless is idle, then uses three independent warm-ups followed by five scored clips, with a 15 second settle window. It stops on a failed warm-up, empty output, timeout, focus loss, routing change, or driver fault. It does not automatically retry. An interrupted or incomplete pilot session is discarded; rerun a fresh bilingual pilot after manually resetting Typeless. A latest incomplete pilot blocks the full run even if an older pilot passed.

After the smoke prints `TYPELESS_SMOKE_PASS`, run the bilingual pilot and check it:

```bash
caffeinate -dimsu python3 -B hardware/typeless.py pilot "$W6" &&
python3 -B hardware/typeless.py llmcheck "$W6"
```

Read the `llmcheck` output and compare every pilot transcript with its public reference. The Driver runs the 3, 5, 10, and 15 second settle decisions through the same Swift helper; `llmcheck` validates the recorded calibration, complete bilingual sessions, timing fields, focus, and contamination. It applies no arbitrary WER pass threshold. Language hints are prompts for manual review, not proof of transcript quality. The 15 second calibration is finite evidence and cannot rule out edits that arrive later. The Sink has no request ID, so it cannot fully distinguish a previous response that arrives after a later key-down.

The pilot is frozen once the first formal session starts. Re-running `llmcheck` on the same pilot is allowed when it reproduces the same receipt; a new pilot requires a fresh workspace.

Only after `llmcheck` prints `PASS` and you have reviewed the text, start the full run:

```bash
caffeinate -dimsu python3 -B hardware/typeless.py run "$W6" --confirm-pilot
```

Each language gets three warm-ups before its scored clips. The full settle is 3 seconds; the deadline remains 60 seconds plus the source WAV duration after stop. A product empty/timeout is recorded and the session stops. To continue after any stop, manually reset Typeless and confirm it is idle when prompted, then run:

```bash
caffeinate -dimsu python3 -B hardware/typeless.py run "$W6" --confirm-pilot --resume
```

Resume retains accepted outcomes from normally completed sessions, including genuine product empty/timeout failures. It reruns every sample from a discarded session, including samples that appeared successful before the interruption; it never retries accepted product failures. A session is one Driver invocation for one language, including its warm-ups and scored rows:

| Session end | Resume treatment |
| --- | --- |
| Exit 0 with every expected row valid | Accept the session's scored outcomes |
| Exit 4 after a valid prefix and one scored empty/timeout | Accept the prefix and the product failure; do not retry those IDs |
| Exit 4 during warm-up | Keep the local failure record; accept no scored outcomes and rerun with fresh warm-ups |
| Interruption, driver fault, focus/audio interference, or any other abnormal exit | Discard the entire session for scoring and rerun its samples |
| Completed receipt with changed/missing results, bad hash, or invalid row order | Fail closed; inspect the workspace instead of treating it as retryable |

Before resuming after an interruption, confirm the previous Driver and Sink have stopped and reset Typeless manually. The READY prompt asks you to confirm this. Do not send an extra shortcut to recover the session. A Ctrl-C or SIGTERM releases only keys the driver itself posted, stops playback, and cleans up its own Sink process. SIGKILL cannot guarantee that cleanup. If a toggle session is interrupted, manually stop any recording before continuing. Discarding interrupted sessions may introduce selection bias if interruption is related to response time; it does not eliminate that risk. It may require replaying earlier clips from the same language session.

After the run has one valid outcome for every fixed ID:

```bash
python3 -B hardware/typeless.py pack "$W6"
```

The local result package is `$W6/v2/other-apps-part6-results.zip`. Inspect the text and archive before sharing it. Product empty/timeout outcomes may be included with honest coverage statistics; incomplete runs and IDs awaiting an invalid-attempt rerun are rejected. The runner does not upload results. Full-run duration depends on audio lengths and Typeless response time; no fixed completion time is promised.

## Data and privacy

The AASR-Bench dataset does not include a license in this checkout. This runner does not redistribute audio. Researchers must verify permission for publication or sharing separately. SHA-256 values are checked against metadata from the same pinned dataset revision; this is not an independent signature verification.

Raw Sink text-change logs stay in the private local attempt directory. The result ZIP is rebuilt from an explicit field allowlist and excludes raw logs, argv, absolute paths, audio, device IDs, app history, environment variables, and unfiltered error strings. A Sink cannot tell whether text in its own text box came from Typeless or a person. Typeless output could also contain unexpected private text, so use a blank dedicated Sink and manually inspect the final text and ZIP. The runner cannot prevent Typeless itself from uploading test audio or context to its service.

Afterward, switch the system input back yourself and decide whether to remove your experiment directory or revoke Terminal Accessibility access. Typeless history is not read or deleted automatically.
