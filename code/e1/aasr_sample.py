#!/usr/bin/env python3
"""The AASR-Bench utterances E1 plays to every dictation app, and the driver
manifest for them.

    python3 aasr_sample.py select --benchmark benchmark.jsonl --n 150 --out data/e1/aasr-sample.jsonl
    python3 aasr_sample.py select --benchmark benchmark.jsonl --n 150 --block 3 --out data/e1/aasr-test.jsonl
    python3 aasr_sample.py fetch --sample data/e1/aasr-sample.jsonl --dir W/aasr --out W/manifest-aasr.jsonl

select: a stratified sample over language x scene. Each stratum gets its
proportional share of N, rounded by largest remainder; within a stratum the
utterances are taken in the order of the SHA-256 of their source_record_id, so
the sample is fixed by the benchmark alone. Block k takes the k-th run of each
stratum's share in that order, so blocks have the same strata and counts and
share no utterance. Block 0 (aasr-sample.jsonl) is the set Voxt's clean-up
rules were written against; blocks 1 and 2 hold 147 and 3 of the 150 clips of
the prompt kit's development set (prompt_kit/build_kit.py); block 3
(aasr-test.jsonl) shares no clip with either and is the test set.

fetch: downloads benchmark.jsonl, the checksums and the sampled clips from the
Hugging Face dataset at the pinned revision (no account needed), checks every
clip against the dataset's sha256sums.txt, and writes the e1-driver manifest:
id (the clip's file name), wav, lang, reference (the spoken transcript, `oral`),
source_record_id and scene. The dataset carries no license; it is used for
evaluation only and not redistributed, so the clips stay on the measuring Mac.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import struct
import tempfile
import urllib.parse
from collections import defaultdict
from pathlib import Path

DATASET = "Andrew0425/AASR-Bench"
REVISION = "802577d4ee1424653b0152e9e37b7b4a1fa5efbf"
# HF_ENDPOINT names a Hugging Face mirror, as in huggingface_hub.
BASE = f"{os.environ.get('HF_ENDPOINT', 'https://huggingface.co').rstrip('/')}/datasets/{DATASET}/resolve/{REVISION}"
SAMPLE_FIELDS = ("source_record_id", "audio", "language", "scene", "voice_id")
ATTEMPTS = 4
V2_BASE = f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}"
MAX_REMOTE_BYTES = 128 * 1024 * 1024
_V2_AUDIO = re.compile(r"audio/[A-Za-z0-9][A-Za-z0-9_.-]*\.wav\Z")


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def key(row: dict) -> str:
    return hashlib.sha256(row["source_record_id"].encode()).hexdigest()


def select(rows: list[dict], n: int, block: int = 0) -> list[dict]:
    strata = defaultdict(list)
    for row in rows:
        strata[(row["language"], row["scene"])].append(row)
    quotas = {s: n * len(members) / len(rows) for s, members in strata.items()}
    counts = {s: int(q) for s, q in quotas.items()}
    by_remainder = sorted(quotas, key=lambda s: (-(quotas[s] - counts[s]), s))
    for s in by_remainder[: n - sum(counts.values())]:
        counts[s] += 1
    chosen = []
    for s in sorted(strata):
        members = sorted(strata[s], key=key)[block * counts[s]: (block + 1) * counts[s]]
        if len(members) < counts[s]:
            sys.exit(f"stratum {s} has {len(strata[s])} utterances, too few for block {block}")
        chosen += members
    return chosen


def download(path: str, dest: Path) -> None:
    """Hugging Face sometimes stalls a read; each file is tried ATTEMPTS times."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(f"{BASE}/{path}", timeout=60) as resp, tmp.open("wb") as f:
                while chunk := resp.read(1 << 20):
                    f.write(chunk)
            tmp.rename(dest)
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == ATTEMPTS:
                raise
            time.sleep(5 * attempt)


def wav_seconds(path: Path) -> float:
    """The clips are written as a stream: the RIFF and data sizes are 0xFFFFFFFF
    placeholders, so the length comes from the bytes after the data chunk header."""
    with path.open("rb") as f:
        f.seek(12)
        while header := f.read(8):
            chunk, size = struct.unpack("<4sI", header)
            if chunk == b"fmt ":
                fmt = f.read(size)
                channels, rate, block = struct.unpack("<HI4xH", fmt[2:14])
                continue
            if chunk == b"data":
                return min(size, path.stat().st_size - f.tell()) / block / rate
            f.seek(size + size % 2, 1)
    raise ValueError(f"{path} has no data chunk")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_v2_audio(value: str) -> str:
    """Accept only the pinned dataset's plain, single-component WAV names."""
    if not isinstance(value, str) or not _V2_AUDIO.fullmatch(value):
        raise ValueError(f"unsafe AASR audio path: {value!r}")
    name = value.removeprefix("audio/")
    if name in (".", "..") or ".." in name or any(ord(c) < 32 for c in value):
        raise ValueError(f"unsafe AASR audio path: {value!r}")
    return value


