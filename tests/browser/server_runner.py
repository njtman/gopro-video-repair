"""Test-only server configuration; production exposes no worker override endpoint."""
import argparse
from pathlib import Path
import signal
import sys
import threading
import json

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--root', type=Path, required=True)
parser.add_argument('--data-dir', type=Path, required=True)
parser.add_argument('--ffmpeg', required=True)
parser.add_argument('--ffprobe', required=True)
parser.add_argument('--controlled', action='store_true')
parser.add_argument('--port', type=int, default=0)
args = parser.parse_args()
sys.path.insert(0, str(args.root / 'apps/server'))
from server import Config, RecoveryHTTPServer, RecoveryService

config = Config(args.data_dir, args.ffmpeg, args.ffprobe)
if args.controlled:
    config.worker = Path(__file__).with_name('controlled_worker.py')
service = RecoveryService(config)
http = RecoveryHTTPServer(('127.0.0.1', args.port), service)


def stop(signum, frame):
    threading.Thread(target=http.shutdown, daemon=True).start()


signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
print(json.dumps({'port': http.server_port, 'url': f'http://127.0.0.1:{http.server_port}/'}), flush=True)
try:
    http.serve_forever()
finally:
    http.server_close()
    service.close()
