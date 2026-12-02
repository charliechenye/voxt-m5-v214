"""Offline boundary and scoring fixtures for Typeless Part 6."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
from zipfile import ZipFile

E1 = Path(__file__).resolve().parents[1]
REPO = E1.parents[1]
sys.path.insert(0, str(E1))
sys.path.insert(0, str(E1 / "hardware"))

import package_typeless
import typeless
try:
    import run_cells
except ModuleNotFoundError:
    run_cells = None

aasr = typeless.aasr_sample
score = typeless.score


def wav_fixture(seconds=0.1):
    rate, channels, bits = 16000, 1, 16
    data = b"\0" * int(rate * channels * (bits // 8) * seconds)
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * bits // 8,
                      channels * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


class SampleBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "audio/data").mkdir(parents=True)
        (self.root / "v2").mkdir()
        self.wav = wav_fixture()

    def tearDown(self):
        self.temp.cleanup()

    def _fixture_files(self, audio="audio/clip.wav", remote_audio=None, fetch_bytes=None):
        sample = self.root / "sample.jsonl"
        item = {"source_record_id": "fixture:1", "audio": audio, "language": "en",
                "scene": "academic", "voice_id": "voice-a"}
        sample.write_text(json.dumps(item) + "\n")
        remote = dict(item, audio=remote_audio or audio, oral="A fixture sentence.")
        data = fetch_bytes if fetch_bytes is not None else self.wav
        relative = "data/" + remote["audio"]
        checksums = f"{hashlib.sha256(data).hexdigest()} {relative}\n".encode()
        return sample, json.dumps(remote).encode() + b"\n", checksums, {relative: data}

    def test_audio_path_grammar_rejects_traversal_and_url_forms(self):
        self.assertEqual(aasr.validate_v2_audio("audio/a_1.wav"), "audio/a_1.wav")
        for value in ("../x.wav", "/audio/x.wav", "audio/../x.wav", "audio/x.wav?x=1",
                      "audio/x.wav#f", "audio\\x.wav", "audio/%2e%2e.wav", "audio/x.mp3"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                aasr.validate_v2_audio(value)

    def test_pinned_metadata_download_writes_private_cache_and_manifest(self):
        sample, metadata, checksums, files = self._fixture_files()
        calls = []

        def fetcher(relative, limit):
            calls.append(relative)
            self.assertLessEqual(limit, 128 * 1024 * 1024)
            return files[relative]

        rows = aasr.fetch_v2(sample, self.root / "audio/data", self.root / "v2/manifest.jsonl",
                             metadata_bytes=metadata, checksums_bytes=checksums, fetcher=fetcher)
        clip = self.root / "audio/data/audio/clip.wav"
        manifest = self.root / "v2/manifest.jsonl"
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sha256"], hashlib.sha256(self.wav).hexdigest())
        self.assertEqual(rows[0]["duration_s"], 0.1)
        self.assertEqual(calls, ["data/audio/clip.wav"])
        self.assertEqual(clip.read_bytes(), self.wav)
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(clip.stat().st_mode & 0o777, 0o600)

    def test_bad_pinned_metadata_is_rejected_before_download_or_manifest_write(self):
        sample, metadata, checksums, files = self._fixture_files(remote_audio="audio/other.wav")
        calls = []
        with self.assertRaisesRegex(ValueError, "metadata mismatch"):
            aasr.fetch_v2(sample, self.root / "audio/data", self.root / "v2/manifest.jsonl",
                           metadata_bytes=metadata, checksums_bytes=checksums,
                           fetcher=lambda *args: calls.append(args) or files["data/audio/other.wav"])
        self.assertEqual(calls, [])
        self.assertFalse((self.root / "v2/manifest.jsonl").exists())
        self.assertFalse((self.root / "audio/data/audio/other.wav").exists())

    def test_bad_sample_path_and_symlink_cache_are_rejected_without_writes(self):
        sample, _, _, _ = self._fixture_files(audio="audio/../secret.wav")
        calls = []
        with self.assertRaisesRegex(ValueError, "unsafe AASR audio path"):
            aasr.fetch_v2(sample, self.root / "audio/data", self.root / "v2/manifest.jsonl",
                           metadata_bytes=b"", checksums_bytes=b"", fetcher=lambda *a: calls.append(a))
        self.assertEqual(calls, [])
        sample.write_text(json.dumps({"source_record_id": "fixture:1", "audio": "audio/clip.wav",
                                      "language": "en", "scene": "academic", "voice_id": "voice-a"}) + "\n")
        (self.root / "audio/data").rmdir()
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "audio/data").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            aasr.fetch_v2(self.root / "sample.jsonl", self.root / "audio/data", self.root / "v2/out.jsonl",
                           metadata_bytes=b"", checksums_bytes=b"")

    def test_checksum_failure_does_not_replace_existing_cache(self):
        sample, metadata, checksums, files = self._fixture_files()
        cached = self.root / "audio/data/audio/clip.wav"
        cached.parent.mkdir(parents=True)
        original = b"prior damaged cache kept for diagnosis"
        cached.write_bytes(original)
        wrong = b"not the pinned WAV"
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            aasr.fetch_v2(sample, self.root / "audio/data", self.root / "v2/manifest.jsonl",
                           metadata_bytes=metadata, checksums_bytes=checksums,
                           fetcher=lambda relative, limit: wrong)
        self.assertEqual(cached.read_bytes(), original)
        self.assertFalse(list(cached.parent.glob(".e1-*.part")))

    def test_fixed_official_manifest_is_unchanged(self):
        raw = (REPO / "data/e1/aasr-test.jsonl").read_bytes()
        rows = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(hashlib.sha256(raw).hexdigest(), "fad6234189f65fbc7890fcf4bd3a3203c454de782dfa7e90de46ce4b60eec52d")
        self.assertEqual(len(rows), 150)
        self.assertEqual([sum(row["language"] == lang for row in rows) for lang in ("en", "zh")], [67, 83])
        self.assertEqual(len({row["source_record_id"] for row in rows}), 150)
        self.assertTrue(all(row["audio"].startswith("audio/") and row["audio"].endswith(".wav") for row in rows))


class V2ScoringTests(unittest.TestCase):
    def setUp(self):
        self.manifest = [
            {"id": "en-early", "source_record_id": "src-en-1", "lang": "en", "reference": "hello world"},
            {"id": "en-late", "source_record_id": "src-en-2", "lang": "en", "reference": "good morning"},
            {"id": "zh-empty", "source_record_id": "src-zh-1", "lang": "zh", "reference": "你好世界"},
            {"id": "zh-timeout", "source_record_id": "src-zh-2", "lang": "zh", "reference": "今天天气很好"},
        ]

    @staticmethod
    def result(ident, lang, status, text, tstop=10_000_000_000, tlast=10_000_000_000,
               **extra):
        settled = status == "complete"
        deadline = tstop + 60_100_000_000
        text_events = ([{"event": "text", "t": tlast, "seq": 0,
                         "text_length": len(text.encode("utf-8")), "focus": None}] if text else [])
        return {"id": ident, "lang": lang, "phase": "scored", "status": status,
                "final_text": text, "driver_fault": False, "operator_abort": False,
                "dry_run": False, "t_clear": tstop - 3_000_000_000,
                "t_keydown": tstop - 2_500_000_000,
                "t_audio_start": tstop - 2_400_000_000,
                "t_content_end_est": tstop - 800_000_000,
                "t_audio_end": tstop - 700_000_000,
                "t_stop": tstop, "t_last": tlast if text else None, "t_first": tlast if text else None,
                "observe_end": max(tlast, tstop) + 3_000_000_000 if settled else deadline,
                "deadline": deadline, "settled": settled, "n_changes": len(text_events),
                "n_changes_before_stop": sum(event["t"] < tstop for event in text_events),
                "n_changes_before_keydown": 0, "late_changes_prev": 0,
                "late_changes_after_observe": 0,
                "audio_duration_s": 0.1, "padded_duration_s": 2.1,
                "early_output": bool(text_events and tlast < tstop),
                "pre_content_end_output": bool(text_events and tlast < tstop - 800_000_000),
                "event_timing": text_events, **extra}

    def test_signed_early_wait_clamp_medians_denominators_and_timeout_quality(self):
        rows = [
            self.result("en-early", "en", "complete", "hello world", tlast=9_500_000_000),
            self.result("en-late", "en", "complete", "good morning", tlast=11_000_000_000),
            self.result("zh-empty", "zh", "empty", ""),
            self.result("zh-timeout", "zh", "timeout", "今天"),
        ]
        self.assertEqual(score.v2_timing(rows[0])["signed_final_ms"], -500)
        self.assertEqual(score.v2_timing(rows[0])["wait_final_ms"], 0)
        report = score.score_v2(self.manifest, rows)
        self.assertEqual(report["all"]["success_count"], 2)
        self.assertEqual(report["all"]["empty_count"], 1)
        self.assertEqual(report["all"]["timeout_count"], 1)
        self.assertEqual(report["all"]["valid_measured"], 4)
        self.assertEqual(report["all"]["final_latency_ms"]["p50"], 500)
        self.assertEqual(report["all"]["final_latency_ms"]["p95"], 1000)
        self.assertIsNone(report["per_lang"]["zh"]["final_latency_ms"]["p50"])
        self.assertEqual(report["per_lang"]["zh"]["timeout_partial_quality_only"]["sample_count"], 1)
        self.assertIsNone(report["all"]["complete_run_success_rate_150"])

    def test_invalid_focus_and_duplicate_valid_outcome_are_not_silent(self):
        invalid = self.result("en-early", "en", "complete", "wrong", focus_lost=True)
        self.assertEqual(score.v2_attempt_class(invalid)["class"], "invalid")
        valid = self.result("en-early", "en", "complete", "hello world")
        second = self.result("en-early", "en", "complete", "hello world")
        with self.assertRaisesRegex(ValueError, "duplicate valid product outcomes"):
            score.score_v2(self.manifest, [valid, second])
        dry = self.result("en-early", "en", "complete", "hello world", dry_run=True)
        self.assertEqual(score.v2_attempt_class(dry)["class"], "invalid")
        invalid_only = score.score_v2(self.manifest[:1], [invalid])
        self.assertEqual(invalid_only["all"]["missing_count"], 0)
        self.assertEqual(invalid_only["all"]["unresolved_count"], 1)
        self.assertEqual(invalid_only["missing_ids"], [])
        self.assertEqual(invalid_only["unresolved_ids"], ["en-early"])

    def test_paired_v2_uses_source_record_id_and_reports_protocol_mismatch(self):
        left_manifest = [{"id": "a", "source_record_id": "same-source", "lang": "en", "reference": "hello"}]
        right_manifest = [{"id": "b", "source_record_id": "same-source", "lang": "en", "reference": "hello"}]
        left = self.result("a", "en", "complete", "hello", tlast=11_000_000_000)
        right = self.result("b", "en", "complete", "hello", tlast=12_000_000_000)
        left_protocol = {"protocol_version": "v2", "stop_definition": "hold key-up",
                         "pre_silence_s": 1.5, "post_silence_s": 0.5,
                         "settle_s": 3, "deadline_base_s": 60}
        right_protocol = dict(left_protocol, settle_s=15)
        right.update({"observe_end": 27_000_000_000})
        report = score.paired_v2(left_manifest, [left], right_manifest, [right],
                                 left_protocol, right_protocol)
        self.assertFalse(report["comparable"])
        self.assertEqual(report["paired_n"], 1)
        self.assertIn("settle_s", report["protocol_mismatches"])
        self.assertIsNone(report["right_minus_left_final_wait_ms_p50"])
        right_same_protocol = dict(right, observe_end=15_000_000_000)
        comparable = score.paired_v2(left_manifest, [left], right_manifest, [right_same_protocol],
                                     left_protocol, left_protocol)
        self.assertTrue(comparable["comparable"])
        self.assertEqual(comparable["right_minus_left_final_wait_ms_p50"], 1000)

    def test_v1_outcome_semantics_are_unchanged(self):
        row = {"status": "complete", "t_last": 9, "t_stop": 10, "contamination": []}
        self.assertEqual(score.outcome(row), "early")


class PilotAndSourceIsolationTests(unittest.TestCase):
    def test_pilot_selection_is_deterministic_round_robin_and_disjoint(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data").mkdir()
            rows = []
            for lang in ("en", "zh"):
                for index in range(16):
                    rows.append({"source_record_id": f"fixture-{lang}-{index}",
                                 "audio": f"audio/{lang}-{index}.wav", "language": lang,
                                 "scene": f"scene-{index % 3}", "voice_id": f"v-{lang}-{index}"})
            (root / "data/benchmark.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
            official = [{"source_record_id": "fixture-en-15", "audio": "audio/en-15.wav"}]
            first = typeless.select_pilot_rows(root, official)
            second = typeless.select_pilot_rows(root, official)
            self.assertEqual(first, second)
            self.assertEqual(len(first), 16)
            for lang in ("en", "zh"):
                chosen = [row for row in first if row["language"] == lang]
                self.assertEqual(sum(row["pilot_phase"] == "warmup" for row in chosen), 3)
                self.assertEqual(sum(row["pilot_phase"] == "scored" for row in chosen), 5)
            self.assertNotIn("fixture-en-15", {row["source_record_id"] for row in first})

    def test_part6_module_imports_no_legacy_permission_or_process_helpers(self):
        source = (E1 / "hardware/typeless.py").read_text()
        for forbidden in ("from m5 import", "import m5", "app_settings", "run_cells", "MemorySampler",
                          "voxt_log(", "pkill", "osascript", "quit_all(", "voiceink_prefs("):
            self.assertNotIn(forbidden, source)
        legacy = (E1 / "hardware/v214.py").read_text()
        self.assertNotIn('"v214-typeless"', legacy)
        self.assertNotIn("    6:", legacy)
        self.assertIn("if system in SETS[kind]:", legacy)

    def test_source_zip_exact_allowlist_excludes_build_cache_and_legacy(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "typeless-source.zip"
            package_typeless.build(out)
            with ZipFile(out) as archive:
                names = set(archive.namelist())
                self.assertEqual(names, set(package_typeless.ALLOWLIST))
                self.assertFalse(any("build/" in name or "__pycache__" in name or name.endswith(".pyc")
                                     for name in names))
                self.assertNotIn("code/e1/hardware/v214.py", names)
                self.assertNotIn("code/e1/app_settings.py", names)
                self.assertNotIn("code/e1/run_cells.py", names)
            with self.assertRaises(FileExistsError):
                package_typeless.build(out)

    def test_private_workspace_lock_rejects_a_concurrent_prepare(self):
        with tempfile.TemporaryDirectory() as temp:
            root = typeless.private_directory(Path(temp) / "workspace", create=True)
            typeless.ensure_dir(root, "v2")
            lock = typeless.workspace_lock(root)
            try:
                with self.assertRaisesRegex(typeless.TypelessError, "another Typeless Part 6 operation"):
                    typeless.prepare(root, "fn", "hold", {})
            finally:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_UN)
                os.close(lock)

    def test_sink_handshake_and_quit_use_only_the_owned_process_handle(self):
        class FakeProcess:
            pid = 4321
            returncode = None
            terminated = False

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = 0
                return 0

            def terminate(self):
                self.terminated = True
                self.returncode = -15

            def kill(self):
                self.returncode = -9

        commands = []

        class FakeClient:
            command = ""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def settimeout(self, _seconds):
                pass

            def connect(self, _path):
                pass

            def sendall(self, data):
                self.command = data.decode().strip()
                commands.append(self.command)

            def makefile(self, _mode):
                response = b"ok 4321\n" if self.command == "ping" else b"ok\n"
                return io.BytesIO(response)

        proc = FakeProcess()
        with patch.object(typeless.socket, "socket", side_effect=lambda *_args: FakeClient()):
            typeless.wait_sink(Path("/private/tmp/sink.sock"), proc)
            typeless.quit_sink(Path("/private/tmp/sink.sock"), proc)
        self.assertEqual(commands, ["ping", "quit"])
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(proc.terminated)

    @unittest.skipIf(run_cells is None, "legacy runner is excluded from the source-only package")
    def test_legacy_runner_stops_on_exit_one_but_retains_bounded_exit_two_recovery(self):
        dummy = Path("/private/tmp/codex-no-io")
        with patch.object(run_cells, "drive", side_effect=[1, 0]) as drive, \
                patch.object(run_cells, "run") as app_action, \
                patch.object(run_cells.time, "sleep"):
            self.assertFalse(run_cells.drive_until_done({}, {}, dummy, dummy, dummy, dummy))
            self.assertEqual(drive.call_count, 1)
            app_action.assert_not_called()
        with patch.object(run_cells, "drive", side_effect=[2, 0]) as drive, \
                patch.object(run_cells, "run") as app_action, \
                patch.object(run_cells.time, "sleep"):
            self.assertTrue(run_cells.drive_until_done({}, {}, dummy, dummy, dummy, dummy))
            self.assertEqual(drive.call_count, 2)
            app_action.assert_called_once_with(["open", "-b", "local.e1.sink"])


class OfflineEndToEndFixtureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = (Path(self.temp.name) / "typeless-work").resolve()
        self.app = {"bundle_id": "now.typeless.desktop", "version": "fixture",
                    "build": "fixture-build", "executable_sha256": "c" * 64}
        self.hardware = {"hardware_model": "fixture-mac", "chip": "fixture-chip",
                         "memory_bytes": "1234", "macos": "fixture-os", "macos_build": "fixture-build"}
        self.build_hashes = ("a" * 64, "b" * 64)
        self.rows_by_source = {}
        fixed = aasr.read_jsonl(REPO / "data/e1/aasr-test.jsonl")
        metadata = []
        for index, row in enumerate(fixed):
            lang = row["language"]
            audio_data = wav_fixture()
            metadata_row = dict(row, oral="A small English test sentence." if lang == "en" else "这是一句普通话测试。")
            metadata.append(metadata_row)
            self.rows_by_source[row["source_record_id"]] = (audio_data, metadata_row)
        for lang in ("en", "zh"):
            for index in range(8):
                row = {"source_record_id": f"pilot-{lang}-{index}",
                       "audio": f"audio/pilot-{lang}-{index}.wav", "language": lang,
                       "scene": f"scene-{index % 4}", "voice_id": f"pilot-voice-{lang}-{index}",
                       "oral": "A small English pilot sentence." if lang == "en" else "普通话试验文本。"}
                metadata.append(row)
                self.rows_by_source[row["source_record_id"]] = (wav_fixture(), row)
        self.metadata = metadata

    def tearDown(self):
        self.temp.cleanup()

    def fixture_fetch(self, sample_path, audio_root, out_path):
        cache_root = audio_root.parent
        audio_dir = cache_root / "data/audio"
        audio_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (cache_root / "metadata").mkdir(mode=0o700, exist_ok=True)
        metadata_path = cache_root / "data/benchmark.jsonl"
        if not metadata_path.exists():
            typeless.atomic_write(self.root.resolve() if self.root.exists() else self.root,
                                  "audio/data/benchmark.jsonl",
                                  ("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in self.metadata)).encode())
            checksum_rows = []
            for row in self.metadata:
                audio, _ = self.rows_by_source[row["source_record_id"]]
                clip_path = audio_dir / Path(row["audio"]).name
                clip_path.write_bytes(audio)
                checksum_rows.append(f"{hashlib.sha256(audio).hexdigest()} data/{row['audio']}\n")
            typeless.atomic_write(self.root, "audio/metadata/sha256sums.txt", "".join(checksum_rows).encode())
        metadata_map = {row["source_record_id"]: row for row in self.metadata}
        rows = []
        for sample in aasr.read_jsonl(sample_path):
            item = metadata_map[sample["source_record_id"]]
            clip = audio_dir / Path(item["audio"]).name
            rows.append({"id": Path(item["audio"]).stem,
                         "wav": os.path.relpath(clip, out_path.parent), "lang": item["language"],
                         "reference": item["oral"], "source_record_id": item["source_record_id"],
                         "scene": item["scene"], "voice_id": item["voice_id"],
                         "sha256": hashlib.sha256(clip.read_bytes()).hexdigest(), "duration_s": 0.1})
        typeless.write_jsonl(out_path.parent, out_path.name, rows)
        return rows

    def fixture_session(self, **kwargs):
        rows = []
        for index, item in enumerate(kwargs["manifest"]):
            reference = item["reference"]
            stop = 10_000_000_000 + index * 1_000_000_000
            audio_start = stop - 2_200_000_000
            final_time = stop + 200_000_000
            row = {"id": item["id"], "source_record_id": item["source_record_id"],
                   "lang": item["lang"], "phase": item["phase"], "status": "complete",
                   "final_text": reference, "run_id": kwargs["session_parent"].name,
                   "session_id": kwargs["session_id"], "attempt": kwargs["attempt_no"],
                   "driver_fault": False, "operator_abort": False, "dry_run": False,
                   "t_clear": stop - 2_300_000_000, "t_keydown": stop - 2_250_000_000,
                   "t_audio_start": audio_start, "t_audio_end": stop - 100_000_000,
                   "t_stop": stop, "t_end_keydown": None,
                   "t_first": stop + 100_000_000, "t_last": final_time,
                   "t_content_end_est": audio_start + 1_600_000_000,
                   "observe_end": final_time + int(kwargs["settle_s"] * 1_000_000_000),
                   "deadline": stop + int((kwargs["deadline_base_s"] + 0.1) * 1_000_000_000),
                   "settled": True,
                   "audio_duration_s": 0.1, "padded_duration_s": 2.1,
                   "n_changes": 2, "n_changes_before_stop": 0, "n_changes_before_keydown": 0,
                   "late_changes_prev": 0, "late_changes_after_observe": 0,
                   "early_output": False, "pre_content_end_output": False,
                   "focus_lost": False, "route_lost": False, "late_write": False,
                   "late_mutation": False, "thermal_state": "nominal", "low_power_mode": False,
                   "event_timing": [{"event": "text", "t": stop + 100_000_000,
                                     "seq": 0, "text_length": len(reference.encode("utf-8")), "focus": None},
                                    {"event": "text", "t": final_time,
                                     "seq": 1, "text_length": len(reference.encode("utf-8")), "focus": None}]}
            if kwargs["category"] == "pilot" and item["phase"] == "scored":
                row["calibration"] = {str(second): {"same_as_15s": True,
                                                    "short_text_length": len(reference.encode("utf-8")),
                                                    "short_observe_end": stop + 200_000_000 + second * 1_000_000_000,
                                                    "last_mutation_after_short_ms": None,
                                                    "final_last_mutation_ms": 200}
                                       for second in (3, 5, 10)}
            rows.append(row)
        if kwargs["category"] == "main" and kwargs["lang"] == "en":
            bad = dict(rows[3])
            bad.update({"driver_fault": True, "driver_fault_reason": "/Users/private/secret.log",
                        "final_text": "CONTAMINATED_PRIVATE_TEXT", "argv": ["--token", "SECRET"],
                        "invalid_reasons": ["/Users/private/reason-secret"],
                        "interference_type": "/Users/private/interference-secret",
                        "event_timing": [{"event": "text", "text": "RAW_EVENT_SECRET", "t": "BAD"}],
                        "calibration": {"3": {"secret": "CALIBRATION_SECRET"}}})
            rows.append(bad)
        (kwargs["root"] / kwargs["driver_log_rel"]).write_text("SECRET argv /Users/private/private.log\n")
        (kwargs["root"] / kwargs["sink_log_rel"]).write_text(
            json.dumps({"event": "text", "text": "SECRET_RAW_SINK_SNAPSHOT"}) + "\n")
        os.chmod(kwargs["root"] / kwargs["driver_log_rel"], 0o600)
        os.chmod(kwargs["root"] / kwargs["sink_log_rel"], 0o600)
        return 0, rows

    def prepare_fixture(self):
        return typeless.prepare(self.root, None, None, {"account_plan": "pro", "languages_enabled": "en_zh",
                                 "default_input": "system_default", "personal_dictionary": "off",
                                 "writing_style": "off", "network_type": "wifi", "vpn": "off", "region": "overseas"},
                                fixture_fetch=self.fixture_fetch, fixture_preflight=lambda config: None,
                                fixture_build=lambda: self.build_hashes, fixture_app=self.app,
                                fixture_hardware=self.hardware)

    def validate_fixture(self):
        return {"fixture_build": self.build_hashes, "fixture_app": self.app,
                "fixture_hardware": self.hardware}

    def test_prepare_preflight_failure_happens_before_fixture_download(self):
        calls = []
        with self.assertRaisesRegex(RuntimeError, "missing BlackHole"):
            typeless.prepare(self.root, None, None, {},
                             fixture_fetch=lambda *args: calls.append(args),
                             fixture_preflight=lambda config: (_ for _ in ()).throw(RuntimeError("missing BlackHole")),
                             fixture_build=lambda: self.build_hashes, fixture_app=self.app,
                             fixture_hardware=self.hardware)
        self.assertEqual(calls, [])
        self.assertFalse((self.root / "audio/data/benchmark.jsonl").exists())

    def test_default_fn_toggle_and_independent_device_overrides(self):
        default = typeless.validate_user_config(None, None, None)
        self.assertEqual(default, {
            "playback_device": "BlackHole 2ch", "expected_input_device": "Benchmark Input",
            "key": "fn", "trigger": "toggle", "presses": 1, "press_ms": 40,
            "press_gap_ms": 80,
        })
        custom = typeless.validate_user_config("right_option", "hold", None,
                                               "Virtual Playback", "Custom Loopback Aggregate")
        self.assertEqual(custom["playback_device"], "Virtual Playback")
        self.assertEqual(custom["expected_input_device"], "Custom Loopback Aggregate")
        self.assertEqual((custom["key"], custom["trigger"], custom["presses"]),
                         ("right_option", "hold", None))
        self.assertEqual(typeless.audio_preflight_record(default), {
            "playback_device": "BlackHole 2ch", "playback_output_channels": True,
            "expected_input_device": "Benchmark Input", "expected_input_channels": True,
            "expected_input_is_default": True, "aggregate_subdevices": ["BlackHole 2ch"],
            "physical_microphone_excluded": True,
        })

    def test_preflight_forwards_distinct_playback_and_input_names(self):
        config = typeless.validate_user_config(None, None, None)
        completed = type("Completed", (), {"returncode": 0, "stderr": "", "stdout": ""})()
        with patch.object(typeless.subprocess, "run", return_value=completed) as run:
            typeless.preflight(Path("/fixture/e1-driver"), config)
        self.assertEqual(run.call_args.args[0], ["/fixture/e1-driver", "preflight",
                                                 "--playback-device", "BlackHole 2ch",
                                                 "--expected-input-device", "Benchmark Input"])

    def test_plan_refuses_changed_app_shortcut_protocol_and_manifest(self):
        self.prepare_fixture()
        fixture = self.validate_fixture()
        changed_app = dict(self.app, executable_sha256="d" * 64)
        with self.assertRaisesRegex(typeless.TypelessError, "Typeless version/build/executable changed"):
            typeless.validate_plan(self.root, fixture_build=self.build_hashes,
                                   fixture_app=changed_app, fixture_hardware=self.hardware)
        with self.assertRaisesRegex(typeless.TypelessError, "shortcut or audio device configuration differs"):
            typeless.prepare(self.root, "right_option", "hold", {}, fixture_build=lambda: self.build_hashes,
                             fixture_app=self.app, fixture_hardware=self.hardware)
        with self.assertRaisesRegex(typeless.TypelessError, "shortcut or audio device configuration differs"):
            typeless.prepare(self.root, None, None, {}, playback_device="Other Output",
                             fixture_build=lambda: self.build_hashes,
                             fixture_app=self.app, fixture_hardware=self.hardware)
        with self.assertRaisesRegex(typeless.TypelessError, "shortcut or audio device configuration differs"):
            typeless.prepare(self.root, None, None, {}, expected_input_device="Other Input",
                             fixture_build=lambda: self.build_hashes,
                             fixture_app=self.app, fixture_hardware=self.hardware)
        samples_path = self.root / "v2/samples.jsonl"
        original_manifest = samples_path.read_bytes()
        typeless.atomic_write(self.root, "v2/samples.jsonl", original_manifest + b" ", replace=True)
        with self.assertRaisesRegex(typeless.TypelessError, "generated official sample manifest changed"):
            typeless.validate_plan(self.root, **fixture)
        typeless.atomic_write(self.root, "v2/samples.jsonl", original_manifest, replace=True)
        plan = json.loads((self.root / "v2/plan.json").read_text())
        plan["protocol"]["settle_s"] = 4
        typeless.atomic_write(self.root, "v2/plan.json", typeless.json_bytes(plan), replace=True)
        with self.assertRaisesRegex(typeless.TypelessError, "plan schema or protocol differs"):
            typeless.validate_plan(self.root, **fixture)

    def test_llmcheck_rejects_a_short_settle_rewrite(self):
        self.prepare_fixture()
        fixture = self.validate_fixture()
        typeless.pilot(self.root, **fixture, fixture_session=self.fixture_session)
        cycle = typeless._latest_complete_pilot(self.root, typeless.validate_plan(self.root, **fixture)[0]["fingerprint"])[0]
        result_rel = f"v2/pilot/{cycle.name}/en/results.jsonl"
        rows = typeless.read_jsonl(self.root / result_rel)
        target = next(row for row in rows if row["phase"] == "scored")
        target["calibration"]["3"]["same_as_15s"] = False
        target["calibration"]["3"]["last_mutation_after_short_ms"] = 4000
        result_path = typeless.atomic_write(
            self.root, result_rel,
            b"".join((json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode() for row in rows),
            replace=True)
        meta_rel = f"v2/pilot/{cycle.name}/en/session.json"
        meta = json.loads((self.root / meta_rel).read_text())
        meta["results_sha256"] = typeless.sha256(result_path)
        typeless.atomic_write(self.root, meta_rel, typeless.json_bytes(meta), replace=True)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(typeless.llmcheck(self.root, **fixture), 1)

    def test_failed_warmup_stops_pilot_before_scored_rows_or_next_language(self):
        self.prepare_fixture()
        calls = []

        def failed_warmup(**kwargs):
            calls.append(kwargs["lang"])
            code, rows = self.fixture_session(**kwargs)
            rows = rows[:3]
            failed = rows[-1]
            failed.update({"status": "empty", "final_text": "", "t_first": None, "t_last": None,
                           "settled": False, "observe_end": failed["deadline"], "n_changes": 0,
                           "event_timing": []})
            return 4, rows

        code = typeless.pilot(self.root, **self.validate_fixture(), fixture_session=failed_warmup)
        self.assertEqual(code, 4)
        self.assertEqual(calls, ["en"])
        cycle = typeless._latest_pilot_cycle(self.root)[0]
        rows = typeless.read_jsonl(cycle / "en/results.jsonl")
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["phase"] == "warmup" for row in rows))

    def test_llmcheck_rejects_a_missing_pilot_id(self):
        self.prepare_fixture()
        fixture = self.validate_fixture()
        typeless.pilot(self.root, **fixture, fixture_session=self.fixture_session)
        cycle = typeless._latest_complete_pilot(self.root, typeless.validate_plan(self.root, **fixture)[0]["fingerprint"])[0]
        result_rel = f"v2/pilot/{cycle.name}/en/results.jsonl"
        rows = typeless.read_jsonl(self.root / result_rel)
        rows.pop()
        data = b"".join((json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode() for row in rows)
        result_path = typeless.atomic_write(self.root, result_rel, data, replace=True)
        meta_rel = f"v2/pilot/{cycle.name}/en/session.json"
        meta = json.loads((self.root / meta_rel).read_text())
        meta["results_sha256"] = typeless.sha256(result_path)
        typeless.atomic_write(self.root, meta_rel, typeless.json_bytes(meta), replace=True)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(typeless.llmcheck(self.root, **fixture), 1)

    def test_part6_exit_one_stops_without_retry_or_starting_next_language(self):
        self.prepare_fixture()
        fixture = self.validate_fixture()
        typeless.pilot(self.root, **fixture, fixture_session=self.fixture_session)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(typeless.llmcheck(self.root, **fixture), 0)
        calls = []

        def failed_driver(**kwargs):
            calls.append((kwargs["category"], kwargs["lang"]))
            return 1, []

        self.assertEqual(typeless.run_main(self.root, resume=False, confirm_pilot=True,
                                           **fixture, fixture_session=failed_driver), 1)
        self.assertEqual(calls, [("main", "en")])

    def test_fixture_prepare_pilot_gate_run_and_safe_pack(self):
        plan = self.prepare_fixture()
        self.assertEqual(plan["dataset"]["languages"], {"en": 67, "zh": 83})
        self.assertEqual(plan["config"]["key"], "fn")
        self.assertEqual(plan["config"]["trigger"], "toggle")
        self.assertEqual(plan["config"]["playback_device"], "BlackHole 2ch")
        self.assertEqual(plan["config"]["expected_input_device"], "Benchmark Input")
        self.assertEqual(len(typeless.read_jsonl(self.root / "v2/pilot-samples.jsonl")), 16)
        fixture = self.validate_fixture()
        self.assertEqual(typeless.smoke(self.root, "en", **fixture, fixture_session=self.fixture_session), 0)
        pilot_by_id = {r["id"]: r for r in typeless.read_jsonl(self.root / "v2/pilot-samples.jsonl")}
        smoke_sessions = typeless._session_directories(self.root, "v2/smoke")
        smoke_manifest = typeless.read_jsonl(smoke_sessions[0][1] / "manifest.jsonl")
        self.assertEqual(len(smoke_manifest), 1)
        self.assertEqual(pilot_by_id[smoke_manifest[0]["id"]]["pilot_phase"], "scored")
        self.assertEqual(typeless.pilot(self.root, **fixture, fixture_session=self.fixture_session), 0)
        self.assertEqual(typeless.llmcheck(self.root, **fixture), 0)
        self.assertEqual(typeless.run_main(self.root, resume=False, confirm_pilot=True,
                                           **fixture, fixture_session=self.fixture_session), 0)
        secret = self.root / "v2/secret.log"
        secret.write_text("SECRET_WORKSPACE_FILE")
        (self.root / "v2/secret-env.json").write_text('{"API_TOKEN":"SECRET"}')
        package = typeless.pack(self.root, **fixture)
        self.assertEqual(package, self.root / "v2/other-apps-part6-results.zip")
        with ZipFile(package) as archive:
            names = set(archive.namelist())
            self.assertEqual(names, {"about.json", "results.json"})
            payload = b"".join(archive.read(name) for name in names)
            for secret_text in (b"SECRET_RAW_SINK_SNAPSHOT", b"CONTAMINATED_PRIVATE_TEXT",
                                b"private.log", b"API_TOKEN", b"SECRET_WORKSPACE_FILE",
                                b"reason-secret", b"interference-secret", b"RAW_EVENT_SECRET",
                                b"CALIBRATION_SECRET"):
                self.assertNotIn(secret_text, payload)
            result_data = json.loads(archive.read("results.json"))
            invalid_rows = [item["invalid_attempts"] for item in result_data["rows"]
                            if item["invalid_attempts"]]
            self.assertEqual(len(invalid_rows), 1)
            invalid = invalid_rows[0]
            self.assertEqual(invalid[0]["class"], "invalid")
            self.assertNotIn("final_text", invalid[0])
        previous_sessions = len(list((self.root / "v2/main").glob("*/??/manifest.jsonl")))
        self.assertEqual(typeless.run_main(self.root, resume=True, confirm_pilot=True, **fixture,
                                           fixture_session=self.fixture_session), 0)
        self.assertEqual(len(list((self.root / "v2/main").glob("*/??/manifest.jsonl"))), previous_sessions)

    def test_unpassed_pilot_gate_prevents_session_start(self):
        self.prepare_fixture()
        calls = []
        with self.assertRaisesRegex(typeless.TypelessError, "pilot-validation|no matching complete PASS"):
            typeless.run_main(self.root, resume=False, confirm_pilot=True,
                              **self.validate_fixture(), fixture_session=lambda **kw: calls.append(kw))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
