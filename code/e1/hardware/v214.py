"""Every Voxt configuration of the M5 main result on one Voxt 2.1.4 build, and long dictations.

TAG is that build. A system is one Voxt configuration: its speech model (Qwen3-ASR
1.7B 8-bit or MOSS-Transcribe-Diarize, each with its Faster transcription draft),
the clean-up's service and model or none, and whether that clean-up waits for the
stop key (Transcribe's cleanAfterStop). Every cell sets Faster transcription on for
its speech model, except the FASTER_OFF cells, which turn it off. With a service on the internet the build's
default asks for the clean-up before the stop key (the head start: the whole text
known so far, after half a second of silence and at the stop key; "live"
systems); it does not run for a model on this Mac (local), and the "stop" systems
turn it off on the same build. SYSTEMS play the 150 AASR-Bench utterances of the
test sample (aasr-test.jsonl), LONG the long dictations of long_dictation.py, and
OTHER the other dictation apps, set up by hand: VoiceInk with its enhancement by
the local Qwen3-4B (part 1) and without it (part 2), Wispr Flow and macOS's own
Dictation on the 150 utterances, and Wispr Flow on the long dictations. Typeless
Part 6 is dispatched to the standalone runner below before legacy setup or runs.
Dictation keeps one language until it is changed by hand, so its English block
runs in part 1 and its Mandarin block in part 2, each after the operator sets
that language; VoiceInk's enhancement is switched by hand between the parts
alike.

PARTS orders the cells (a system on one language block) so that the configurations
the paper leans on run first; a live system and its stop twin run in the order
ABBA over the two blocks, so that a drift over the night falls on both. `run`
runs one cell at a time with run_cells.py, skips finished cells and resumes an
interrupted one; after each run it keeps Voxt's log lines of that time window that
say what the clean-up did (they carry counts, no text), since Voxt's own log rotates.

    python3 hardware/v214.py prepare W
    caffeinate -dimsu python3 hardware/v214.py pilot W --part 1
    python3 hardware/v214.py llmcheck W --part 1
    caffeinate -dimsu python3 hardware/v214.py run W --part 1
    python3 hardware/v214.py pack W --part 1

Part 3 runs the SELF_HOSTED systems: clean-up models the operator serves on GPUs of
their own (an OpenAI-compatible server under the model names below), reached through
Voxt's "custom" service. It has a work directory of its own, whose self-hosted.json
gives each system's API root and Voxt request settings (a provider's "generation"):

    {"v214-live-glm-5.3-flash": {"endpoint": "http://voxt-gpu.test:30001/v1", "generation": {}}, ...}

Voxt takes a loopback API root (localhost, 127.0.0.1) for a model on this Mac and
cleans up nothing while recording, so prepare refuses one: an SSH tunnel is reached
under a name that /etc/hosts points at 127.0.0.1. prepare also asks each server for
its models.

    python3 hardware/v214.py prepare W3 --part 3

prepare, llmcheck and pack check that the installed Voxt is TAG and stayed one
executable, the speech model and its draft, the clean-up's service and model and
live or stop in every cell's settings, the log lines of the sentence-by-sentence
live clean-up (none where the head start runs: it stands aside for it, and the
head start's own lines are debug lines, which Voxt does not write to its log
file), and, in Voxt's history, that every clean-up went to the intended
service. The history names the model by the service's id ("anthropic"); the API
model is the one the service's settings name, which each cell records.
"""

import argparse
from datetime import datetime
import hashlib
import ipaddress
import json
from pathlib import Path
import plistlib
import re
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from zipfile import ZipFile, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
E1 = HERE.parent
REPO = E1.parents[1]
SAMPLE = REPO / "data/e1/aasr-test.jsonl"
LONG_PLAN = REPO / "data/e1/long-dictation.jsonl"

TAG = "voxt-v2.1.5-beta.20261128.150"
DMG_SHA256 = "e6c37a6af8002b83590b48b130d755491ad6128d0f552eccbf2e104ef8188cba"
VERSION = TAG.removeprefix("voxt-v")
APP = Path("/Applications/Voxt.app")
VOICEINK = "com.prakashjoshipax.VoiceInk"
VOICEINK_SWITCH = "isAIEnhancementEnabled"
DICTATION_IM = Path("/System/Library/Input Methods/DictationIM.app")
DB = Path.home() / "Library/Application Support/VoxtNew/voxtnew.db"
LOGS = Path.home() / "Library/Logs/VoxtNew"

QWEN, MOSS = "asr.accurate", "asr.moss"
# Each speech model and its Faster transcription draft, at the revisions of Voxt's catalog.
SPEECH_MODELS = {
    QWEN: {"mlx-community/Qwen3-ASR-1.7B-8bit": "a8379a2e2f9e313c9292cdf1af4055ab56d50d55",
           "wilsonzheng0327/Qwen3-ASR-1.7B-dflash": "23a0db8ae3f0724ccb7227c969a57651ddade2e0"},
    MOSS: {"OpenMOSS-Team/MOSS-Transcribe-Diarize": "704aa4a9c304e8520be88901e0d1960158ef5b15",
           "wilsonzheng0327/MOSS-Transcribe-Diarize-dflash": "2e3f00b0932112e4f92a4ef67a4cd60ee855056c"},
}
OLLAMA = "0.13.1"
LOCAL_4B = ("ollama", "qwen3:4b-instruct-2507-q4_K_M")
LOCAL_30B = ("ollama", "qwen3:30b-a3b-instruct-2507-q4_K_M")
HAIKU = ("anthropic", "claude-haiku-5-5")
GPT_52 = ("openai", "gpt-5.2")
# Voxt 2.1.4's default (settings.DefaultRecleanSentences), set in every cell that cleans up.
RECLEAN = 2

