"""Build one offline acknowledgments document using cargo-about and runtime notices."""
import argparse
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import shutil
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[3]
DESKTOP = ROOT / 'apps/desktop'


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def inputs():
    # The desktop notice build includes Rust, Python and browser SDK inputs.
    runtime_lock = json.loads((DESKTOP / 'runtime-lock.json').read_text())
    return {'cargo_lock': digest(DESKTOP / 'src-tauri/Cargo.lock'),
            'runtime_lock': digest(DESKTOP / 'runtime-lock.json'),
            'npm_lock': digest(DESKTOP / 'package-lock.json'),
            'sentry_requirements': digest(ROOT / 'requirements/reporting.txt'),
            'python_wheels': {item['name']: item['sha256'] for item in runtime_lock['sentry_python_packages']}}


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
    def handle_data(self, data):
        self.parts.append(data)


def rust_sections(report):
    for license in report['licenses']:
        crates = license['used_by']
        attribution = '\n'.join(c['crate']['name'] + ' ' + c['crate']['version'] +
            '\n' + ', '.join(c['crate']['authors']) for c in crates)
        yield license['name'] + '\n' + attribution, license['text']


def javascript_sections():
    lock = json.loads((DESKTOP / 'package-lock.json').read_text())
    packages = lock.get('packages', {})
    roots = packages.get('', {}).get('dependencies', {})
    pending = [(name, '') for name in roots]
    seen = set()

    def resolve(name, parent):
        current = parent
        while True:
            key = (current + '/node_modules/' if current else 'node_modules/') + name
            if key in packages:
                return key
            if not current:
                return None
            current = current.rsplit('/node_modules/', 1)[0] if '/node_modules/' in current else ''

    while pending:
        name, parent = pending.pop()
        key = resolve(name, parent)
        if not key or key in seen:
            continue
        seen.add(key)
        package = packages[key]
        pending.extend((dependency, key) for dependency in package.get('dependencies', {}))
        pending.extend((dependency, key) for dependency in package.get('optionalDependencies', {}))
        directory = DESKTOP / key
        license_files = [path for path in sorted(directory.iterdir()) if path.is_file() and
                         path.name.lower().startswith(('license', 'licence', 'copying'))]
        if not license_files:
            raise ValueError('Missing license text for bundled npm dependency: ' + name)
        heading = 'npm package ' + name + ' ' + package.get('version', 'unknown') + ' (' + package.get('license', 'license not specified') + ')'
        for path in license_files:
            yield heading + ': ' + path.name, path.read_text()


