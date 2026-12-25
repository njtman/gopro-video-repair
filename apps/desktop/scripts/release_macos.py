"""Sign a private app copy, then notarize and package it using a Keychain profile."""
import argparse
import json
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile

MACHO = {b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca'}


def run(*args):
    return subprocess.run(list(map(str, args)), check=True, capture_output=True, text=True)


def code_files(app):
    """Reject escaping aliases before signing; never sign the same alias twice."""
    app = app.resolve(strict=True)
    files = []
    for path in app.rglob('*'):
        if path.is_symlink():
            if Path(path.readlink()).is_absolute() or not path.resolve(strict=True).is_relative_to(app):
                raise ValueError(f'Unsafe bundle symlink: {path}')
        elif path.is_file():
            with path.open('rb') as stream:
                if stream.read(4) in MACHO:
                    files.append(path)
    if not files:
        raise ValueError('App contains no Mach-O code.')
    return sorted(files, key=lambda path: (-len(path.parts), str(path)))


def signature_team(details):
    team = re.search(r'^TeamIdentifier=([A-Z0-9]{10})$', details, re.M)
    if (not team or not re.search(r'^Authority=Developer ID Application: ', details, re.M)
            or not re.search(r'^Timestamp=.+', details, re.M)
            or not re.search(r'^CodeDirectory .*flags=.*\bruntime\b', details, re.M)):
        raise ValueError('Expected Developer ID Application, secure timestamp and hardened runtime.')
    return team[1]


def verify(app, notarized=False):
    app = app.resolve(strict=True)
    team = None
    files = code_files(app)
    for path in [*files, app]:
        run('/usr/bin/codesign', '--verify', '--strict', path)
        details = run('/usr/bin/codesign', '-d', '--verbose=3', path).stderr
        current = signature_team(details)
        if team is not None and current != team:
            raise ValueError(f'Mixed signing teams: {path}')
        team = current
    run('/usr/bin/codesign', '--verify', '--deep', '--strict', app)
    if notarized:
        run('/usr/bin/xcrun', 'stapler', 'validate', app)
        run('/usr/sbin/spctl', '--assess', '--type', 'execute', '--verbose=2', app)
    return {'team': team, 'signed_macho_files': len(files), 'notarized': notarized}


def sign(source, destination, identity):
    source = source.resolve(strict=True)
    destination = destination.absolute()
    if source.suffix != '.app' or destination.suffix != '.app':
        raise ValueError('Source and destination must be .app directories.')
    if destination.resolve().is_relative_to(source):
        raise ValueError('Destination must be outside the original app.')
    code_files(source)
    identities = run('/usr/bin/security', 'find-identity', '-v', '-p', 'codesigning').stdout
    matches = re.findall(r'\b([A-Fa-f0-9]{40}) "(Developer ID Application: [^"]+)"', identities)
    chosen = [digest for digest, name in matches if identity == name or identity.upper() == digest.upper()]
    if len(chosen) != 1:
        raise ValueError('Select one valid Developer ID Application identity from security find-identity -v -p codesigning.')
    # Reserve the directory exclusively; ditto must never merge into an existing app.
    destination.mkdir(parents=True, exist_ok=False)
    run('/usr/bin/ditto', source, destination)
    files = code_files(destination)
    nested = [path for path in destination.rglob('*') if not path.is_symlink()
              and path.is_dir() and path.suffix in ('.framework', '.app', '.xpc', '.bundle')]
    for path in [*files, *sorted(nested, key=lambda path: (-len(path.parts), str(path))), destination]:
        run('/usr/bin/codesign', '--force', '--sign', chosen[0], '--timestamp', '--options', 'runtime', path)
    return verify(destination)


def archive(app, destination):
    run('/usr/bin/ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', app, destination)


def verify_symbols(app, dsym):
    with (app / 'Contents/Info.plist').open('rb') as plist:
        executable = plistlib.load(plist)['CFBundleExecutable']
    binary = app / 'Contents/MacOS' / executable
    dsym = dsym.resolve(strict=True)
    pattern = r'^UUID: ([0-9A-Fa-f-]{36}) \(arm64\) '
    binary_uuids = re.findall(pattern, run('/usr/bin/xcrun', 'dwarfdump', '--uuid', binary).stdout, re.M)
    symbol_uuids = re.findall(pattern, run('/usr/bin/xcrun', 'dwarfdump', '--uuid', dsym).stdout, re.M)
    if len(binary_uuids) != 1 or binary_uuids != symbol_uuids:
        raise ValueError('The dSYM and bundled app must have the same arm64 UUID.')
    sections = run('/usr/bin/xcrun', 'dwarfdump', '--show-section-sizes', dsym).stdout
    if not re.search(r'^__debug_line\s+[1-9]\d*\s', sections, re.M):
        raise ValueError('The dSYM is missing DWARF line information.')
    return {'arm64_uuid': binary_uuids[0]}


def notarize(app, profile, output, keychain=None):
    app = app.resolve(strict=True)
    if output.resolve().is_relative_to(app):
        raise ValueError('Notarization output must be outside the signed app.')
    verify(app)
    # Keep submission receipts/logs locally, even when Apple rejects or times out.
    output.mkdir(parents=True, exist_ok=False)
    submission_zip = output / 'submission.zip'
    archive(app, submission_zip)
    credentials = ['--keychain-profile', profile]
    if keychain is not None:
        credentials.extend(['--keychain', str(keychain)])
    result = run('/usr/bin/xcrun', 'notarytool', 'submit', submission_zip, *credentials, '--output-format', 'json')
    receipt = json.loads(result.stdout)
    (output / 'submission.json').write_text(json.dumps(receipt, indent=2) + '\n')
    submission_id = receipt['id']
    print(f'Apple submission: {submission_id}. Receipts: {output}', flush=True)
    result = subprocess.run(['/usr/bin/xcrun', 'notarytool', 'wait', submission_id,
                             *credentials, '--output-format', 'json',
                             '--timeout', '30m'], capture_output=True, text=True)
    (output / 'result.json').write_text(result.stdout)
    if result.returncode:
        raise RuntimeError(f'Notarization did not finish successfully. Resume using the submission ID in {output}.\n{result.stderr}')
    run('/usr/bin/xcrun', 'notarytool', 'log', submission_id, *credentials, output / 'notary-log.json')
    if json.loads(result.stdout).get('status') != 'Accepted':
        raise RuntimeError(f'Apple did not accept the app. See {output / "notary-log.json"}.')
    run('/usr/bin/xcrun', 'stapler', 'staple', app)
    report = verify(app, notarized=True)
    final_zip = output / (app.stem + '.zip')
    staged_zip = output / 'stapled-candidate.zip'
    archive(app, staged_zip)
    with tempfile.TemporaryDirectory(prefix='gopro-signed-zip-') as directory:
        run('/usr/bin/ditto', '-x', '-k', staged_zip, directory)
        verify(Path(directory) / app.name, notarized=True)
    staged_zip.rename(final_zip)
    submission_zip.unlink()
    return {**report, 'archive': str(final_zip), 'submission': submission_id}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    signing = commands.add_parser('sign', help='Sign a new copy; preserve the original app.')
    signing.add_argument('app', type=Path)
    signing.add_argument('--output', type=Path, required=True)
    signing.add_argument('--identity', required=True)
    checking = commands.add_parser('verify')
    checking.add_argument('app', type=Path)
    checking.add_argument('--notarized', action='store_true')
    symbols = commands.add_parser('verify-symbols', help='Check that the app and dSYM match.')
    symbols.add_argument('app', type=Path)
    symbols.add_argument('dsym', type=Path)
    notary = commands.add_parser('notarize', help='Upload to Apple, staple, verify and ZIP.')
    notary.add_argument('app', type=Path)
    notary.add_argument('--keychain-profile', required=True)
    notary.add_argument('--keychain', type=Path, help='Keychain containing the notarization profile.')
    notary.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != 'darwin':
        parser.error('Signing requires macOS and Xcode command-line tools.')
    try:
        if args.command == 'sign':
            report = sign(args.app, args.output, args.identity)
        elif args.command == 'verify':
            report = verify(args.app, args.notarized)
        elif args.command == 'verify-symbols':
            report = verify_symbols(args.app, args.dsym)
        else:
            report = notarize(args.app, args.keychain_profile, args.output_dir, args.keychain)
        print(json.dumps(report, indent=2))
    except subprocess.CalledProcessError as error:
        parser.exit(1, f'{error.cmd[0]} failed:\n{error.stderr or error.stdout}\n')
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