# name: (speech model, clean-up service and model or None, the clean-up waits for the stop key)
SYSTEMS = {
    "v214-live-haiku": (QWEN, HAIKU, False),
    "v214-stop-haiku": (QWEN, HAIKU, True),
    "v214-live-gpt-5.2": (QWEN, GPT_52, False),
    "v214-stop-gpt-5.2": (QWEN, GPT_52, True),
    "v214-asr-qwen": (QWEN, None, False),
    "v214-asr-qwen-faster-off": (QWEN, None, False),
    "v214-local-4b": (QWEN, LOCAL_4B, False),
    "v214-asr-moss": (MOSS, None, False),
    "v214-moss-local-4b": (MOSS, LOCAL_4B, False),
    "v214-local-30b": (QWEN, LOCAL_30B, False),
    "v214-live-gpt-4.1-mini": (QWEN, ("openai", "gpt-4.1-mini"), False),
    "v214-live-sonnet": (QWEN, ("anthropic", "claude-sonnet-5-5"), False),
    "v214-live-opus": (QWEN, ("anthropic", "claude-opus-5-5"), False),
    "v214-live-gpt-6.1-sol": (QWEN, ("openai", "gpt-6.1-sol"), False),
    "v214-live-gpt-6-astra": (QWEN, ("openai", "gpt-6-astra"), False),
    "v214-live-glm-5.3-flash": (QWEN, ("custom", "glm-5.3-flash"), False),
    "v214-live-gemma-4-31b": (QWEN, ("custom", "gemma-4-31b"), False),
}
# Part 3's systems: models the operator serves, under these names, behind Voxt's custom service;
# HOSTED_FILE in part 3's work directory gives their API roots and request settings.
SELF_HOSTED = {"v214-live-glm-5.3-flash", "v214-live-gemma-4-31b"}
HOSTED_FILE = "self-hosted.json"
# Systems run with Faster transcription off: the speech model without its draft.
FASTER_OFF = {"v214-asr-qwen-faster-off"}
LONG = {
    "v214-long-asr-qwen": (QWEN, None, False),
    "v214-long-live-gpt-5.2": (QWEN, GPT_52, False),
    "v214-long-stop-gpt-5.2": (QWEN, GPT_52, True),
}
# Other dictation apps, set up by hand: name -> (set, the system of plan.main.example.json it
# copies or None, the fields it sets). Dictation starts and stops on Control pressed twice.
OTHER = {
    "v214-voiceink-enhance": ("main", "voiceink", {}),
    "v214-voiceink": ("main", "voiceink", {}),
    "v214-wispr-flow": ("main", "wispr-flow", {"key": "fn"}),
    "v214-macos-dictation": ("main", None, {"app": str(DICTATION_IM), "family": "system", "key": "left_control",
                                            "trigger": "toggle", "presses": 2, "press_gap_ms": 150}),
    "v214-long-wispr-flow": ("long", "wispr-flow", {"key": "fn"}),
}
SETS = {"main": SYSTEMS, "long": LONG}
# (set, system, block) in the order they run.
PARTS = {
    1: [("main", "v214-live-haiku", "en"), ("main", "v214-stop-haiku", "en"),
        ("main", "v214-stop-haiku", "zh"), ("main", "v214-live-haiku", "zh"),
        ("main", "v214-stop-gpt-5.2", "en"), ("main", "v214-live-gpt-5.2", "en"),
        ("main", "v214-live-gpt-5.2", "zh"), ("main", "v214-stop-gpt-5.2", "zh"),
        ("main", "v214-asr-qwen", "en"), ("main", "v214-asr-qwen-faster-off", "en"),
        ("main", "v214-asr-qwen-faster-off", "zh"), ("main", "v214-asr-qwen", "zh"),
        ("main", "v214-local-4b", "en"), ("main", "v214-local-4b", "zh"),
        ("long", "v214-long-asr-qwen", "en"), ("long", "v214-long-live-gpt-5.2", "en"),
        ("long", "v214-long-stop-gpt-5.2", "en"), ("long", "v214-long-stop-gpt-5.2", "zh"),
        ("long", "v214-long-live-gpt-5.2", "zh"), ("long", "v214-long-asr-qwen", "zh"),
        ("main", "v214-voiceink-enhance", "en"), ("main", "v214-voiceink-enhance", "zh"),
        ("main", "v214-macos-dictation", "en")],
    2: [("main", s, b) for s in ("v214-voiceink", "v214-wispr-flow", "v214-asr-moss", "v214-moss-local-4b",
                                 "v214-local-30b", "v214-live-gpt-4.1-mini", "v214-live-sonnet", "v214-live-opus",
                                 "v214-live-gpt-6.1-sol", "v214-live-gpt-6-astra") for b in ("en", "zh")]
       + [("long", "v214-long-wispr-flow", "en"), ("long", "v214-long-wispr-flow", "zh"),
          ("main", "v214-macos-dictation", "zh")],
    3: [("main", "v214-live-glm-5.3-flash", "en"), ("main", "v214-live-gemma-4-31b", "en"),
        ("main", "v214-live-gemma-4-31b", "zh"), ("main", "v214-live-glm-5.3-flash", "zh")],
}
# Utterances of each pilot cell (run_cells.py warms up on the same ones first); the
# long pilot plays the first round's 20 to 120 s dictations of one live system.
PILOT = {"main": 2, "long": 5}
PILOT_LONG = ("v214-long-live-gpt-5.2", "v214-long-wispr-flow")

