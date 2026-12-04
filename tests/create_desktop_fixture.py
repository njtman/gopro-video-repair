"""Create synthetic files for manual app checks; never use personal footage."""
import argparse
from fractions import Fraction
import json
from pathlib import Path
import subprocess
import tempfile

from fixtures import make_fixture, make_telemetry_proxy


def run(*args):
    return subprocess.run(list(map(str, args)), capture_output=True, text=True, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, nargs='?', help='new directory (default: a new temporary directory)')
    parser.add_argument('--seconds', type=int, default=3, help='synthetic video duration (default: 3)')
    parser.add_argument('--size', default='320x180', help='synthetic video dimensions (default: 320x180)')
    args = parser.parse_args()
    if args.directory is None:
        directory = Path(tempfile.mkdtemp(prefix='gopro-desktop-fixture-'))
    else:
        directory = args.directory.expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=False)
    make_fixture(directory, Fraction(30), run, seconds=args.seconds, size=args.size)
    make_telemetry_proxy(directory / 'GL000001.LRV')
    (directory / 'output').mkdir()
    print(json.dumps({'directory': str(directory), 'reference': str(directory / 'good.MP4'),
        'damaged': str(directory / 'GX000001.MP4'), 'lrv': str(directory / 'GL000001.LRV'),
        'output_folder': str(directory / 'output')}, indent=2))
