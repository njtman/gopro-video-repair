"""Reap one worker even if the HTTP service disappears (POSIX only)."""
import argparse
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--control-fd', type=int, required=True)
    parser.add_argument('--worker', required=True)
    parser.add_argument('--ffmpeg', required=True)
    parser.add_argument('--ffprobe', required=True)
    parser.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args()
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    child = subprocess.Popen([sys.executable, '-B', args.worker, '--ffmpeg', args.ffmpeg,
                              '--ffprobe', args.ffprobe], stdin=sys.stdin,
                             start_new_session=True)
    deadline = None
    control_open = True
    while child.poll() is None:
        if control_open and select.select([args.control_fd], [], [], 0.1)[0]:
            if not os.read(args.control_fd, 1):
                stopping = True
                control_open = False
        if not control_open:
            time.sleep(0.05)
        if stopping and deadline is None:
            deadline = time.monotonic() + 5
            try:
                os.killpg(child.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
        if deadline is not None and time.monotonic() >= deadline:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            break
    code = child.wait()
    # A worker crash must not leave an FFmpeg descendant holding the HTTP
    # service's diagnostic pipe open. This group belongs only to this worker.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # Recovery normally removes these itself. Forced termination still must not
    # leave large unpublished intermediates in the private job directory.
    for path in args.directory.glob('.recover-gopro-*'):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
    if code:
        (args.directory / 'recovered.MP4').unlink(missing_ok=True)
    os.close(args.control_fd)
    return code if code >= 0 else 128 - code


if __name__ == '__main__':
    raise SystemExit(main())