# Voxt's log lines about the clean-up (internal/session, internal/omni).
LOG_LINES = {
    "live_request": re.compile(r"cleaned up \d+ characters while recording in \S+ \((\d+) prompt tokens, (\d+) cached\)"),
    "live_stop": re.compile(r"the live clean-up covered (\d+) of (\d+) characters \((\d+) cleaned characters asked again "
                            r"with the rest; (\d+) requests while recording, (\d+) cancelled[^;]*"
                            r"(?:; adopted the request under way: (true|false))?"),
    "live_failed": re.compile(r"the live clean-up stops, Stop cleans the whole text"),
    "stand_down": re.compile(r"no clean-up while recording: the language model \S+ runs on this Mac"),
    "early": re.compile(r"(\d+) characters were cleaned while the recording went on"),
    "asr_piece": re.compile(r": piece \d+ of the recording, "),
    "after_stop_piece": re.compile(r"piece \d+ of \d+: (\d+) prompt tokens, (\d+) cached"),
    "llm_failed": re.compile(r"language model \S+ \(.*\) failed after"),
    "delivery": re.compile(r"stop_to_delivery=(\S+)"),
}
HISTORY = (
    "select created_at, status, error, asr_provider, llm_provider, llm_model, audio_ms, asr_ms, llm_ms, total_ms, "
    "result = raw_text as unchanged from history where kind = 'transcribe' and created_at >= {start} "
    "and created_at < {end} order by created_at"
)
LONG_FIELDS = ("padded_duration_s", "n_changes")
LANGUAGE = {"en": "English", "zh": "Mandarin"}
HAN = re.compile(r"[\u4e00-\u9fff]")


def mode(spec):
    """asr, local, live or stop: what the clean-up does in a system."""
    _, polish, after_stop = spec
    if polish is None:
        return "asr"
    if polish[0] == "ollama":
        return "local"
    return "stop" if after_stop else "live"


def system_entry(spec, template, faster, hosted=None):
    asr, polish, after_stop = spec
    entry = dict(template, db=str(DB), asr=asr, faster=faster, enhance=polish is not None,
                 clean_after_stop=after_stop)
    if polish:
        entry["llm"], entry["llm_model"] = polish
        entry["reclean_sentences"] = RECLEAN
    if hosted:
        entry["llm_endpoint"], entry["llm_generation"] = hosted["endpoint"], hosted["generation"]
    return entry


def on_this_mac(host):
    """Voxt's rule for a model on this Mac (core.IsLoopback): localhost, a *.localhost name or a loopback address."""
    host = host.lower().strip("[]").rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def served_models(endpoint):
    """The model names an OpenAI-compatible server lists under endpoint/models."""
    with urllib.request.urlopen(endpoint.rstrip("/") + "/models", timeout=15) as r:
        return [m["id"] for m in json.load(r)["data"]]


def self_hosted(root, names):
    """HOSTED_FILE's entry for each of names, checked against its server."""
    path = root / HOSTED_FILE
    if not path.exists():
        sys.exit(f"Write {path} first: the API root and request settings of {', '.join(sorted(names))} "
                 "(M5-v214.md, part 3).")
    given = json.loads(path.read_text())
    out = {}
    for name in sorted(names):
        if name not in given:
            sys.exit(f"{path} has no entry for {name}.")
        endpoint = given[name]["endpoint"]
        url = urllib.parse.urlparse(endpoint)
        if url.scheme not in ("http", "https") or not url.hostname:
            sys.exit(f"{name}: {endpoint} is not an http(s) API root.")
        if on_this_mac(url.hostname):
            sys.exit(f"{name}: Voxt takes {url.hostname} for a model on this Mac and cleans up nothing while "
                     "recording; reach the tunnel under a name /etc/hosts points at 127.0.0.1 (M5-v214.md, part 3).")
        model = SYSTEMS[name][1][1]
        try:
            served = served_models(endpoint)
        except OSError as e:
            sys.exit(f"{name}: no answer from {endpoint}/models ({e}). Is the server up and the tunnel open?")
        if model not in served:
            sys.exit(f"{name}: the server at {endpoint} serves {served}, not {model}.")
        out[name] = {"endpoint": endpoint, "generation": given[name].get("generation", {}), "served": served}
    return out


def voiceink_prefs():
    """The enhancement service and Ollama model VoiceInk stores in its defaults, and
    its plain settings whose names mention the enhancement (the switch among them)."""
    out = subprocess.run(["defaults", "export", VOICEINK, "-"], capture_output=True)
    prefs = plistlib.loads(out.stdout) if out.returncode == 0 and out.stdout else {}
    named = {k: v for k, v in prefs.items() if "enhancement" in k.lower() and isinstance(v, (bool, int, float, str))}
    return {**{k: prefs.get(k) for k in ("selectedAIProvider", "ollamaSelectedModel", "ollamaBaseURL")}, **named}


def wrong_language(rows, block):
    """Rows whose text is not in the block's language: Mandarin text has Han characters, English text none."""
    return [r for r in rows if bool(HAN.search(r.get("final_text", ""))) != (block == "zh")]


