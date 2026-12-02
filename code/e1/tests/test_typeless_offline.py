"""Offline policy, scoring, archive, and real no-activate Sink tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from unittest.mock import patch
from zipfile import ZipFile

E1 = Path(__file__).resolve().parents[1]
REPO = E1.parents[1]
sys.path.insert(0, str(E1))
sys.path.insert(0, str(E1 / "hardware"))

import package_typeless
import typeless

score = typeless.score
aasr = typeless.aasr_sample
PROTOCOL = {
    "protocol_version": "typeless-v2.2",
    "stop_definition": "hold key-up; toggle final key-up",
    "pre_silence_s": 1.5, "post_silence_s": 0.5,
    "settle_s": 3, "deadline_base_s": 60,
}


def wav_fixture(seconds=0.1):
    rate, channels, bits = 16000, 1, 16
    data = b"\0" * int(rate * channels * bits // 8 * seconds)
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * bits // 8,
                      channels * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def v2_row(ident, lang="en", *, phase="scored", status="complete", final_text="hello world",
           stop=10_000_000_000, last=11_000_000_000, focus_lost=False,
           deadline_base_s=60, settle_s=3, duration_s=0.1, **extra):
    duration = duration_s
    audio_start = stop - 2_400_000_000
    deadline = stop + int((deadline_base_s + duration) * 1_000_000_000)
    if status == "complete":
        first = min(last, stop + 500_000_000)
        observe = max(last, stop) + int(settle_s * 1_000_000_000)
        settled = True
        events = [{"event": "text", "t": first, "seq": 0, "text_length": len(final_text.encode())},
                  {"event": "text", "t": last, "seq": 1, "text_length": len(final_text.encode())}]
    elif status == "timeout":
        first = stop + 100_000_000
        last = stop + 500_000_000
        observe, settled = deadline, False
        events = [{"event": "text", "t": first, "seq": 0, "text_length": len(final_text.encode())},
                  {"event": "text", "t": last, "seq": 1, "text_length": len(final_text.encode())}]
    else:
        first = last = None
        observe, settled, events = deadline, False, []
    return {
        "id": ident, "lang": lang, "phase": phase, "status": status, "final_text": final_text,
        "driver_fault": False, "operator_abort": False, "dry_run": False,
        "t_clear": stop - 3_000_000_000, "t_keydown": stop - 2_500_000_000,
        "t_audio_start": audio_start,
        "t_content_end_est": audio_start + int((1.5 + duration) * 1_000_000_000),
        "t_audio_end": audio_start + int((2 + duration) * 1_000_000_000), "t_stop": stop,
        "t_end_keydown": stop - 20_000_000, "t_first": first, "t_last": last,
        "observe_end": observe, "deadline": deadline, "settled": settled,
        "n_changes": len(events), "n_changes_before_stop": sum(event["t"] < stop for event in events),
        "n_changes_before_keydown": 0, "late_changes_prev": 0, "late_changes_after_observe": 0,
        "audio_duration_s": duration, "padded_duration_s": duration + 2,
        "early_output": False, "pre_content_end_output": False,
        "focus_lost": focus_lost, "route_lost": False, "late_write": False, "late_mutation": False,
        "changes_before_keydown": False, "event_timing": events, **extra,
    }


def fixture_sample(root, ident, lang, source_record_id, *, phase=None, duration=0.1, reference="hello world"):
    audio_dir = root / "audio/data/audio"
    audio_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for directory in (root / "audio", root / "audio/data", audio_dir):
        os.chmod(directory, 0o700)
    audio = audio_dir / f"{ident}.wav"
    if not audio.exists():
        audio.write_bytes(wav_fixture(duration))
        os.chmod(audio, 0o600)
    row = {"id": ident, "lang": lang, "source_record_id": source_record_id,
           "wav": f"../audio/data/audio/{ident}.wav", "reference": reference, "duration_s": duration}
    if phase is not None:
        row["pilot_phase"] = phase
    return row


def fixture_pilot_plan(root):
    (root / "v2").mkdir(mode=0o700, exist_ok=True)
    os.chmod(root / "v2", 0o700)
    rows = [fixture_sample(root, f"{lang}-{phase[0]}{index}", lang,
                           f"fixture:{lang}:{phase}:{index}", phase=phase)
            for lang in ("en", "zh")
            for phase, count in (("warmup", 3), ("scored", 5))
            for index in range(count)]
    typeless.write_jsonl(root, "v2/pilot-samples.jsonl", rows)
    return rows


def fixture_calibration(row):
    length = len(row["final_text"].encode("utf-8"))
    row["calibration"] = {
        str(window): {"same_as_15s": True, "short_text_length": length,
                      "short_observe_end": max(row["t_last"], row["t_stop"]) + window * 1_000_000_000,
                      "last_mutation_after_short_ms": None,
                      "final_last_mutation_ms": (row["t_last"] - row["t_stop"]) / 1e6}
        for window in (3, 5, 10)}
    return row


def fixture_valid_pilot(root, run_id="pilot-run", *, calibration_mismatch=None):
    pilot = fixture_pilot_plan(root)
    parent = root / f"v2/pilot/{run_id}"
    parent.mkdir(mode=0o700, parents=True)
    os.chmod(root / "v2/pilot", 0o700)
    for lang in ("en", "zh"):
        warmups = [row for row in pilot if row["lang"] == lang and row["pilot_phase"] == "warmup"]
        scored = [row for row in pilot if row["lang"] == lang and row["pilot_phase"] == "scored"]
        session_dir = parent / lang
        expected, _ = typeless.phase_manifest(scored, warmups, root, session_dir)
        results = [v2_row(row["id"], lang=lang, phase=row["phase"], settle_s=15,
                          duration_s=row["duration_s"],
                          final_text="试点私密中文文本" if lang == "zh" else "PILOT_PRIVATE_EN_TEXT")
                   for row in expected]
        results = [fixture_calibration(row) if row["phase"] == "scored" else row for row in results]
        if calibration_mismatch and lang == "en":
            calibration = next(row for row in results if row["phase"] == "scored")["calibration"]["3"]
            calibration[calibration_mismatch] += (1_000_000_000 if calibration_mismatch == "short_observe_end" else 1)
        write_session_fixture(root, "pilot", run_id, lang, expected, results, 0)
    return pilot


def write_session_fixture(root, category, run_id, lang, manifest, rows, exit_status,
                          *, include_receipt=True, sealed=True, malformed_results=False,
                          wrong_results_hash=False):
    session_dir = root / f"v2/{category}/{run_id}/{lang}"
    session_dir.mkdir(parents=True, mode=0o700)
    for directory in (root, root / "v2", root / f"v2/{category}", session_dir.parent, session_dir):
        os.chmod(directory, 0o700)
    session_id = str(uuid.uuid4())
    prepared_rows = []
    for row, item in zip(rows, manifest):
        prepared = dict(row)
        prepared.update({"session_id": session_id, "run_id": run_id, "attempt": 1,
                         "lang": lang, "phase": item["phase"],
                         "source_record_id": item["source_record_id"]})
        prepared_rows.append(prepared)
    typeless.write_jsonl(root, f"v2/{category}/{run_id}/{lang}/manifest.jsonl", manifest)
    results_path = session_dir / "results.jsonl"
    if malformed_results:
        typeless.atomic_write(root, f"v2/{category}/{run_id}/{lang}/results.jsonl", b"{not json\n")
    else:
        typeless.write_jsonl(root, f"v2/{category}/{run_id}/{lang}/results.jsonl", prepared_rows)
    if include_receipt:
        metadata = {"session_id": session_id, "run_id": run_id, "attempt": 1, "phase": category,
                    "plan_fingerprint": "fixture", "language": lang, "started_utc": "fixture",
                    "manifest_sha256": typeless.sha256(session_dir / "manifest.jsonl"),
                    "warmup_count": sum(row["phase"] == "warmup" for row in manifest),
                    "scored_count": sum(row["phase"] == "scored" for row in manifest)}
        if sealed:
            metadata.update({"finished_utc": "fixture", "exit_status": exit_status,
                             "results_sha256": "0" * 64 if wrong_results_hash else typeless.sha256(results_path)})
        typeless.atomic_write(root, f"v2/{category}/{run_id}/{lang}/session.json",
                              typeless.json_bytes(metadata))
    return session_dir


class LegacyScoringTests(unittest.TestCase):
    def test_score_run_returns_complete_legacy_report_and_formats_it(self):
        manifest = [
            {"id": "complete", "lang": "en", "reference": "hello world"},
            {"id": "early", "lang": "en", "reference": "good morning"},
            {"id": "contaminated", "lang": "zh", "reference": "你好"},
            {"id": "control", "lang": "en", "reference": ""},
            {"id": "missing", "lang": "zh", "reference": "未出现"},
        ]
        results = [
            {"id": "complete", "status": "complete", "final_text": "hello world",
             "t_first": 1_010_000_000, "t_last": 1_020_000_000, "t_stop": 1_000_000_000},
            {"id": "early", "status": "complete", "final_text": "good morning",
             "t_first": 1_190_000_000, "t_last": 1_190_000_000, "t_stop": 1_200_000_000},
            {"id": "contaminated", "status": "complete", "final_text": "你好",
             "t_first": 3, "t_last": 4, "t_stop": 2, "focus_lost": True},
            {"id": "control", "status": "complete", "final_text": "noise",
             "t_first": 4, "t_last": 5, "t_stop": 3},
        ]
        report = score.score_run(manifest, results)
        self.assertEqual(report["statuses"], {"complete": 2, "early": 1, "contaminated": 1})
        self.assertEqual(report["missing"], ["missing"])
        self.assertEqual(report["contaminated"], {"focus_lost": 1})
        self.assertEqual(report["controls"], {"n": 1, "with_text": 1, "false_output_rate": 1.0})
        self.assertEqual(report["per_lang"]["en"], {
            "segments": 2, "n_ref": 4, "sub": 0, "del": 0, "ins": 0, "error_rate": 0.0,
            "complete_with_latency": 1, "early": 1,
            "median_last_minus_stop_ms": 20.0, "median_first_minus_stop_ms": 10.0,
        })
        self.assertIn("controls: 1/1 wrote text", score.format_report(report))
        self.assertIn("statuses: complete=2, contaminated=1, early=1", score.format_report(report))


class V2ScoringTests(unittest.TestCase):
    def test_signed_latency_denominators_and_non_mutating_classification(self):
        manifest = [{"id": ident, "source_record_id": ident, "lang": lang, "reference": reference}
                    for ident, lang, reference in (
                        ("early", "en", "hello world"), ("late", "en", "good morning"),
                        ("empty", "zh", "你好"), ("timeout", "zh", "今天天气"),
                        ("invalid", "en", "a sentence"), ("missing", "zh", "缺失"))]
        rows = [v2_row("early", last=9_500_000_000), v2_row("late", last=11_000_000_000),
                v2_row("empty", lang="zh", status="empty", final_text=""),
                v2_row("timeout", lang="zh", status="timeout", final_text="今天"),
                v2_row("invalid", focus_lost=True)]
        report, classified = score.score_v2(manifest, rows, protocol=PROTOCOL, return_classifications=True)
        self.assertEqual(score.v2_timing(rows[0], classified[0][1])["signed_final_ms"], -500)
        self.assertEqual(score.v2_timing(rows[0], classified[0][1])["wait_final_ms"], 0)
        self.assertEqual(report["all"]["success_count"], 2)
        self.assertEqual(report["all"]["empty_count"], 1)
        self.assertEqual(report["all"]["timeout_count"], 1)
        self.assertEqual(report["all"]["valid_measured"], 4)
        self.assertEqual(report["all"]["final_latency_ms"]["p50"], 500)
        self.assertEqual(report["all"]["final_latency_ms"]["p95"], 1000)
        self.assertEqual(report["all"]["unresolved_count"], 2)
        self.assertEqual(report["all"]["missing_count"], 1)
        self.assertNotIn("v2_class", rows[0])
        self.assertEqual(classified[4][1]["class"], "invalid")

    def test_paired_results_use_source_ids_and_protocol_match(self):
        left_manifest = [{"id": "left", "source_record_id": "same", "lang": "en", "reference": "hello world"}]
        right_manifest = [{"id": "right", "source_record_id": "same", "lang": "en", "reference": "hello world"}]
        left = v2_row("left")
        right = v2_row("right", last=12_000_000_000)
        mismatched_right = v2_row("right", last=12_000_000_000, settle_s=15)
        mismatch = score.paired_v2(left_manifest, [left], right_manifest, [mismatched_right],
                                   PROTOCOL, {**PROTOCOL, "settle_s": 15})
        self.assertEqual(mismatch["paired_n"], 1)
        self.assertFalse(mismatch["comparable"])
        self.assertIsNone(mismatch["right_minus_left_final_wait_ms_p50"])
        paired = score.paired_v2(left_manifest, [left], right_manifest, [right], PROTOCOL, PROTOCOL)
        self.assertEqual(paired["right_minus_left_final_wait_ms_p50"], 1000)
        with self.assertRaisesRegex(ValueError, "duplicate valid product outcomes"):
            score.score_v2(left_manifest, [left, dict(left)], protocol=PROTOCOL)


class AASRSampleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        (self.root / "audio/data").mkdir(parents=True)
        (self.root / "v2").mkdir()
        self.wav = wav_fixture()
        self.sample = self.root / "sample.jsonl"
        self.sample.write_text(json.dumps({"source_record_id": "fixture:1", "audio": "audio/clip.wav",
                                          "language": "en", "scene": "academic", "voice_id": "voice-a"}) + "\n")
        remote = {"source_record_id": "fixture:1", "audio": "audio/clip.wav", "language": "en",
                  "scene": "academic", "voice_id": "voice-a", "oral": "A fixture sentence."}
        self.metadata = json.dumps(remote).encode() + b"\n"
        self.checksums = f"{hashlib.sha256(self.wav).hexdigest()} data/audio/clip.wav\n".encode()

    def tearDown(self):
        self.temp.cleanup()

    def fetch(self, **kwargs):
        return aasr.fetch_v2(self.sample, self.root / "audio/data", self.root / "v2/manifest.jsonl",
                             metadata_bytes=self.metadata, checksums_bytes=self.checksums,
                             fetcher=lambda relative, limit: self.wav)

    def test_path_grammar_and_fixed_sample_identity(self):
        self.assertEqual(aasr.validate_v2_audio("audio/a_1.wav"), "audio/a_1.wav")
        for path in ("../x.wav", "/audio/x.wav", "audio/../x.wav", "audio/x.wav?x=1",
                     "audio\\x.wav", "audio/x.mp3"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                aasr.validate_v2_audio(path)
        raw = (REPO / "data/e1/aasr-test.jsonl").read_bytes()
        rows = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "fad6234189f65fbc7890fcf4bd3a3203c454de782dfa7e90de46ce4b60eec52d")
        self.assertEqual(len(rows), 150)
        self.assertEqual([sum(row["language"] == lang for row in rows) for lang in ("en", "zh")], [67, 83])
        self.assertEqual(len({row["source_record_id"] for row in rows}), 150)

    def test_pinned_fixture_writes_private_cache_and_manifest(self):
        (self.root / "audio/data/benchmark.jsonl").write_text("untrusted mirror metadata\n")
        (self.root / "audio/metadata").mkdir(mode=0o700)
        (self.root / "audio/metadata/sha256sums.txt").write_text("untrusted mirror checksums\n")
        requested = []
        def official(relative, _limit):
            requested.append(relative)
            return {"data/benchmark.jsonl": self.metadata,
                    "metadata/sha256sums.txt": self.checksums,
                    "data/audio/clip.wav": self.wav}[relative]
        rows = aasr.fetch_v2(self.sample, self.root / "audio/data", self.root / "v2/manifest.jsonl",
                             fetcher=official)
        clip = self.root / "audio/data/audio/clip.wav"
        self.assertEqual(requested, ["data/benchmark.jsonl", "metadata/sha256sums.txt", "data/audio/clip.wav"])
        self.assertEqual((self.root / "audio/data/benchmark.jsonl").read_bytes(), self.metadata)
        self.assertEqual((self.root / "audio/metadata/sha256sums.txt").read_bytes(), self.checksums)
        self.assertEqual(rows[0]["sha256"], hashlib.sha256(self.wav).hexdigest())
        self.assertEqual(rows[0]["duration_s"], 0.1)
        self.assertEqual(clip.read_bytes(), self.wav)
        self.assertEqual(clip.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / "v2/manifest.jsonl").stat().st_mode & 0o777, 0o600)
        reused = aasr.fetch_v2(self.sample, self.root / "audio/data", self.root / "v2/reused.jsonl",
                               metadata_bytes=self.metadata, checksums_bytes=self.checksums,
                               fetcher=lambda *_: self.fail("verified cache should not download again"))
        self.assertEqual(reused[0]["sha256"], rows[0]["sha256"])

    def test_metadata_checksum_cap_and_symlink_fail_closed(self):
        bad = json.dumps({"source_record_id": "fixture:1", "audio": "audio/other.wav",
                          "language": "en", "scene": "academic", "voice_id": "voice-a",
                          "oral": "wrong"}).encode() + b"\n"
        with self.assertRaisesRegex(ValueError, "metadata mismatch"):
            aasr.fetch_v2(self.sample, self.root / "audio/data", self.root / "v2/out.jsonl",
                          metadata_bytes=bad, checksums_bytes=self.checksums, fetcher=lambda *_: self.wav)
        with patch.object(aasr, "MAX_REMOTE_BYTES", len(self.wav) - 1):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                aasr.fetch_v2(self.sample, self.root / "audio/data", self.root / "v2/out.jsonl",
                              metadata_bytes=self.metadata, checksums_bytes=self.checksums,
                              fetcher=lambda *_: self.wav)
        (self.root / "audio/data/benchmark.jsonl").unlink()
        (self.root / "audio/metadata/sha256sums.txt").unlink()
        (self.root / "audio/metadata").rmdir()
        (self.root / "audio/data").rmdir()
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "audio/data").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            aasr.fetch_v2(self.sample, self.root / "audio/data", self.root / "v2/out.jsonl",
                          metadata_bytes=self.metadata, checksums_bytes=self.checksums)

    def test_checksum_failure_preserves_existing_cache(self):
        cached = self.root / "audio/data/audio/clip.wav"
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"diagnostic cache retained")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            aasr.fetch_v2(self.sample, self.root / "audio/data", self.root / "v2/out.jsonl",
                          metadata_bytes=self.metadata, checksums_bytes=self.checksums,
                          fetcher=lambda *_: b"not pinned")
        self.assertEqual(cached.read_bytes(), b"diagnostic cache retained")
        self.assertEqual(list(cached.parent.glob(".e1-*.part")), [])


class RunnerPolicyTests(unittest.TestCase):
    def test_configuration_defaults_and_independent_expected_input_override(self):
        self.assertEqual(typeless.validate_user_config(None, None, None), {
            "playback_device": "BlackHole 2ch", "expected_input_device": "Benchmark Input",
            "key": "fn", "trigger": "toggle", "presses": 1, "press_ms": 40})
        hold = typeless.validate_user_config("right_option", "hold", None,
                                             expected_input_device="BlackHole 2ch")
        self.assertEqual((hold["key"], hold["trigger"], hold["presses"], hold["press_ms"]),
                         ("right_option", "hold", None, None))
        self.assertEqual(hold["playback_device"], "BlackHole 2ch")
        with self.assertRaisesRegex(typeless.TypelessError, "fixed to BlackHole"):
            typeless.validate_user_config(None, None, None, playback_device="Speakers")
        self.assertEqual(set(hold), {"playback_device", "expected_input_device", "key", "trigger", "presses", "press_ms"})

    def test_sink_factory_and_prepare_preflight_boundary(self):
        cmd = typeless.sink_command(Path("sink"), Path("/tmp/s"), Path("/tmp/log"))
        self.assertNotIn("--activate", cmd)
        test_cmd = typeless.sink_command(Path("sink"), Path("/tmp/s"), Path("/tmp/log"), no_activate=True)
        self.assertEqual(test_cmd[-1], "--no-activate")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "work"
            driver, sink = Path(temp) / "driver", Path(temp) / "sink"
            driver.write_bytes(b"driver")
            sink.write_bytes(b"sink")
            with patch.object(typeless, "app_identity", return_value={}), \
                 patch.object(typeless, "build_typeless", return_value=(driver, sink)), \
                 patch.object(typeless, "preflight", side_effect=typeless.TypelessError("missing BlackHole")), \
                 patch.object(aasr, "fetch_v2") as fetch:
                with self.assertRaisesRegex(typeless.TypelessError, "missing BlackHole"):
                    typeless.prepare(root, None, None, {})
            fetch.assert_not_called()
            self.assertFalse((root / "audio/data/benchmark.jsonl").exists())

    def test_prepare_normal_orchestration_uses_mocked_external_boundaries(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "work"
            driver, sink = Path(temp) / "driver", Path(temp) / "sink"
            driver.write_bytes(b"driver")
            sink.write_bytes(b"sink")
            official = aasr.read_jsonl(typeless.SAMPLE)
            metadata_rows = []
            for row in official:
                metadata_rows.append({**row, "oral": "fixture reference"})
            for lang in ("en", "zh"):
                for index in range(8):
                    metadata_rows.append({"source_record_id": f"fixture:{lang}:{index}",
                        "audio": f"audio/extra-{lang}-{index}.wav", "language": lang,
                        "scene": "fixture-scene", "voice_id": f"voice-{lang}-{index}",
                        "oral": "pilot reference"})
            metadata = "".join(json.dumps(row) + "\n" for row in metadata_rows).encode()

            def fetch(sample_path, audio_root, out_path, **_kwargs):
                if not (audio_root / "benchmark.jsonl").exists():
                    (audio_root / "benchmark.jsonl").write_bytes(metadata)
                    (audio_root.parent / "metadata").mkdir(mode=0o700)
                    (audio_root.parent / "metadata/sha256sums.txt").write_text("fixture checksum metadata\n")
                index = {row["source_record_id"]: row for row in metadata_rows}
                result = []
                for source in aasr.read_jsonl(sample_path):
                    remote = index[source["source_record_id"]]
                    clip = audio_root / source["audio"]
                    clip.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if not clip.exists():
                        clip.write_bytes(wav_fixture())
                    result.append({"id": clip.stem, "wav": os.path.relpath(clip, out_path.parent),
                        "lang": remote["language"], "reference": remote["oral"],
                        "source_record_id": remote["source_record_id"], "scene": remote["scene"],
                        "voice_id": remote["voice_id"], "sha256": typeless.sha256(clip), "duration_s": 0.1})
                typeless.write_jsonl(out_path.parent, out_path.name, result)
                return result

            with patch.object(typeless, "app_identity", return_value={"bundle_id": "fixture"}), \
                 patch.object(typeless, "build_typeless", return_value=(driver, sink)), \
                 patch.object(typeless, "preflight") as preflight, \
                 patch.object(typeless, "hardware_fingerprint", return_value={"hardware_model": "fixture"}), \
                 patch.object(aasr, "fetch_v2", side_effect=fetch), \
                 patch.object(aasr, "_read_official", side_effect=lambda path, _limit:
                              metadata if path == "data/benchmark.jsonl" else b"fixture checksum metadata\n"), \
                 patch.object(aasr.urllib.request, "build_opener", side_effect=AssertionError("network forbidden")):
                plan = typeless.prepare(root, None, None, {})
            preflight.assert_called_once()
            self.assertEqual(plan["schema_version"], 5)
            self.assertEqual(plan["protocol"]["protocol_version"], "typeless-v2.2")
            self.assertNotIn("audio_preflight", plan)
            self.assertEqual(len(typeless.read_jsonl(root / "v2/samples.jsonl")), 150)
            pilot = typeless.read_jsonl(root / "v2/pilot-samples.jsonl")
            self.assertEqual(len(pilot), 16)
            self.assertFalse({row["source_record_id"] for row in official}
                             & {row["source_record_id"] for row in pilot})
            self.assertEqual(preflight.call_count, 1)

    def test_pilot_selection_and_latest_incomplete_run_blocks_stale_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "v2/pilot/20260101T000000Z-old").mkdir(parents=True, mode=0o700)
            (root / "v2/pilot/20260102T000000Z-new").mkdir(parents=True, mode=0o700)
            for directory in (root / "v2", root / "v2/pilot"):
                os.chmod(directory, 0o700)
            self.assertEqual(typeless._latest_pilot(root).name, "20260102T000000Z-new")
            work = root / "work"
            work.mkdir(mode=0o700)
            v2 = work / "v2"
            v2.mkdir(mode=0o700)
            for run in ("20260101T000000Z-old", "20260102T000000Z-new"):
                (v2 / "pilot" / run).mkdir(parents=True, mode=0o700)
            os.chmod(v2 / "pilot", 0o700)
            typeless.atomic_write(work, "v2/pilot-validation.json", typeless.json_bytes({
                "plan_fingerprint": "fingerprint", "run_id": "20260101T000000Z-old",
                "results_sha256": {"en": "a", "zh": "b"}, "pass": True, "reasons": []}))
            with patch.object(typeless, "validate_plan", return_value=({"fingerprint": "fingerprint"}, Path("d"), Path("s"))):
                with self.assertRaisesRegex(typeless.TypelessError, "latest pilot has no matching PASS"):
                    typeless.run_main(work, resume=False, confirm_pilot=True)

    def test_pilot_stops_after_first_language_warmup_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "work"
            root.mkdir(mode=0o700)
            (root / "v2").mkdir(mode=0o700)
            pilot_rows = fixture_pilot_plan(root)
            partial = write_session_fixture(
                root, "pilot", "20260101T000000Z-interrupted", "en",
                [{"id": "en-w0", "lang": "en", "phase": "warmup", "source_record_id": "fixture:en:warmup:0"}],
                [v2_row("en-w0", phase="warmup")], 3, malformed_results=True)
            partial_results = (partial / "results.jsonl").read_bytes()
            plan = {"fingerprint": "fixture", "protocol": PROTOCOL}
            with patch.object(typeless, "validate_plan", return_value=(plan, Path("d"), Path("s"))), \
                 patch.object(typeless, "execute_session", return_value=(2, root, [])) as execute:
                self.assertEqual(typeless.pilot(root), 2)
            execute.assert_called_once()
            self.assertEqual(execute.call_args.kwargs["lang"], "en")
            self.assertEqual(len(execute.call_args.kwargs["warmup_rows"]), 3)
            self.assertEqual(len(execute.call_args.kwargs["scored_rows"]), 5)
            self.assertEqual((partial / "results.jsonl").read_bytes(), partial_results)

    def test_completed_resume_does_not_create_an_empty_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "work"
            root.mkdir(mode=0o700)
            (root / "v2/main/existing").mkdir(parents=True, mode=0o700)
            (root / "v2/pilot/latest/en").mkdir(parents=True, mode=0o700)
            (root / "v2/pilot/latest/zh").mkdir(parents=True, mode=0o700)
            for path in (root / "v2", root / "v2/main", root / "v2/pilot", root / "v2/pilot/latest",
                         root / "v2/pilot/latest/en", root / "v2/pilot/latest/zh"):
                os.chmod(path, 0o700)
            official = [{"id": "en-one", "lang": "en"}, {"id": "zh-one", "lang": "zh"}]
            typeless.write_jsonl(root, "v2/samples.jsonl", official)
            typeless.write_jsonl(root, "v2/pilot-samples.jsonl", [])
            hashes = {}
            for lang in ("en", "zh"):
                result = root / f"v2/pilot/latest/{lang}/results.jsonl"
                result.write_text("fixture\n")
                os.chmod(result, 0o600)
                hashes[lang] = typeless.sha256(result)
            typeless.atomic_write(root, "v2/pilot-validation.json", typeless.json_bytes({
                "pass": True, "plan_fingerprint": "fixture", "run_id": "latest", "results_sha256": hashes}))
            plan = {"fingerprint": "fixture", "protocol": PROTOCOL}
            attempts = {lang: [v2_row(f"{lang}-one", lang=lang)] for lang in ("en", "zh")}
            with patch.object(typeless, "validate_plan", return_value=(plan, Path("d"), Path("s"))), \
                 patch.object(typeless, "_validated_pilot", return_value=({}, {})), \
                 patch.object(typeless, "_load_sessions", return_value=[]), \
                 patch.object(typeless, "_session_attempts", side_effect=lambda _sessions, lang: attempts[lang]), \
                 patch.object(typeless, "execute_session") as execute:
                self.assertEqual(typeless.run_main(root, resume=True, confirm_pilot=True), 0)
            execute.assert_not_called()
            self.assertEqual([path.name for path in (root / "v2/main").iterdir()], ["existing"])

    def test_source_package_matches_shared_build_list_and_excludes_memory_sampler(self):
        source_lines = [line.split(maxsplit=1)[1] for line in (E1 / "typeless-swift-sources.txt").read_text().splitlines()]
        self.assertNotIn("Sources/Driver/MemorySampler.swift", source_lines)
        with tempfile.TemporaryDirectory() as temp:
            package = package_typeless.build(Path(temp).resolve() / "source.zip")
            with ZipFile(package) as archive:
                self.assertEqual(set(archive.namelist()), set(package_typeless.ALLOWLIST))
                for source in source_lines:
                    self.assertIn("code/e1/" + source, archive.namelist())
                self.assertNotIn("code/e1/Sources/Driver/MemorySampler.swift", archive.namelist())
                self.assertNotIn("code/e1/hardware/v214.py", archive.namelist())

    def test_strict_driver_rejects_memory_and_non_strict_cli_without_keys(self):
        driver = typeless.BUILD / "e1-driver"
        self.assertTrue(driver.is_file())
        memory = subprocess.run([str(driver), "mem"], capture_output=True, text=True)
        legacy_run = subprocess.run([str(driver), "run"], capture_output=True, text=True)
        self.assertNotEqual(memory.returncode, 0)
        self.assertNotIn("mem --app", memory.stderr + memory.stdout)
        self.assertNotEqual(legacy_run.returncode, 0)
        self.assertIn("only strict Typeless", legacy_run.stderr)

    def test_product_failures_are_resumable_and_invalid_attempts_are_not(self):
        rows = [v2_row("success"), v2_row("empty", status="empty", final_text=""),
                v2_row("timeout", status="timeout", final_text="partial"),
                v2_row("invalid", focus_lost=True)]
        self.assertEqual(typeless._valid_product_ids(rows, PROTOCOL), {"success", "empty", "timeout"})


class SmokeAndSessionPolicyTests(unittest.TestCase):
    def test_smoke_rejects_zero_extra_and_wrong_rows_and_accepts_one_valid_row(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "work"
            root.mkdir(mode=0o700)
            (root / "v2").mkdir(mode=0o700)
            pilot_rows = []
            for lang in ("en", "zh"):
                for index in range(3):
                    pilot_rows.append({"id": f"{lang}-w{index}", "lang": lang, "pilot_phase": "warmup",
                                       "duration_s": 0.1, "source_record_id": f"{lang}-w{index}"})
                for index in range(5):
                    pilot_rows.append({"id": f"{lang}-s{index}", "lang": lang, "pilot_phase": "scored",
                                       "duration_s": 0.2 + index, "source_record_id": f"{lang}-s{index}",
                                       "reference": "hello"})
            typeless.write_jsonl(root, "v2/pilot-samples.jsonl", pilot_rows)
            plan = {"protocol": PROTOCOL}
            expected = "en-s0"
            responses = [
                (0, root, [v2_row(expected, deadline_base_s=15, duration_s=0.2)]),
                (0, root, []),
                (0, root, [v2_row(expected, deadline_base_s=15, duration_s=0.2),
                           v2_row(expected, deadline_base_s=15, duration_s=0.2)]),
                (0, root, [v2_row("unexpected", deadline_base_s=15, duration_s=0.2)]),
            ]
            with patch.object(typeless, "validate_plan", return_value=(plan, Path("driver"), Path("sink"))), \
                 patch.object(typeless, "execute_session", side_effect=responses) as execute:
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(typeless.smoke(root, "en"), 0)
                    self.assertEqual(typeless.smoke(root, "en"), 1)
                    self.assertEqual(typeless.smoke(root, "en"), 1)
                    self.assertEqual(typeless.smoke(root, "en"), 1)
            self.assertEqual(execute.call_count, 4)
            self.assertIn("status=complete", output.getvalue())
            self.assertIn("late_write=False", output.getvalue())
            self.assertIn("first_wait_ms=500.0", output.getvalue())
            self.assertIn("final_wait_ms=1000.0", output.getvalue())
            self.assertEqual(execute.call_args.kwargs["scored_rows"][0]["id"], expected)

    def test_normal_and_exit4_outcomes_are_accepted_but_failed_warmup_is_discarded(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            pilot_rows = fixture_pilot_plan(root)
            warmups = [row for row in pilot_rows if row["lang"] == "en" and row["pilot_phase"] == "warmup"]
            official = [fixture_sample(root, ident, "en", f"src-{ident}")
                        for ident in ("normal-success", "accepted-success", "accepted-timeout",
                                      "not-attempted", "discarded-success")]
            typeless.write_jsonl(root, "v2/samples.jsonl", official)

            def session_manifest(run_id, ids):
                scored = [row for row in official if row["id"] in ids]
                return typeless.phase_manifest(scored, warmups, root, root / f"v2/main/{run_id}/en")[0]

            success_row = v2_row("normal-success")
            warm_rows = [v2_row(row["id"], phase="warmup") for row in warmups]
            write_session_fixture(root, "main", "normal", "en",
                                  session_manifest("normal", ["normal-success"]),
                                  warm_rows + [success_row], 0)
            failure_manifest = session_manifest("product-failure", ["accepted-success", "accepted-timeout"])
            write_session_fixture(root, "main", "product-failure", "en", failure_manifest,
                                  warm_rows + [v2_row("accepted-success"),
                                               v2_row("accepted-timeout", status="timeout", final_text="partial")], 4)
            warm_failure = v2_row(warmups[1]["id"], lang="en", phase="warmup", status="empty", final_text="")
            write_session_fixture(root, "main", "warmup-failure", "en",
                                  session_manifest("warmup-failure", ["not-attempted"]),
                                  [warm_rows[0], warm_failure], 4)
            sessions = typeless._load_sessions(root, "v2/main", "fixture")
            warm_discard = next(session for session in sessions if session["run_id"] == "warmup-failure")
            self.assertEqual((warm_discard["disposition"], warm_discard["discard_reason"], warm_discard["rows"]),
                             ("discarded", "warmup_failure", []))
            accepted = typeless._session_attempts(sessions, "en")
            accepted_ids = typeless._valid_product_ids(accepted, PROTOCOL)
            self.assertEqual(accepted_ids, {"normal-success", "accepted-success", "accepted-timeout"})
            official_ids = {row["id"] for row in official}
            self.assertEqual(official_ids - accepted_ids, {"not-attempted", "discarded-success"})

    def test_abnormal_exit_and_missing_receipts_discard_without_parsing_partial_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            expected_reasons = {1: "startup_failure", 2: "driver_fault", 3: "interference",
                                130: "interrupted", -9: "interrupted", 77: "unknown_exit"}
            for index, (code, reason) in enumerate(expected_reasons.items()):
                item = {"id": f"partial-{index}", "lang": "en", "phase": "scored",
                        "source_record_id": f"src-{index}"}
                session_dir = write_session_fixture(root, "main", f"abnormal-{index}", "en", [item],
                                                    [v2_row(item["id"])], code, malformed_results=True,
                                                    wrong_results_hash=True)
                result_path = session_dir / "results.jsonl"
                before = result_path.read_bytes()
                sessions = typeless._load_sessions(root, "v2/main", "fixture")
                session = next(row for row in sessions if row["run_id"] == f"abnormal-{index}")
                self.assertEqual((session["disposition"], session["discard_reason"], session["rows"]),
                                 ("discarded", reason, []))
                self.assertEqual(result_path.read_bytes(), before)

            item = {"id": "unsealed", "lang": "en", "phase": "scored", "source_record_id": "src-unsealed"}
            unsealed = write_session_fixture(root, "main", "unsealed", "en", [item], [v2_row("unsealed")],
                                             3, sealed=False, malformed_results=True)
            missing = write_session_fixture(root, "main", "missing-receipt", "zh",
                                            [{"id": "orphan", "lang": "zh", "phase": "scored",
                                              "source_record_id": "src-orphan"}],
                                            [v2_row("orphan", lang="zh")], 3,
                                            include_receipt=False, malformed_results=True)
            sessions = typeless._load_sessions(root, "v2/main", "fixture")
            by_run = {row["run_id"]: row for row in sessions}
            self.assertEqual((by_run["unsealed"]["discard_reason"], by_run["unsealed"]["rows"]),
                             ("interrupted", []))
            self.assertEqual((by_run["missing-receipt"]["discard_reason"],
                              by_run["missing-receipt"]["rows"]), ("startup_failure", []))
            self.assertTrue((unsealed / "results.jsonl").exists())
            self.assertTrue((missing / "results.jsonl").exists())

    def test_accepted_receipts_with_bad_hash_or_row_order_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            pilot_rows = fixture_pilot_plan(root)
            warmups = [row for row in pilot_rows if row["lang"] == "en" and row["pilot_phase"] == "warmup"]
            item = fixture_sample(root, "expected", "en", "src-expected")
            typeless.write_jsonl(root, "v2/samples.jsonl", [item])
            manifest = typeless.phase_manifest([item], warmups, root, root / "v2/main/bad-hash/en")[0]
            rows = [v2_row(row["id"], phase="warmup") for row in warmups] + [v2_row("expected")]
            write_session_fixture(root, "main", "bad-hash", "en", manifest, rows, 0, wrong_results_hash=True)
            with self.assertRaisesRegex(typeless.TypelessError, "results changed"):
                typeless._load_sessions(root, "v2/main", "fixture")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            pilot_rows = fixture_pilot_plan(root)
            warmups = [row for row in pilot_rows if row["lang"] == "en" and row["pilot_phase"] == "warmup"]
            item = fixture_sample(root, "expected", "en", "src-expected")
            typeless.write_jsonl(root, "v2/samples.jsonl", [item])
            manifest = typeless.phase_manifest([item], warmups, root, root / "v2/main/bad-order/en")[0]
            rows = [v2_row(row["id"], phase="warmup") for row in warmups] + [v2_row("wrong-id")]
            write_session_fixture(root, "main", "bad-order", "en", manifest, rows, 0)
            with self.assertRaisesRegex(typeless.TypelessError, "provenance"):
                typeless._load_sessions(root, "v2/main", "fixture")

    def test_completed_receipts_without_hash_or_results_fail_closed(self):
        for failure in ("missing_hash", "missing_results"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                pilot_rows = fixture_pilot_plan(root)
                warmups = [row for row in pilot_rows if row["lang"] == "en" and row["pilot_phase"] == "warmup"]
                item = fixture_sample(root, "expected", "en", "src-expected")
                typeless.write_jsonl(root, "v2/samples.jsonl", [item])
                manifest = typeless.phase_manifest([item], warmups, root, root / "v2/main/complete/en")[0]
                results = [v2_row(row["id"], phase="warmup") for row in warmups] + [v2_row("expected")]
                session = write_session_fixture(root, "main", "complete", "en", manifest, results, 0)
                if failure == "missing_hash":
                    receipt_path = session / "session.json"
                    receipt = json.loads(receipt_path.read_text())
                    del receipt["results_sha256"]
                    typeless.atomic_write(root, "v2/main/complete/en/session.json",
                                          typeless.json_bytes(receipt), replace=True)
                    message = "completed session receipt has no results hash"
                else:
                    (session / "results.jsonl").unlink()
                    message = "accepted session results are missing"
                with self.assertRaisesRegex(typeless.TypelessError, message):
                    typeless._load_sessions(root, "v2/main", "fixture")

    def test_resume_replays_discarded_ids_but_keeps_accepted_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "work"
            root.mkdir(mode=0o700)
            (root / "v2").mkdir(mode=0o700)
            receipt = {"fixture": True}
            typeless.atomic_write(root, "v2/pilot-validation.json", typeless.json_bytes(receipt))
            pilot_hash = typeless.sha256(root / "v2/pilot-validation.json")
            pilot_rows = fixture_pilot_plan(root)
            official = [fixture_sample(root, ident, "en", f"src-{ident}")
                        for ident in ("accepted-timeout", "discarded-success", "new-sample")]
            typeless.write_jsonl(root, "v2/samples.jsonl", official)
            warmups = [row for row in pilot_rows if row["lang"] == "en" and row["pilot_phase"] == "warmup"]
            accepted_item = official[0]
            accepted_manifest = typeless.phase_manifest([accepted_item], warmups, root,
                                                        root / "v2/main/accepted-run/en")[0]
            accepted_results = [v2_row(row["id"], phase="warmup") for row in warmups]
            accepted_results.append(v2_row("accepted-timeout", status="timeout", final_text="partial"))
            write_session_fixture(root, "main", "accepted-run", "en", accepted_manifest,
                                  accepted_results, 4)
            discarded_item = {**official[1], "phase": "scored"}
            write_session_fixture(root, "main", "discarded-run", "en", [discarded_item],
                                  [v2_row("discarded-success")], 3, malformed_results=True)
            for session in typeless._load_sessions(root, "v2/main", "fixture"):
                if session["metadata"]:
                    session["metadata"]["pilot_validation_sha256"] = pilot_hash
                    typeless.atomic_write(root,
                        f"v2/main/{session['run_id']}/en/session.json", typeless.json_bytes(session["metadata"]),
                        replace=True)
            plan = {"fingerprint": "fixture", "protocol": PROTOCOL}
            captured = []
            with patch.object(typeless, "validate_plan", return_value=(plan, Path("driver"), Path("sink"))), \
                 patch.object(typeless, "_validated_pilot", return_value=({}, {})), \
                 patch.object(typeless, "execute_session", side_effect=lambda *args, **kwargs:
                              (captured.append(kwargs) or (0, root, []))):
                self.assertEqual(typeless.run_main(root, resume=True, confirm_pilot=True), 0)
            self.assertEqual([row["id"] for row in captured[0]["scored_rows"]],
                             ["discarded-success", "new-sample"])
            self.assertEqual(captured[0]["pilot_validation_sha256"], pilot_hash)

    def test_llmcheck_receipt_summarizes_real_bilingual_rows_and_rejects_calibration_mismatch(self):
        for mismatch in (None, "short_text_length", "short_observe_end"):
            with self.subTest(calibration_mismatch=mismatch), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve() / "work"
                root.mkdir(mode=0o700)
                fixture_valid_pilot(root, calibration_mismatch=mismatch)
                plan = {"fingerprint": "fixture", "protocol": PROTOCOL}
                output = io.StringIO()
                with patch.object(typeless, "validate_plan", return_value=(plan, Path("d"), Path("s"))), \
                     redirect_stdout(output):
                    result = typeless.llmcheck(root)
                receipt = json.loads((root / "v2/pilot-validation.json").read_text())
                self.assertEqual(result, 1 if mismatch else 0)
                self.assertEqual(receipt["pass"], not mismatch)
                self.assertEqual(receipt["run_id"], "pilot-run")
                self.assertEqual(receipt["plan_fingerprint"], "fixture")
                self.assertEqual(receipt["summary"]["results_sha256"], receipt["results_sha256"])
                self.assertEqual(set(receipt["results_sha256"]), {"en", "zh"})
                self.assertEqual(receipt["summary"]["counts_by_language"], {
                    "en": {"warmups": 3, "scored": 5}, "zh": {"warmups": 3, "scored": 5}})
                self.assertEqual(receipt["summary"]["settle_windows_s"], [3, 5, 10, 15])
                self.assertEqual(receipt["summary"]["scored_rows_with_late_mutation_or_calibration_mismatch"],
                                 1 if mismatch else 0)
                if mismatch:
                    self.assertIn("pilot_calibration_mismatch: sample=en-s0 window=3s", output.getvalue())
                    self.assertIn("recorded_final_last_mutation_ms=1000.0", output.getvalue())
                else:
                    formal_session = root / "v2/main/formal-run/en"
                    formal_session.mkdir(parents=True, mode=0o700)
                    for directory in (root / "v2/main", root / "v2/main/formal-run", formal_session):
                        os.chmod(directory, 0o700)
                    before = (root / "v2/pilot-validation.json").read_bytes()
                    with patch.object(typeless, "validate_plan", return_value=(
                            plan, Path("d"), Path("s"))):
                        self.assertEqual(typeless.llmcheck(root), 0)
                    self.assertEqual((root / "v2/pilot-validation.json").read_bytes(), before)

    def test_pack_exports_only_matching_pilot_receipt_and_aggregate_discards(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "work"
            root.mkdir(mode=0o700)
            fixture_valid_pilot(root)
            os.chmod(root, 0o700)
            manifest = [{"id": "one", "source_record_id": "src-one", "lang": "en", "reference": "hello world"},
                        {"id": "two", "source_record_id": "src-two", "lang": "zh", "reference": "你好"}]
            typeless.write_jsonl(root, "v2/samples.jsonl", manifest)
            plan = {"fingerprint": "fixture", "protocol": PROTOCOL,
                    "dataset": {"name": "fixture", "revision": "pinned"},
                    "sample_sha256": "a" * 64, "metadata_sha256": "b" * 64,
                    "audio_hashes": {"one": "c" * 64, "two": "d" * 64},
                    "source_hashes": {"runner": "e" * 64}, "driver_sha256": "f" * 64,
                    "sink_sha256": "0" * 64, "typeless": {"version": "fixture"},
                    "hardware": {"hardware_model": "fixture"},
                    "config": typeless.validate_user_config(None, None, None), "declarations": {}}
            with patch.object(typeless, "validate_plan", return_value=(plan, Path("d"), Path("s"))):
                self.assertEqual(typeless.llmcheck(root), 0)
            pilot_validation = json.loads((root / "v2/pilot-validation.json").read_text())
            pilot_sha = typeless.sha256(root / "v2/pilot-validation.json")
            discarded_text = "DISCARDED_PRIVATE_TEXT"
            discarded_item = {"id": "discarded", "lang": "en", "phase": "scored",
                              "source_record_id": "src-discarded"}
            session_dir = write_session_fixture(root, "main", "discarded-en", "en", [discarded_item],
                                                [v2_row("discarded", final_text=discarded_text)], 130)
            metadata = json.loads((session_dir / "session.json").read_text())
            metadata["pilot_validation_sha256"] = pilot_sha
            typeless.atomic_write(root, "v2/main/discarded-en/en/session.json", typeless.json_bytes(metadata),
                                  replace=True)
            missing_item = {"id": "missing", "lang": "zh", "phase": "scored", "source_record_id": "src-missing"}
            write_session_fixture(root, "main", "discarded-zh", "zh", [missing_item],
                                  [v2_row("missing", lang="zh", final_text=discarded_text)], 3,
                                  include_receipt=False)
            good = [v2_row("one", final_text="hello world"), v2_row("two", lang="zh", final_text="你好")]
            bad = dict(v2_row("one", final_text="PRIVATE_CONTAMINATED_TEXT"), driver_fault=True,
                       driver_fault_reason="/Users/private/secret.log", argv=["--token", "SECRET"],
                       raw_snapshot="RAW_SINK_SECRET")
            bad["event_timing"] = [{"event": "text", "t": 10, "seq": 0, "text": "RAW_EVENT_SECRET"}]
            rows = {"en": [bad, good[0]], "zh": [good[1]]}
            with patch.object(typeless, "validate_plan", return_value=(plan, Path("d"), Path("s"))), \
                 patch.object(typeless, "_session_attempts", side_effect=lambda _sessions, lang: rows[lang]):
                output = typeless.pack(root)
            with ZipFile(output) as archive:
                self.assertEqual(set(archive.namelist()), {"about.json", "results.json"})
                payload = "".join(archive.read(name).decode() for name in archive.namelist())
                self.assertIn("hello world", payload)
                for secret in ("PRIVATE_CONTAMINATED_TEXT", "/Users/private/secret.log", "SECRET",
                               "RAW_SINK_SECRET", "RAW_EVENT_SECRET", "PILOT_PRIVATE_EN_TEXT",
                               "试点私密中文文本"):
                    self.assertNotIn(secret, payload)
                results = json.loads(archive.read("results.json"))
                self.assertEqual(results["rows"][0]["outcome"]["final_text"], "hello world")
                self.assertIn("driver_fault", results["rows"][0]["invalid_attempts"][0]["invalid_reasons"])
                about = json.loads(archive.read("about.json"))
                self.assertEqual(about["pilot_validation"], pilot_validation["summary"])
                self.assertEqual(about["discarded_sessions"], {
                    "en": {"interrupted": 1}, "zh": {"startup_failure": 1}})
                self.assertNotIn(discarded_text, payload)

    def test_pack_rejects_stale_pilot_receipt(self):
        receipts = [
            {"pass": True, "plan_fingerprint": "fixture", "run_id": "20260101T000000Z-old"},
            {"pass": False, "plan_fingerprint": "fixture", "run_id": "20260102T000000Z-latest"},
        ]
        for receipt in receipts:
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve() / "work"
                (root / "v2/pilot/20260102T000000Z-latest").mkdir(parents=True, mode=0o700)
                os.chmod(root, 0o700)
                os.chmod(root / "v2", 0o700)
                os.chmod(root / "v2/pilot", 0o700)
                typeless.atomic_write(root, "v2/pilot-validation.json", typeless.json_bytes(receipt))
                with patch.object(typeless, "validate_plan", return_value=(
                        {"fingerprint": "fixture"}, Path("d"), Path("s"))):
                    with self.assertRaisesRegex(typeless.TypelessError, "latest pilot has no matching PASS"):
                        typeless.pack(root)


class SinkIPCTests(unittest.TestCase):
    @unittest.skipUnless((typeless.BUILD / "E1Sink.app/Contents/MacOS/e1-sink").is_file(),
                         "build the strict Typeless Sink before this integration test")
    def test_real_sink_no_activate_ipc_lifecycle_and_permissions(self):
        with tempfile.TemporaryDirectory(dir="/private/tmp") as temp:
            directory = Path(temp)
            os.chmod(directory, 0o700)
            sock = directory / "s"
            log = directory / "sink.log"
            log.touch(mode=0o600)
            os.chmod(log, 0o600)
            sink = typeless.BUILD / "E1Sink.app/Contents/MacOS/e1-sink"
            command = typeless.sink_command(sink, sock, log, no_activate=True)
            with log.open("ab") as output:
                proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                                        stderr=subprocess.STDOUT, close_fds=True)
            try:
                try:
                    typeless.wait_sink(sock, proc, log, log, timeout=5)
                except typeless.TypelessError:
                    text = log.read_text(errors="replace") if log.exists() else ""
                    if proc.poll() is not None and any(token in text.lower()
                            for token in ("window server", "no gui session", "connection invalid")):
                        self.skipTest("Mac graphical session is unavailable for the real Sink IPC test")
                    raise
                self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
                self.assertEqual(sock.lstat().st_mode & 0o777, 0o600)
                self.assertEqual(log.stat().st_mode & 0o777, 0o600)
                with typeless.socket.socket(typeless.socket.AF_UNIX, typeless.socket.SOCK_STREAM) as client:
                    client.settimeout(2)
                    client.connect(str(sock))
                    stream = client.makefile("rb")

                    def send(line):
                        client.sendall(line.encode() + b"\n")
                        return stream.readline(4097).decode().strip()

                    self.assertEqual(send("ping"), f"ok {proc.pid}")
                    self.assertRegex(send("status"), r"^ok key=[01]$")
                    self.assertRegex(send("clear fixture-1"), r"^ok [0-9]+ key=[01]$")
                    self.assertRegex(send("mark fixture-1 end"), r"^ok [0-9]+$")
                    self.assertTrue(send("type no-keys-sent").startswith("err command disabled"))
                    self.assertTrue(send("text").startswith("err command disabled"))
                    self.assertEqual(send("quit"), "ok")
                    stream.close()
                self.assertEqual(proc.wait(timeout=5), 0)
                self.assertIn('"event":"start"', log.read_text())
            finally:
                typeless.quit_sink(sock, proc)


if __name__ == "__main__":
    unittest.main()
