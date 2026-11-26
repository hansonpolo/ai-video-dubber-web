#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Submit a video to a running AI-Video-Dubber-Web server")
    parser.add_argument("video", type=Path)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--mock", action="store_true", help="Explicitly select all mock AI adapters")
    parser.add_argument("--subtitle-mode", choices=["box", "blur", "soft"], default=None)
    parser.add_argument("--target-language", default=None)
    parser.add_argument("--max-tempo", type=float, default=None)
    parser.add_argument("--skip-unfit", action="store_true")
    parser.add_argument("--allow-degraded-audio", action="store_true")
    parser.add_argument("--no-clone", action="store_true")
    parser.add_argument("--timeout", type=float, default=3600)
    parser.add_argument("--poll-interval", type=float, default=1.2)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    video = args.video.expanduser().resolve()
    if not video.is_file():
        print(f"Video not found: {video}", file=sys.stderr)
        return 2
    options: dict[str, Any] = {}
    if args.mock:
        options.update(
            {
                "separation_provider": "mock",
                "asr_provider": "mock",
                "translation_provider": "mock",
                "tts_provider": "mock",
                "diarization_provider": "single",
            }
        )
    for key, value in (
        ("subtitle_mode", args.subtitle_mode),
        ("target_language", args.target_language),
        ("max_tempo", args.max_tempo),
    ):
        if value is not None:
            options[key] = value
    if args.skip_unfit:
        options["skip_unfit"] = True
    if args.allow_degraded_audio:
        options["allow_degraded_audio"] = True
    if args.no_clone:
        options["clone_voice"] = False

    base = args.base_url.rstrip("/")
    with httpx.Client(timeout=httpx.Timeout(120.0)) as client:
        with video.open("rb") as handle:
            response = client.post(
                f"{base}/api/jobs",
                files={"file": (video.name, handle, "video/mp4")},
                data={"options": json.dumps(options)},
            )
        if response.status_code != 202:
            print(f"Upload failed: HTTP {response.status_code}: {response.text}", file=sys.stderr)
            return 1
        created = response.json()
        job_id = created["job_id"]
        print(f"job_id={job_id}")
        print(f"status_url={base}/api/jobs/{job_id}")

        cursor = 0
        last_progress = -1.0
        deadline = time.monotonic() + args.timeout
        job: dict[str, Any] = {}
        while time.monotonic() < deadline:
            response = client.get(f"{base}/api/jobs/{job_id}", params={"after": cursor})
            response.raise_for_status()
            job = response.json()
            for entry in job.get("logs", []):
                cursor = max(cursor, entry.get("seq", 0))
                print(f"[{entry.get('level', 'info')}] {entry.get('message', '')}")
            progress = job.get("progress", 0)
            if progress != last_progress:
                print(f"progress={progress:.1f}% stage={job.get('stage')} status={job.get('status')}")
                last_progress = progress
            if job["status"] in {"completed", "failed", "interrupted", "cancelled"}:
                break
            time.sleep(args.poll_interval)
        else:
            print("Timed out waiting for job", file=sys.stderr)
            return 1

        output_dir = args.output_dir or Path("runs") / job_id
        output_dir.mkdir(parents=True, exist_ok=True)
        artifacts = job.get("artifacts", {})
        for key in (
            "video",
            "subtitles",
            "ass",
            "bilingual_subtitles",
            "timeline",
            "report",
            "quality_report",
            "quality_report_md",
        ):
            artifact = artifacts.get(key)
            if not artifact:
                continue
            download = client.get(f"{base}{artifact['url']}", params={"download": "true"})
            download.raise_for_status()
            filename = Path(artifact["path"]).name
            (output_dir / filename).write_bytes(download.content)
            print(f"downloaded={output_dir / filename}")

        if job["status"] != "completed":
            error = job.get("error") or {}
            print(
                f"Job {job['status']} at {error.get('stage')}: {error.get('message')}",
                file=sys.stderr,
            )
            if error.get("details"):
                print(error["details"], file=sys.stderr)
            return 1
        print(f"completed output_dir={output_dir.resolve()}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