def _checked_path(root: Path, relative: str, *, create_parent: bool = False) -> Path:
    """Resolve a relative path beneath root while rejecting symlinks and non-files."""
    root = root.resolve(strict=True)
    rel = Path(relative)
    if rel.is_absolute() or not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        raise ValueError(f"unsafe relative path: {relative!r}")
    cur = root
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            if cur.is_symlink() or not cur.is_dir():
                raise ValueError(f"unsafe path component: {cur}")
        elif create_parent:
            cur.mkdir(mode=0o700)
    dest = cur / rel.parts[-1]
    if dest.is_symlink():
        raise ValueError(f"refusing symlink: {dest}")
    if dest.exists() and not dest.is_file():
        raise ValueError(f"not a regular file: {dest}")
    try:
        dest.resolve(strict=False).relative_to(root)
    except ValueError as e:
        raise ValueError(f"path escapes data root: {relative!r}") from e
    return dest


class _HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlparse(newurl).scheme != "https":
            raise urllib.error.URLError("refusing non-HTTPS redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_official(relative: str, limit: int) -> bytes:
    if relative.startswith("/") or "\\" in relative or "?" in relative or "#" in relative:
        raise ValueError(f"unsafe dataset path: {relative!r}")
    url = V2_BASE + "/" + relative
    request = urllib.request.Request(url, headers={"User-Agent": "E1-Typeless-Benchmark/2"})
    opener = urllib.request.build_opener(_HTTPSRedirect())
    with opener.open(request, timeout=60) as response:
        if urllib.parse.urlparse(response.geturl()).scheme != "https":
            raise ValueError("dataset redirected away from HTTPS")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"dataset file exceeds {limit} bytes")
    return data


def _atomic_bytes(root: Path, relative: str, data: bytes, expected_sha256: str | None = None) -> Path:
    dest = _checked_path(root, relative, create_parent=True)
    fd, temporary = tempfile.mkstemp(prefix=".e1-", suffix=".part", dir=dest.parent)
    temp = Path(temporary)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ValueError(f"SHA-256 mismatch for {relative}")
        if dest.is_symlink() or (dest.exists() and not dest.is_file()):
            raise ValueError(f"unsafe cache destination: {dest}")
        os.replace(temp, dest)
        return dest
    except BaseException:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        raise


def wav_seconds_checked(path: Path) -> float:
    """Parse a bounded RIFF/WAVE header without trusting streaming size sentinels."""
    size = path.stat().st_size
    if size < 44 or size > MAX_REMOTE_BYTES:
        raise ValueError(f"invalid WAV size: {path}")
    with path.open("rb") as f:
        if f.read(4) != b"RIFF":
            raise ValueError(f"not a RIFF WAV: {path}")
        f.seek(8)
        if f.read(4) != b"WAVE":
            raise ValueError(f"not a WAVE file: {path}")
        fmt = None
        data_bytes = None
        while f.tell() + 8 <= size:
            chunk, chunk_size = struct.unpack("<4sI", f.read(8))
            remaining = size - f.tell()
            if chunk == b"fmt ":
                if chunk_size < 16 or chunk_size > remaining:
                    raise ValueError(f"invalid WAV fmt chunk: {path}")
                fmt = f.read(min(chunk_size, 64))
                f.seek(chunk_size - len(fmt), 1)
            elif chunk == b"data":
                data_bytes = min(chunk_size, remaining)
                break
            else:
                if chunk_size > remaining:
                    raise ValueError(f"truncated WAV chunk: {path}")
                f.seek(chunk_size + (chunk_size % 2), 1)
        if fmt is None or data_bytes is None:
            raise ValueError(f"WAV has no fmt/data chunk: {path}")
        channels, rate = struct.unpack_from("<HI", fmt, 2)
        block_align = struct.unpack_from("<H", fmt, 12)[0]
        if channels not in (1, 2) or rate <= 0 or block_align <= 0:
            raise ValueError(f"invalid WAV audio format: {path}")
        duration = data_bytes / block_align / rate
        if not (0 < duration < 3600):
            raise ValueError(f"invalid WAV duration: {path}")
        return duration


