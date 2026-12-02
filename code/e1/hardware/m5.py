"""Prepare the M5 Voxt conditions and export the fields needed for paired scoring.

Every condition uses one speech model, Qwen3-ASR 1.7B (8bit) by default or
MOSS-Transcribe-Diarize with --asr asr.moss, with its Faster transcription
draft installed and on. The systems in LIVE need the 2.1.4 beta, the others
any 2.1.3 build. "voxt" inserts the transcript; each system in POLISH cleans
it up with its language model service and model first, and a system in LIVE
also sets whether the clean-up starts while the speaker talks; the pack counts
those clean-ups in Voxt's log. Clean-ups are checked against Voxt's history, which
records the service and error of every one (its llm_model column holds the
service's id too; the API model is in the settings each cell records): after a
pilot with `llmcheck`, and in the pack.
"""

import argparse
from datetime import datetime
import json
from pathlib import Path
import plistlib
import re
import subprocess
import sys
from urllib.request import urlopen
from zipfile import ZipFile, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
E1 = HERE.parent
SAMPLE = E1.parents[1] / "data/e1/aasr-sample.jsonl"
SYSTEMS = ("voxt", "voxt-llm")
MODEL = "qwen3:4b-instruct-2507-q4_K_M"
# Transcribe's clean-up service and model; "codex" is Voxt's ChatGPT sign-in.
POLISH = {
    "voxt-llm": ("ollama", MODEL),
    "voxt-30b": ("ollama", "qwen3:30b-a3b-instruct-2507-q4_K_M"),
    "voxt-gpt-sol": ("codex", "gpt-6.1-sol"),
    "voxt-gpt-astra": ("codex", "gpt-6-astra"),
    "voxt-gpt-5.2": ("openai", "gpt-5.2"),
    "voxt-gpt-4.1-mini": ("openai", "gpt-4.1-mini"),
    "voxt-claude-haiku": ("anthropic", "claude-haiku-5-5"),
    "voxt-live-haiku": ("anthropic", "claude-haiku-5-5"),
    "voxt-live-gpt-5.2": ("openai", "gpt-5.2"),
    "voxt-stop-haiku": ("anthropic", "claude-haiku-5-5"),
    "voxt-stop-gpt-5.2": ("openai", "gpt-5.2"),
}
# Systems that need the 2.1.4 beta: True cleans up while the speaker talks,
# False is the same build with that off (Transcribe's cleanAfterStop).
LIVE = {"voxt-live-haiku": True, "voxt-live-gpt-5.2": True, "voxt-stop-haiku": False, "voxt-stop-gpt-5.2": False}
# Whole sentences before the text left at Stop that the live clean-up cleans again.
RECLEAN = 2
LOGS = Path.home() / "Library/Logs/VoxtNew"
LIVE_LINES = {
    "recording": re.compile(r"cleaned up \d+ characters while recording in \S+ \((\d+) prompt tokens, (\d+) cached\)"),
    "stop": re.compile(r"the live clean-up covered (\d+) of (\d+) characters \((\d+) cleaned characters asked again with the rest; (\d+) requests while recording, (\d+) cancelled"),
    "piece": re.compile(r"piece \d+ of \d+: (\d+) prompt tokens, (\d+) cached"),
}
SPEECH_MODELS = {
    "asr.accurate": ("Voxt-2.1.3-M5-results.zip", ("mlx-community/Qwen3-ASR-1.7B-8bit", "wilsonzheng0327/Qwen3-ASR-1.7B-dflash")),
    "asr.moss": ("Voxt-2.1.3-M5-MOSS-results.zip", ("OpenMOSS-Team/MOSS-Transcribe-Diarize", "wilsonzheng0327/MOSS-Transcribe-Diarize-dflash")),
}
MODEL_HUB = Path.home() / "Library/Application Support/SGLang Omni/models"
RESULT_FIELDS = (
    "id",
    "status",
    "driver_fault",
    "driver_fault_reason",
    "final_text",
    "t_stop",
    "t_first",
    "t_last",
    "t_keydown",
    "focus_lost",
    "late_changes_prev",
    "n_changes_before_keydown",
    "settled",
    "n_changes_before_stop",
    "mem_peak_phys_footprint",
    "mem_read_failures",
    "thermal_state",
    "audio_duration_s",
    "dry_run",
)


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def keep(row, keys):
    return {k: row[k] for k in keys if k in row}


