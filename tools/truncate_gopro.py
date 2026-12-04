#!/usr/bin/env python3
"""Create test copies containing exactly the first 4,294,967,295 input bytes."""
import argparse
import os
from pathlib import Path
import stat
import sys

TRUNCATED_BYTES = 4_294_967_295
BUFFER_BYTES = 8 * 1024 * 1024


def truncate_copy(source, destination):
    """Copy a prefix without padding short inputs or replacing existing files."""
    with source.open('rb') as original:
        before = os.fstat(original.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size <= TRUNCATED_BYTES:
            raise ValueError(f'{source}: source must be a regular file larger than '
                             f'{TRUNCATED_BYTES:,} bytes; smaller/equal inputs cannot be truncated to this size.')
        # Exclusive creation also refuses aliases to the source and broken links.
        target = destination.open('xb')
        try:
            with target:
                remaining = TRUNCATED_BYTES
                while remaining:
                    chunk = original.read(min(BUFFER_BYTES, remaining))
                    if not chunk:
                        raise OSError('Source ended before the requested truncation point.')
                    target.write(chunk)
                    remaining -= len(chunk)
                after = os.fstat(original.fileno())
                if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                    raise OSError('Source changed during copying; incomplete test copy removed.')
        except BaseException:
            # Only remove the file this invocation successfully created.
            destination.unlink(missing_ok=True)
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=
        'This copies bytes only. Whether truncation makes an MP4 unplayable depends '
        'on its layout; it does not remove an index stored near the beginning.')
    parser.add_argument('sources', type=Path, nargs='+', help='MP4 files larger than 4,294,967,295 bytes')
    parser.add_argument('--output-dir', type=Path,
                        help='write copies here with original filenames (directory is created if needed); '
                             'default: beside each source as NAME-truncated.MP4')
    args = parser.parse_args(argv)
    plan = []
    try:
        for path in args.sources:
            source = path.expanduser().resolve(strict=True)
            if source.suffix.lower() != '.mp4':
                raise ValueError(f'{path}: expected an MP4 file.')
            if not source.is_file() or source.stat().st_size <= TRUNCATED_BYTES:
                raise ValueError(f'{path}: source must be larger than {TRUNCATED_BYTES:,} bytes.')
            destination = (args.output_dir.expanduser() / source.name if args.output_dir else
                           source.with_name(source.stem + '-truncated.MP4'))
            if os.path.lexists(destination):
                raise FileExistsError(f'Refusing to overwrite {destination}')
            if any(destination.resolve() == previous.resolve() for _, previous in plan):
                raise ValueError(f'Duplicate output filename: {destination}')
            plan.append((source, destination))
        if args.output_dir:
            args.output_dir.expanduser().mkdir(parents=True, exist_ok=True)
        for source, destination in plan:
            print(f'Copying {source.name} → {destination} ({TRUNCATED_BYTES:,} bytes)', flush=True)
            truncate_copy(source, destination)
        return 0
    except (OSError, ValueError) as error:
        print(f'Error: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nCancelled; the current incomplete copy was removed. Completed copies remain.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    sys.exit(main())
