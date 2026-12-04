# SPDX-License-Identifier: MIT
# See BUILD-LICENSE for scope and copyright.
"""Build a relocatable Linux FFmpeg bundle, including its own ELF loader.

Using the bundled loader keeps Debian's libraries isolated from Ubuntu and
from subprocesses. No LD_LIBRARY_PATH changes are needed on the runner.
"""
from pathlib import Path
import re
import shutil
import subprocess

root = Path('/opt/ci-tools')
for directory in ('bin', 'lib', 'libexec', 'source'):
    (root / directory).mkdir(parents=True)
loader = None
libraries = set()
for tool in ('ffmpeg', 'ffprobe'):
    binary = Path('/opt/ffmpeg/bin') / tool
    shutil.copy2(binary, root / 'libexec' / tool)
    dependencies = subprocess.check_output(['ldd', str(binary)], text=True)
    if 'not found' in dependencies:
        raise RuntimeError(dependencies)
    for library in re.findall(r'(/[^\s()]+)', dependencies):
        path = Path(library)
        libraries.add(path)
        if path.name.startswith('ld-linux'):
            loader = path
    (root / 'bin' / tool).write_text(
        '#!/bin/sh\nset -eu\n'
        'root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)\n'
        f'exec "$root/lib/ld.so" --library-path "$root/lib" "$root/libexec/{tool}" "$@"\n')
    (root / 'bin' / tool).chmod(0o755)
if loader is None:
    raise RuntimeError('ELF loader missing from ldd output')
for library in sorted(libraries):
    shutil.copy2(library, root / 'lib' / library.name, follow_symlinks=True)
shutil.copy2(loader, root / 'lib/ld.so')
for component in ('ffmpeg', 'x265'):
    shutil.copytree(f'/opt/{component}/source', root / 'source' / component)
# Preserve system-library notices; these libraries come from the pinned Python
# base's Debian toolchain. Codec corresponding source is included above.
for package in ('libc6', 'libgcc-s1', 'libstdc++6'):
    shutil.copytree(f'/usr/share/doc/{package}', root / 'source' / package,
                    symlinks=False)
shutil.copy2(__file__, root / 'source/bundle-ci-tools.py')
subprocess.run([str(root / 'bin/ffmpeg'), '-version'], check=True)
subprocess.run([str(root / 'bin/ffprobe'), '-version'], check=True)