def other_problems(system, block, rows):
    """What the text and settings of another app's cell say against its setup."""
    problems = []
    if system == "v214-macos-dictation" and (wrong := wrong_language(rows, block)):
        problems.append(f"{len(wrong)} of {len(rows)} texts are not in {LANGUAGE[block]}: "
                        f"set Dictation's language to {LANGUAGE[block]} and run this part again")
    if system in ("v214-voiceink", "v214-voiceink-enhance"):
        prefs = voiceink_prefs()
        enhance = system == "v214-voiceink-enhance"
        switch = prefs.get(VOICEINK_SWITCH)
        if switch is not None and bool(switch) != enhance:
            problems.append(f"VoiceInk's AI Enhancement is {'on' if switch else 'off'}: turn it "
                            f"{'on' if enhance else 'off'} and run this part's pilot again")
        if enhance and ((prefs["selectedAIProvider"] or "").lower() != "ollama"
                        or prefs["ollamaSelectedModel"] != LOCAL_4B[1]):
            problems.append(f"VoiceInk's enhancement uses {prefs['selectedAIProvider']} "
                            f"{prefs['ollamaSelectedModel']}, not Ollama {LOCAL_4B[1]}")
    return problems


def now_ms():
    return int(time.time() * 1000)


def append_jsonl(path, rows):
    with path.open("a") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def installed_voxt():
    with (APP / "Contents/Info.plist").open("rb") as f:
        plist = plistlib.load(f)
    exe = APP / "Contents/MacOS" / plist["CFBundleExecutable"]
    return {"version": plist.get("CFBundleShortVersionString"), "build": plist.get("CFBundleVersion"),
            "executable_sha256": sha256(exe)}


def require_build(root):
    """The installed Voxt is TAG and the executable prepare saw."""
    voxt = installed_voxt()
    if voxt["version"] != VERSION:
        sys.exit(f"Voxt {VERSION} ({TAG}) required; /Applications/Voxt.app is {voxt['version']}.")
    env = root / "environment.json"
    if env.exists() and json.loads(env.read_text())["voxt"] != voxt:
        sys.exit("Voxt changed since prepare (an update?). Install TAG again and report it; keep this work directory.")
    return voxt


def voxt_log(start, end):
    """Voxt's clean-up log lines between two times in ms, as {t_ms, kind, line}."""
    out = []
    for path in sorted(LOGS.glob("voxtnew.log*")):
        for line in path.read_text(errors="replace").splitlines():
            try:
                t = int(datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S.%f").timestamp() * 1000)
            except ValueError:
                continue
            if not start <= t < end:
                continue
            for kind, pattern in LOG_LINES.items():
                if pattern.search(line):
                    out.append({"t_ms": t, "kind": kind, "line": line[:400]})
                    break
    return sorted(out, key=lambda r: r["t_ms"])


def log_counts(lines):
    keys = ("live_requests", "live_prompt_tokens", "live_cached_tokens", "stops", "covered_chars", "chars",
            "asked_again_chars", "cancelled", "adopted", "live_failed", "stand_downs", "early_cleanups",
            "early_chars", "asr_pieces", "after_stop_requests", "after_stop_prompt_tokens",
            "after_stop_cached_tokens", "llm_failed", "deliveries")
    out = dict.fromkeys(keys, 0)
    for r in lines:
        m = LOG_LINES[r["kind"]].search(r["line"])
        kind = r["kind"]
        if kind == "live_request":
            out["live_requests"] += 1
            out["live_prompt_tokens"] += int(m[1])
            out["live_cached_tokens"] += int(m[2])
        elif kind == "live_stop":
            out["stops"] += 1
            out["covered_chars"] += int(m[1])
            out["chars"] += int(m[2])
            out["asked_again_chars"] += int(m[3])
            out["cancelled"] += int(m[5])
            out["adopted"] += m[6] == "true"
        elif kind == "early":
            out["early_cleanups"] += 1
            out["early_chars"] += int(m[1])
        elif kind == "after_stop_piece":
            out["after_stop_requests"] += 1
            out["after_stop_prompt_tokens"] += int(m[1])
            out["after_stop_cached_tokens"] += int(m[2])
        else:
            out[{"live_failed": "live_failed", "stand_down": "stand_downs", "asr_piece": "asr_pieces",
                 "llm_failed": "llm_failed", "delivery": "deliveries"}[kind]] += 1
    return out


def run_root(root, kind, pilot):
    """main, long, pilot or pilot-long."""
    if kind == "main":
        return root / ("pilot" if pilot else "main")
    return root / ("pilot-long" if pilot else "long")


def run_one(root, kind, system, block, pilot):
    """Runs one cell with run_cells.py and keeps the windows and log lines of that run."""
    out = run_root(root, kind, pilot)
    plan = json.loads((root / f"plan-{kind}.json").read_text())
    manifest = read_rows(Path(plan["manifest"]))
    rows = [r for r in manifest if r["lang"] in {"en": {"en", "none"}, "zh": {"zh", "mixed"}}[block]][:pilot]
    cell = out / f"{system}-{block}"
    results = cell / "results.jsonl"
    finished = {r["id"] for r in read_rows(results) if not r["driver_fault"]} if results.exists() else set()
    if finished >= {r["id"] for r in rows}:
        print(f"{cell.name}: done before", flush=True)
        return True
    plan["cells"] = [[system, block]]
    path = root / "plans" / f"{out.name}-{system}-{block}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(plan, indent=1) + "\n")
    cell.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(E1 / "run_cells.py"), "--plan", str(path), "--root", str(out)]
    if pilot:
        cmd += ["--pilot", str(pilot)]
    start = now_ms()
    try:
        code = subprocess.run(cmd).returncode
    finally:
        end = now_ms()
        append_jsonl(cell / "windows.jsonl", [{"start_ms": start, "end_ms": end}])
        if system in SETS[kind]:
            append_jsonl(cell / "voxt-log.jsonl", voxt_log(start, end))
    return code == 0


def cells_of(part, pilot=False):
    cells = PARTS[part] if part else PARTS[1] + PARTS[2]
    if not pilot:
        return cells
    first = {}
    for kind, system, block in cells:
        if kind == "main" or system in PILOT_LONG:
            first.setdefault(system, (kind, system, block))
    return list(first.values())