def installed_revisions(repo):
    snapshots = MODEL_HUB / ("models--" + repo.replace("/", "--")) / "snapshots"
    return sorted(p.name for p in snapshots.iterdir() if (p / "config.json").is_file()) if snapshots.is_dir() else []


def local_json(path):
    with urlopen("http://127.0.0.1:11434/api/" + path, timeout=8) as response:
        return json.load(response)


def query(db, sql):
    out = subprocess.check_output(["sqlite3", "-json", db, sql], text=True)
    return json.loads(out) if out.strip() else []


def voxt_settings(db):
    return json.loads(query(db, "select doc from documents where key='settings:app'")[0]["doc"])


def ms(stamp):
    return int(datetime.fromisoformat(stamp).timestamp() * 1000)


def version_for(systems):
    """The Voxt release every cell of this run must use."""
    live = {s in LIVE for s in systems}
    if len(live) > 1:
        sys.exit("Run the live clean-up systems in a work directory of their own: they need the 2.1.4 beta.")
    return "2.1.4" if live == {True} else "2.1.3"


def live_cleanup(start, end):
    """Totals of Voxt's live clean-up log lines between two times in ms."""
    keys = ("recording_requests", "recording_prompt_tokens", "recording_cached_tokens", "stops",
            "covered_chars", "chars", "asked_again_chars", "cancelled", "after_stop_requests",
            "after_stop_prompt_tokens", "after_stop_cached_tokens")
    out = dict.fromkeys(keys, 0)
    for path in sorted(LOGS.glob("voxtnew.log*")):
        for line in path.read_text(errors="replace").splitlines():
            try:
                t = int(datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S.%f").timestamp() * 1000)
            except ValueError:
                continue
            if t < start or (end is not None and t >= end):
                continue
            if m := LIVE_LINES["recording"].search(line):
                out["recording_requests"] += 1
                out["recording_prompt_tokens"] += int(m[1])
                out["recording_cached_tokens"] += int(m[2])
            elif m := LIVE_LINES["stop"].search(line):
                out["stops"] += 1
                out["covered_chars"] += int(m[1])
                out["chars"] += int(m[2])
                out["asked_again_chars"] += int(m[3])
                out["cancelled"] += int(m[5])
            elif m := LIVE_LINES["piece"].search(line):
                out["after_stop_requests"] += 1
                out["after_stop_prompt_tokens"] += int(m[1])
                out["after_stop_cached_tokens"] += int(m[2])
    return out


HISTORY = (
    "select created_at, status, error, llm_provider, llm_model, asr_ms, llm_ms, total_ms, "
    "result = raw_text as unchanged from history where kind = 'transcribe' and created_at >= {start}{end} "
    "order by created_at"
)


def prepare(root, systems=SYSTEMS, asr="asr.accurate"):
    base = json.loads((E1 / "plan.main.example.json").read_text())
    template = base["systems"]["voxt-llm"]
    base["cells"] = [cell for cell in base["cells"] if cell[0] in systems] + [
        [s, block] for s in systems if s not in base["systems"] for block in ("en", "zh")
    ]
    base["systems"] = {s: dict(base["systems"].get(s, template)) for s in systems}
    db = str(Path.home() / "Library/Application Support/VoxtNew/voxtnew.db")
    for name, s in base["systems"].items():
        s["db"] = db
        s["asr"] = asr
        if name in POLISH:
            s["llm"], s["llm_model"] = POLISH[name]
        if name in LIVE:
            s["clean_after_stop"] = not LIVE[name]
            if LIVE[name]:
                s["reclean_sentences"] = RECLEAN
    app = Path(template["app"])
    with (app / "Contents/Info.plist").open("rb") as f:
        version = plistlib.load(f)["CFBundleShortVersionString"]
    required = version_for(systems)
    if version.split("-")[0] != required:
        sys.exit(f"Voxt {required} required for the matched comparison. Found {version}.")
    speech_models = {repo: installed_revisions(repo) for repo in SPEECH_MODELS[asr][1]}
    missing = [repo for repo, revisions in speech_models.items() if not revisions]
    if missing:
        sys.exit(f"Download these in Voxt's Speech models first (looked in {MODEL_HUB}): {', '.join(missing)}")
    polish = {s: POLISH[s] for s in systems if s in POLISH}
    if polish:
        settings = voxt_settings(db)
        if not settings.get("privacy", {}).get("keepHistory"):
            sys.exit("Turn on Keep history in Voxt's Privacy settings: the pack checks every clean-up there.")
        if any(LIVE.get(s) for s in systems) and settings.get("privacy", {}).get("sendWindow"):
            sys.exit("Turn off sending a screenshot of the window in Voxt's Privacy settings: with it on, the clean-up waits for the stop key.")
        services = {p["id"] for p in settings.get("providers", {}).get("llm", [])}
        missing = sorted({service for service, _ in polish.values()} - services)
        if missing:
            sys.exit(f"Set up these in Voxt's Language models first ('codex' is Sign in with ChatGPT, 'openai' and 'anthropic' an API key): {', '.join(missing)}")
    local = sorted({model for service, model in polish.values() if service == "ollama"})
    ollama_version, ollama_models = None, {}
    if local:
        ollama_version = local_json("version")["version"]
        if ollama_version != "0.13.1":
            sys.exit(f"Ollama server 0.13.1 required for matched timing; running {ollama_version}.")
        tags = {m["name"].lower(): m for m in local_json("tags")["models"]}
        missing = [m for m in local if m.lower() not in tags]
        if missing:
            sys.exit("Pull these first: " + "; ".join(f"ollama pull {m}" for m in missing))
        ollama_models = {m: keep(tags[m.lower()], ["name", "digest", "details"]) for m in local}
    base.update(
        driver=str(E1 / "build/e1-driver"),
        sink_app=str(E1 / "build/E1Sink.app"),
        manifest=str(root / "manifest.jsonl"),
    )
    gpu = subprocess.check_output(["system_profiler", "-json", "SPDisplaysDataType"], text=True)
    hardware = json.loads(
        subprocess.check_output(["system_profiler", "-json", "SPHardwareDataType"], text=True)
    )
    hw = keep(
        hardware["SPHardwareDataType"][0],
        ["machine_name", "machine_model", "chip_type", "physical_memory", "number_processors"],
    )
    gfx = [keep(g, ["sppci_model", "sppci_cores"]) for g in json.loads(gpu)["SPDisplaysDataType"]]
    env = dict(
        hardware=hw,
        graphics=gfx,
        macos=subprocess.check_output(["sw_vers", "-productVersion"], text=True).strip(),
        macos_build=subprocess.check_output(["sw_vers", "-buildVersion"], text=True).strip(),
        voxt=version,
        asr=asr,
        speech_models=speech_models,
        polish={s: {"service": service, "model": model} for s, (service, model) in polish.items()},
        ollama=ollama_version,
        ollama_models=ollama_models,
    )
    root.mkdir(parents=True, exist_ok=True)
    ep = root / "environment.json"
    if ep.exists() and json.loads(ep.read_text()) != env:
        sys.exit("Environment changed. Use a new work directory for this configuration.")
    ep.write_text(json.dumps(env, indent=2) + "\n")
    print(json.dumps(env, ensure_ascii=False, indent=2), flush=True)
    subprocess.run(["bash", str(E1 / "build.sh")], check=True)
    subprocess.run(
        [
            sys.executable,
            str(E1 / "aasr_sample.py"),
            "fetch",
            "--sample",
            str(SAMPLE),
            "--dir",
            str(root / "audio"),
            "--out",
            base["manifest"],
        ],
        check=True,
    )
    (root / "plan.json").write_text(json.dumps(base, indent=2) + "\n")
    subprocess.run(
        [sys.executable, str(E1 / "run_cells.py"), "--plan", str(root / "plan.json"), "--check"],
        check=True,
    )


def pack(root, systems=SYSTEMS, asr="asr.accurate", filename=None):
    if filename is None:
        if set(systems) <= set(SYSTEMS):
            filename = SPEECH_MODELS[asr][0]
        elif version_for(systems) == "2.1.4":
            filename = "Voxt-2.1.4-M5-live-results.zip"
        else:
            filename = "Voxt-2.1.3-M5-pareto-results.zip"
    required = version_for(systems)
    if (root / filename).exists():
        print(f"{root / filename} already exists; a pack is only written for a complete run.")
        return
    sample = {r["source_record_id"]: r["language"] for r in read_rows(SAMPLE)}
    payload = {"environment.json": (root / "environment.json").read_text()}
    db = next((s["db"] for s in json.loads((root / "plan.json").read_text())["systems"].values() if "db" in s), None)
    starts = sorted(
        (ms(r["started_utc"]), d.name)
        for d in (root / "main").iterdir()
        if (d / "cells.jsonl").exists()
        for r in read_rows(d / "cells.jsonl")
    )
    counts = {}
    for system in systems:
        for lang in ("en", "zh"):
            cell = f"{system}-{lang}"
            path = root / "main" / cell
            manifest = {r["id"]: r["source_record_id"] for r in read_rows(path / "manifest.jsonl")}
            expected = {sid for sid, language in sample.items() if language == lang}
            if set(manifest.values()) != expected or len(manifest) != len(expected):
                sys.exit(f"{cell}: manifest differs from the fixed sample.")
            rows = read_rows(path / "results.jsonl")
            finished = {r["id"] for r in rows if not r["driver_fault"]}
            if finished != set(manifest) or any(r.get("dry_run") for r in rows):
                sys.exit(f"{cell}: incomplete or dry run. Keep this run and resume it.")
            exported = [
                dict(keep(r, RESULT_FIELDS), source_record_id=manifest[r["id"]]) for r in rows
            ]
            payload[cell + "/results.jsonl"] = "".join(
                json.dumps(r, ensure_ascii=False) + "\n" for r in exported
            )
            records = []
            for r in read_rows(path / "cells.jsonl"):
                rec = keep(
                    r,
                    [
                        "system",
                        "block",
                        "version",
                        "build",
                        "executable_sha256",
                        "default_input",
                        "started_utc",
                    ],
                )
                if system != "voxt" and system not in POLISH:
                    rec["hotkey"] = keep(r["plan"], ["key", "trigger", "presses"])
                    records.append(rec)
                    continue
                cfg = r["settings"]
                rec["transcribe"] = keep(
                    cfg["features"]["transcribe"], ["asr", "enhance", "cleanup", "cleanAfterStop", "recleanSentences", "hotkeys"]
                )
                rec["main_language"] = cfg["general"]["mainLanguage"]
                rec["send_window"] = bool(cfg.get("privacy", {}).get("sendWindow"))
                rec["faster_transcription"] = cfg.get("models", {}).get("faster", {}).get(asr, "default")
                if rec["faster_transcription"] is False:
                    sys.exit(f"{cell}: Faster transcription was off. Preserve this run and report it.")
                if (
                    rec["version"].split("-")[0] != required
                    or rec["transcribe"].get("asr") != asr
                    or rec["transcribe"].get("enhance") != (system in POLISH)
                    or (system in LIVE and rec["transcribe"].get("cleanAfterStop", False) == LIVE[system])
                    or (LIVE.get(system) and rec["transcribe"].get("recleanSentences") != RECLEAN)
                    or (LIVE.get(system) and rec["send_window"])
                ):
                    sys.exit(
                        f"{cell}: actual Voxt configuration differs. Preserve this run and report the mismatch."
                    )
                if system in POLISH:
                    service, model = POLISH[system]
                    models = {p["id"]: p.get("model", "") for p in cfg["providers"]["llm"]}
                    rec["llm"] = cfg["features"]["transcribe"].get("llm", "")
                    rec["llm_model"] = models.get(rec["llm"], "")
                    if (
                        rec["llm"] != service
                        or rec["llm_model"].lower() != model.lower()
                        or not rec["transcribe"].get("cleanup")
                    ):
                        sys.exit(f"{cell}: expected clean-up by {service} {model}. Preserve this run and report it.")
                records.append(rec)
            payload[cell + "/cells.json"] = json.dumps(records, indent=2) + "\n"
            history = None
            live = None
            if system in POLISH:
                start = min(t for t, name in starts if name == cell)
                end = min((t for t, name in starts if t > start and name != cell), default=None)
                if system in LIVE:
                    live = live_cleanup(start, end)
                rows_h = query(db, HISTORY.format(start=start, end="" if end is None else f" and created_at < {end}"))
                payload[cell + "/history.jsonl"] = "".join(json.dumps(r) + "\n" for r in rows_h)
                service, model = POLISH[system]
                history = {
                    "entries": len(rows_h),
                    "errors": sum(1 for r in rows_h if r["error"]),
                    "other_model": sum(1 for r in rows_h if (r["llm_provider"], r["llm_model"]) != (service, service)),
                    "unchanged": sum(1 for r in rows_h if r["unchanged"]),
                }
            flags = [
                r["source_record_id"]
                for r in exported
                if not r["driver_fault"]
                and (
                    r.get("status") != "complete"
                    or not r.get("final_text", "").strip()
                    or r.get("t_last") is None
                    or r["t_last"] < r["t_stop"]
                    or r.get("focus_lost")
                )
            ]
            counts[cell] = {"attempted": len(finished), "flagged_for_review": flags}
            if history:
                counts[cell]["clean_up_history"] = history
            if live:
                counts[cell]["live_cleanup"] = live
    payload["coverage.json"] = json.dumps(counts, indent=2) + "\n"
    out = root / filename
    with ZipFile(out, "x", compression=ZIP_DEFLATED) as z:
        for name, value in payload.items():
            z.writestr(name, value)
    print(out)
    for cell, info in counts.items():
        print(
            f"{cell}: {info['attempted']} attempts, {len(info['flagged_for_review'])} flagged for review"
            + (f", clean-up {info['clean_up_history']}" if "clean_up_history" in info else "")
            + (f", live {info['live_cleanup']}" if "live_cleanup" in info else "")
        )


def llmcheck(root, systems=SYSTEMS, asr="asr.accurate"):
    """After the pilot: each system's clean-ups since it started, as Voxt's history records them."""
    db = json.loads((root / "plan.json").read_text())["systems"]
    pilot = root / "pilot"
    ok = True
    for system in systems:
        if system not in POLISH:
            continue
        service, model = POLISH[system]
        records = [r for d in pilot.glob(f"{system}-*") if (d / "cells.jsonl").exists() for r in read_rows(d / "cells.jsonl")]
        if not records:
            print(f"{system}: no pilot cell yet")
            ok = False
            continue
        start = min(ms(r["started_utc"]) for r in records)
        others = [ms(r["started_utc"]) for d in pilot.iterdir() if (d / "cells.jsonl").exists() and not d.name.startswith(system + "-") for r in read_rows(d / "cells.jsonl")]
        end = min((t for t in others if t > start), default=None)
        rows = query(db[system]["db"], HISTORY.format(start=start, end="" if end is None else f" and created_at < {end}"))
        wrong = [r for r in rows if r["error"] or (r["llm_provider"], r["llm_model"]) != (service, service)]
        llm_ms = sorted(r["llm_ms"] for r in rows if not r["error"])
        median = llm_ms[len(llm_ms) // 2] if llm_ms else None
        print(f"{system} ({service} {model}): {len(rows)} clean-ups, {len(wrong)} failed or by another model, "
              f"{sum(1 for r in rows if r['unchanged'])} unchanged, median clean-up {median} ms")
        if system in LIVE:
            live = live_cleanup(start, end)
            print(f"    live clean-up: {live['recording_requests']} while recording, covered {live['covered_chars']} of {live['chars']} characters at {live['stops']} stops")
            ok = ok and (live["stops"] > 0) == LIVE[system]
        for r in wrong[:3]:
            print(f"    {r['llm_provider'] or '-'} {r['llm_model'] or '-'}: {r['error'] or 'no clean-up'}")
        ok = ok and rows and not wrong
    print("OK" if ok else "NOT OK: see the lines above")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "pack", "llmcheck"])
    parser.add_argument("workdir", type=Path)
    parser.add_argument("--systems", nargs="+", choices=("voxt", *POLISH), default=list(SYSTEMS))
    parser.add_argument("--asr", choices=sorted(SPEECH_MODELS), default="asr.accurate")
    args = parser.parse_args()
    action = {"prepare": prepare, "pack": pack, "llmcheck": llmcheck}[args.action]
    action(args.workdir.expanduser().resolve(), tuple(args.systems), args.asr)