def prepare(bundle, python_archive):
    import tomllib  # Preparation runs with bundled Python 3.15.
    lock = json.loads((DESKTOP / 'runtime-lock.json').read_text())
    report = json.loads(subprocess.check_output(['cargo', 'about', 'generate', '--locked', '--format', 'json',
        '--config', str(DESKTOP / 'notices/about.toml'), '--manifest-path',
        str(DESKTOP / 'src-tauri/Cargo.toml')], text=True))
    sections = [('Application license', (ROOT / 'LICENSE').read_text()),
                ('Build-support license', (ROOT / 'BUILD-LICENSE').read_text()),
                ('Source and library replacement information', (ROOT / 'docs/release-licensing.md').read_text())]
    with tarfile.open(python_archive, 'r:zst') as archive:
        metadata = json.load(archive.extractfile('python/PYTHON.json'))
        if (metadata['python_version'], metadata['target_triple']) != (lock['python']['version'], lock['target']):
            raise ValueError('Python license archive does not match the runtime')
        for member in archive:
            if member.isfile() and member.name.startswith('python/licenses/'):
                sections.append((member.name, archive.extractfile(member).read().decode()))
    # Keep original installed Python/pip/vendor copyright and license notices.
    for path in sorted((bundle / 'python').rglob('*')):
        if path.is_file() and path.name.lower().startswith(('license', 'licence', 'copying', 'notice', 'copyright')):
            sections.append(('Python: ' + str(path.relative_to(bundle / 'python')), path.read_text()))
    site_packages = bundle / 'python/lib' / ('python' + '.'.join(lock['python']['version'].split('.')[:2])) / 'site-packages'
    for package in lock['sentry_python_packages']:
        dist_info = package['name'].replace('-', '_') + '-' + package['version'] + '.dist-info'
        licenses = [path for path in sorted((site_packages / dist_info / 'licenses').glob('*'))
                    if path.is_file() and path.name.lower().startswith(('license', 'licence', 'copying'))]
        if not licenses:
            raise ValueError('Missing license text for bundled Python dependency: ' + package['name'])
        for path in licenses:
            sections.append(('Python package ' + package['name'] + ' ' + package['version'] + ': ' + path.name,
                             path.read_text()))
    for name in ('COPYING.LGPLv2.1', 'LICENSE.md'):
        sections.append(('FFmpeg ' + lock['ffmpeg']['version'] + ': ' + name,
                         (bundle / 'ffmpeg/source' / name).read_text()))
    sections.extend(rust_sections(report))
    sections.extend(javascript_sections())
    for name in ('objc2-LICENSE.md', 'alloc-stdlib-LICENSE'):
        sections.append((name, (DESKTOP / 'notices' / name).read_text()))
    # Preserve additional NOTICE files (e.g. Apache attribution) alongside tool output.
    crates = {c['crate']['name']: c['crate'] for license in report['licenses'] for c in license['used_by']}
    for crate in crates.values():
        directory = Path(crate['manifest_path']).parent
        for path in sorted(directory.rglob('*')):
            if path.is_file() and path.name.lower().startswith(('notice', 'copyright')):
                sections.append((crate['name'] + ': ' + str(path.relative_to(directory)), path.read_text()))
    sysroot = Path(subprocess.check_output(['rustc', '--print', 'sysroot'], text=True).strip())
    parser = PlainText()
    parser.feed((sysroot / 'share/doc/rust/COPYRIGHT-library.html').read_text())
    sections.append(('Rust standard library copyright and licenses', ''.join(parser.parts)))
    destination = bundle / 'notices'
    if destination.exists():
        shutil.rmtree(destination)  # Remove obsolete files from earlier builds.
    destination.mkdir()
    # Include corresponding source only for MPL components; permissive crate
    # source archives do not need to be shipped just to preserve attribution.
    locked = {(p['name'], p['version']): p.get('checksum') for p in
              tomllib.loads((DESKTOP / 'src-tauri/Cargo.lock').read_text())['package']}
    for crate in crates.values():
        if 'MPL-2.0' not in (crate['license'] or ''):
            continue
        directory = Path(crate['manifest_path']).parent
        source = directory.parents[2] / 'cache' / directory.parent.name / (directory.name + '.crate')
        if digest(source) != locked[(crate['name'], crate['version'])]:
            raise ValueError('MPL source differs from Cargo.lock: ' + crate['name'])
        (destination / 'sources').mkdir(exist_ok=True)
        shutil.copy2(source, destination / 'sources' / source.name)
    # Consolidate identical texts while preserving every associated attribution.
    grouped = {}
    for heading, text in sections:
        grouped.setdefault(text, []).append(heading)
    source_names = sorted(p.name for p in (destination / 'sources').glob('*.crate'))
    intro = ('GoPro Video Repair — Licenses & acknowledgments\n\n'
        'This software uses FFmpeg under LGPL 2.1 or later, CPython and its native dependencies, '
        'Tauri and Rust libraries, Sentry browser and Python SDKs, urllib3 and certifi under their respective licenses.\n'
        'Original copyright notices, license texts and source information follow. '
        'The system fonts, WebKit and macOS frameworks are supplied by macOS.\n\n'
        'MPL source code is included under Contents/Resources/recovery/notices/sources '
        'under the MPL 2.0 terms printed below. Python vendor sources remain in the Python runtime.\n'
        'Included MPL archives: ' + ', '.join(source_names) + '\n\n')
    document = intro + '\n\n'.join('===== ' + '\n'.join(headings) + ' =====\n' + text for text, headings in grouped.items())
    (destination / 'ACKNOWLEDGMENTS.txt').write_text(document)
    print('Prepared consolidated acknowledgments and MPL source archives')


def verify(bundle):
    document = (bundle / 'notices/ACKNOWLEDGMENTS.txt').read_text()
    if not document.startswith('GoPro Video Repair — Licenses & acknowledgments') or len(document) < 1000:
        raise ValueError('Bundled acknowledgments are missing or incomplete')
    manifest = json.loads((bundle / 'manifest.json').read_text())
    if manifest.get('notices_inputs') != inputs():
        raise ValueError('Dependency inputs changed; rebuild desktop notices')
    for tool in ('ffmpeg', 'ffprobe'):
        executable = str(bundle / 'ffmpeg/bin' / tool)
        config = subprocess.check_output([executable, '-buildconf'], stderr=subprocess.STDOUT, text=True)
        if '--enable-shared' not in config or '--disable-static' not in config or any(
                flag in config for flag in ('--enable-gpl', '--enable-nonfree', '--enable-version3')):
            raise ValueError('Unexpected FFmpeg license/build configuration')
        license = subprocess.check_output([executable, '-L'], stderr=subprocess.STDOUT, text=True)
        if 'version 2.1 of the License, or (at your option) any later version.' not in license:
            raise ValueError('Expected FFmpeg LGPL 2.1-or-later build')
    sources = manifest.get('notices_sources', [])
    if not sources or any(Path(name).name != name or not (bundle / 'notices/sources' / name).is_file() for name in sources):
        raise ValueError('MPL corresponding sources are missing')
    print('Verified bundled acknowledgments, dependency freshness and FFmpeg license configuration')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', required=True, type=Path)
    parser.add_argument('--python-archive', type=Path)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    if args.verify:
        verify(args.bundle)
    elif args.python_archive:
        prepare(args.bundle, args.python_archive)
    else:
        parser.error('--python-archive is required when generating notices')
