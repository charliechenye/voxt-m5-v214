#!/usr/bin/env python3
"""Build the explicit source-only distribution for Typeless Part 6."""

import argparse
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

REPO = Path(__file__).resolve().parents[2]
BASE_ALLOWLIST = (
    "README-Typeless.md",
    "code/e1/aasr_sample.py",
    "code/e1/score.py",
    "code/e1/hanzi.py",
    "code/e1/build.sh",
    "code/e1/hardware/typeless.py",
    "code/e1/package_typeless.py",
    "code/e1/typeless-swift-sources.txt",
    "code/e1/tests/test_typeless_offline.py",
    "code/e1/tests/settle_tests.swift",
    "data/e1/aasr-test.jsonl",
)


def source_list() -> tuple[str, ...]:
    path = REPO / "code/e1/typeless-swift-sources.txt"
    sources = []
    for line in path.read_text().splitlines():
        if line.strip():
            target, relative = line.split(maxsplit=1)
            if target not in {"both", "driver", "sink"} or Path(relative).is_absolute() or ".." in Path(relative).parts:
                raise ValueError("Typeless Swift source list is malformed")
            sources.append("code/e1/" + relative)
    if len(sources) != len(set(sources)):
        raise ValueError("Typeless Swift source list contains duplicates")
    return tuple(sources)


ALLOWLIST = BASE_ALLOWLIST + source_list()


def source_entries() -> list[tuple[str, Path]]:
    entries = []
    for relative in ALLOWLIST:
        path = REPO / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"allowlisted source file is missing or unsafe: {relative}")
        entries.append((relative, path))
    return entries


def build(output: Path) -> Path:
    output = output.expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"refusing to overwrite existing package: {output}")
    entries = source_entries()
    fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            for arcname, path in entries:
                archive.write(path, arcname)
        os.chmod(output, 0o600)
    except BaseException:
        try:
            output.unlink()
        except FileNotFoundError:
            pass
        raise
    with ZipFile(output) as archive:
        names = set(archive.namelist())
    if names != set(ALLOWLIST):
        output.unlink()
        raise ValueError("source package contents differ from the explicit allowlist")
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        result = build(args.output)
    except (OSError, ValueError) as e:
        parser.exit(1, f"package_typeless: {e}\n")
    print(result)
    print("\n".join(ALLOWLIST))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