def history(cell):
    windows = read_rows(cell / "windows.jsonl") if (cell / "windows.jsonl").exists() else []
    return [r for w in windows for r in query(str(DB), HISTORY.format(start=w["start_ms"], end=w["end_ms"]))]


def check_cell(cell, spec, required_exe, faster):
    """What a cell's files say against its system: the exported records, history,
    log lines and counts, and the problems found."""
    asr, polish, after_stop = spec
    m = mode(spec)
    problems = []
    records = []
    for r in read_rows(cell / "cells.jsonl"):
        rec = keep(r, ["system", "block", "version", "build", "executable_sha256", "default_input", "capture_uid",
                       "started_utc"])
        cfg = r["settings"]
        tr = cfg["features"]["transcribe"]
        rec["transcribe"] = keep(tr, ["asr", "enhance", "cleanup", "cleanAfterStop", "recleanSentences", "llm", "hotkeys"])
        rec["main_language"] = cfg["general"]["mainLanguage"]
        rec["send_window"] = bool(cfg.get("privacy", {}).get("sendWindow"))
        rec["keep_history"] = bool(cfg.get("privacy", {}).get("keepHistory"))
        rec["faster_transcription"] = cfg.get("models", {}).get("faster", {}).get(asr, "default")
        if polish:
            rec["llm_model"] = {p["id"]: p.get("model", "") for p in cfg["providers"]["llm"]}.get(tr.get("llm"), "")
        if polish and "llm_endpoint" in r["plan"]:
            service = next((p for p in cfg["providers"]["llm"] if p["id"] == polish[0]), {})
            rec["llm_endpoint"], rec["llm_generation"] = service.get("endpoint"), service.get("generation", {})
            if (rec["llm_endpoint"], rec["llm_generation"]) != (r["plan"]["llm_endpoint"], r["plan"]["llm_generation"]):
                problems.append(f"the {polish[0]} service at {rec['llm_endpoint']} with {rec['llm_generation']}, "
                                f"not as {HOSTED_FILE} gives")
        if rec["version"] != VERSION:
            problems.append(f"Voxt {rec['version']}, not {VERSION}")
        if rec["executable_sha256"] != required_exe:
            problems.append("another Voxt executable than at prepare")
        if tr.get("asr") != asr or (rec["faster_transcription"] is not False) != faster:
            problems.append(f"speech model {tr.get('asr')} with Faster transcription {rec['faster_transcription']}, "
                            f"not {asr} with it {'on' if faster else 'off'}")
        if tr.get("enhance") != (polish is not None) or tr.get("cleanAfterStop", False) != after_stop:
            problems.append(f"clean-up {tr.get('enhance')}, waits for stop {tr.get('cleanAfterStop', False)}")
        if polish and (tr.get("llm") != polish[0] or rec["llm_model"].lower() != polish[1].lower()
                       or not tr.get("cleanup") or tr.get("recleanSentences") != RECLEAN):
            problems.append(f"clean-up by {tr.get('llm')} {rec['llm_model']} (recleanSentences "
                            f"{tr.get('recleanSentences')}), not {polish[0]} {polish[1]}")
        if m == "live" and rec["send_window"]:
            problems.append("the window screenshot is on, so the clean-up waits for the stop key")
        if not rec["keep_history"]:
            problems.append("Keep history is off")
        if not rec.get("capture_uid") or cfg.get("audio", {}).get("devices") != [rec["capture_uid"]]:
            problems.append(f"Voxt's microphone was {cfg.get('audio', {}).get('devices')}, not BlackHole 2ch alone")
        records.append(rec)
    hist = history(cell)
    other_asr = [r for r in hist if r["asr_provider"] not in ("", asr)]
    if other_asr:
        problems.append(f"{len(other_asr)} dictations recognised by {other_asr[0]['asr_provider']}, not {asr}")
    lines = read_rows(cell / "voxt-log.jsonl") if (cell / "voxt-log.jsonl").exists() else []
    counts = log_counts(lines)
    if polish:
        service = polish[0]
        wrong = [r for r in hist if not r["error"] and (r["llm_provider"], r["llm_model"]) != (service, service)]
        summary = {"entries": len(hist), "errors": sum(1 for r in hist if r["error"]),
                   "other_service": sum(1 for r in hist if r["llm_provider"] != service),
                   "unchanged": sum(1 for r in hist if r["unchanged"])}
        if wrong:
            problems.append(f"{len(wrong)} clean-ups by {wrong[0]['llm_provider'] or 'no service'}, not {service}")
    else:
        summary = {"entries": len(hist), "with_clean_up": sum(1 for r in hist if r["llm_provider"])}
        if summary["with_clean_up"]:
            problems.append(f"{summary['with_clean_up']} dictations were cleaned up")
    if not hist:
        problems.append("no dictation in Voxt's history (Keep history?)")
    if m == "live" and counts["stand_downs"]:
        problems.append(f"Voxt took the service for a model on this Mac {counts['stand_downs']} times and cleaned up "
                        "nothing while recording")
    if m != "live" and (counts["stops"] or counts["live_requests"]):
        problems.append(f"{counts['live_requests']} clean-up requests while recording, {counts['stops']} at stop")
    if m == "stop" and counts["early_cleanups"]:
        problems.append(f"{counts['early_cleanups']} early clean-ups of a long recording")
    return records, hist, lines, counts, summary, problems


def runs_voxt(cells):
    """Whether any of these cells runs Voxt; a part of other apps alone needs no Voxt on the Mac."""
    return any(system not in OTHER for _, system, _ in cells)


