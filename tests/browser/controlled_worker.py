"""Test-only long-lived worker for browser reconnection/cancellation checks."""
import json
from pathlib import Path
import signal
import sys
import tempfile
import time

request = json.load(sys.stdin)


def emit(event, **fields):
    print(json.dumps({'version': 1, 'job_id': request['job_id'], 'event': event, **fields}), flush=True)


def cancel(signum, frame):
    raise KeyboardInterrupt


signal.signal(signal.SIGINT, cancel)
signal.signal(signal.SIGTERM, cancel)
try:
    with tempfile.TemporaryDirectory(prefix='.recover-gopro-browser-', dir=Path(request['output']).parent) as temporary:
        (Path(temporary) / 'intermediate').write_text('synthetic incomplete recovery')
        emit('started')
        emit('stage', stage='checking_video', index=4, total=7)
        # Force bounded-history behavior without real footage or an expensive
        # encoder job. This controlled worker never publishes a successful file.
        sys.stderr.write(('Synthetic browser test diagnostic ' + 'x' * 90 + '\n') * 800)
        sys.stderr.flush()
        count = 0
        while True:
            count += 1
            print(f'Synthetic browser test worker is waiting for cancellation: {count}.', file=sys.stderr, flush=True)
            time.sleep(0.1)
except KeyboardInterrupt:
    emit('cancelled')
    raise SystemExit(130)
