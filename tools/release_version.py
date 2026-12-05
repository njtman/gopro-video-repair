"""Keep application and packaging versions in sync with the Tauri configuration."""

import argparse
import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
TAURI_CONFIG = 'apps/desktop/src-tauri/tauri.conf.json'
VERSION = re.compile(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}')
JSON_VERSION = r'(^  "version": ")[^"\n]+(?=")'
FIELDS = {
    TAURI_CONFIG: (JSON_VERSION,),
    'pyproject.toml': (r'(^\[project\]\nname = "[^"\n]+"\nversion = ")[^"\n]+(?=")',),
    'apps/desktop/package.json': (JSON_VERSION,),
    'apps/desktop/package-lock.json': (
        JSON_VERSION,
        r'(^    "": \{\n      "name": "[^"\n]+",\n      "version": ")[^"\n]+(?=")',
    ),
    'apps/desktop/src-tauri/Cargo.toml': (r'(^\[package\]\nname = "[^"\n]+"\nversion = ")[^"\n]+(?=")',),
    'apps/desktop/src-tauri/Cargo.lock': (
        r'(^\[\[package\]\]\nname = "gopro-recovery-experiment"\nversion = ")[^"\n]+(?=")',
    ),
    'src/gopro_video_repair/resources/application-metadata.json': (
        r'(^  "release": "gopro-video-repair@)[^"\n]+(?=")',
    ),
    'compose.yaml': (r'(^ *GOPRO_APP_RELEASE: "\$\{GOPRO_APP_RELEASE:-gopro-video-repair@)[^}\n]+(?=\}")',),
    'compose.env.example': (r'(^GOPRO_APP_RELEASE=gopro-video-repair@)[^\n]+',),
    'docs/sentry.md': (
        r'(^\| `GOPRO_APP_RELEASE` \| Release identity; default `gopro-video-repair@)[^`\n]+(?=`)',
    ),
}


def changes(version):
    updates = {}
    for filename, patterns in FIELDS.items():
        path = ROOT / filename
        original = updated = path.read_text(encoding='utf-8')
        for pattern in patterns:
            updated, count = re.subn(pattern, lambda match: match[1] + version, updated, flags=re.MULTILINE)
            if count != 1:
                raise ValueError(f'Expected one matching version field in {filename}. Found {count}.')
        if updated != original:
            updates[path] = updated
    return updates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--version', help='Set a stable MAJOR.MINOR.PATCH version.')
    action.add_argument('--check', action='store_true', help='Report version drift without writing files.')
    args = parser.parse_args()

    try:
        version = args.version
        if args.check:
            version = json.loads((ROOT / TAURI_CONFIG).read_text(encoding='utf-8'))['version']
        if not isinstance(version, str) or not VERSION.fullmatch(version):
            raise ValueError('Use a stable MAJOR.MINOR.PATCH version, for example 0.1.2.')
        updates = changes(version)
        if args.check and updates:
            filenames = '\n'.join(f'  {path.relative_to(ROOT)}' for path in updates)
            raise ValueError(f'These files differ from the Tauri version {version}.\n{filenames}\n'
                             f'Run make bump-version VERSION={version} to synchronize these files.')
        for path, updated in updates.items():
            path.write_text(updated, encoding='utf-8')
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f'{error}\n')
    print(f'Application and package versions match {version}.')


if __name__ == '__main__':
    main()