def voxt_environment(root, used):
    """Checks the installed Voxt, its models and services for the systems used; returns the
    environment record and the self-hosted servers."""
    voxt = require_build(root)
    specs = {name: spec for name, spec in {**SYSTEMS, **LONG}.items() if name in used}
    asrs = [asr for asr in SPEECH_MODELS if any(a == asr for a, _, _ in specs.values())]
    missing = [f"{repo} {rev[:7]}" for asr in asrs for repo, rev in SPEECH_MODELS[asr].items()
               if rev not in installed_revisions(repo)]
    if missing:
        sys.exit("Download these in Voxt's Speech models first: " + ", ".join(missing))
    settings = voxt_settings(str(DB))
    privacy = settings.get("privacy", {})
    if not privacy.get("keepHistory"):
        sys.exit("Turn on Keep history in Voxt's Privacy settings: the checks read every clean-up there.")
    if privacy.get("sendWindow"):
        sys.exit("Turn off sending a screenshot of the window in Voxt's Privacy settings: with it on, "
                 "the clean-up waits for the stop key.")
    off = [asr for asr in asrs if settings.get("models", {}).get("faster", {}).get(asr) is False]
    if off:
        sys.exit(f"Turn on Faster transcription for {', '.join(off)} in Voxt's Speech models.")
    polish = {p for spec in specs.values() if (p := spec[1])}
    services = {p["id"] for p in settings.get("providers", {}).get("llm", [])}
    missing = sorted({s for s, _ in polish} - services)
    if missing:
        sys.exit("Set up these in Voxt's Language models first ('openai' and 'anthropic' with the API keys of the "
                 f"2.1.3 runs, 'ollama' local, 'custom' for part 3): {', '.join(missing)}")
    extra = {}
    local = sorted({m for s, m in polish if s == "ollama"})
    if local:
        ollama = local_json("version")["version"]
        if ollama != OLLAMA:
            sys.exit(f"Ollama server {OLLAMA} required for matched timing; running {ollama}.")
        tags = {m["name"].lower(): m for m in local_json("tags")["models"]}
        missing = [m for m in local if m.lower() not in tags]
        if missing:
            sys.exit("Pull these first: " + "; ".join(f"ollama pull {m}" for m in missing))
        extra.update(ollama=ollama, ollama_models={m: keep(tags[m.lower()], ["name", "digest", "details"]) for m in local})
    hosted = self_hosted(root, used & SELF_HOSTED) if used & SELF_HOSTED else {}
    if hosted:
        extra["self_hosted"] = hosted
    env = dict(
        hardware_info(),
        tag=TAG, dmg_sha256=DMG_SHA256, voxt=voxt,
        speech_models={repo: installed_revisions(repo) for models in SPEECH_MODELS.values() for repo in models},
        systems={name: {"asr": a, "polish": p and {"service": p[0], "model": p[1]}, "mode": mode((a, p, s)),
                        "faster": name not in FASTER_OFF}
                 for name, (a, p, s) in specs.items()},
        reclean_sentences=RECLEAN,
        **extra,
    )
    return env, hosted


def prepare(root, part=None):
    """Checks the Mac for the cells of a part (parts 1 and 2 when part is None) and writes their plans."""
    cells = cells_of(part)
    used = {system for _, system, _ in cells}
    env, hosted = voxt_environment(root, used) if runs_voxt(cells) else (hardware_info(), {})
    root.mkdir(parents=True, exist_ok=True)
    ep = root / "environment.json"
    if ep.exists() and json.loads(ep.read_text()) != env:
        sys.exit("Environment changed since prepare. Report it; keep this work directory.")
    ep.write_text(json.dumps(env, indent=2) + "\n")
    print(json.dumps(env, ensure_ascii=False, indent=2), flush=True)
    build_driver()
    subprocess.run([sys.executable, str(E1 / "aasr_sample.py"), "fetch", "--sample", str(SAMPLE),
                    "--dir", str(root / "audio"), "--out", str(root / "manifest.jsonl")], check=True)
    if any(kind == "long" for kind, _, _ in cells):
        subprocess.run([sys.executable, str(HERE / "long_dictation.py"), "build", "--plan", str(LONG_PLAN),
                        "--aasr", str(root / "audio"), "--out", str(root / "long-set")], check=True)
    base = json.loads((E1 / "plan.main.example.json").read_text())
    template = {k: base["systems"]["voxt-llm"][k] for k in ("app", "family", "key", "trigger", "presses")}
    template["app"] = str(APP)
    for kind, manifest in (("main", root / "manifest.jsonl"), ("long", root / "long-set/manifest.jsonl")):
        kind_cells = [[s, b] for k, s, b in cells if k == kind]
        if not kind_cells:
            continue
        systems = {n: system_entry(s, template, n not in FASTER_OFF, hosted.get(n))
                   for n, s in SETS[kind].items() if n in used}
        systems.update({n: dict(base["systems"][src] if src else {}, **fields)
                        for n, (k, src, fields) in OTHER.items() if k == kind and n in used})
        plan = dict(driver=str(E1 / "build/e1-driver"), sink_app=str(E1 / "build/E1Sink.app"), manifest=str(manifest),
                    settle_s=base["settle_s"], systems=systems, cells=kind_cells)
        path = root / f"plan-{kind}.json"
        path.write_text(json.dumps(plan, indent=2) + "\n")
        check_plan(path)


