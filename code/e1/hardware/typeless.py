#!/usr/bin/env python3
"""Isolated Typeless Part 6 runner. No Voxt settings, history, or log access."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from types import ModuleType
import uuid
from datetime import datetime, timezone
from zipfile import ZIP_DEFLATED, ZipFile

HERE = Path(__file__).resolve().parent
E1 = HERE.parent
REPO = E1.parents[1]
def _load_python_source(name: str, path: Path) -> ModuleType:
    module = ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


# `-B` suppresses writes but Python may still read a neighboring pyc. Load these
# fixed pure-data helpers directly from source so an old cache cannot run here.
_load_python_source("hanzi", E1 / "hanzi.py")
aasr_sample = _load_python_source("aasr_sample", E1 / "aasr_sample.py")
score = _load_python_source("score", E1 / "score.py")

SAMPLE = REPO / "data/e1/aasr-test.jsonl"
APP = Path("/Applications/Typeless.app")
BUILD = E1 / "build/typeless"
PROTOCOL_VERSION = "typeless-v2"
SCHEMA_VERSION = 3
OFFICIAL_COUNT = {"en": 67, "zh": 83}
ALLOWED_KEYS = {"fn", "right_option", "right_command", "right_control"}
ALLOWED_TRIGGERS = {"hold", "toggle"}
DEFAULT_PLAYBACK_DEVICE = "BlackHole 2ch"
DEFAULT_EXPECTED_INPUT_DEVICE = "Benchmark Input"
DEFAULT_KEY = "fn"
DEFAULT_TRIGGER = "toggle"
STATIC_PROTOCOL = {
    "protocol_version": PROTOCOL_VERSION,
    "stop_definition": "hold key-up; toggle final key-up",
    "pre_silence_s": 1.5,
    "post_silence_s": 0.5,
    "settle_s": 3,
    "deadline_base_s": 60,
    "pilot_settle_s": 15,
    "pilot_short_settles_s": [3, 5, 10],
    "smoke_deadline_base_s": 15,
    "smoke_settle_s": 3,
    "memory_sampling": False,
    "normalization": "score.py existing normalization; unchanged",
}
PILOT_PROTOCOL = {**STATIC_PROTOCOL, "settle_s": 15}
DECLARATION_VALUES = {
    "account_plan": {"pro", "free", "unknown", "other"},
    "languages_enabled": {"en_zh", "en", "zh", "unknown", "other"},
    "default_input": {"system_default", "blackhole", "other", "unknown"},
    "personal_dictionary": {"on", "off", "unknown"},
    "writing_style": {"on", "off", "unknown"},
    "network_type": {"wifi", "ethernet", "other", "unknown"},
    "vpn": {"on", "off", "unknown"},
    "region": {"domestic", "overseas", "unknown", "other"},
}
PLAN_KEYS = {
    "schema_version", "protocol", "dataset", "source_hashes", "driver_sha256", "sink_sha256",
    "sample_sha256", "manifest_sha256", "metadata_sha256", "checksums_sha256", "audio_hashes",
    "pilot_sha256", "typeless", "hardware", "audio_preflight", "config", "declarations", "fingerprint",
}
SOURCE_FILES = (
    E1 / "hardware/typeless.py", E1 / "aasr_sample.py", E1 / "score.py", E1 / "hanzi.py",
    E1 / "build.sh", E1 / "Sources/Common/JSONLines.swift", E1 / "Sources/Common/MachClock.swift",
    E1 / "Sources/Common/UnixSocket.swift", E1 / "Sources/Driver/Args.swift",
    E1 / "Sources/Driver/Audio.swift", E1 / "Sources/Driver/Hotkey.swift",
    E1 / "Sources/Driver/Run.swift", E1 / "Sources/Driver/SinkLink.swift",
    E1 / "Sources/Driver/main.swift", E1 / "Sources/Sink/main.swift",
)
RESULT_ALLOWLIST = {
    "id", "source_record_id", "lang", "status", "phase", "attempt", "run_id", "session_id",
    "t_keydown", "t_clear", "t_audio_start", "t_audio_end", "t_content_end_est", "t_stop",
    "t_end_keydown", "t_first", "t_last", "observe_end", "deadline", "n_changes",
    "n_changes_before_stop", "n_changes_before_keydown", "late_changes_prev",
    "late_changes_after_observe", "audio_duration_s", "padded_duration_s", "early_output",
    "pre_content_end_output", "focus_lost", "route_lost", "late_write", "late_mutation",
    "changes_before_keydown", "settled", "final_text", "event_timing", "calibration",
    "thermal_state", "low_power_mode", "operator_abort", "driver_fault", "dry_run", "interference_type",
}
EVENT_ALLOWLIST = {"event", "t", "seq", "text_length", "focus"}


class TypelessError(RuntimeError):
    pass


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for part in iter(lambda: f.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def private_directory(path: Path, *, create=False) -> Path:
    """Create/check one private directory; never chmod an existing user directory."""
    path = path.expanduser().absolute()
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_dir():
            raise TypelessError(f"workspace path is not a plain directory: {path}; choose a new work directory")
        resolved = path.resolve(strict=True)
        info = resolved.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise TypelessError(f"{resolved} must be owned by this user and private (mode 0700); fix it manually")
        return resolved
    if not create:
        raise TypelessError(f"directory does not exist: {path}")
    old = os.umask(0o077)
    try:
        path.mkdir(mode=0o700, parents=True)
    finally:
        os.umask(old)
    return path.resolve(strict=True)


def _no_symlink_components(root: Path, relative: Path) -> Path:
    if relative.is_absolute() or any(p in ("", ".", "..") for p in relative.parts):
        raise TypelessError(f"unsafe workspace-relative path: {relative}")
    cur = root
    for part in relative.parts:
        cur = cur / part
        if cur.is_symlink():
            raise TypelessError(f"refusing symlink inside work directory: {cur}")
    try:
        cur.resolve(strict=False).relative_to(root)
    except ValueError as e:
        raise TypelessError(f"path leaves work directory: {relative}") from e
    return cur


def ensure_dir(root: Path, relative: str) -> Path:
    path = _no_symlink_components(root, Path(relative))
    if path.exists():
        if not path.is_dir():
            raise TypelessError(f"expected a directory: {path}")
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise TypelessError(f"{path} must be owned by this user and mode 0700; fix it manually")
    else:
        path.mkdir(mode=0o700)
    return path


def safe_file(root: Path, relative: str, *, required=False) -> Path:
    path = _no_symlink_components(root, Path(relative))
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise TypelessError(f"expected a regular file: {path}")
    elif required:
        raise TypelessError(f"required file is missing: {path}")
    return path


def atomic_write(root: Path, relative: str, data: bytes, *, replace=False) -> Path:
    path = safe_file(root, relative)
    if path.exists() and not replace:
        raise TypelessError(f"refusing to overwrite existing file: {path}")
    fd, name = tempfile.mkstemp(prefix=".e1-", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if path.is_symlink() or (path.exists() and not stat.S_ISREG(path.lstat().st_mode)):
            raise TypelessError(f"refusing unsafe destination: {path}")
        if path.exists() and not replace:
            raise TypelessError(f"refusing to overwrite existing file: {path}")
        os.replace(tmp, path)
        return path
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_jsonl(root: Path, relative: str, rows: list[dict], *, replace=False) -> Path:
    data = b"".join((json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode() for row in rows)
    return atomic_write(root, relative, data, replace=replace)


def workspace_lock(root: Path):
    lock_path = safe_file(root, "v2/.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    os.fchmod(fd, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as e:
        os.close(fd)
        raise TypelessError("another Typeless Part 6 operation is using this work directory") from e
    return fd


def run_checked(command: list[str], *, cwd=E1, stdout=subprocess.PIPE) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(command, cwd=cwd, stdout=stdout, stderr=subprocess.PIPE,
                                text=stdout == subprocess.PIPE, check=False)
    except OSError as e:
        raise TypelessError(f"cannot run {Path(command[0]).name}: {e}") from e
    if result.returncode:
        detail = (result.stderr or "").strip()
        raise TypelessError(f"{Path(command[0]).name} failed ({result.returncode})"
                            + (f": {detail}" if detail else ""))
    return result


def app_identity() -> dict:
    info_path = APP / "Contents/Info.plist"
    try:
        contents = APP / "Contents"
        macos = contents / "MacOS"
        if (APP.is_symlink() or contents.is_symlink() or macos.is_symlink()
                or not contents.is_dir() or not macos.is_dir()
                or info_path.is_symlink() or not info_path.is_file()):
            raise TypelessError("/Applications/Typeless.app/Contents/Info.plist is missing or unsafe")
        plist = plistlib.loads(info_path.read_bytes())
        if plist.get("CFBundleIdentifier") != "now.typeless.desktop":
            raise TypelessError("/Applications/Typeless.app is not bundle now.typeless.desktop")
        executable_name = plist.get("CFBundleExecutable")
        if not isinstance(executable_name, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", executable_name):
            raise TypelessError("Typeless Info.plist has an unsafe CFBundleExecutable")
        executable = APP / "Contents/MacOS" / executable_name
        if executable.is_symlink() or not executable.is_file() or not os.access(executable, os.X_OK):
            raise TypelessError("the executable named by Typeless Info.plist is missing or not executable")
        if not executable.resolve(strict=True).is_relative_to(APP.resolve(strict=True)):
            raise TypelessError("Typeless executable points outside its app bundle")
        return {"bundle_id": plist["CFBundleIdentifier"],
                "version": plist.get("CFBundleShortVersionString", "unknown"),
                "build": plist.get("CFBundleVersion", "unknown"),
                "executable_sha256": sha256(executable)}
    except (OSError, ValueError, KeyError, plistlib.InvalidFileException) as e:
        if isinstance(e, TypelessError):
            raise
        raise TypelessError(f"cannot inspect Typeless app bundle: {e}") from e


def hardware_fingerprint() -> dict:
    values = {}
    for key in ("hw.model", "hw.memsize", "machdep.cpu.brand_string"):
        result = subprocess.run(["sysctl", "-n", key], text=True, capture_output=True, check=False)
        values[key] = result.stdout.strip() if result.returncode == 0 else "unknown"
    version = run_checked(["sw_vers", "-productVersion"]).stdout.strip()
    build = run_checked(["sw_vers", "-buildVersion"]).stdout.strip()
    return {"hardware_model": values["hw.model"], "chip": values["machdep.cpu.brand_string"],
            "memory_bytes": values["hw.memsize"], "macos": version, "macos_build": build}


def source_fingerprint() -> dict:
    missing = [str(p.relative_to(REPO)) for p in SOURCE_FILES if not p.is_file()]
    if missing:
        raise TypelessError("missing source files: " + ", ".join(missing))
    return {p.relative_to(REPO).as_posix(): sha256(p) for p in SOURCE_FILES}


def build_typeless() -> tuple[Path, Path]:
    result = subprocess.run(["bash", str(E1 / "build.sh"), "--typeless"], cwd=E1,
                            text=True, capture_output=True, check=False)
    if result.returncode:
        raise TypelessError(f"Typeless clean build failed ({result.returncode}): {result.stderr.strip()}")
    driver = BUILD / "e1-driver"
    sink = BUILD / "E1Sink.app/Contents/MacOS/e1-sink"
    for path in (driver, sink):
        if path.is_symlink() or not path.is_file() or not os.access(path, os.X_OK):
            raise TypelessError(f"build did not produce a safe executable: {path}")
    return driver, sink


def preflight(driver: Path, config: dict) -> None:
    result = subprocess.run([str(driver), "preflight",
                             "--playback-device", config["playback_device"],
                             "--expected-input-device", config["expected_input_device"]],
                            text=True, capture_output=True, check=False)
    if result.returncode:
        message = (result.stderr or result.stdout or "preflight failed").strip()
        raise TypelessError(message)


def validate_user_config(key: str | None, trigger: str | None, old: dict | None,
                         playback_device: str | None = None,
                         expected_input_device: str | None = None) -> dict:
    old_config = old.get("config") if old is not None else {}
    if not isinstance(old_config, dict):
        raise TypelessError("existing plan shortcut/device configuration is malformed; use a new work directory")
    selected_key = key if key is not None else old_config.get("key", DEFAULT_KEY)
    selected_trigger = trigger if trigger is not None else old_config.get("trigger", DEFAULT_TRIGGER)
    selected_playback = (playback_device if playback_device is not None
                         else old_config.get("playback_device", DEFAULT_PLAYBACK_DEVICE))
    selected_input = (expected_input_device if expected_input_device is not None
                      else old_config.get("expected_input_device", DEFAULT_EXPECTED_INPUT_DEVICE))
    if selected_key not in ALLOWED_KEYS:
        raise TypelessError(f"--key must be one of {', '.join(sorted(ALLOWED_KEYS))}")
    if selected_trigger not in ALLOWED_TRIGGERS:
        raise TypelessError("--trigger must be hold or toggle")
    for flag, value in (("--playback-device", selected_playback),
                        ("--expected-input-device", selected_input)):
        if (not isinstance(value, str) or not value or len(value) > 128 or value.strip() != value
                or any(ord(char) < 32 for char in value)):
            raise TypelessError(f"{flag} must be a non-empty device name of at most 128 printable characters")
    config = {"playback_device": selected_playback, "expected_input_device": selected_input,
              "key": selected_key, "trigger": selected_trigger,
              "presses": 1 if selected_trigger == "toggle" else None,
              "press_ms": 40 if selected_trigger == "toggle" else None,
              "press_gap_ms": 80 if selected_trigger == "toggle" else None}
    if old is not None and config != {k: old_config.get(k) for k in config}:
        raise TypelessError("shortcut or audio device configuration differs from plan.json; use a new work directory")
    return config


def audio_preflight_record(config: dict) -> dict:
    return {"playback_device": config["playback_device"], "playback_output_channels": True,
            "expected_input_device": config["expected_input_device"], "expected_input_channels": True,
            "expected_input_is_default": True,
            "aggregate_subdevices": None if config["expected_input_device"] == "BlackHole 2ch"
            else ["BlackHole 2ch"], "physical_microphone_excluded": True}


def _check_audio_preflight(config: dict, driver: Path | None, fixture_preflight) -> None:
    if fixture_preflight is not None:
        fixture_preflight(config)
    else:
        if driver is None:
            raise TypelessError("fixture prepare needs a fixture preflight callback")
        preflight(driver, config)


def declared_settings(args) -> dict:
    return {"account_plan": args.account_plan, "languages_enabled": args.languages,
            "default_input": args.typeless_input, "personal_dictionary": args.personal_dictionary,
            "writing_style": args.writing_style, "network_type": args.network_type,
            "vpn": args.vpn, "region": args.region}


def _workspace_audio(root: Path, row: dict) -> Path:
    path = Path(os.path.abspath(root / "v2" / row["wav"]))
    try:
        relative = path.relative_to(root)
    except ValueError as e:
        raise TypelessError(f"sample audio leaves the selected work directory: {row['id']}") from e
    if not any(relative.parts[i:i + 3] == ("audio", "data", "audio")
               for i in range(max(0, len(relative.parts) - 2))) or path.suffix.lower() != ".wav":
        raise TypelessError(f"sample does not point to the fixed audio cache: {row['id']}")
    return safe_file(root, relative.as_posix(), required=True)


def select_pilot_rows(audio_root: Path, official_sample: list[dict]) -> list[dict]:
    metadata = audio_root / "data/benchmark.jsonl"
    rows = read_jsonl(metadata)
    official_ids = {r["source_record_id"] for r in official_sample}
    official_paths = {r["audio"] for r in official_sample}
    candidates = {"en": {}, "zh": {}}
    for row in rows:
        lang = row.get("language")
        if lang not in candidates:
            continue
        rid = row.get("source_record_id")
        if rid in official_ids:
            continue
        audio = aasr_sample.validate_v2_audio(row.get("audio"))
        if audio in official_paths:
            continue
        scene = row.get("scene")
        if not isinstance(scene, str) or not scene:
            continue
        candidates[lang].setdefault(scene, []).append(row)
    selected = []
    for lang in ("en", "zh"):
        scenes = sorted(candidates[lang])
        for values in candidates[lang].values():
            values.sort(key=lambda r: hashlib.sha256(r["source_record_id"].encode()).hexdigest())
        per_scene = {scene: 0 for scene in scenes}
        chosen = []
        while len(chosen) < 8:
            progressed = False
            for scene in scenes:
                index = per_scene[scene]
                if index < len(candidates[lang][scene]):
                    chosen.append(candidates[lang][scene][index])
                    per_scene[scene] += 1
                    progressed = True
                    if len(chosen) == 8:
                        break
            if not progressed:
                raise TypelessError(f"not enough eligible {lang} pilot records in pinned metadata")
        for index, row in enumerate(chosen):
            selected.append({k: row[k] for k in aasr_sample.SAMPLE_FIELDS} | {
                "pilot_phase": "warmup" if index < 3 else "scored"})
    return selected


def _print_pilot_coverage(rows: list[dict]) -> None:
    for lang in ("en", "zh"):
        selected = [row for row in rows if row.get("lang") == lang]
        durations = sorted(row["duration_s"] for row in selected)
        scenes = sorted({row["scene"] for row in selected})
        if not durations:
            print(f"Pilot coverage {lang}: no clips")
            continue
        median = durations[len(durations) // 2] if len(durations) % 2 else (
            durations[len(durations) // 2 - 1] + durations[len(durations) // 2]) / 2
        print(f"Pilot coverage {lang}: {len(selected)} clips; {len(scenes)} scenes; "
              f"duration {durations[0]:.2f}/{median:.2f}/{durations[-1]:.2f}s min/median/max")


def plan_fingerprint_fields(plan: dict) -> dict:
    return {k: plan[k] for k in ("schema_version", "protocol", "dataset", "source_hashes", "driver_sha256",
                                  "sink_sha256", "sample_sha256", "manifest_sha256", "metadata_sha256",
                                  "checksums_sha256", "audio_hashes", "pilot_sha256", "typeless", "hardware",
                                  "audio_preflight", "config", "declarations")}


def calculate_plan_fingerprint(plan: dict) -> str:
    return digest_bytes(json.dumps(plan_fingerprint_fields(plan), sort_keys=True,
                                   ensure_ascii=False, separators=(",", ":")).encode())


def _prepare(workdir: Path, key: str | None, trigger: str | None, declarations: dict,
            *, fixture_fetch=None, fixture_preflight=None, fixture_build=None,
            fixture_app=None, fixture_hardware=None, playback_device=None,
            expected_input_device=None) -> dict:
    root = private_directory(workdir, create=True)
    v2 = ensure_dir(root, "v2")
    existing_path = safe_file(root, "v2/plan.json")
    existing = json.loads(existing_path.read_text()) if existing_path.exists() else None
    config = validate_user_config(key, trigger, existing, playback_device, expected_input_device)
    if existing is not None:
        for name, value in declarations.items():
            if value != "unknown" and value != existing["declarations"].get(name):
                raise TypelessError(f"declared setting {name} differs from plan.json; use a new work directory")
        plan, driver, _sink = validate_plan(root, fixture_build=fixture_build,
                                            fixture_app=fixture_app, fixture_hardware=fixture_hardware)
        if plan["config"] != config:
            raise TypelessError("shortcut or audio device configuration changed; use a new work directory")
        _check_audio_preflight(config, driver, fixture_preflight)
        _print_pilot_coverage(read_jsonl(root / "v2/pilot-samples.jsonl"))
        print(f"plan OK: {plan['dataset']['languages']['en']} en / {plan['dataset']['languages']['zh']} zh")
        print(f"workspace: {root / 'v2'}")
        return plan
    partial = [entry.name for entry in v2.iterdir() if entry.name != ".lock"]
    if partial:
        raise TypelessError("partial v2 artifacts already exist without a valid plan; use a new work directory")
    app = fixture_app if fixture_app is not None else app_identity()
    if fixture_build:
        driver_hash, sink_hash = fixture_build()
    else:
        driver, sink = build_typeless()
        driver_hash, sink_hash = sha256(driver), sha256(sink)
    _check_audio_preflight(config, driver if not fixture_build else None, fixture_preflight)
    audio_dir = ensure_dir(root, "audio")
    data_dir = ensure_dir(root, "audio/data")
    sample_file = SAMPLE
    if not sample_file.is_file():
        raise TypelessError(f"fixed sample manifest is missing: {sample_file}")
    official_manifest_path = v2 / "samples.jsonl"
    if fixture_fetch:
        official_rows = fixture_fetch(sample_file, data_dir, official_manifest_path)
    else:
        official_rows = aasr_sample.fetch_v2(sample_file, data_dir, official_manifest_path)
    if len(official_rows) != 150:
        raise TypelessError(f"fixed sample must have 150 rows, got {len(official_rows)}")
    sample_langs = {lang: sum(r["lang"] == lang for r in official_rows) for lang in OFFICIAL_COUNT}
    if sample_langs != OFFICIAL_COUNT:
        raise TypelessError(f"fixed sample language counts changed: {sample_langs}")
    pilot_samples = select_pilot_rows(audio_dir, read_jsonl(SAMPLE))
    # Remove the internal phase marker before passing the subset to the strict downloader.
    pilot_source = [{k: r[k] for k in aasr_sample.SAMPLE_FIELDS} for r in pilot_samples]
    write_jsonl(v2, "pilot-source.jsonl", pilot_source, replace=True)
    pilot_manifest_path = v2 / "pilot-samples.jsonl"
    if fixture_fetch:
        pilot_rows = fixture_fetch(v2 / "pilot-source.jsonl", data_dir, pilot_manifest_path)
    else:
        pilot_rows = aasr_sample.fetch_v2(v2 / "pilot-source.jsonl", data_dir, pilot_manifest_path)
    # The first three deterministically selected records per language are warm-ups.
    for row, selected in zip(pilot_rows, pilot_samples):
        row["pilot_phase"] = selected["pilot_phase"]
    write_jsonl(v2, "pilot-samples.jsonl", pilot_rows, replace=True)
    audio_hashes = {r["id"]: r["sha256"] for r in official_rows + pilot_rows}
    pilot_sha = sha256(v2 / "pilot-samples.jsonl")
    sample_sha = sha256(SAMPLE)
    metadata_sha = sha256(audio_dir / "data/benchmark.jsonl")
    if existing is not None:
        old_declarations = existing["declarations"]
        for name, value in declarations.items():
            if value != "unknown" and value != old_declarations.get(name):
                raise TypelessError(f"declared setting {name} differs from plan.json; use a new work directory")
        declarations = old_declarations
    plan = {
        "schema_version": SCHEMA_VERSION, "protocol": dict(STATIC_PROTOCOL),
        "dataset": {"name": aasr_sample.DATASET, "revision": aasr_sample.REVISION,
                    "sample_count": 150, "languages": sample_langs,
                    "checksum_origin": "pinned dataset metadata; not an independent signature"},
        "source_hashes": source_fingerprint(), "driver_sha256": driver_hash, "sink_sha256": sink_hash,
        "sample_sha256": sample_sha, "manifest_sha256": sha256(official_manifest_path),
        "metadata_sha256": metadata_sha, "checksums_sha256": sha256(audio_dir / "metadata/sha256sums.txt"),
        "audio_hashes": audio_hashes,
        "pilot_sha256": pilot_sha, "typeless": app,
        "hardware": fixture_hardware if fixture_hardware is not None else hardware_fingerprint(),
        "audio_preflight": audio_preflight_record(config),
        "config": config, "declarations": declarations,
    }
    plan["fingerprint"] = calculate_plan_fingerprint(plan)
    plan_path = v2 / "plan.json"
    atomic_write(root, "v2/plan.json", json_bytes(plan))
    print(f"plan OK: {sample_langs['en']} en / {sample_langs['zh']} zh; 16 deterministic pilot clips")
    _print_pilot_coverage(pilot_rows)
    print(f"workspace: {root / 'v2'}")
    return plan


def prepare(workdir: Path, key: str | None, trigger: str | None, declarations: dict,
            *, fixture_fetch=None, fixture_preflight=None, fixture_build=None,
            fixture_app=None, fixture_hardware=None, playback_device=None,
            expected_input_device=None) -> dict:
    root = private_directory(workdir, create=True)
    ensure_dir(root, "v2")
    lock = workspace_lock(root)
    try:
        return _prepare(root, key, trigger, declarations,
                        fixture_fetch=fixture_fetch, fixture_preflight=fixture_preflight,
                        fixture_build=fixture_build, fixture_app=fixture_app,
                        fixture_hardware=fixture_hardware, playback_device=playback_device,
                        expected_input_device=expected_input_device)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def validate_plan(root: Path, *, fixture_build=None, fixture_app=None, fixture_hardware=None) -> tuple[dict, Path, Path]:
    v2 = safe_file(root, "v2/plan.json", required=True).parent
    plan = json.loads((v2 / "plan.json").read_text())
    if (not isinstance(plan, dict) or set(plan) != PLAN_KEYS
            or plan.get("schema_version") != SCHEMA_VERSION or plan.get("protocol") != STATIC_PROTOCOL):
        raise TypelessError("plan schema or protocol differs; use a new work directory")
    expected_dataset = {"name": aasr_sample.DATASET, "revision": aasr_sample.REVISION,
                        "sample_count": 150, "languages": OFFICIAL_COUNT,
                        "checksum_origin": "pinned dataset metadata; not an independent signature"}
    if plan.get("dataset") != expected_dataset:
        raise TypelessError("plan dataset identity differs from the fixed public sample")
    config = plan.get("config")
    if (not isinstance(config, dict) or not isinstance(config.get("key"), str)
            or not isinstance(config.get("trigger"), str)):
        raise TypelessError("plan shortcut configuration is malformed")
    try:
        expected_config = validate_user_config(config.get("key"), config.get("trigger"), None,
                                               config.get("playback_device"),
                                               config.get("expected_input_device"))
    except TypelessError as e:
        raise TypelessError("plan shortcut configuration is malformed") from e
    if config != expected_config:
        raise TypelessError("plan shortcut press settings differ from the fixed protocol")
    declarations = plan.get("declarations")
    if (not isinstance(declarations, dict) or set(declarations) != set(DECLARATION_VALUES) or any(
            not isinstance(value, str) or value not in DECLARATION_VALUES[key]
            for key, value in declarations.items())):
        raise TypelessError("plan declarations are outside the allowed manual value lists")
    expected_audio = audio_preflight_record(config) if isinstance(config, dict) else None
    if plan.get("audio_preflight") != expected_audio:
        raise TypelessError("plan audio device preflight record is malformed")
    if plan.get("fingerprint") != calculate_plan_fingerprint(plan):
        raise TypelessError("plan fingerprint is invalid")
    if plan["sample_sha256"] != sha256(SAMPLE):
        raise TypelessError("fixed sample manifest changed; use a new work directory")
    if plan["manifest_sha256"] != sha256(safe_file(root, "v2/samples.jsonl", required=True)):
        raise TypelessError("generated official sample manifest changed")
    if plan["metadata_sha256"] != sha256(safe_file(root, "audio/data/benchmark.jsonl", required=True)):
        raise TypelessError("cached pinned dataset metadata changed")
    if plan["checksums_sha256"] != sha256(safe_file(root, "audio/metadata/sha256sums.txt", required=True)):
        raise TypelessError("cached pinned checksum metadata changed")
    if source_fingerprint() != plan["source_hashes"]:
        raise TypelessError("runner source changed since prepare; use a new work directory")
    app = fixture_app if fixture_app is not None else app_identity()
    if app != plan["typeless"]:
        raise TypelessError("Typeless version/build/executable changed; use a new work directory")
    if fixture_build is None:
        driver = BUILD / "e1-driver"
        sink = BUILD / "E1Sink.app/Contents/MacOS/e1-sink"
        if driver.is_symlink() or sink.is_symlink() or not driver.is_file() or not sink.is_file():
            raise TypelessError("clean Typeless build is missing; run prepare in a new work directory")
        driver_hash, sink_hash = sha256(driver), sha256(sink)
    else:
        driver_hash, sink_hash = fixture_build
        driver, sink = Path("fixture/e1-driver"), Path("fixture/e1-sink")
    if driver_hash != plan["driver_sha256"] or sink_hash != plan["sink_sha256"]:
        raise TypelessError("driver or Sink binary changed since prepare; use a new work directory")
    hardware = fixture_hardware if fixture_hardware is not None else hardware_fingerprint()
    if hardware != plan["hardware"]:
        raise TypelessError("static hardware or OS fingerprint changed; use a new work directory")
    samples = read_jsonl(safe_file(root, "v2/samples.jsonl", required=True))
    pilot = read_jsonl(safe_file(root, "v2/pilot-samples.jsonl", required=True))
    if sha256(v2 / "pilot-samples.jsonl") != plan["pilot_sha256"]:
        raise TypelessError("pilot sample selection changed; use a new work directory")
    if len(samples) != 150 or len(pilot) != 16:
        raise TypelessError("sample or pilot manifest count changed")
    for row in samples + pilot:
        wav = _workspace_audio(root, row)
        if not wav.is_file() or sha256(wav) != plan["audio_hashes"].get(row["id"]):
            raise TypelessError(f"sample audio changed: {row['id']}")
    return plan, driver, sink


def _confirm_manual_idle() -> None:
    answer = input("Confirm Typeless is idle; after a failed or interrupted session, confirm you manually reset it. Type READY: ")
    if answer.strip() != "READY":
        raise TypelessError("operator did not confirm Typeless is idle")


def create_attempt(v2: Path, category: str, parent_id: str, lang: str) -> Path:
    root = v2.parent
    return ensure_dir(root, f"v2/{category}/{parent_id}/{lang}")


def _require_private_directory(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        raise TypelessError(f"unsafe directory in work directory: {path}")
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise TypelessError(f"{path} must be owned by this user and mode 0700; fix it manually")


def _child_directories(root: Path, relative: str) -> list[Path]:
    base = _no_symlink_components(root, Path(relative))
    if not base.exists():
        return []
    _require_private_directory(base)
    children = []
    for entry in sorted(base.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            raise TypelessError(f"unexpected non-directory or symlink in run workspace: {entry}")
        _require_private_directory(entry)
        children.append(entry)
    return children


def _session_directories(root: Path, relative: str) -> list[tuple[Path, Path]]:
    sessions = []
    for parent in _child_directories(root, relative):
        for entry in parent.iterdir():
            if entry.is_symlink():
                raise TypelessError(f"refusing symlink in session directory: {entry}")
            if entry.name in ("en", "zh"):
                _require_private_directory(entry)
            elif entry.name == "cycle.json" and entry.is_file():
                info = entry.stat()
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                    raise TypelessError(f"{entry} must be owned by this user and mode 0600")
                continue
            else:
                raise TypelessError(f"unexpected entry in session directory: {entry}")
        for lang in ("en", "zh"):
            rel = Path(relative) / parent.name / lang
            session = _no_symlink_components(root, rel)
            if not session.exists():
                continue
            _require_private_directory(session)
            for entry in session.iterdir():
                if entry.is_symlink() or not entry.is_file():
                    raise TypelessError(f"unsafe file in session directory: {entry}")
                info = entry.stat()
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                    raise TypelessError(f"{entry} must be owned by this user and mode 0600")
            sessions.append((parent, session))
    return sessions


def _session_result_paths(root: Path, relative: str, lang: str) -> list[Path]:
    paths = []
    plan_path = safe_file(root, "v2/plan.json", required=True)
    expected_fingerprint = json.loads(plan_path.read_text()).get("fingerprint")
    for _parent, session in _session_directories(root, relative):
        if session.name != lang:
            continue
        result = safe_file(root, (session.relative_to(root) / "results.jsonl").as_posix())
        meta_path = safe_file(root, (session.relative_to(root) / "session.json").as_posix())
        if result.exists() and not meta_path.exists():
            raise TypelessError(f"session metadata is missing for results: {result}")
        if not meta_path.exists():
            continue
        metadata = json.loads(meta_path.read_text())
        if not isinstance(metadata, dict):
            raise TypelessError(f"session metadata is malformed: {meta_path}")
        expected_phase = Path(relative).name
        try:
            uuid.UUID(metadata.get("session_id", ""))
            valid_session_id = True
        except (ValueError, TypeError, AttributeError):
            valid_session_id = False
        attempt = metadata.get("attempt")
        if (not isinstance(metadata, dict) or metadata.get("plan_fingerprint") != expected_fingerprint
                or metadata.get("run_id") != session.parent.name
                or metadata.get("language") != lang
                or metadata.get("phase") != expected_phase or not valid_session_id
                or not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1):
            raise TypelessError(f"session plan fingerprint differs from the current plan: {session}")
        if not result.exists():
            continue
        recorded_hash = metadata.get("results_sha256")
        if not isinstance(recorded_hash, str) or recorded_hash != sha256(result):
            raise TypelessError(f"session results changed after completion: {result}")
        for row in read_jsonl(result):
            if (row.get("session_id") != metadata.get("session_id")
                    or row.get("run_id") != metadata.get("run_id")
                    or row.get("attempt") != metadata.get("attempt")
                    or row.get("lang") != lang):
                raise TypelessError(f"result row provenance differs from session metadata: {result}")
        paths.append(result)
    return paths


def _attempt_count(root: Path, relative: str, lang: str) -> int:
    return sum(1 for _parent, session in _session_directories(root, relative)
               if session.name == lang)


def wait_sink(sock_path: Path, proc: subprocess.Popen, timeout=5) -> None:
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise TypelessError(f"E1 Sink exited during startup ({proc.returncode})")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(str(sock_path))
                client.sendall(b"ping\n")
                reply = client.makefile("rb").readline(4097).decode().strip()
            if reply == f"ok {proc.pid}":
                return
            raise TypelessError("E1 Sink handshake PID did not match the child started for this session")
        except (OSError, UnicodeError) as e:
            last = e
            time.sleep(0.05)
    raise TypelessError(f"E1 Sink IPC did not become ready: {last}")


def quit_sink(sock_path: Path, proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(sock_path))
            client.sendall(b"quit\n")
            client.makefile("rb").readline(4097)
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def phase_manifest(rows: list[dict], warmups: list[dict], root: Path,
                   manifest_directory: Path) -> tuple[list[dict], int]:
    combined = []
    for row in warmups:
        wav = _workspace_audio(root, row)
        combined.append({"id": row["id"], "wav": os.path.relpath(wav, manifest_directory), "lang": row["lang"],
                         "phase": "warmup", "source_record_id": row["source_record_id"],
                         "reference": row["reference"], "duration_s": row["duration_s"]})
    for row in rows:
        wav = _workspace_audio(root, row)
        combined.append({"id": row["id"], "wav": os.path.relpath(wav, manifest_directory), "lang": row["lang"],
                         "phase": "scored", "source_record_id": row["source_record_id"],
                         "reference": row["reference"], "duration_s": row["duration_s"]})
    return combined, len(warmups)


def run_session(root: Path, plan: dict, driver: Path, sink_exe: Path, *, category: str,
                session_parent: Path, lang: str, scored_rows: list[dict], warmup_rows: list[dict],
                settle_s: int, deadline_base_s: int, smoke=False, operator_confirm=False,
                attempt_no: int = 1, fixture_session=None) -> tuple[int, Path, list[dict]]:
    if operator_confirm and fixture_session is None:
        _confirm_manual_idle()
    session_id = str(uuid.uuid4())
    attempt = create_attempt(root / "v2", category, session_parent.name, lang)
    v2 = root / "v2"
    session_uuid = session_id
    manifest_dir = root / f"v2/{category}/{session_parent.name}/{lang}"
    manifest, warmup_count = phase_manifest(scored_rows, warmup_rows, root, manifest_dir)
    write_jsonl(root, f"v2/{category}/{session_parent.name}/{lang}/manifest.jsonl", manifest)
    result_rel = f"v2/{category}/{session_parent.name}/{lang}/results.jsonl"
    sink_log_rel = f"v2/{category}/{session_parent.name}/{lang}/sink-events.jsonl"
    driver_log_rel = f"v2/{category}/{session_parent.name}/{lang}/driver.log"
    safe_file(root, result_rel)
    safe_file(root, sink_log_rel)
    safe_file(root, driver_log_rel)
    session_meta = {"session_id": session_uuid, "run_id": session_parent.name,
                    "attempt": attempt_no, "phase": "smoke" if smoke else category,
                    "plan_fingerprint": plan["fingerprint"],
                    "language": lang, "started_utc": utc_now(),
                    "warmup_count": warmup_count, "scored_count": len(scored_rows),
                    "sink_pid_handshake": fixture_session is None}
    if fixture_session is not None:
        atomic_write(root, f"v2/{category}/{session_parent.name}/{lang}/session.json", json_bytes(session_meta))
        code, rows = fixture_session(root=root, plan=plan, category=category,
                                     session_parent=session_parent, lang=lang,
                                     manifest=manifest, attempt_no=attempt_no,
                                     session_id=session_uuid,
                                     smoke=smoke, settle_s=settle_s,
                                     deadline_base_s=deadline_base_s, result_rel=result_rel,
                                     sink_log_rel=sink_log_rel, driver_log_rel=driver_log_rel)
        data = b"".join((json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode() for row in rows)
        atomic_write(root, result_rel, data)
        session_meta.update({"finished_utc": utc_now(), "exit_status": code,
                             "results_sha256": sha256(root / result_rel)})
        atomic_write(root, f"v2/{category}/{session_parent.name}/{lang}/session.json", json_bytes(session_meta), replace=True)
        if not (root / sink_log_rel).exists():
            atomic_write(root, sink_log_rel, b"fixture sink log\n")
        if not (root / driver_log_rel).exists():
            atomic_write(root, driver_log_rel, b"fixture driver log\n")
        print(f"{lang}: exit {code}; results {result_rel}; driver log {driver_log_rel}")
        return code, attempt, rows
    with (root / driver_log_rel).open("xb") as driver_log, (root / sink_log_rel).open("xb") as sink_log:
        os.chmod(root / driver_log_rel, 0o600)
        os.chmod(root / sink_log_rel, 0o600)
        socket_dir = Path(tempfile.mkdtemp(prefix="e1-", dir="/tmp"))
        os.chmod(socket_dir, 0o700)
        sock_path = socket_dir / "s"
        if len(os.fsencode(sock_path)) >= 104:
            shutil.rmtree(socket_dir)
            raise TypelessError("private E1 Sink socket path exceeds macOS's sockaddr_un limit")
        sink_cmd = [str(sink_exe), "--strict", "--socket", str(sock_path),
                    "--log", str(root / sink_log_rel), "--activate"]
        old_umask = os.umask(0o077)
        sink_proc = driver_proc = None
        socket_identity = None
        try:
            sink_proc = subprocess.Popen(sink_cmd, stdin=subprocess.DEVNULL, stdout=sink_log,
                                         stderr=sink_log, close_fds=True)
            wait_sink(sock_path, sink_proc)
            socket_stat = sock_path.lstat()
            socket_identity = (socket_stat.st_dev, socket_stat.st_ino)
            atomic_write(root, f"v2/{category}/{session_parent.name}/{lang}/session.json",
                         json_bytes(session_meta))
            command = [str(driver), "run", "--strict", "--manifest", str(root / f"v2/{category}/{session_parent.name}/{lang}/manifest.jsonl"),
                       "--out", str(root / result_rel), "--sink-socket", str(sock_path),
                       "--sink-log", str(root / sink_log_rel), "--sink-pid", str(sink_proc.pid),
                       "--key", plan["config"]["key"], "--trigger", plan["config"]["trigger"],
                       "--playback-device", plan["config"]["playback_device"],
                       "--expected-input-device", plan["config"]["expected_input_device"],
                       "--presses", str(plan["config"]["presses"] or 1),
                       "--press-ms", str(plan["config"]["press_ms"] or 40),
                       "--press-gap-ms", str(plan["config"]["press_gap_ms"] or 80),
                       "--settle-s", str(settle_s), "--deadline-base-s", str(deadline_base_s),
                       "--session-id", session_uuid, "--run-id", session_parent.name,
                       "--attempt", str(attempt_no), "--warmup-count", str(warmup_count),
                       "--workspace-root", str(root)]
            driver_proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=driver_log,
                                           stderr=driver_log, close_fds=True)
            received_signal = [signal.SIGINT]
            old_sigterm = signal.getsignal(signal.SIGTERM)
            def on_sigterm(_signum, _frame):
                received_signal[0] = signal.SIGTERM
                raise KeyboardInterrupt
            signal.signal(signal.SIGTERM, on_sigterm)
            try:
                code = driver_proc.wait()
            except KeyboardInterrupt:
                if driver_proc.poll() is None:
                    driver_proc.send_signal(received_signal[0])
                code = driver_proc.wait()
            finally:
                signal.signal(signal.SIGTERM, old_sigterm)
        finally:
            if driver_proc is not None and driver_proc.poll() is None:
                driver_proc.send_signal(signal.SIGTERM)
                try:
                    driver_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    driver_proc.terminate()
                    driver_proc.wait()
            if sink_proc is not None:
                quit_sink(sock_path, sink_proc)
            # Unlink only the exact socket inode created by the child; never recurse
            # into a directory that might contain a different process's endpoint.
            try:
                socket_info = sock_path.lstat()
                if (stat.S_ISSOCK(socket_info.st_mode) and socket_info.st_uid == os.getuid()
                        and sock_path.parent == socket_dir and socket_identity == (socket_info.st_dev, socket_info.st_ino)):
                    sock_path.unlink()
                try:
                    socket_dir.rmdir()
                except OSError:
                    pass
            except FileNotFoundError:
                pass
            os.umask(old_umask)
    rows = read_jsonl(root / result_rel) if (root / result_rel).exists() else []
    session_path = root / f"v2/{category}/{session_parent.name}/{lang}/session.json"
    metadata = json.loads(session_path.read_text())
    metadata.update({"finished_utc": utc_now(), "exit_status": code,
                     "results_sha256": sha256(root / result_rel) if (root / result_rel).exists() else None})
    atomic_write(root, f"v2/{category}/{session_parent.name}/{lang}/session.json", json_bytes(metadata), replace=True)
    print(f"{lang}: exit {code}; results {root / result_rel}; driver log {root / driver_log_rel}; "
          f"sink log {root / sink_log_rel}")
    if code != 0:
        try:
            lines = (root / driver_log_rel).read_text(errors="replace").splitlines()
            detail = next((line for line in reversed(lines) if line.startswith("e1-driver:")), None)
            if detail is None:
                detail = next((line for line in reversed(lines) if line.startswith("[")), None)
            if detail:
                print(f"  {detail}")
        except OSError:
            pass
    return code, attempt, rows


def execute_session(root: Path, plan: dict, driver: Path, sink_exe: Path, *, category: str,
                    session_parent: Path, lang: str, **kwargs):
    try:
        return run_session(root, plan, driver, sink_exe, category=category,
                           session_parent=session_parent, lang=lang, **kwargs)
    except BaseException as e:
        log_dir = root / "v2" / category / session_parent.name / lang
        print(f"{lang}: session failed: {e}; driver log {log_dir / 'driver.log'}; "
              f"sink log {log_dir / 'sink-events.jsonl'}", file=sys.stderr)
        raise


def _pilot_warmup_and_scored(pilot_rows: list[dict], lang: str) -> tuple[list[dict], list[dict]]:
    selected = [r for r in pilot_rows if r["lang"] == lang]
    warmups = [r for r in selected if r.get("pilot_phase") == "warmup"]
    scored = [r for r in selected if r.get("pilot_phase") == "scored"]
    if len(warmups) != 3 or len(scored) != 5 or len({r["id"] for r in selected}) != 8:
        raise TypelessError(f"pilot selection for {lang} is malformed")
    return warmups, scored


def smoke(workdir: Path, lang: str, *, fixture_build=None, fixture_app=None,
          fixture_hardware=None, fixture_session=None) -> int:
    if lang not in ("en", "zh"):
        raise TypelessError("--lang must be en or zh")
    root = private_directory(workdir)
    plan, driver, sink = validate_plan(root, fixture_build=fixture_build,
                                       fixture_app=fixture_app, fixture_hardware=fixture_hardware)
    lock = workspace_lock(root)
    try:
        ensure_dir(root, "v2/smoke")
        pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
        warmups, scored = _pilot_warmup_and_scored(pilot_rows, lang)
        row = min(scored, key=lambda r: (r["duration_s"], r["source_record_id"]))
        parent_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + str(uuid.uuid4())
        parent = root / f"v2/smoke/{parent_id}"
        parent.mkdir(mode=0o700, parents=True, exist_ok=False)
        code, _, _ = execute_session(root, plan, driver, sink, category="smoke", session_parent=parent,
                                 lang=lang, scored_rows=[row], warmup_rows=[], settle_s=3,
                                 deadline_base_s=15, smoke=True,
                                 operator_confirm=True,
                                 attempt_no=_attempt_count(root, "v2/smoke", lang) + 1,
                                 fixture_session=fixture_session)
        return 0 if code == 0 else code
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def pilot(workdir: Path, *, fixture_build=None, fixture_app=None,
          fixture_hardware=None, fixture_session=None) -> int:
    root = private_directory(workdir)
    plan, driver, sink = validate_plan(root, fixture_build=fixture_build,
                                       fixture_app=fixture_app, fixture_hardware=fixture_hardware)
    lock = workspace_lock(root)
    try:
        ensure_dir(root, "v2/pilot")
        pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
        cycle_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + str(uuid.uuid4())
        cycle = root / f"v2/pilot/{cycle_id}"
        cycle.mkdir(mode=0o700, parents=True, exist_ok=False)
        cycle_info = {"cycle_id": cycle_id, "started_utc": utc_now(), "fingerprint": plan["fingerprint"],
                      "sessions": [], "complete": False}
        atomic_write(root, f"v2/pilot/{cycle_id}/cycle.json", json_bytes(cycle_info))
        for lang in ("en", "zh"):
            warmups, scored = _pilot_warmup_and_scored(pilot_rows, lang)
            session_parent = cycle / lang
            attempt_no = _attempt_count(root, "v2/pilot", lang) + 1
            session_parent.mkdir(mode=0o700)
            code, _, _ = execute_session(root, plan, driver, sink, category="pilot", session_parent=cycle,
                                     lang=lang, scored_rows=scored, warmup_rows=warmups,
                                     settle_s=15, deadline_base_s=60, operator_confirm=True,
                                     attempt_no=attempt_no, fixture_session=fixture_session)
            cycle_info["sessions"].append({"lang": lang, "exit_status": code})
            if code != 0:
                cycle_info.update({"finished_utc": utc_now(), "complete": False})
                atomic_write(root, f"v2/pilot/{cycle_id}/cycle.json", json_bytes(cycle_info), replace=True)
                return code
        cycle_info.update({"finished_utc": utc_now(), "complete": True})
        atomic_write(root, f"v2/pilot/{cycle_id}/cycle.json", json_bytes(cycle_info), replace=True)
        return 0
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def _latest_complete_pilot(root: Path, fingerprint: str) -> tuple[Path, dict] | None:
    cycles = []
    for directory in _child_directories(root, "v2/pilot"):
        path = safe_file(root, (directory.relative_to(root) / "cycle.json").as_posix())
        if not path.exists():
            continue
        try:
            info = json.loads(path.read_text())
            sessions = info.get("sessions", []) if isinstance(info, dict) else None
            if (isinstance(sessions, list) and len(sessions) == 2
                    and info.get("complete") is True and info.get("fingerprint") == fingerprint
                    and all(isinstance(r, dict) for r in sessions)
                    and {r.get("lang") for r in sessions} == {"en", "zh"}
                    and all(r.get("exit_status") == 0 for r in sessions)):
                cycles.append((directory.name, directory, info))
        except (OSError, json.JSONDecodeError):
            continue
    if not cycles:
        return None
    _, path, info = max(cycles, key=lambda x: (x[0], x[1].name))
    return path, info


def _latest_pilot_cycle(root: Path) -> tuple[Path, dict] | None:
    cycles = []
    for directory in _child_directories(root, "v2/pilot"):
        path = safe_file(root, (directory.relative_to(root) / "cycle.json").as_posix())
        try:
            info = json.loads(path.read_text()) if path.exists() else {"complete": False}
        except (OSError, json.JSONDecodeError):
            info = {"complete": False}
        cycles.append((directory.name, directory, info))
    if not cycles:
        return None
    _, path, info = max(cycles, key=lambda x: (x[0], x[1].name))
    return path, info


def _session_rows(path: Path) -> list[dict]:
    result = path / "results.jsonl"
    return read_jsonl(result) if result.is_file() else []


def _read_pilot_cycle(root: Path, cycle: Path, pilot_rows: list[dict]) -> tuple[list[dict], list[str]]:
    failures = []
    rows = []
    cycle_rel = (cycle.relative_to(root) / "cycle.json").as_posix()
    cycle_path = safe_file(root, cycle_rel)
    try:
        cycle_info = json.loads(cycle_path.read_text()) if cycle_path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        cycle_info = {}
    if (not isinstance(cycle_info, dict) or cycle_info.get("cycle_id") != cycle.name
            or cycle_info.get("complete") is not True):
        failures.append("pilot cycle metadata is missing or inconsistent")
    session_rows = cycle_info.get("sessions", []) if isinstance(cycle_info, dict) else []
    if (not isinstance(session_rows, list) or len(session_rows) != 2
            or {s.get("lang") for s in session_rows if isinstance(s, dict)} != {"en", "zh"}
            or any(not isinstance(s, dict) or s.get("exit_status") != 0 for s in session_rows)):
        failures.append("pilot cycle does not contain exactly two successful language sessions")
    session_ids = set()
    for lang in ("en", "zh"):
        session = cycle / lang
        session_rel = (session.relative_to(root)).as_posix()
        result_path = safe_file(root, f"{session_rel}/results.jsonl")
        meta_path = safe_file(root, f"{session_rel}/session.json")
        records = []
        meta = None
        try:
            records = read_jsonl(result_path) if result_path.is_file() else []
        except (OSError, ValueError, json.JSONDecodeError) as e:
            failures.append(f"{lang}: results cannot be read ({type(e).__name__})")
        if not meta_path.is_file():
            failures.append(f"{lang}: session metadata is missing")
        else:
            try:
                meta = json.loads(meta_path.read_text())
            except (OSError, json.JSONDecodeError):
                failures.append(f"{lang}: session metadata cannot be read")
            if isinstance(meta, dict):
                if (meta.get("exit_status") != 0 or not result_path.is_file()
                        or meta.get("run_id") != cycle.name or meta.get("phase") != "pilot"
                        or meta.get("plan_fingerprint") != cycle_info.get("fingerprint")
                        or meta.get("language") != lang or meta.get("warmup_count") != 3
                        or meta.get("scored_count") != 5):
                    failures.append(f"{lang}: session provenance or completion metadata is invalid")
                if not isinstance(meta.get("session_id"), str) or not meta.get("session_id"):
                    failures.append(f"{lang}: session UUID is missing")
                elif meta["session_id"] in session_ids:
                    failures.append("pilot language sessions share a session UUID")
                else:
                    session_ids.add(meta["session_id"])
                if not isinstance(meta.get("attempt"), int) or isinstance(meta.get("attempt"), bool) or meta["attempt"] < 1:
                    failures.append(f"{lang}: attempt number is invalid")
                if result_path.is_file() and meta.get("results_sha256") != sha256(result_path):
                    failures.append(f"{lang}: pilot results changed after the session completed")
            else:
                failures.append(f"{lang}: session metadata is invalid")
        expected_warm, expected_scored = _pilot_warmup_and_scored(pilot_rows, lang)
        expected_order = [("warmup", r["id"]) for r in expected_warm] + [("scored", r["id"]) for r in expected_scored]
        expected_items = {(phase, item["id"]): item for phase, group in (("warmup", expected_warm), ("scored", expected_scored))
                          for item in group}
        seen = []
        attempt_no = meta.get("attempt") if isinstance(meta, dict) else None
        session_id = meta.get("session_id") if isinstance(meta, dict) else None
        for r in records:
            if not isinstance(r, dict):
                failures.append(f"{lang}: result row is not an object")
                continue
            pair = (r.get("phase"), r.get("id"))
            if not all(isinstance(value, str) for value in pair):
                failures.append(f"{lang}: result phase or ID is malformed")
                continue
            seen.append(pair)
            item = expected_items.get(pair)
            if item is None:
                failures.append(f"{lang}: unexpected row {pair}")
                continue
            if (r.get("source_record_id") != item.get("source_record_id")
                    or r.get("lang") != lang or r.get("run_id") != cycle.name
                    or r.get("session_id") != session_id or r.get("attempt") != attempt_no):
                failures.append(f"{lang}: {pair[1]} result provenance does not match its session")
            try:
                c = score.v2_attempt_class(r, PILOT_PROTOCOL)
            except (KeyError, TypeError, ValueError):
                failures.append(f"{lang}: {pair[1]} result fields are malformed")
                continue
            if pair[0] == "warmup" and c["class"] != "warmup_success":
                failures.append(f"{lang}: warm-up {pair[1]} did not complete ({c['class']})")
            if pair[0] == "scored" and c["class"] != "success":
                failures.append(f"{lang}: pilot {pair[1]} did not complete ({c['class']})")
            if c["class"] in ("warmup_success", "success"):
                duration = r.get("audio_duration_s")
                expected_duration = item.get("duration_s")
                if (not isinstance(duration, (int, float)) or isinstance(duration, bool)
                        or not isinstance(expected_duration, (int, float)) or isinstance(expected_duration, bool)
                        or duration <= 0 or abs(duration - expected_duration) > 0.001):
                    failures.append(f"{lang}: {pair[1]} audio duration differs from the pinned manifest")
                else:
                    stop = r["t_stop"]
                    audio_start = r["t_audio_start"]
                    final_time = r["t_last"]
                    expected_deadline = stop + round((STATIC_PROTOCOL["deadline_base_s"] + duration) * 1e9)
                    expected_content_end = audio_start + round((STATIC_PROTOCOL["pre_silence_s"] + duration) * 1e9)
                    expected_observe_end = max(final_time, stop) + 15_000_000_000
                    if abs(r["deadline"] - expected_deadline) > 1_000_000:
                        failures.append(f"{lang}: {pair[1]} deadline does not match the protocol")
                    if abs(r["t_content_end_est"] - expected_content_end) > 1_000_000:
                        failures.append(f"{lang}: {pair[1]} content-end estimate does not match the protocol")
                    if abs(r["observe_end"] - expected_observe_end) > 1_000_000:
                        failures.append(f"{lang}: {pair[1]} observation window is not max(t_last,t_stop)+15s")
                events = r.get("event_timing")
                if not isinstance(events, list):
                    failures.append(f"{lang}: {pair[1]} event trail is missing")
                    events = []
                event_times = []
                for index, event in enumerate(events):
                    if (not isinstance(event, dict) or not set(event).issubset(EVENT_ALLOWLIST)
                            or event.get("event") not in {"start", "text", "clear", "mark", "focus"}
                            or event.get("seq") != index or not isinstance(event.get("t"), int)
                            or isinstance(event.get("t"), bool)):
                        failures.append(f"{lang}: {pair[1]} event trail is malformed")
                        continue
                    event_times.append(event["t"])
                    if (event.get("event") == "text"
                            and (not isinstance(event.get("text_length"), int)
                                 or isinstance(event.get("text_length"), bool)
                                 or event["text_length"] < 0)):
                        failures.append(f"{lang}: {pair[1]} text event has no safe length")
                    if (event.get("event") == "focus"
                            and not isinstance(event.get("focus"), bool)):
                        failures.append(f"{lang}: {pair[1]} focus event is malformed")
                    if (event.get("event") == "focus" and event.get("t", 0) <= r.get("observe_end", 0)
                            and event.get("focus") is False):
                        failures.append(f"{lang}: {pair[1]} lost focus during the measured session")
                if event_times != sorted(event_times):
                    failures.append(f"{lang}: {pair[1]} event trail is not time ordered")
                valid_events = [e for e in events if isinstance(e, dict) and isinstance(e.get("t"), int)
                                and not isinstance(e.get("t"), bool) and e.get("event") == "text"]
                keydown = r.get("t_keydown")
                stop = r.get("t_stop")
                observe_end = r.get("observe_end")
                if all(isinstance(t, int) and not isinstance(t, bool) for t in (keydown, stop, observe_end)):
                    if sum(keydown <= e["t"] <= observe_end for e in valid_events) != r.get("n_changes"):
                        failures.append(f"{lang}: {pair[1]} text event count differs from n_changes")
                    if sum(e["t"] < stop for e in valid_events if e["t"] >= keydown) != r.get("n_changes_before_stop"):
                        failures.append(f"{lang}: {pair[1]} pre-stop change count is inconsistent")
                    if sum(e["t"] < keydown for e in valid_events) != r.get("n_changes_before_keydown"):
                        failures.append(f"{lang}: {pair[1]} pre-keydown change count is inconsistent")
                    if sum(e["t"] > observe_end for e in valid_events) != r.get("late_changes_after_observe"):
                        failures.append(f"{lang}: {pair[1]} post-observation change count is inconsistent")
            if pair[0] == "scored":
                calibrations = r.get("calibration")
                if not isinstance(calibrations, dict):
                    failures.append(f"{lang}: {pair[1]} settle calibration is missing")
                    calibrations = {}
                text_events = [e for e in r.get("event_timing", [])
                               if isinstance(e, dict) and e.get("event") == "text"
                               and isinstance(e.get("t"), int) and not isinstance(e.get("t"), bool)]
                stop = r.get("t_stop")
                final_time = r.get("t_last")
                end15 = r.get("observe_end")
                for settle in (3, 5, 10):
                    cal = calibrations.get(str(settle))
                    if not isinstance(cal, dict):
                        failures.append(f"{lang}: {pair[1]} has no {settle}s settle replay")
                        continue
                    if cal.get("same_as_15s") is not True:
                        failures.append(f"{lang}: {pair[1]} changed after {settle}s; later mutation at "
                                        f"{cal.get('last_mutation_after_short_ms')} ms after stop")
                    if not isinstance(stop, int) or not isinstance(final_time, int) or not isinstance(end15, int):
                        continue
                    last_before_stop = max([stop] + [e["t"] for e in text_events if e["t"] <= stop])
                    short_end = max(last_before_stop, stop) + settle * 1_000_000_000
                    for event in text_events:
                        if stop < event["t"] <= short_end:
                            short_end = max(event["t"], stop) + settle * 1_000_000_000
                    short_observe_end = cal.get("short_observe_end")
                    if (not isinstance(short_observe_end, int) or isinstance(short_observe_end, bool)
                            or abs(short_observe_end - short_end) > 1_000_000):
                        failures.append(f"{lang}: {pair[1]} {settle}s replay has an incorrect observation boundary")
                    later = [e["t"] for e in text_events if short_end < e["t"] <= end15]
                    expected_late_ms = (later[-1] - stop) / 1e6 if later else None
                    recorded_late_ms = cal.get("last_mutation_after_short_ms")
                    if (recorded_late_ms is None) != (expected_late_ms is None) or (
                            recorded_late_ms is not None and
                            (not isinstance(recorded_late_ms, (int, float)) or isinstance(recorded_late_ms, bool)
                             or abs(recorded_late_ms - expected_late_ms) > 0.001)):
                        failures.append(f"{lang}: {pair[1]} {settle}s replay mutation time is inconsistent")
                    if cal.get("short_text_length") != len(str(r.get("final_text") or "").encode("utf-8")):
                        failures.append(f"{lang}: {pair[1]} {settle}s text differs in length from the 15s output")
                    final_mutation_ms = cal.get("final_last_mutation_ms")
                    if (not isinstance(final_mutation_ms, (int, float)) or isinstance(final_mutation_ms, bool)
                            or abs(final_mutation_ms - (final_time - stop) / 1e6) > 0.001):
                        failures.append(f"{lang}: {pair[1]} {settle}s replay final mutation time is inconsistent")
            rows.append(r)
        if seen != expected_order or len(set(seen)) != len(seen):
            failures.append(f"{lang}: expected exactly 3 warm-ups and 5 pilot IDs")
    return rows, failures


def llmcheck(workdir: Path, *, fixture_build=None, fixture_app=None, fixture_hardware=None) -> int:
    root = private_directory(workdir)
    plan, _, _ = validate_plan(root, fixture_build=fixture_build,
                               fixture_app=fixture_app, fixture_hardware=fixture_hardware)
    lock = workspace_lock(root)
    try:
        found = _latest_complete_pilot(root, plan["fingerprint"])
        if not found:
            print("NOT OK: no complete current pilot cycle")
            return 1
        cycle, info = found
        pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
        try:
            attempts, failures = _read_pilot_cycle(root, cycle, pilot_rows)
        except (TypelessError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            attempts, failures = [], [f"pilot session validation failed ({type(e).__name__})"]
        manifest = [r for r in pilot_rows if r.get("pilot_phase") == "scored"]
        scored = [r for r in attempts if r.get("phase") == "scored"]
        try:
            report = score.score_v2(manifest, scored, protocol={**plan["protocol"],
                                                                 "settle_s": plan["protocol"]["pilot_settle_s"]})
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            failures.append(f"pilot scoring failed ({type(e).__name__})")
            report = {"per_lang": {}}
        language_hints = []
        for lang in ("en", "zh"):
            print(f"\n{lang.upper()} pilot")
            by_id = {r["id"]: r for r in scored if r.get("lang") == lang}
            for item in manifest:
                if item["lang"] != lang:
                    continue
                result = by_id.get(item["id"], {})
                print(f"{item['id']}\n  output: {result.get('final_text', '')}\n  reference: {item.get('reference', '')}")
                text = str(result.get("final_text") or "")
                if lang == "en" and re.search(r"[\u4e00-\u9fff]", text):
                    language_hints.append(f"{item['id']}: English output contains Han characters; manually review")
                if lang == "zh" and text.strip() and not re.search(r"[\u4e00-\u9fff]", text):
                    language_hints.append(f"{item['id']}: Chinese output has no Han characters; manually review")
        print("\nPilot metrics:")
        print(json.dumps(report.get("per_lang", {}), ensure_ascii=False, indent=2))
        if language_hints:
            print("Language review hints (not automatic quality proof):")
            for hint in language_hints:
                print(f"  {hint}")
        validation = {"plan_fingerprint": plan["fingerprint"], "cycle_id": info["cycle_id"],
                      "cycle_path": cycle.name, "results_sha256": {
                          lang: sha256(cycle / lang / "results.jsonl") if (cycle / lang / "results.jsonl").exists() else None
                          for lang in ("en", "zh")}, "pass": not failures, "failures": failures,
                      "language_review_hints": language_hints, "checked_utc": utc_now()}
        val_path = safe_file(root, "v2/pilot-validation.json")
        atomic_write(root, "v2/pilot-validation.json", json_bytes(validation), replace=val_path.exists())
        if failures:
            for failure in failures:
                print(f"FAIL: {failure}")
            print("NOT OK")
            return 1
        print("PASS: current complete bilingual pilot passed automated checks; review all text above before run")
        return 0
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def _all_main_attempts(root: Path, lang: str) -> list[dict]:
    rows = []
    for path in _session_result_paths(root, "v2/main", lang):
        rows.extend(read_jsonl(path))
    return rows


def _valid_product_ids(rows: list[dict], protocol: dict) -> set[str]:
    valid = set()
    for row in rows:
        cls = score.v2_attempt_class(row, protocol)["class"]
        if cls in ("success", "empty", "timeout"):
            if row["id"] in valid:
                raise TypelessError(f"duplicate valid product outcome for {row['id']}")
            valid.add(row["id"])
    return valid


def run_main(workdir: Path, *, resume: bool, confirm_pilot: bool,
             fixture_build=None, fixture_app=None, fixture_hardware=None, fixture_session=None) -> int:
    root = private_directory(workdir)
    plan, driver, sink = validate_plan(root, fixture_build=fixture_build,
                                       fixture_app=fixture_app, fixture_hardware=fixture_hardware)
    if not confirm_pilot:
        raise TypelessError("full run requires --confirm-pilot after manual review of a current PASS")
    validation_path = safe_file(root, "v2/pilot-validation.json", required=True)
    validation = json.loads(validation_path.read_text())
    if not validation.get("pass") or validation.get("plan_fingerprint") != plan["fingerprint"]:
        raise TypelessError("full run is blocked: no matching complete PASS from llmcheck")
    latest = _latest_complete_pilot(root, plan["fingerprint"])
    if not latest or latest[0].name != validation.get("cycle_id"):
        raise TypelessError("a newer complete pilot exists; rerun llmcheck before the full run")
    latest_any = _latest_pilot_cycle(root)
    if not latest_any or latest_any[0].name != validation.get("cycle_id"):
        raise TypelessError("a newer incomplete pilot exists; complete and validate a fresh bilingual pilot")
    for lang in ("en", "zh"):
        result_path = safe_file(root, f"v2/pilot/{validation['cycle_id']}/{lang}/results.jsonl", required=True)
        if sha256(result_path) != validation.get("results_sha256", {}).get(lang):
            raise TypelessError(f"{lang} pilot results changed after llmcheck; rerun pilot validation")
    has_session = bool(_child_directories(root, "v2/main"))
    if has_session and not resume:
        raise TypelessError("results already exist; use --resume after manually resetting Typeless")
    if resume and not has_session:
        raise TypelessError("--resume requested but no previous run exists")
    lock = workspace_lock(root)
    try:
        official = read_jsonl(root / "v2/samples.jsonl")
        pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
        ensure_dir(root, "v2/main")
        parent_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + str(uuid.uuid4())
        parent = root / f"v2/main/{parent_id}"
        parent.mkdir(mode=0o700, parents=True, exist_ok=False)
        for lang in ("en", "zh"):
            all_rows = _all_main_attempts(root, lang)
            completed = _valid_product_ids(all_rows, plan["protocol"])
            scored = [r for r in official if r["lang"] == lang and r["id"] not in completed]
            if not scored:
                print(f"{lang}: all official sample outcomes already recorded")
                continue
            warmups, _ = _pilot_warmup_and_scored(pilot_rows, lang)
            attempt_no = _attempt_count(root, "v2/main", lang) + 1
            code, _, rows = execute_session(root, plan, driver, sink, category="main", session_parent=parent,
                                        lang=lang, scored_rows=scored, warmup_rows=warmups,
                                        settle_s=3, deadline_base_s=60,
                                        operator_confirm=True, attempt_no=attempt_no,
                                        fixture_session=fixture_session)
            if code != 0:
                return code
        return 0
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def _safe_attempt_for_pack(row: dict, item: dict, protocol: dict) -> dict:
    classification = score.v2_attempt_class(row, protocol)
    safe = {"id": item["id"], "source_record_id": item["source_record_id"],
            "lang": item["lang"], "phase": "scored", "class": classification["class"],
            "invalid_reasons": classification["reasons"], "timing_ms": score.v2_timing(row)}
    status = row.get("status")
    safe["status"] = status if isinstance(status, str) and status in {"complete", "empty", "timeout", "interrupted"} else "invalid"
    for field in ("run_id", "session_id"):
        value = row.get(field)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
            safe[field] = value
    attempt = row.get("attempt")
    if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 0:
        safe["attempt"] = attempt
    for field in ("t_keydown", "t_clear", "t_audio_start", "t_audio_end", "t_content_end_est", "t_stop",
                  "t_end_keydown", "t_first", "t_last", "observe_end", "deadline"):
        value = row.get(field)
        if value is None and field in ("t_end_keydown", "t_first", "t_last"):
            safe[field] = None
        elif isinstance(value, int) and not isinstance(value, bool):
            safe[field] = value
    for field in ("n_changes", "n_changes_before_stop", "n_changes_before_keydown", "late_changes_prev",
                  "late_changes_after_observe"):
        value = row.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            safe[field] = value
    for field in ("audio_duration_s", "padded_duration_s"):
        value = row.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
            safe[field] = value
    for field in ("early_output", "pre_content_end_output", "focus_lost", "route_lost", "late_write",
                  "late_mutation", "changes_before_keydown", "settled", "operator_abort", "driver_fault", "dry_run",
                  "low_power_mode"):
        value = row.get(field)
        if isinstance(value, bool):
            safe[field] = value
    if isinstance(row.get("thermal_state"), str) and row["thermal_state"] in {"nominal", "fair", "serious", "critical", "unknown"}:
        safe["thermal_state"] = row["thermal_state"]
    if (isinstance(row.get("interference_type"), str)
            and row["interference_type"] in {"focus_lost", "late_write", "audio_route_lost", "user_interrupt"}):
        safe["interference_type"] = row["interference_type"]
    if classification["class"] in ("success", "empty", "timeout") and isinstance(row.get("final_text"), str):
        safe["final_text"] = row["final_text"]

    events = []
    if isinstance(row.get("event_timing"), list):
        for event in row["event_timing"]:
            if (not isinstance(event, dict) or not isinstance(event.get("event"), str)
                    or event["event"] not in {"start", "text", "clear", "mark", "focus"}):
                continue
            timestamp, sequence = event.get("t"), event.get("seq")
            if (not isinstance(timestamp, int) or isinstance(timestamp, bool)
                    or not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0):
                continue
            cleaned = {"event": event["event"], "t": timestamp, "seq": sequence}
            length = event.get("text_length")
            if length is None or (isinstance(length, int) and not isinstance(length, bool) and length >= 0):
                cleaned["text_length"] = length
            focus = event.get("focus")
            if focus is None or isinstance(focus, bool):
                cleaned["focus"] = focus
            events.append(cleaned)
    if events:
        safe["event_timing"] = events

    calibration = row.get("calibration")
    if isinstance(calibration, dict):
        clean_calibration = {}
        for settle in ("3", "5", "10"):
            value = calibration.get(settle)
            if not isinstance(value, dict):
                continue
            clean = {}
            if isinstance(value.get("same_as_15s"), bool):
                clean["same_as_15s"] = value["same_as_15s"]
            text_length = value.get("short_text_length")
            if isinstance(text_length, int) and not isinstance(text_length, bool) and text_length >= 0:
                clean["short_text_length"] = text_length
            boundary = value.get("short_observe_end")
            if isinstance(boundary, int) and not isinstance(boundary, bool):
                clean["short_observe_end"] = boundary
            for field in ("last_mutation_after_short_ms", "final_last_mutation_ms"):
                number = value.get(field)
                if number is None and field == "last_mutation_after_short_ms":
                    clean[field] = None
                elif isinstance(number, (int, float)) and not isinstance(number, bool) and math.isfinite(number):
                    clean[field] = number
            if clean:
                clean_calibration[settle] = clean
        if clean_calibration:
            safe["calibration"] = clean_calibration
    return safe


def _export_report(plan: dict, manifest: list[dict], rows: list[dict]) -> dict:
    return score.score_v2(manifest, [r for r in rows if r.get("phase") == "scored"],
                          protocol=plan["protocol"])


def pack(workdir: Path, *, fixture_build=None, fixture_app=None, fixture_hardware=None) -> Path:
    root = private_directory(workdir)
    plan, _, _ = validate_plan(root, fixture_build=fixture_build,
                               fixture_app=fixture_app, fixture_hardware=fixture_hardware)
    lock = workspace_lock(root)
    try:
        manifest = read_jsonl(root / "v2/samples.jsonl")
        rows_by_lang = {lang: _all_main_attempts(root, lang) for lang in ("en", "zh")}
        all_rows = rows_by_lang["en"] + rows_by_lang["zh"]
        report = _export_report(plan, manifest, all_rows)
        effective = {}
        for row in all_rows:
            if row.get("phase") != "scored":
                continue
            classification = score.v2_attempt_class(row, plan["protocol"])
            if classification["class"] in ("success", "empty", "timeout"):
                if row["id"] in effective:
                    raise TypelessError(f"duplicate valid product outcome for {row['id']}")
                effective[row["id"]] = row
        expected = {r["id"] for r in manifest}
        if set(effective) != expected:
            missing = sorted(expected - set(effective))
            raise TypelessError(f"run is incomplete or has invalid IDs awaiting resume ({len(missing)} missing)")
        out = root / "v2/other-apps-part6-results.zip"
        if out.exists() or out.is_symlink():
            raise TypelessError(f"refusing to overwrite existing result zip: {out}")
        manifest_by_id = {r["id"]: r for r in manifest}
        result_rows = []
        for item in manifest:
            chosen = effective[item["id"]]
            history = [r for r in all_rows if r.get("phase") == "scored" and r["id"] == item["id"]]
            result_rows.append({"id": item["id"], "source_record_id": item["source_record_id"],
                                "lang": item["lang"], "outcome": _safe_attempt_for_pack(chosen, item, plan["protocol"]),
                                "invalid_attempts": [_safe_attempt_for_pack(r, item, plan["protocol"]) for r in history
                                                     if score.v2_attempt_class(r, plan["protocol"])["class"] == "invalid"]})
        hardware = {k: plan["hardware"].get(k) for k in ("hardware_model", "chip", "memory_bytes", "macos", "macos_build")}
        payload = {
            "about.json": {"schema_version": SCHEMA_VERSION, "protocol": plan["protocol"],
                           "dataset": plan["dataset"], "sample_sha256": plan["sample_sha256"],
                           "metadata_sha256": plan["metadata_sha256"], "audio_hashes": plan["audio_hashes"],
                           "runner_hashes": plan["source_hashes"], "driver_sha256": plan["driver_sha256"],
                           "sink_sha256": plan["sink_sha256"], "typeless": plan["typeless"],
                           "hardware": hardware, "config": plan["config"],
                           "declarations": plan["declarations"]},
            "results.json": {"rows": result_rows, "report": report},
        }
        tmp_name = f".other-apps-part6-{uuid.uuid4()}.tmp"
        tmp = root / "v2" / tmp_name
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with ZipFile(tmp, "w", compression=ZIP_DEFLATED) as z:
                for name, obj in payload.items():
                    z.writestr(name, json_bytes(obj))
            os.chmod(tmp, 0o600)
            os.link(tmp, out)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
        with ZipFile(out) as z:
            print("Archive contents:")
            for name in z.namelist():
                print(f"  {name}")
        print(f"Coverage: {len(effective)}/150 ({sum(1 for r in effective.values() if r['lang'] == 'en')}/67 en, "
              f"{sum(1 for r in effective.values() if r['lang'] == 'zh')}/83 zh)")
        print(f"Review every output and the zip before sharing: {out}")
        return out
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "smoke", "pilot", "llmcheck", "run", "pack"))
    parser.add_argument("workdir", type=Path)
    parser.add_argument("--key", choices=sorted(ALLOWED_KEYS))
    parser.add_argument("--trigger", choices=sorted(ALLOWED_TRIGGERS))
    parser.add_argument("--playback-device")
    parser.add_argument("--expected-input-device")
    parser.add_argument("--lang", choices=("en", "zh"))
    parser.add_argument("--confirm-pilot", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--account-plan", default="unknown", choices=("pro", "free", "unknown", "other"))
    parser.add_argument("--languages", default="unknown", choices=("en_zh", "en", "zh", "unknown", "other"))
    parser.add_argument("--typeless-input", default="unknown", choices=("system_default", "blackhole", "other", "unknown"))
    parser.add_argument("--personal-dictionary", default="unknown", choices=("on", "off", "unknown"))
    parser.add_argument("--writing-style", default="unknown", choices=("on", "off", "unknown"))
    parser.add_argument("--network-type", default="unknown", choices=("wifi", "ethernet", "other", "unknown"))
    parser.add_argument("--vpn", default="unknown", choices=("on", "off", "unknown"))
    parser.add_argument("--region", default="unknown", choices=("domestic", "overseas", "unknown", "other"))
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    os.umask(0o077)
    try:
        if args.action == "prepare":
            prepare(args.workdir, args.key, args.trigger, declared_settings(args),
                    playback_device=args.playback_device,
                    expected_input_device=args.expected_input_device)
            return 0
        if args.action == "smoke":
            if not args.lang:
                raise TypelessError("smoke requires --lang en or --lang zh")
            return smoke(args.workdir, args.lang)
        if args.action == "pilot":
            return pilot(args.workdir)
        if args.action == "llmcheck":
            return llmcheck(args.workdir)
        if args.action == "run":
            return run_main(args.workdir, resume=args.resume, confirm_pilot=args.confirm_pilot)
        if args.action == "pack":
            pack(args.workdir)
            return 0
    except (TypelessError, OSError, ValueError, KeyError, json.JSONDecodeError) as e:
        print(f"typeless: {e}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