def fetch_v2(sample_path: Path, audio_root: Path, out_path: Path, *, metadata_bytes: bytes | None = None,
             checksums_bytes: bytes | None = None, fetcher=None) -> list[dict]:
    """Fetch and validate Typeless's pinned public sample into a restricted cache.

    Optional byte inputs/fetcher exist for offline fixture tests; the production
    path always reads the pinned Hugging Face HTTPS origin.
    """
    sample_path = sample_path.resolve(strict=True)
    fixed = read_jsonl(sample_path)
    expected: dict[str, dict] = {}
    expected_paths: set[str] = set()
    for n, row in enumerate(fixed, 1):
        missing = set(SAMPLE_FIELDS) - row.keys()
        if missing:
            raise ValueError(f"fixed sample row {n} lacks {sorted(missing)}")
        path = validate_v2_audio(row["audio"])
        rid = row["source_record_id"]
        if rid in expected or path in expected_paths:
            raise ValueError(f"duplicate pinned sample id/path at row {n}")
        expected[rid] = row
        expected_paths.add(path)

    if audio_root.is_symlink() or audio_root.parent.is_symlink():
        raise ValueError(f"refusing symlink in AASR cache root: {audio_root}")
    if not audio_root.is_dir() or not audio_root.parent.is_dir():
        raise ValueError(f"AASR cache roots must already be private directories: {audio_root}")
    audio_root = audio_root.resolve(strict=True)
    # Metadata stays under a dedicated pinned cache directory, with all generated
    # files validated against this same root.
    cache_root = audio_root.parent
    if metadata_bytes is None:
        meta_path = _checked_path(cache_root, "data/benchmark.jsonl", create_parent=True)
        if meta_path.exists():
            metadata_bytes = meta_path.read_bytes()
            if len(metadata_bytes) > MAX_REMOTE_BYTES:
                raise ValueError("cached metadata exceeds 128 MiB")
        else:
            metadata_bytes = (fetcher or _read_official)("data/benchmark.jsonl", MAX_REMOTE_BYTES)
            _atomic_bytes(cache_root, "data/benchmark.jsonl", metadata_bytes)
    if checksums_bytes is None:
        sum_path = _checked_path(cache_root, "metadata/sha256sums.txt", create_parent=True)
        if sum_path.exists():
            checksums_bytes = sum_path.read_bytes()
            if len(checksums_bytes) > MAX_REMOTE_BYTES:
                raise ValueError("cached checksum metadata exceeds 128 MiB")
        else:
            checksums_bytes = (fetcher or _read_official)("metadata/sha256sums.txt", MAX_REMOTE_BYTES)
            _atomic_bytes(cache_root, "metadata/sha256sums.txt", checksums_bytes)
    if len(metadata_bytes) > MAX_REMOTE_BYTES or len(checksums_bytes) > MAX_REMOTE_BYTES:
        raise ValueError("pinned dataset metadata exceeds 128 MiB")

    remote_rows = [json.loads(line) for line in metadata_bytes.decode("utf-8").splitlines() if line.strip()]
    remote: dict[str, dict] = {}
    paths: set[str] = set()
    for n, row in enumerate(remote_rows, 1):
        rid = row.get("source_record_id")
        if not isinstance(rid, str) or rid in remote:
            raise ValueError(f"metadata has missing or duplicate source_record_id at row {n}")
        if rid in expected:
            path = validate_v2_audio(row.get("audio"))
            if path in paths:
                raise ValueError(f"metadata has duplicate audio path {path}")
            paths.add(path)
            pinned = expected[rid]
            mismatch = [field for field in SAMPLE_FIELDS if row.get(field) != pinned[field]]
            if mismatch:
                raise ValueError(f"pinned sample metadata mismatch for {rid}: {', '.join(mismatch)}")
            if not isinstance(row.get("oral"), str):
                raise ValueError(f"pinned sample metadata has no transcript for {rid}")
            remote[rid] = row
    absent = set(expected) - remote.keys()
    if absent:
        raise ValueError(f"pinned sample IDs missing from remote metadata: {len(absent)}")

    sums: dict[str, str] = {}
    for line in checksums_bytes.decode("utf-8").splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            continue
        digest, name = parts
        name = name.lstrip("*").removeprefix("./")
        if re.fullmatch(r"[0-9a-fA-F]{64}", digest) and name.startswith("data/"):
            if name in sums:
                raise ValueError(f"duplicate pinned checksum path: {name}")
            sums[name] = digest.lower()
    todo = []
    for rid, row in remote.items():
        rel = "data/" + validate_v2_audio(row["audio"])
        digest = sums.get(rel)
        if not digest:
            raise ValueError(f"pinned checksum missing for {rel}")
        dest = _checked_path(cache_root, rel)
        if dest.exists() and sha256(dest) == digest:
            wav_seconds_checked(dest)
            continue
        todo.append((rel, dest, digest))

    def obtain(task):
        rel, dest, digest = task
        payload = (fetcher or _read_official)(rel, MAX_REMOTE_BYTES)
        if len(payload) > MAX_REMOTE_BYTES:
            raise ValueError(f"dataset file exceeds {MAX_REMOTE_BYTES} bytes")
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError(f"SHA-256 mismatch for {rel}")
        # Validate the WAV in a private temporary file before atomically replacing
        # a stale cache entry.
        dest = _checked_path(cache_root, rel, create_parent=True)
        fd, name = tempfile.mkstemp(prefix=".e1-", suffix=".part", dir=dest.parent)
        temp = Path(name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            wav_seconds_checked(temp)
            if dest.is_symlink() or (dest.exists() and not dest.is_file()):
                raise ValueError(f"unsafe cache destination: {dest}")
            os.replace(temp, dest)
        except BaseException:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
            raise

    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(obtain, todo))

    manifest: list[dict] = []
    for row in fixed:
        item = remote[row["source_record_id"]]
        rel = "data/" + row["audio"]
        clip = _checked_path(cache_root, rel)
        digest = sums[rel]
        actual = sha256(clip)
        if actual != digest:
            raise ValueError(f"cached WAV checksum mismatch after fetch: {rel}")
        duration = wav_seconds_checked(clip)
        # The driver resolves relative WAV paths from the manifest's directory.
        relative_wav = os.path.relpath(clip, out_path.parent.resolve())
        manifest.append({"id": Path(row["audio"]).stem, "wav": relative_wav, "lang": item["language"],
                         "reference": item["oral"], "source_record_id": item["source_record_id"],
                         "scene": item["scene"], "voice_id": item["voice_id"],
                         "sha256": actual, "duration_s": duration})
    out_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if out_path.exists() or out_path.is_symlink():
        raise FileExistsError(f"refusing to overwrite existing AASR manifest: {out_path}")
    data = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in manifest).encode()
    _atomic_bytes(out_path.parent.resolve(), out_path.name, data)
    return manifest