def hardware_info():
    hardware = json.loads(subprocess.check_output(["system_profiler", "-json", "SPHardwareDataType"], text=True))
    gpu = json.loads(subprocess.check_output(["system_profiler", "-json", "SPDisplaysDataType"], text=True))
    return dict(
        hardware=keep(hardware["SPHardwareDataType"][0],
                      ["machine_name", "machine_model", "chip_type", "physical_memory", "number_processors"]),
        graphics=[keep(g, ["sppci_model", "sppci_cores"]) for g in gpu["SPDisplaysDataType"]],
        macos=subprocess.check_output(["sw_vers", "-productVersion"], text=True).strip(),
        macos_build=subprocess.check_output(["sw_vers", "-buildVersion"], text=True).strip(),
    )


def build_driver():
    subprocess.run(["bash", str(E1 / "build.sh")], check=True)


def check_plan(path):
    subprocess.run([sys.executable, str(E1 / "run_cells.py"), "--plan", str(path), "--check"], check=True)


def run(root, part, pilot=False):
    """Runs every cell of a part, going on past a cell that did not finish, and
    exits non-zero when one did not."""
    if runs_voxt(cells_of(part, pilot)):
        require_build(root)
    failed = [f"{system}-{block}" for kind, system, block in cells_of(part, pilot)
              if not run_one(root, kind, system, block, PILOT[kind] if pilot else None)]
    for name in (("pilot", "pilot-long") if pilot else ("main", "long")):
        if (root / name).is_dir():
            subprocess.run([sys.executable, str(E1 / "run_cells.py"), "--summary", "--root", str(root / name)])
    if failed:
        sys.exit(f"{len(failed)} cell(s) did not finish: {', '.join(failed)}. Run the same command again; "
                 "it goes on where it stopped. Send these lines back if it stops again.")


def llmcheck(root, part):
    """After the pilot: each pilot cell's settings, clean-ups and log lines."""
    voxt = require_build(root) if runs_voxt(cells_of(part, pilot=True)) else None
    ok = True
    for kind, system, block in cells_of(part, pilot=True):
        cell = run_root(root, kind, True) / f"{system}-{block}"
        if not (cell / "cells.jsonl").exists():
            print(f"{system}: no pilot cell yet")
            ok = False
            continue
        if system in OTHER:
            rows = read_rows(cell / "results.jsonl")
            silent = [r for r in rows if r["status"] != "complete" or not r["final_text"].strip()]
            version = read_rows(cell / "cells.jsonl")[-1].get("version")
            print(f"{system} (other, version {version}): {len(rows) - len(silent)} of {len(rows)} dictations written")
            if silent or not rows:
                print("    the app wrote no text for some dictations: check that it is signed in, dictation is enabled, "
                      "and its manually configured shortcut matches this cell.")
                ok = False
            for problem in other_problems(system, block, rows):
                print(f"    {problem}")
                ok = False
            continue
        spec = SETS[kind][system]
        _, hist, _, counts, summary, problems = check_cell(cell, spec, voxt["executable_sha256"],
                                                           system not in FASTER_OFF)
        notes = []
        if kind == "long" and not (counts["asr_pieces"] and counts["early_cleanups"]):
            notes.append(f"{counts['asr_pieces']} pieces recognised and {counts['early_cleanups']} cleaned up "
                         "while recording beyond 60 s")
        llm_ms = [r["llm_ms"] for r in hist if not r["error"] and r["llm_provider"]]
        median = f"{statistics.median(llm_ms):.0f} ms" if llm_ms else "-"
        print(f"{system} ({mode(spec)}): {summary}, median clean-up {median}; live: {counts['live_requests']} "
              f"while recording, {counts['stops']} stops, {counts['stand_downs']} stood down; "
              f"long: {counts['asr_pieces']} pieces, {counts['early_cleanups']} early clean-ups")
        if mode(spec) == "live" and counts["stops"]:
            notes.append(f"the sentence-by-sentence live clean-up ran {counts['stops']} times, so the head start "
                         "was off for those dictations (a rest after a rate limit?)")
        for note in notes:
            print(f"    note: {note}")
        for problem in problems:
            print(f"    {problem}")
        ok = ok and not problems
    print("OK" if ok else "NOT OK: see the lines above")


