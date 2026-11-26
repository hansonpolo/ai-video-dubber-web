#!/usr/bin/env python3
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
EXCLUDED_PARTS = {
    ".venv",
    ".reference",
    ".git",
    "data",
    "runs",
    "node_modules",
    "__pycache__",
}


def discover_videos(root: Path) -> list[Path]:
    candidates = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in VIDEO_SUFFIXES:
            continue
        relative_parts = set(path.relative_to(root).parts[:-1])
        if relative_parts & EXCLUDED_PARTS:
            continue
        try:
            if path.stat().st_size > 0:
                candidates.append(path)
        except OSError:
            continue
    return sorted(candidates)


def choose_candidate(candidates: list[Path], root: Path) -> Path:
    def score(path: Path) -> tuple[float, float, float]:
        parts = set(path.relative_to(root).parts)
        attachment_bonus = 3.0 if "attachments" in parts or ".autocase" in parts else 0.0
        container_bonus = 1.0 if path.suffix.lower() == ".mp4" else 0.0
        size_score = min(2.0, path.stat().st_size / (50 * 1024 * 1024))
        return attachment_bonus + container_bonus + size_score, path.stat().st_size, -len(path.parts)

    return max(candidates, key=lambda path: score(path))


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover the workspace sample and submit it")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--list", action="store_true", help="List discovered candidates and exit")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--subtitle-mode", choices=["box", "blur", "soft"], default="soft")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args, passthrough = parser.parse_known_args()
    root = args.root.resolve()
    candidates = discover_videos(root)
    if not candidates:
        print("No video candidates found", file=sys.stderr)
        return 2
    print("Discovered video candidates:")
    for candidate in candidates:
        print(f"  {candidate} ({candidate.stat().st_size} bytes)")
    selected = choose_candidate(candidates, root)
    print(f"Selected sample: {selected}")
    if args.list:
        return 0
    command = [
        sys.executable,
        str(root / "scripts" / "submit_job.py"),
        str(selected),
        "--base-url",
        args.base_url,
        "--subtitle-mode",
        args.subtitle_mode,
    ]
    if args.mock:
        command.append("--mock")
    if args.output_dir:
        command.extend(["--output-dir", str(args.output_dir)])
    command.extend(passthrough)
    return subprocess.call(command, cwd=root)


if __name__ == "__main__":
    raise SystemExit(main())