def cmd_select(args) -> None:
    rows = select(read_jsonl(Path(args.benchmark)), args.n, args.block)
    sample = [{k: row[k] for k in SAMPLE_FIELDS} for row in rows]
    write_jsonl(Path(args.out), sample)
    langs = defaultdict(int)
    for row in sample:
        langs[row["language"]] += 1
    print(f"wrote {len(sample)} utterances to {args.out}: {dict(langs)}")


def cmd_fetch(args) -> None:
    root = Path(args.dir).resolve()
    for path in ("data/benchmark.jsonl", "metadata/sha256sums.txt"):
        if not (root / path).exists():
            download(path, root / path)
    sums = {}
    for line in (root / "metadata/sha256sums.txt").read_text().splitlines():
        digest, name = line.split(maxsplit=1)
        sums[name.lstrip("*").removeprefix("./")] = digest
    bench = {row["source_record_id"]: row for row in read_jsonl(root / "data/benchmark.jsonl")}
    items = [bench[row["source_record_id"]] for row in read_jsonl(Path(args.sample))]
    todo = [item["audio"] for item in items if not (root / "data" / item["audio"]).exists()]
    with cf.ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda audio: download(f"data/{audio}", root / "data" / audio), todo))
    manifest, seconds = [], 0.0
    for item in items:
        clip = root / "data" / item["audio"]
        expected = sums[f"data/{item['audio']}"]
        if sha256(clip) != expected:
            clip.unlink()
            sys.exit(f"{clip} does not match the dataset's checksum; run fetch again")
        seconds += wav_seconds(clip)
        manifest.append({"id": clip.stem, "wav": str(clip), "lang": item["language"], "reference": item["oral"],
                         "source_record_id": item["source_record_id"], "scene": item["scene"],
                         "voice_id": item["voice_id"]})
    write_jsonl(Path(args.out), manifest)
    print(f"wrote {len(manifest)} rows to {args.out}; {seconds / 60:.1f} minutes of audio")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("select")
    p.add_argument("--benchmark", required=True)
    p.add_argument("--n", type=int, required=True)
    p.add_argument("--block", type=int, default=0, help="which disjoint sample of the same strata and counts")
    p.add_argument("--out", required=True)
    p = sub.add_parser("fetch")
    p.add_argument("--sample", required=True)
    p.add_argument("--dir", required=True, help="where the dataset files go")
    p.add_argument("--out", required=True, help="the e1-driver manifest")
    args = parser.parse_args()
    {"select": cmd_select, "fetch": cmd_fetch}[args.cmd](args)


if __name__ == "__main__":
    main()