def pack(root, part):
    voxt = require_build(root) if runs_voxt(cells_of(part)) else None
    stem = f"Voxt-{VERSION}-M5" if voxt else "other-apps"
    filename = f"{stem}-part{part}-results.zip" if part else f"{stem}-results.zip"
    out = root / filename
    if out.exists():
        print(f"{out} already exists; a pack is only written for a complete run.")
        return
    sample = {r["source_record_id"]: r["language"] for r in read_rows(SAMPLE)}
    long_plan = {r["id"]: r for r in read_rows(LONG_PLAN)}
    payload = {"environment.json": (root / "environment.json").read_text()}
    if any(kind == "long" for kind, _, _ in cells_of(part)):
        long_set = {r["id"]: r for r in read_rows(root / "long-set/manifest.jsonl")}
        payload["long-set.jsonl"] = "".join(
            json.dumps({k: r[k] for k in ("id", "lang", "target_s", "round", "source_record_ids", "planned_s",
                                          "audio_duration_s", "sha256")}) + "\n" for r in long_set.values())
    coverage = {}
    failed = []
    for kind, system, block in cells_of(part):
        cell = run_root(root, kind, False) / f"{system}-{block}"
        name = f"{system}-{block}"
        if not (cell / "manifest.jsonl").exists():
            sys.exit(f"{name}: not run yet. Run this part again; it goes on where it stopped.")
        manifest = {r["id"]: r for r in read_rows(cell / "manifest.jsonl")}
        if kind == "main":
            expected = {sid for sid, lang in sample.items() if lang == block}
            same = sorted(r["source_record_id"] for r in manifest.values()) == sorted(expected)
        else:
            expected = {i for i, r in long_plan.items() if r["lang"] == block}
            same = set(manifest) == expected and all(
                manifest[i]["sha256"] == long_set[i]["sha256"] for i in manifest)
        if not same:
            sys.exit(f"{name}: manifest differs from the fixed set.")
        rows = read_rows(cell / "results.jsonl")
        finished = {r["id"] for r in rows if not r["driver_fault"]}
        if finished != set(manifest) or any(r.get("dry_run") for r in rows):
            sys.exit(f"{name}: incomplete or dry run. Run this part again; it goes on where it stopped.")
        fields = RESULT_FIELDS + (LONG_FIELDS if kind == "long" else ())
        exported = []
        for r in rows:
            row = keep(r, fields)
            if kind == "main":
                row["source_record_id"] = manifest[r["id"]]["source_record_id"]
            else:
                row.update(keep(manifest[r["id"]], ["source_record_ids", "target_s", "round", "planned_s"]))
            exported.append(row)
        flags = [r.get("source_record_id", r["id"]) for r in exported if not r["driver_fault"] and (
            r.get("status") != "complete" or not r.get("final_text", "").strip() or r.get("t_last") is None
            or r["t_last"] < r["t_stop"] or r.get("focus_lost") or r.get("late_changes_prev")
            or r.get("n_changes_before_keydown"))]
        payload[name + "/results.jsonl"] = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in exported)
        payload[name + "/windows.jsonl"] = (cell / "windows.jsonl").read_text()
        if system in OTHER:
            records = [keep(r, ["system", "block", "app", "version", "build", "executable_sha256", "default_input",
                                "started_utc"]) for r in read_rows(cell / "cells.jsonl")]
            if system in ("v214-voiceink", "v214-voiceink-enhance"):
                for rec in records:
                    rec["enhancement"] = voiceink_prefs()
            payload[name + "/cells.json"] = json.dumps(records, indent=2) + "\n"
            coverage[name] = {"mode": "other", "attempted": len(finished), "flagged_for_review": flags,
                              "runs": len(records), "wrong_language": len(wrong_language(rows, block))}
            continue
        records, hist, lines, counts, summary, problems = check_cell(cell, SETS[kind][system], voxt["executable_sha256"],
                                                                     system not in FASTER_OFF)
        if kind == "long" and mode(SETS[kind][system]) == "live" and not counts["early_cleanups"]:
            print(f"{name}: no early clean-up beyond 60 s in Voxt's log")
        failed += [f"{name}: {p}" for p in problems]
        payload[name + "/cells.json"] = json.dumps(records, indent=2) + "\n"
        payload[name + "/history.jsonl"] = "".join(json.dumps(r) + "\n" for r in hist)
        payload[name + "/voxt-log.jsonl"] = "".join(json.dumps(r) + "\n" for r in lines)
        coverage[name] = {"mode": mode(SETS[kind][system]), "attempted": len(finished), "flagged_for_review": flags,
                          "runs": len(records), "clean_up_history": summary, "voxt_log": counts}
    if failed:
        sys.exit("Actual Voxt configuration differs. Keep this work directory and report these lines:\n"
                 + "\n".join(failed))
    payload["coverage.json"] = json.dumps(coverage, indent=2) + "\n"
    with ZipFile(out, "x", compression=ZIP_DEFLATED) as z:
        for name, value in payload.items():
            z.writestr(name, value)
    print(out)
    for name, info in coverage.items():
        if info["mode"] == "other":
            print(f"{name}: {info['attempted']} attempts, {len(info['flagged_for_review'])} flagged, "
                  f"{info['wrong_language']} not in the block's language")
            continue
        c = info["voxt_log"]
        print(f"{name}: {info['attempted']} attempts, {len(info['flagged_for_review'])} flagged, "
              f"history {info['clean_up_history']}, live {c['stops']} stops ({c['live_requests']} while recording), "
              f"{c['stand_downs']} stood down, {c['early_cleanups']} early clean-ups")


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv and argv[0] in {"prepare", "smoke", "pilot", "llmcheck", "run", "pack"}:
        part6 = "--part=6" in argv or any(
            value == "6" and index > 0 and argv[index - 1] == "--part"
            for index, value in enumerate(argv)
        )
        if part6:
            if len(argv) < 2:
                raise SystemExit("a work directory is required")
            forwarded = []
            index = 0
            while index < len(argv):
                if argv[index] == "--part=6":
                    index += 1
                    continue
                if argv[index] == "--part" and index + 1 < len(argv) and argv[index + 1] == "6":
                    index += 2
                    continue
                forwarded.append(argv[index])
                index += 1
            raise SystemExit(subprocess.run([sys.executable, "-B", str(HERE / "typeless.py"), *forwarded],
                                            cwd=E1).returncode)

    from m5 import RESULT_FIELDS, installed_revisions, keep, local_json, query, read_rows, voxt_settings

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["prepare", "pilot", "llmcheck", "run", "pack"])
    parser.add_argument("workdir", type=Path)
    parser.add_argument("--part", type=int, choices=sorted(PARTS),
                        help="prepare and pack: parts 1 and 2 when left out")
    args = parser.parse_args()
    root = args.workdir.expanduser().resolve()
    if args.action in ("pilot", "llmcheck", "run") and not args.part:
        parser.error(f"{args.action} needs --part")
    if args.action == "prepare":
        prepare(root, args.part)
    elif args.action == "pilot":
        run(root, args.part, pilot=True)
    elif args.action == "run":
        run(root, args.part)
    elif args.action == "llmcheck":
        llmcheck(root, args.part)
    else:
        pack(root, args.part)
