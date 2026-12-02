#!/usr/bin/env python3
"""Isolated Typeless Part 6 runner. No Voxt settings, history, or log access."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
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
PROTOCOL_VERSION = "typeless-v2.2"
SCHEMA_VERSION = 5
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
    "pilot_sha256", "typeless", "hardware", "config", "declarations", "fingerprint",
}
def typeless_swift_sources() -> tuple[Path, ...]:
    source_list = E1 / "typeless-swift-sources.txt"
    entries = []
    for line in source_list.read_text().splitlines():
        if line.strip():
            target, relative = line.split(maxsplit=1)
            if target not in {"both", "driver", "sink"} or Path(relative).is_absolute() or ".." in Path(relative).parts:
                raise ValueError("Typeless Swift source list is malformed")
            entries.append(E1 / relative)
    if len(entries) != len(set(entries)):
        raise ValueError("Typeless Swift source list contains duplicates")
    return tuple(entries)


SOURCE_FILES = (
    E1 / "hardware/typeless.py", E1 / "aasr_sample.py", E1 / "score.py", E1 / "hanzi.py",
    E1 / "build.sh", E1 / "package_typeless.py", E1 / "typeless-swift-sources.txt",
) + typeless_swift_sources()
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


@contextmanager
def locked_workspace(root: Path):
    fd = workspace_lock(root)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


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
    if selected_playback != DEFAULT_PLAYBACK_DEVICE:
        raise TypelessError("Typeless benchmark playback is fixed to BlackHole 2ch")
    config = {"playback_device": selected_playback, "expected_input_device": selected_input,
              "key": selected_key, "trigger": selected_trigger,
              "presses": 1 if selected_trigger == "toggle" else None,
              "press_ms": 40 if selected_trigger == "toggle" else None}
    if old is not None and config != {k: old_config.get(k) for k in config}:
        raise TypelessError("shortcut or audio device configuration differs from plan.json; use a new work directory")
    return config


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
                                  "config", "declarations")}


def calculate_plan_fingerprint(plan: dict) -> str:
    return digest_bytes(json.dumps(plan_fingerprint_fields(plan), sort_keys=True,
                                   ensure_ascii=False, separators=(",", ":")).encode())


def _discard_interrupted_prepare(v2: Path) -> None:
    allowed = {"samples.jsonl", "pilot-source.jsonl", "pilot-samples.jsonl"}
    entries = [entry for entry in v2.iterdir() if entry.name != ".lock"]
    unexpected = [entry.name for entry in entries if entry.name not in allowed]
    if unexpected:
        raise TypelessError("prepare artifacts are incomplete beside existing session data; use a new work directory")
    for entry in entries:
        path = safe_file(v2.parent, f"v2/{entry.name}")
        if path.exists():
            path.unlink()


def _prepare(workdir: Path, key: str | None, trigger: str | None, declarations: dict,
             *, playback_device=None, expected_input_device=None) -> dict:
    root = private_directory(workdir, create=True)
    v2 = ensure_dir(root, "v2")
    existing_path = safe_file(root, "v2/plan.json")
    existing = json.loads(existing_path.read_text()) if existing_path.exists() else None
    config = validate_user_config(key, trigger, existing, playback_device, expected_input_device)
    if existing is not None:
        for name, value in declarations.items():
            if value != "unknown" and value != existing["declarations"].get(name):
                raise TypelessError(f"declared setting {name} differs from plan.json; use a new work directory")
        plan, driver, _sink = validate_plan(root)
        preflight(driver, config)
        _print_pilot_coverage(read_jsonl(root / "v2/pilot-samples.jsonl"))
        print(f"plan OK: {plan['dataset']['languages']['en']} en / {plan['dataset']['languages']['zh']} zh")
        print(f"workspace: {root / 'v2'}")
        return plan

    _discard_interrupted_prepare(v2)
    app = app_identity()
    driver, sink = build_typeless()
    driver_hash, sink_hash = sha256(driver), sha256(sink)
    preflight(driver, config)
    audio_dir = ensure_dir(root, "audio")
    data_dir = ensure_dir(root, "audio/data")
    if not SAMPLE.is_file():
        raise TypelessError(f"fixed sample manifest is missing: {SAMPLE}")
    metadata_bytes = aasr_sample._read_official("data/benchmark.jsonl", aasr_sample.MAX_REMOTE_BYTES)
    checksums_bytes = aasr_sample._read_official("metadata/sha256sums.txt", aasr_sample.MAX_REMOTE_BYTES)
    official_manifest = v2 / "samples.jsonl"
    official_rows = aasr_sample.fetch_v2(SAMPLE, data_dir, official_manifest,
                                          metadata_bytes=metadata_bytes, checksums_bytes=checksums_bytes)
    if len(official_rows) != 150:
        raise TypelessError(f"fixed sample must have 150 rows, got {len(official_rows)}")
    sample_langs = {lang: sum(row["lang"] == lang for row in official_rows) for lang in OFFICIAL_COUNT}
    if sample_langs != OFFICIAL_COUNT:
        raise TypelessError(f"fixed sample language counts changed: {sample_langs}")

    pilot_samples = select_pilot_rows(audio_dir, read_jsonl(SAMPLE))
    pilot_source = [{key: row[key] for key in aasr_sample.SAMPLE_FIELDS} for row in pilot_samples]
    write_jsonl(v2, "pilot-source.jsonl", pilot_source)
    pilot_manifest = v2 / "pilot-samples.jsonl"
    pilot_rows = aasr_sample.fetch_v2(v2 / "pilot-source.jsonl", data_dir, pilot_manifest,
                                      metadata_bytes=metadata_bytes, checksums_bytes=checksums_bytes)
    for row, selected in zip(pilot_rows, pilot_samples):
        row["pilot_phase"] = selected["pilot_phase"]
    write_jsonl(v2, "pilot-samples.jsonl", pilot_rows, replace=True)

    audio_hashes = {row["id"]: row["sha256"] for row in official_rows + pilot_rows}
    plan = {
        "schema_version": SCHEMA_VERSION, "protocol": dict(STATIC_PROTOCOL),
        "dataset": {"name": aasr_sample.DATASET, "revision": aasr_sample.REVISION,
                    "sample_count": 150, "languages": sample_langs,
                    "checksum_origin": "pinned dataset metadata; not an independent signature"},
        "source_hashes": source_fingerprint(), "driver_sha256": driver_hash, "sink_sha256": sink_hash,
        "sample_sha256": sha256(SAMPLE), "manifest_sha256": sha256(official_manifest),
        "metadata_sha256": sha256(audio_dir / "data/benchmark.jsonl"),
        "checksums_sha256": sha256(audio_dir / "metadata/sha256sums.txt"),
        "audio_hashes": audio_hashes, "pilot_sha256": sha256(pilot_manifest),
        "typeless": app, "hardware": hardware_fingerprint(),
        "config": config,
        "declarations": declarations,
    }
    plan["fingerprint"] = calculate_plan_fingerprint(plan)
    atomic_write(root, "v2/plan.json", json_bytes(plan))
    print(f"plan OK: {sample_langs['en']} en / {sample_langs['zh']} zh; 16 deterministic pilot clips")
    _print_pilot_coverage(pilot_rows)
    print(f"workspace: {root / 'v2'}")
    return plan


def prepare(workdir: Path, key: str | None, trigger: str | None, declarations: dict,
            *, playback_device=None, expected_input_device=None) -> dict:
    root = private_directory(workdir, create=True)
    ensure_dir(root, "v2")
    with locked_workspace(root):
        return _prepare(root, key, trigger, declarations,
                        playback_device=playback_device,
                        expected_input_device=expected_input_device)


def validate_plan(root: Path) -> tuple[dict, Path, Path]:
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
    app = app_identity()
    if app != plan["typeless"]:
        raise TypelessError("Typeless version/build/executable changed; use a new work directory")
    driver = BUILD / "e1-driver"
    sink = BUILD / "E1Sink.app/Contents/MacOS/e1-sink"
    if driver.is_symlink() or sink.is_symlink() or not driver.is_file() or not sink.is_file():
        raise TypelessError("clean Typeless build is missing; run prepare in a new work directory")
    driver_hash, sink_hash = sha256(driver), sha256(sink)
    if driver_hash != plan["driver_sha256"] or sink_hash != plan["sink_sha256"]:
        raise TypelessError("driver or Sink binary changed since prepare; use a new work directory")
    hardware = hardware_fingerprint()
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
    answer = input("Confirm previous Driver/Sink processes have stopped and Typeless is idle; "
                   "after a failed or interrupted session, confirm you manually reset it. Type READY: ")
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


def _discard_reason(exit_code) -> str:
    if exit_code is None:
        return "interrupted"
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return {1: "startup_failure", 2: "driver_fault", 3: "interference",
                130: "interrupted"}.get(exit_code, "interrupted" if exit_code < 0 else "unknown_exit")
    return "unknown_exit"


def _session_disposition(metadata, load_accepted, protocol: dict) -> tuple[str, str | None, list, list, str | None]:
    """Discard abnormal sessions before reading partial results; validate accepted rows fully."""
    if metadata is None:
        return "discarded", "startup_failure", [], [], None
    exit_code = metadata.get("exit_status")
    finished = (isinstance(metadata.get("finished_utc"), str) and bool(metadata["finished_utc"])
                and isinstance(exit_code, int) and not isinstance(exit_code, bool))
    if not finished:
        return "discarded", _discard_reason(exit_code), [], [], None
    if exit_code not in (0, 4):
        return "discarded", _discard_reason(exit_code), [], [], None
    if not isinstance(metadata.get("results_sha256"), str):
        raise TypelessError("completed session receipt has no results hash")

    manifest, rows, results_hash = load_accepted()
    if not manifest or len(rows) > len(manifest):
        raise TypelessError("accepted session has an impossible result sequence")
    classifications = [score.v2_attempt_class(row, protocol) for row in rows]

    def prefix_is_valid(stop: int) -> bool:
        for index in range(stop):
            expected = "warmup_success" if manifest[index]["phase"] == "warmup" else "success"
            if classifications[index]["class"] != expected:
                return False
        return True

    if exit_code == 0:
        if len(rows) != len(manifest) or not prefix_is_valid(len(rows)):
            raise TypelessError("normally completed session has an incomplete or invalid result sequence")
        return "accepted", None, manifest, rows, results_hash

    if not rows:
        raise TypelessError("exit-4 session has no terminal product failure")
    terminal_index = len(rows) - 1
    terminal = rows[-1]
    terminal_class = classifications[-1]["class"]
    if not prefix_is_valid(terminal_index):
        raise TypelessError("exit-4 session has an invalid measured prefix")
    if manifest[terminal_index]["phase"] == "warmup":
        if (terminal["status"] not in ("empty", "timeout") or terminal_class != "warmup_failure"
                or classifications[-1]["reasons"] != ["warmup_noncompletion"]
                or any(row["phase"] != "warmup" for row in manifest[:len(rows)])):
            raise TypelessError("exit-4 warm-up failure has an invalid result sequence")
        return "discarded", "warmup_failure", [], [], None
    if terminal_class not in ("empty", "timeout") or terminal["status"] != terminal_class:
        raise TypelessError("exit-4 session does not end in one valid scored empty/timeout outcome")
    return "accepted", None, manifest, rows, results_hash


def _load_sessions(root: Path, relative: str, fingerprint: str, *, run_id: str | None = None,
                   lang: str | None = None, protocol: dict | None = None) -> list[dict]:
    """Load accepted outcomes and count discarded sessions without reading their partial rows."""
    phase = Path(relative).name
    if protocol is None:
        protocol = PILOT_PROTOCOL if phase == "pilot" else STATIC_PROTOCOL
    sessions, session_ids = [], set()
    for parent in _child_directories(root, relative):
        if run_id is not None and parent.name != run_id:
            continue
        for session in sorted(parent.iterdir()):
            if session.is_symlink() or not session.is_dir() or session.name not in ("en", "zh"):
                raise TypelessError(f"unexpected entry in session run: {session}")
            session_lang = session.name
            if lang is not None and session_lang != lang:
                continue
            _require_private_directory(session)
            for entry in session.iterdir():
                if entry.is_symlink() or not entry.is_file():
                    raise TypelessError(f"unsafe entry in session directory: {entry}")
                info = entry.stat()
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                    raise TypelessError(f"{entry} must be owned by this user and mode 0600")

            base = f"{relative}/{parent.name}/{session_lang}"
            metadata_path = safe_file(root, f"{base}/session.json")
            result_path = safe_file(root, f"{base}/results.jsonl")
            manifest_path = safe_file(root, f"{base}/manifest.jsonl")
            metadata = None
            if metadata_path.is_file():
                try:
                    metadata = json.loads(metadata_path.read_text())
                    session_id = str(uuid.UUID(metadata.get("session_id", "")))
                except (OSError, ValueError, TypeError, AttributeError) as error:
                    raise TypelessError(f"session receipt is malformed: {metadata_path}") from error
                attempt = metadata.get("attempt") if isinstance(metadata, dict) else None
                if (not isinstance(metadata, dict) or metadata.get("plan_fingerprint") != fingerprint
                        or metadata.get("run_id") != parent.name or metadata.get("phase") != phase
                        or metadata.get("language") != session_lang or metadata.get("session_id") != session_id
                        or not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1):
                    raise TypelessError(f"session identity differs from the current plan: {session}")
                if session_id in session_ids:
                    raise TypelessError(f"session UUID is repeated in {relative}: {session_id}")
                session_ids.add(session_id)

            def load_accepted():
                if not manifest_path.is_file() or metadata.get("manifest_sha256") != sha256(manifest_path):
                    raise TypelessError(f"accepted session manifest changed or is missing: {manifest_path}")
                manifest = read_jsonl(manifest_path)
                if any(not isinstance(row, dict) for row in manifest):
                    raise TypelessError(f"accepted session manifest is malformed: {manifest_path}")
                warmups = sum(row.get("phase") == "warmup" for row in manifest)
                scored = sum(row.get("phase") == "scored" for row in manifest)
                phases = [row.get("phase") for row in manifest]
                if (metadata.get("warmup_count") != warmups or metadata.get("scored_count") != scored
                        or any(row.get("lang") != session_lang
                               or not isinstance(row.get("id"), str)
                               or row.get("phase") not in ("warmup", "scored")
                               or not isinstance(row.get("source_record_id"), str) for row in manifest)
                        or len({row["id"] for row in manifest}) != len(manifest)
                        or phases != sorted(phases, key=lambda item: item != "warmup")):
                    raise TypelessError(f"accepted session manifest differs from its start receipt: {manifest_path}")
                if not result_path.is_file():
                    raise TypelessError(f"accepted session results are missing: {result_path}")
                results_hash = sha256(result_path)
                if metadata.get("results_sha256") != results_hash:
                    raise TypelessError(f"accepted session results changed: {result_path}")
                rows = read_jsonl(result_path)
                if any(not isinstance(row, dict) for row in rows) or len(rows) > len(manifest):
                    raise TypelessError(f"accepted session result sequence is malformed: {result_path}")
                for row, expected in zip(rows, manifest):
                    if (row.get("session_id") != session_id or row.get("run_id") != parent.name
                            or row.get("attempt") != attempt or row.get("lang") != session_lang
                            or row.get("id") != expected.get("id") or row.get("phase") != expected.get("phase")
                            or row.get("source_record_id") != expected.get("source_record_id")):
                        raise TypelessError(f"accepted result provenance differs from its manifest: {result_path}")
                if phase in ("main", "pilot"):
                    pilot_rows = read_jsonl(safe_file(root, "v2/pilot-samples.jsonl", required=True))
                    warmups, _ = _pilot_warmup_and_scored(pilot_rows, session_lang)
                    if phase == "pilot":
                        scored_rows = [row for row in pilot_rows
                                       if row.get("lang") == session_lang and row.get("pilot_phase") == "scored"]
                    else:
                        official = read_jsonl(safe_file(root, "v2/samples.jsonl", required=True))
                        ids = [row["id"] for row in manifest if row["phase"] == "scored"]
                        official_by_id = {row["id"]: row for row in official if row.get("lang") == session_lang}
                        if (not ids or len(ids) != len(set(ids))
                                or any(ident not in official_by_id for ident in ids)):
                            raise TypelessError(f"accepted session manifest has unexpected sample IDs: {manifest_path}")
                        chosen = set(ids)
                        scored_rows = [row for row in official
                                       if row.get("lang") == session_lang and row.get("id") in chosen]
                        if [row["id"] for row in scored_rows] != ids:
                            raise TypelessError(f"accepted session manifest is outside fixed sample order: {manifest_path}")
                    expected, _ = phase_manifest(scored_rows, warmups, root, session)
                    if manifest != expected:
                        raise TypelessError(f"accepted session manifest differs from the fixed plan: {manifest_path}")
                return manifest, rows, results_hash

            disposition, reason, manifest, rows, results_hash = _session_disposition(
                metadata, load_accepted, protocol)
            sessions.append({"run_id": parent.name, "lang": session_lang, "path": session,
                             "metadata": metadata or {}, "manifest": manifest, "rows": rows,
                             "result_path": result_path, "results_sha256": results_hash,
                             "disposition": disposition, "discard_reason": reason})
    return sessions


def sink_command(executable: Path, sock_path: Path, log_path: Path, *, no_activate=False) -> list[str]:
    command = [str(executable), "--strict", "--socket", str(sock_path), "--log", str(log_path)]
    if no_activate:
        command.append("--no-activate")
    return command


def _sink_process_cleanup(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)


def wait_sink(sock_path: Path, proc: subprocess.Popen, driver_log: Path,
              sink_log: Path, timeout=5) -> None:
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        code = proc.poll()
        if code is not None:
            raise TypelessError(f"E1 Sink exited during startup ({code}); driver log {driver_log}; Sink log {sink_log}")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(str(sock_path))
                client.sendall(b"ping\n")
                reply = client.makefile("rb").readline(4097).decode().strip()
            if reply != f"ok {proc.pid}":
                raise TypelessError("E1 Sink handshake PID did not match this child; refusing the socket endpoint")
            return
        except TypelessError:
            raise
        except (OSError, UnicodeError) as e:
            last = e
            time.sleep(0.05)
    code = proc.poll()
    if code is not None:
        raise TypelessError(f"E1 Sink exited during startup ({code}); driver log {driver_log}; Sink log {sink_log}")
    raise TypelessError(f"E1 Sink IPC did not become ready ({last}); driver log {driver_log}; Sink log {sink_log}")


def quit_sink(sock_path: Path, proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(str(sock_path))
                stream = client.makefile("rb")
                client.sendall(b"ping\n")
                if stream.readline(4097).decode().strip() == f"ok {proc.pid}":
                    client.sendall(b"quit\n")
                    stream.readline(4097)
        except (OSError, UnicodeError):
            pass
    _sink_process_cleanup(proc)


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
                attempt_no: int = 1, pilot_validation_sha256: str | None = None) -> tuple[int, Path, list[dict]]:
    if operator_confirm:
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
                    "manifest_sha256": sha256(root / f"v2/{category}/{session_parent.name}/{lang}/manifest.jsonl"),
                    "warmup_count": warmup_count, "scored_count": len(scored_rows)}
    if pilot_validation_sha256 is not None:
        session_meta["pilot_validation_sha256"] = pilot_validation_sha256
    atomic_write(root, f"v2/{category}/{session_parent.name}/{lang}/session.json", json_bytes(session_meta))
    with (root / driver_log_rel).open("xb") as driver_log, (root / sink_log_rel).open("xb") as sink_log:
        os.chmod(root / driver_log_rel, 0o600)
        os.chmod(root / sink_log_rel, 0o600)
        socket_dir = Path(tempfile.mkdtemp(prefix="e1-", dir="/tmp"))
        os.chmod(socket_dir, 0o700)
        sock_path = socket_dir / "s"
        if len(os.fsencode(sock_path)) >= 104:
            socket_dir.rmdir()
            raise TypelessError("private E1 Sink socket path exceeds macOS's sockaddr_un limit")
        sink_cmd = sink_command(sink_exe, sock_path, root / sink_log_rel)
        old_umask = os.umask(0o077)
        sink_proc = driver_proc = None
        socket_identity = None
        try:
            sink_proc = subprocess.Popen(sink_cmd, stdin=subprocess.DEVNULL, stdout=sink_log,
                                         stderr=sink_log, close_fds=True)
            wait_sink(sock_path, sink_proc, root / driver_log_rel, root / sink_log_rel)
            socket_stat = sock_path.lstat()
            socket_identity = (socket_stat.st_dev, socket_stat.st_ino)
            command = [str(driver), "run", "--strict", "--manifest", str(root / f"v2/{category}/{session_parent.name}/{lang}/manifest.jsonl"),
                       "--out", str(root / result_rel), "--sink-socket", str(sock_path),
                       "--sink-log", str(root / sink_log_rel), "--sink-pid", str(sink_proc.pid),
                       "--key", plan["config"]["key"], "--trigger", plan["config"]["trigger"],
                       "--playback-device", plan["config"]["playback_device"],
                       "--expected-input-device", plan["config"]["expected_input_device"],
                       "--presses", str(plan["config"]["presses"] or 1),
                       "--press-ms", str(plan["config"]["press_ms"] or 40),
                       "--press-gap-ms", "80",
                       "--settle-s", str(settle_s), "--deadline-base-s", str(deadline_base_s),
                       "--session-id", session_uuid, "--run-id", session_parent.name,
                       "--attempt", str(attempt_no), "--warmup-count", str(warmup_count),
                       "--workspace-root", str(root)]
            driver_proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=driver_log,
                                           stderr=driver_log, close_fds=True)
            def on_sigterm(_signum, _frame):
                raise KeyboardInterrupt
            old_sigterm = signal.signal(signal.SIGTERM, on_sigterm)
            try:
                code = driver_proc.wait()
            except KeyboardInterrupt:
                if driver_proc.poll() is None:
                    driver_proc.send_signal(signal.SIGTERM)
                try:
                    code = driver_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    driver_proc.terminate()
                    try:
                        code = driver_proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        driver_proc.kill()
                        code = driver_proc.wait(timeout=2)
                    print("driver did not stop after interrupt; terminated the owned process; manually reset Typeless")
            finally:
                signal.signal(signal.SIGTERM, old_sigterm)
        finally:
            if driver_proc is not None and driver_proc.poll() is None:
                driver_proc.send_signal(signal.SIGTERM)
                try:
                    driver_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    driver_proc.terminate()
                    try:
                        driver_proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        driver_proc.kill()
                        driver_proc.wait(timeout=2)
                    print("driver cleanup required terminating the owned process; manually reset Typeless")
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


def smoke(workdir: Path, lang: str) -> int:
    if lang not in ("en", "zh"):
        raise TypelessError("--lang must be en or zh")
    root = private_directory(workdir)
    with locked_workspace(root):
        plan, driver, sink = validate_plan(root)
        ensure_dir(root, "v2/smoke")
        pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
        _, scored = _pilot_warmup_and_scored(pilot_rows, lang)
        row = min(scored, key=lambda item: (item["duration_s"], item["source_record_id"]))
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + str(uuid.uuid4())
        parent = root / f"v2/smoke/{run_id}"
        parent.mkdir(mode=0o700, parents=True, exist_ok=False)
        code, _, rows = execute_session(root, plan, driver, sink, category="smoke", session_parent=parent,
                                        lang=lang, scored_rows=[row], warmup_rows=[], settle_s=3,
                                        deadline_base_s=15, smoke=True, operator_confirm=True,
                                        attempt_no=1)
        result = rows[0] if len(rows) == 1 and isinstance(rows[0], dict) else {}
        protocol = {**plan["protocol"], "settle_s": 3, "deadline_base_s": 15}
        classification = score.v2_attempt_class(result, protocol)
        duration = result.get("audio_duration_s")
        duration_matches = (isinstance(duration, (int, float)) and not isinstance(duration, bool)
                            and math.isfinite(duration) and abs(duration - row["duration_s"]) <= 0.001)
        passed = (code == 0 and len(rows) == 1 and result.get("id") == row["id"]
                  and result.get("lang") == lang and result.get("phase") == "scored"
                  and duration_matches and classification["class"] == "success")
        timing = score.v2_timing(result, classification)
        print(f"Outcome: {classification['class']}; status={result.get('status')}; "
              f"focus_lost={result.get('focus_lost')}; route_lost={result.get('route_lost')}; "
              f"late_write={result.get('late_write')}; late_mutation={result.get('late_mutation')}; "
              f"audio={result.get('audio_duration_s')}s; text_changes={result.get('n_changes')}; "
              f"first_wait_ms={timing['wait_first_ms']}; final_wait_ms={timing['wait_final_ms']}")
        if passed:
            print(f"Transcript: {result.get('final_text', '')}\nReference: {row.get('reference', '')}")
        elif len(rows) != 1:
            print(f"Smoke returned {len(rows)} rows; expected exactly one")
        elif not duration_matches:
            print(f"Smoke audio duration differs from manifest: {duration!r} vs {row['duration_s']}")
        print("TYPELESS_SMOKE_PASS" if passed else "TYPELESS_SMOKE_FAIL")
        return 0 if passed else (code or 1)


def pilot(workdir: Path) -> int:
    root = private_directory(workdir)
    with locked_workspace(root):
        if _formal_session_started(root):
            raise TypelessError("pilot is frozen after the first formal session; use a new workspace for a new pilot")
        plan, driver, sink = validate_plan(root)
        ensure_dir(root, "v2/pilot")
        previous_sessions = _load_sessions(root, "v2/pilot", plan["fingerprint"], protocol=PILOT_PROTOCOL)
        pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + str(uuid.uuid4())
        run = root / f"v2/pilot/{run_id}"
        run.mkdir(mode=0o700, parents=True, exist_ok=False)
        for lang in ("en", "zh"):
            warmups, scored = _pilot_warmup_and_scored(pilot_rows, lang)
            attempt_no = 1 + sum(session["lang"] == lang for session in previous_sessions)
            code, _, _ = execute_session(root, plan, driver, sink, category="pilot", session_parent=run,
                                         lang=lang, scored_rows=scored, warmup_rows=warmups,
                                         settle_s=15, deadline_base_s=60, operator_confirm=True,
                                         attempt_no=attempt_no)
            if code != 0:
                return code
        return 0


def _latest_pilot(root: Path) -> Path | None:
    runs = _child_directories(root, "v2/pilot")
    return max(runs, key=lambda path: path.name) if runs else None


def _read_pilot_run(root: Path, run: Path, pilot_rows: list[dict], fingerprint: str):
    failures, rows, hashes, by_lang = set(), [], {}, {}
    sessions = _load_sessions(root, "v2/pilot", fingerprint, run_id=run.name, protocol=PILOT_PROTOCOL)
    for lang in ("en", "zh"):
        matches = [session for session in sessions if session["lang"] == lang]
        if len(matches) != 1 or matches[0]["disposition"] != "accepted":
            failures.add("pilot_session_incomplete")
            hashes[lang] = None
            continue
        session = matches[0]
        by_lang[lang] = session
        metadata = session["metadata"]
        hashes[lang] = session["results_sha256"]
        if metadata.get("exit_status") != 0:
            failures.add("pilot_receipt_invalid")
        warmups, scored = _pilot_warmup_and_scored(pilot_rows, lang)
        expected, _ = phase_manifest(scored, warmups, root, session["path"])
        if session["manifest"] != expected or len(session["rows"]) != len(expected):
            failures.add("pilot_row_order_invalid")
        for result, item in zip(session["rows"], expected):
            duration = result.get("audio_duration_s")
            if (not isinstance(duration, (int, float)) or isinstance(duration, bool)
                    or not math.isfinite(duration) or abs(duration - item["duration_s"]) > 0.001):
                failures.add("pilot_audio_duration_invalid")
            rows.append(result)
    return rows, sorted(failures), hashes, by_lang


def _pilot_calibration_mismatches(row: dict) -> list[tuple[int, object, object]]:
    mismatches = []
    last, stop = row.get("t_last"), row.get("t_stop")
    valid_times = (isinstance(last, int) and not isinstance(last, bool)
                   and isinstance(stop, int) and not isinstance(stop, bool))
    final_text = row.get("final_text")
    text_length = len(final_text.encode("utf-8")) if isinstance(final_text, str) else -1
    calibration = row.get("calibration")
    for window in (3, 5, 10):
        item = calibration.get(str(window)) if isinstance(calibration, dict) else None
        recorded_final = item.get("final_last_mutation_ms") if isinstance(item, dict) else None
        valid_number = (isinstance(recorded_final, (int, float)) and not isinstance(recorded_final, bool)
                        and math.isfinite(recorded_final))
        valid = (isinstance(item, dict) and isinstance(final_text, str) and valid_times
                 and item.get("same_as_15s") is True
                 and item.get("short_text_length") == text_length
                 and isinstance(item.get("short_text_length"), int)
                 and not isinstance(item.get("short_text_length"), bool)
                 and isinstance(item.get("short_observe_end"), int)
                 and not isinstance(item.get("short_observe_end"), bool)
                 and item.get("last_mutation_after_short_ms") is None
                 and valid_number)
        if valid:
            expected_end = max(last, stop) + window * 1_000_000_000
            expected_final = (last - stop) / 1e6
            valid = (abs(item["short_observe_end"] - expected_end) <= 1_000_000
                     and abs(recorded_final - expected_final) <= 0.001)
        if not valid:
            after_short = item.get("last_mutation_after_short_ms") if isinstance(item, dict) else None
            mismatches.append((window, recorded_final, after_short))
    return mismatches


def _has_late_text(row: dict) -> bool:
    return (row.get("late_changes_after_observe") not in (0, None)
            or row.get("late_mutation") is True or row.get("late_write") is True
            or row.get("changes_before_keydown") is True
            or row.get("n_changes_before_keydown") not in (0, None)
            or row.get("late_changes_prev") not in (0, None))


def llmcheck(workdir: Path) -> int:
    root = private_directory(workdir)
    with locked_workspace(root):
        formal_started = _formal_session_started(root)
        plan, _, _ = validate_plan(root)
        run = _latest_pilot(root)
        pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
        failures = ["pilot_missing"] if run is None else []
        attempts, hashes, pilot_sessions = [], {lang: None for lang in ("en", "zh")}, {}
        run_id = run.name if run else None
        if run is not None:
            try:
                attempts, failures, hashes, pilot_sessions = _read_pilot_run(
                    root, run, pilot_rows, plan["fingerprint"])
            except (TypelessError, OSError, ValueError, TypeError, KeyError, AttributeError):
                failures = ["pilot_session_malformed"]

        manifest = [row for row in pilot_rows if row.get("pilot_phase") == "scored"]
        warmups = [row for row in attempts if row.get("phase") == "warmup"]
        for row in warmups:
            if score.v2_attempt_class(row, PILOT_PROTOCOL)["class"] != "warmup_success":
                failures.append("pilot_warmup_invalid")
        try:
            report, classified = score.score_v2(
                manifest, [row for row in attempts if row.get("phase") == "scored"],
                protocol=PILOT_PROTOCOL, return_classifications=True)
        except (ValueError, TypeError, KeyError, AttributeError):
            failures.append("pilot_scoring_invalid")
            report, classified = {"per_lang": {}}, []

        scored = []
        mismatched_rows, late_rows = set(), set()
        for row, classification in classified:
            row_id = str(row.get("id", "unknown"))
            for window, recorded, after_short in _pilot_calibration_mismatches(row):
                mismatched_rows.add(row_id)
                failures.append("pilot_calibration_invalid")
                print(f"pilot_calibration_mismatch: sample={row_id} window={window}s "
                      f"recorded_final_last_mutation_ms={recorded!r} "
                      f"last_mutation_after_short_ms={after_short!r}")
            if _has_late_text(row):
                late_rows.add(row_id)
                failures.append("pilot_late_text")
            if classification["class"] == "success":
                scored.append(row)
            else:
                failures.append("pilot_attempt_invalid")

        counts = {lang: {"warmups": sum(row.get("lang") == lang and row.get("phase") == "warmup"
                                         for row in attempts),
                         "scored": sum(row.get("lang") == lang and row.get("phase") == "scored"
                                       for row in attempts)}
                  for lang in ("en", "zh")}
        expected_counts = {lang: (len(_pilot_warmup_and_scored(pilot_rows, lang)[0]),
                                  len(_pilot_warmup_and_scored(pilot_rows, lang)[1]))
                           for lang in ("en", "zh")}
        for lang, (warmup_count, scored_count) in expected_counts.items():
            metrics = report.get("per_lang", {}).get(lang, {})
            if (counts[lang]["warmups"] != warmup_count or counts[lang]["scored"] != scored_count
                    or metrics.get("success_count") != scored_count
                    or metrics.get("expected_count") != scored_count):
                failures.append("pilot_language_incomplete")

        mismatch_rows = mismatched_rows | late_rows
        summary = {"run_id": run_id, "plan_fingerprint": plan["fingerprint"],
                   "results_sha256": hashes, "counts_by_language": counts,
                   "settle_windows_s": [3, 5, 10, 15],
                   "scored_rows_with_late_mutation_or_calibration_mismatch": len(mismatch_rows)}
        language_hints = []
        for lang in ("en", "zh"):
            print(f"\n{lang.upper()} pilot")
            by_id = {row["id"]: row for row in scored if row.get("lang") == lang}
            for item in manifest:
                if item["lang"] == lang and item["id"] in by_id:
                    result = by_id[item["id"]]
                    print(f"{item['id']}\n  output: {result.get('final_text', '')}\n  reference: {item.get('reference', '')}")
                    output = str(result.get("final_text") or "")
                    if lang == "en" and re.search(r"[\u4e00-\u9fff]", output):
                        language_hints.append(f"{item['id']}: English output contains Han characters")
                    elif lang == "zh" and output.strip() and not re.search(r"[\u4e00-\u9fff]", output):
                        language_hints.append(f"{item['id']}: Chinese output has no Han characters")
        print("\nPilot metrics:")
        for lang, metrics in report.get("per_lang", {}).items():
            quality = metrics["delivered_quality"]["wer_or_cer"]
            quality_name = "CER" if lang == "zh" else "WER"
            print(f"{lang}: success {metrics['success_count']}/{metrics['expected_count']}; "
                  f"{quality_name} {quality if quality is not None else '-'}; "
                  f"final wait p50 {metrics['final_latency_ms']['p50']} ms")
        if language_hints:
            print("Manual language review hints:")
            for hint in language_hints:
                print(f"  {hint}")
        receipt = {"plan_fingerprint": plan["fingerprint"], "run_id": run_id,
                   "results_sha256": hashes, "summary": summary,
                   "pass": not failures, "reasons": sorted(set(failures))}
        receipt_path = safe_file(root, "v2/pilot-validation.json")
        receipt_bytes = json_bytes(receipt)
        if formal_started:
            if not receipt_path.is_file() or receipt_path.read_bytes() != receipt_bytes:
                failures.append("pilot_validation_changed_after_formal_start")
        else:
            atomic_write(root, "v2/pilot-validation.json", receipt_bytes, replace=receipt_path.exists())
        if failures:
            for reason in sorted(set(failures)):
                print(f"FAIL: {reason}")
            print("NOT OK")
            return 1
        print("PASS: current complete bilingual pilot passed automated checks; review all text above before run")
        return 0


def _validated_pilot(root: Path, plan: dict) -> tuple[dict, dict[str, dict]]:
    receipt_path = safe_file(root, "v2/pilot-validation.json", required=True)
    receipt = json.loads(receipt_path.read_text())
    latest = _latest_pilot(root)
    if (not isinstance(receipt, dict) or receipt.get("pass") is not True
            or receipt.get("plan_fingerprint") != plan["fingerprint"]
            or latest is None or receipt.get("run_id") != latest.name):
        raise TypelessError("latest pilot has no matching PASS")
    pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
    _attempts, failures, hashes, sessions = _read_pilot_run(
        root, latest, pilot_rows, plan["fingerprint"])
    summary = receipt.get("summary")
    counts = {lang: {"warmups": len([row for row in sessions.get(lang, {}).get("rows", [])
                                     if row.get("phase") == "warmup"]),
                     "scored": len([row for row in sessions.get(lang, {}).get("rows", [])
                                    if row.get("phase") == "scored"])}
              for lang in ("en", "zh")}
    mismatches = set()
    for session in sessions.values():
        for row in session["rows"]:
            if row.get("phase") != "scored":
                continue
            if _pilot_calibration_mismatches(row) or _has_late_text(row):
                mismatches.add(str(row.get("id", "unknown")))
    summary_keys = {"run_id", "plan_fingerprint", "results_sha256", "counts_by_language",
                    "settle_windows_s", "scored_rows_with_late_mutation_or_calibration_mismatch"}
    if (failures or receipt.get("reasons") != [] or receipt.get("results_sha256") != hashes
            or not isinstance(summary, dict) or set(summary) != summary_keys
            or summary.get("run_id") != latest.name
            or summary.get("plan_fingerprint") != plan["fingerprint"]
            or summary.get("results_sha256") != hashes or summary.get("counts_by_language") != counts
            or summary.get("settle_windows_s") != [3, 5, 10, 15]
            or summary.get("scored_rows_with_late_mutation_or_calibration_mismatch") != len(mismatches)
            or mismatches):
        raise TypelessError("pilot validation receipt is stale or incompatible with checked pilot results")
    return receipt, sessions


def _session_attempts(sessions: list[dict], lang: str) -> list[dict]:
    return [row for session in sessions
            if session["lang"] == lang and session["disposition"] == "accepted"
            for row in session["rows"]]


def _valid_product_ids(rows: list[dict], protocol: dict) -> set[str]:
    valid = set()
    for row in rows:
        if score.v2_attempt_class(row, protocol)["class"] in ("success", "empty", "timeout"):
            if row["id"] in valid:
                raise TypelessError(f"duplicate valid product outcome for {row['id']}")
            valid.add(row["id"])
    return valid


def _formal_session_started(root: Path) -> bool:
    for run in _child_directories(root, "v2/main"):
        for lang in ("en", "zh"):
            session = run / lang
            if session.is_symlink():
                raise TypelessError(f"unsafe session directory: {session}")
            if session.exists():
                _require_private_directory(session)
                return True
    return False


def run_main(workdir: Path, *, resume: bool, confirm_pilot: bool) -> int:
    root = private_directory(workdir)
    with locked_workspace(root):
        plan, driver, sink = validate_plan(root)
        if not confirm_pilot:
            raise TypelessError("full run requires --confirm-pilot after manual review of a current PASS")
        _validated_pilot(root, plan)
        pilot_validation_sha256 = sha256(root / "v2/pilot-validation.json")
        main_sessions = _load_sessions(root, "v2/main", plan["fingerprint"], protocol=plan["protocol"])
        for session in main_sessions:
            if (session["metadata"]
                    and session["metadata"].get("pilot_validation_sha256") != pilot_validation_sha256):
                raise TypelessError("pilot validation changed after the formal run started")
        official = read_jsonl(root / "v2/samples.jsonl")
        pilot_rows = read_jsonl(root / "v2/pilot-samples.jsonl")
        prior_runs = _child_directories(root, "v2/main")
        if prior_runs and not resume:
            raise TypelessError("main results already exist; use --resume after manually resetting Typeless")
        if resume and not prior_runs:
            raise TypelessError("--resume requested but no previous main session exists")

        accepted_ids = {lang: _valid_product_ids(_session_attempts(main_sessions, lang), plan["protocol"])
                        for lang in ("en", "zh")}
        todo = {lang: [row for row in official if row["lang"] == lang and row["id"] not in accepted_ids[lang]]
                for lang in ("en", "zh")}
        if not any(todo.values()):
            print("all official sample outcomes already recorded")
            return 0

        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + str(uuid.uuid4())
        run = root / f"v2/main/{run_id}"
        run.mkdir(mode=0o700, parents=True, exist_ok=False)
        for lang in ("en", "zh"):
            if not todo[lang]:
                continue
            warmups, _ = _pilot_warmup_and_scored(pilot_rows, lang)
            attempt_no = 1 + sum(session["lang"] == lang for session in main_sessions)
            code, _, _ = execute_session(root, plan, driver, sink, category="main", session_parent=run,
                                         lang=lang, scored_rows=todo[lang], warmup_rows=warmups,
                                         settle_s=3, deadline_base_s=60, operator_confirm=True,
                                         attempt_no=attempt_no,
                                         pilot_validation_sha256=pilot_validation_sha256)
            if code != 0:
                return code
        return 0


def _safe_attempt_for_pack(row: dict, item: dict, classification: dict) -> dict:
    safe = {"id": item["id"], "source_record_id": item["source_record_id"],
            "lang": item["lang"], "phase": "scored", "class": classification["class"],
            "invalid_reasons": classification["reasons"], "timing_ms": score.v2_timing(row, classification)}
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
    for field in ("focus_lost", "route_lost", "late_write", "late_mutation", "changes_before_keydown",
                  "settled", "operator_abort", "driver_fault", "dry_run", "low_power_mode"):
        value = row.get(field)
        if isinstance(value, bool):
            safe[field] = value
    if isinstance(row.get("t_last"), int) and isinstance(row.get("t_stop"), int):
        safe["early_output"] = row["t_last"] < row["t_stop"]
    if isinstance(row.get("t_last"), int) and isinstance(row.get("t_content_end_est"), int):
        safe["pre_content_end_output"] = row["t_last"] < row["t_content_end_est"]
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


def pack(workdir: Path) -> Path:
    root = private_directory(workdir)
    with locked_workspace(root):
        plan, _, _ = validate_plan(root)
        pilot_validation, _ = _validated_pilot(root, plan)
        pilot_validation_sha256 = sha256(root / "v2/pilot-validation.json")
        manifest = read_jsonl(root / "v2/samples.jsonl")
        sessions = _load_sessions(root, "v2/main", plan["fingerprint"], protocol=plan["protocol"])
        for session in sessions:
            if (session["metadata"]
                    and session["metadata"].get("pilot_validation_sha256") != pilot_validation_sha256):
                raise TypelessError("pilot validation changed after the formal run started")
        all_rows = _session_attempts(sessions, "en") + _session_attempts(sessions, "zh")
        scored_rows = [row for row in all_rows if row.get("phase") == "scored"]
        report, classified = score.score_v2(manifest, scored_rows, protocol=plan["protocol"],
                                            return_classifications=True)
        classes = {id(row): classification for row, classification in classified}
        effective = {}
        for row in scored_rows:
            classification = classes[id(row)]
            if classification["class"] in ("success", "empty", "timeout"):
                if row["id"] in effective:
                    raise TypelessError(f"duplicate valid product outcome for {row['id']}")
                effective[row["id"]] = row
        expected = {row["id"] for row in manifest}
        if set(effective) != expected:
            raise TypelessError(f"run is incomplete or has invalid IDs awaiting resume ({len(expected - set(effective))} missing)")

        discarded = {lang: {} for lang in ("en", "zh")}
        for session in sessions:
            if session["disposition"] != "discarded":
                continue
            lang, reason = session["lang"], session["discard_reason"] or "unknown_exit"
            discarded[lang][reason] = discarded[lang].get(reason, 0) + 1

        out = root / "v2/other-apps-part6-results.zip"
        if out.exists() or out.is_symlink():
            raise TypelessError(f"refusing to overwrite existing result zip: {out}")
        result_rows = []
        for item in manifest:
            history = [row for row in scored_rows if row.get("id") == item["id"]]
            chosen = effective[item["id"]]
            result_rows.append({
                "id": item["id"], "source_record_id": item["source_record_id"], "lang": item["lang"],
                "outcome": _safe_attempt_for_pack(chosen, item, classes[id(chosen)]),
                "invalid_attempts": [_safe_attempt_for_pack(row, item, classes[id(row)])
                                     for row in history if classes[id(row)]["class"] == "invalid"],
            })
        hardware = {key: plan["hardware"].get(key)
                    for key in ("hardware_model", "chip", "memory_bytes", "macos", "macos_build")}
        payload = {
            "about.json": {"schema_version": SCHEMA_VERSION, "protocol": plan["protocol"],
                           "dataset": plan["dataset"], "sample_sha256": plan["sample_sha256"],
                           "metadata_sha256": plan["metadata_sha256"], "audio_hashes": plan["audio_hashes"],
                           "runner_hashes": plan["source_hashes"], "driver_sha256": plan["driver_sha256"],
                           "sink_sha256": plan["sink_sha256"], "typeless": plan["typeless"],
                           "hardware": hardware, "config": plan["config"],
                           "declarations": plan["declarations"],
                           "pilot_validation": pilot_validation["summary"],
                           "discarded_sessions": discarded,
                           "measurement_limitations": [
                               "Interrupted sessions are discarded and their samples are rerun. "
                               "If interruption correlates with response time, this may introduce selection bias; "
                               "discarding sessions does not eliminate that risk.",
                               "The 15-second calibration is finite evidence and cannot rule out later edits.",
                               "The Sink cannot identify output from an earlier request that arrives after a later key-down."]},
            "results.json": {"rows": result_rows, "report": report},
        }
        temporary = root / "v2" / f".other-apps-part6-{uuid.uuid4()}.tmp"
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
                for name, value in payload.items():
                    archive.writestr(name, json_bytes(value))
            os.chmod(temporary, 0o600)
            os.link(temporary, out)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        with ZipFile(out) as archive:
            print("Archive contents:\n  " + "\n  ".join(archive.namelist()))
        print(f"Coverage: {len(effective)}/150 ({sum(row['lang'] == 'en' for row in effective.values())}/67 en, "
              f"{sum(row['lang'] == 'zh' for row in effective.values())}/83 zh)")
        print(f"Review every output and the zip before sharing: {out}")
        return out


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
