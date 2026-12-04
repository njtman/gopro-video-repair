#!/usr/bin/env python3
"""One local recovery job: JSON request on stdin, JSON Lines events on stdout.

Human engine logs go to stderr. The desktop host starts a dedicated process
group and sends SIGINT to that group to cancel Python and FFmpeg together.
Tool paths are trusted host arguments, never fields accepted from the UI.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import signal
import sys

from gopro_video_repair.recovery import RecoveryRequest, recover

VERSION = 1
MAX_REQUEST_BYTES = 64 * 1024


def read_request(stream) -> tuple[str, RecoveryRequest]:
    data = stream.read(MAX_REQUEST_BYTES + 1)
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError("Recovery request exceeds 64 KiB.")
    value = json.loads(data)
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != VERSION:
        raise ValueError("Expected a version 1 recovery request.")
    if set(value) - {"version", "job_id", "reference", "damaged", "output", "lrv"}:
        raise ValueError("Recovery request contains unsupported fields.")
    job_id = value.get("job_id")
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
        raise ValueError("A job_id of 1–64 letters, digits, underscores or hyphens is required.")

    def path(name, optional=False):
        item = value.get(name)
        if optional and item is None:
            return None
        if not isinstance(item, str) or not item or len(item) > 4096 or "\0" in item:
            raise ValueError(f"A valid {name} path is required.")
        return Path(item)

    return job_id, RecoveryRequest(path("reference"), path("damaged"), path("output"), path("lrv", True))


def executable(value: str) -> str:
    path = Path(value).expanduser().resolve(strict=True)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"Bundled tool is not executable: {path}")
    return str(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg", required=True)
    parser.add_argument("--ffprobe", required=True)
    args = parser.parse_args()
    job_id = None
    cancelled = False
    summary = []

    def emit(event, **fields):
        print(json.dumps({"version": VERSION, "job_id": job_id, "event": event, **fields}), flush=True)

    def cancel(signum, frame):
        nonlocal cancelled
        if not cancelled and not summary:
            cancelled = True
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    try:
        job_id, request = read_request(sys.stdin.buffer)
        tools = executable(args.ffmpeg), executable(args.ffprobe)
        emit("started", tools={"ffmpeg": tools[0], "ffprobe": tools[1]}, python=sys.executable)
        errors = []
        with contextlib.redirect_stdout(sys.stderr):
            # Keep the event writer on the original stdout while engine prints
            # are redirected; progress is never inferred from human log lines.
            stdout = sys.__stdout__

            def stage(index, name):
                event = {"version": VERSION, "job_id": job_id, "event": "stage",
                         "index": index, "total": 7, "stage": name}
                print(json.dumps(event), file=stdout, flush=True)

            code = recover(request, tools=tools, on_stage=stage, on_result=summary.append,
                           on_error=errors.append)
        # The engine's committed result wins over a late cancellation request.
        if code == 130:
            emit("cancelled")
            return 130
        if code:
            emit("failed", code="recovery_failed", message=errors[-1] if errors else
                 "Recovery failed. See diagnostic details.")
            return code
        if len(summary) != 1:
            raise RuntimeError("Recovery returned without a result.")
        emit("completed", result=summary[0])
        return 0
    except KeyboardInterrupt:
        emit("cancelled")
        return 130
    except (ValueError, OSError) as exc:
        emit("failed", code="invalid_request", message=str(exc))
        return 2
    except Exception as exc:
        print(f"Worker error: {exc}", file=sys.stderr, flush=True)
        emit("failed", code="worker_failed", message="The recovery worker failed. See diagnostic details.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
