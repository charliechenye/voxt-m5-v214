#!/usr/bin/env python3
"""Long dictations made of the test sample's AASR-Bench recordings.

Each long dictation joins recordings of one language with GAP_S seconds of
silence, about 20, 40, 60, 90 or 120 seconds in all, ROUNDS of each length in
each language: the wait after stop as a dictation grows, below and beyond the
60 seconds after which Voxt recognises and cleans up a recording in pieces
while it goes on.

    python3 long_dictation.py select --aasr W/audio --out data/e1/long-dictation.jsonl
    python3 long_dictation.py build --plan data/e1/long-dictation.jsonl --aasr W/audio --out W/long-set

select: the composition, fixed by SEED. A dictation takes at least two
recordings, none twice, and shares at most MAX_SHARED with any other: recordings in a seeded random order are added while
the total stays within TOLERANCE_S of the length, and of TRIES orders the one
whose recordings were used least so far (the most used of them, then all of
them) wins, then the closest total, so that every recording is used about
equally often. The durations are read from the clips as aasr_sample.py fetch
leaves them, the same way build checks them. Rows are ordered by language, then round; the first
round goes from the shortest to the longest, so that the three warm-up
dictations of a cell are the shortest, and the other rounds take the lengths in
a seeded random order, so that every round has each length once and a drift
over the night falls on all lengths alike.

build: on the measuring Mac, after aasr_sample.py fetch has put the clips in W/audio
(checked against the dataset's checksums): writes each dictation as a WAV in
the clips' own format, and the e1-driver manifest with the joined spoken and
clean references, the recordings and the audio's duration. A clip whose
duration differs from the plan stops the build. The clips and their text stay
on that Mac, as the dataset is not redistributed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import struct
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SAMPLE = REPO / "data/e1/aasr-test.jsonl"
LENGTHS_S = (20, 40, 60, 90, 120)
ROUNDS = 6
LANGS = ("en", "zh")
GAP_S = 0.6
TOLERANCE_S = 1.0
MIN_CLIPS = 2
MAX_SHARED = 1
TRIES = 2000
SEED = 2027
# The driver's duration and the one read here differ by rounding only.
DURATION_MATCH_S = 0.002


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def compose(pool: dict[str, float], target: float, uses: Counter, earlier: list[set[str]],
            rng: random.Random) -> list[str] | None:
    """The recordings of one dictation of about target seconds, or None."""
    best = None
    for _ in range(TRIES):
        order = sorted(pool)
        rng.shuffle(order)
        chosen, total = [], 0.0
        for sid in order:
            add = pool[sid] + (GAP_S if chosen else 0.0)
            if total + add <= target + TOLERANCE_S:
                chosen.append(sid)
                total += add
            if total >= target - TOLERANCE_S:
                break
        if len(chosen) < MIN_CLIPS or abs(total - target) > TOLERANCE_S:
            continue
        if any(len(done & set(chosen)) > MAX_SHARED for done in earlier):
            continue
        key = (max(uses[sid] for sid in chosen), sum(uses[sid] for sid in chosen), abs(total - target))
        if best is None or key < best[0]:
            best = (key, chosen)
    return best[1] if best else None


def planned_seconds(durations: list[float]) -> float:
    return sum(durations) + GAP_S * (len(durations) - 1)


def cmd_select(args) -> None:
    aasr = Path(args.aasr).resolve()
    sample = read_jsonl(SAMPLE)
    durations = {r["source_record_id"]: seconds(*read_wav(aasr / "data" / r["audio"])) for r in sample}
    rng = random.Random(SEED)
    rows = []
    for lang in LANGS:
        pool = {r["source_record_id"]: durations[r["source_record_id"]] for r in sample if r["language"] == lang}
        uses, earlier = Counter(), []
        for rnd in range(1, ROUNDS + 1):
            lengths = list(LENGTHS_S)
            if rnd > 1:
                rng.shuffle(lengths)
            for target in lengths:
                chosen = compose(pool, target, uses, earlier, rng)
                if chosen is None:
                    sys.exit(f"no {lang} dictation of {target} s within {TOLERANCE_S} s")
                uses.update(chosen)
                earlier.append(set(chosen))
                clips = [{"source_record_id": sid, "duration_s": pool[sid]} for sid in chosen]
                rows.append({
                    "id": f"long-{lang}-{target:03d}s-r{rnd}", "lang": lang, "target_s": target, "round": rnd,
                    "gap_s": GAP_S, "planned_s": round(planned_seconds([c["duration_s"] for c in clips]), 6),
                    "clips": clips,
                })
        print(f"{lang}: {len(pool)} recordings, each used {min(uses[s] for s in pool)} to {max(uses.values())} times")
    write_jsonl(Path(args.out), rows)
    off = max(abs(r["planned_s"] - r["target_s"]) for r in rows)
    print(f"wrote {len(rows)} dictations to {args.out}; at most {off:.2f} s from their length, "
          f"{sum(r['planned_s'] for r in rows) / 60:.1f} minutes of audio")


def read_wav(path: Path) -> tuple[bytes, bytes]:
    """The fmt chunk and the sample bytes of a PCM WAV. The AASR-Bench clips are
    written as a stream, with 0xFFFFFFFF in place of the RIFF and data sizes, so
    the data runs to the end of the file when its size says more."""
    raw = path.read_bytes()
    if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError(f"{path} is not a WAV file")
    pos, fmt = 12, None
    while pos + 8 <= len(raw):
        chunk, size = struct.unpack("<4sI", raw[pos:pos + 8])
        body = pos + 8
        if chunk == b"fmt ":
            fmt = raw[body:body + size]
        elif chunk == b"data":
            if fmt is None:
                raise ValueError(f"{path}: data before fmt")
            data = raw[body:min(body + size, len(raw))]
            block = struct.unpack("<H", fmt[12:14])[0]
            return fmt, data[: len(data) - len(data) % block]
        pos = body + size + size % 2
    raise ValueError(f"{path} has no data chunk")


def fmt_info(fmt: bytes) -> tuple[int, int, int, int]:
    """Format tag, channels, sample rate and bits per sample."""
    tag, channels, rate = struct.unpack("<HHI", fmt[:8])
    bits = struct.unpack("<H", fmt[14:16])[0]
    return tag, channels, rate, bits


def write_wav(path: Path, fmt: bytes, data: bytes) -> None:
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt)) + fmt + (b"\0" if len(fmt) % 2 else b"")
    body = b"WAVE" + fmt_chunk + b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


def seconds(fmt: bytes, data: bytes) -> float:
    _, _, rate, _ = fmt_info(fmt)
    return len(data) / struct.unpack("<H", fmt[12:14])[0] / rate


def cmd_build(args) -> None:
    aasr = Path(args.aasr).resolve()
    out = Path(args.out).resolve()
    bench = {r["source_record_id"]: r for r in read_jsonl(aasr / "data/benchmark.jsonl")}
    plan = read_jsonl(Path(args.plan))
    clips = {}
    formats = set()
    for sid in sorted({c["source_record_id"] for row in plan for c in row["clips"]}):
        fmt, data = read_wav(aasr / "data" / bench[sid]["audio"])
        tag, channels, rate, bits = fmt_info(fmt)
        if bits < 16:
            sys.exit(f"{sid}: {bits}-bit audio; silence would not be zero bytes")
        formats.add((tag, channels, rate, bits))
        clips[sid] = (fmt, data)
    if len(formats) != 1:
        sys.exit(f"the recordings come in {len(formats)} formats: {sorted(formats)}")
    audio = out / "audio"
    audio.mkdir(parents=True, exist_ok=True)
    manifest = []
    for row in plan:
        parts = []
        for k, clip in enumerate(row["clips"]):
            fmt, data = clips[clip["source_record_id"]]
            actual = seconds(fmt, data)
            if abs(actual - clip["duration_s"]) > DURATION_MATCH_S:
                sys.exit(f"{clip['source_record_id']} is {actual:.3f} s, the plan says {clip['duration_s']:.3f} s")
            if k:
                block = struct.unpack("<H", fmt[12:14])[0]
                rate = fmt_info(fmt)[2]
                parts.append(b"\0" * (round(row["gap_s"] * rate) * block))
            parts.append(data)
        fmt = clips[row["clips"][0]["source_record_id"]][0]
        data = b"".join(parts)
        wav = audio / f"{row['id']}.wav"
        write_wav(wav, fmt, data)
        items = [bench[c["source_record_id"]] for c in row["clips"]]
        join = " " if row["lang"] == "en" else ""
        manifest.append({
            "id": row["id"], "wav": str(wav), "lang": row["lang"],
            "reference": join.join(i["oral"].strip() for i in items),
            "clean": join.join(i["clean"].strip() for i in items),
            "source_record_ids": [c["source_record_id"] for c in row["clips"]],
            "target_s": row["target_s"], "round": row["round"], "planned_s": row["planned_s"],
            "audio_duration_s": round(seconds(fmt, data), 6),
            "sha256": hashlib.sha256(wav.read_bytes()).hexdigest(),
        })
    write_jsonl(out / "manifest.jsonl", manifest)
    print(f"wrote {len(manifest)} long dictations to {out}; "
          f"{sum(r['audio_duration_s'] for r in manifest) / 60:.1f} minutes of audio")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("select")
    p.add_argument("--aasr", required=True, help="the --dir of aasr_sample.py fetch for the sample")
    p.add_argument("--out", required=True)
    p = sub.add_parser("build")
    p.add_argument("--plan", required=True)
    p.add_argument("--aasr", required=True, help="the --dir of aasr_sample.py fetch")
    p.add_argument("--out", required=True)
    args = parser.parse_args()
    {"select": cmd_select, "build": cmd_build}[args.cmd](args)


if __name__ == "__main__":
    main()
