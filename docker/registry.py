"""Private GHCR publication metadata; no personal tokens or registry passwords."""
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request


def visibility(event, repository):
    owner, package = repository.split('/')
    scope = 'orgs' if event['repository']['owner']['type'] == 'Organization' else 'users'
    request = urllib.request.Request(
        f'https://api.github.com/{scope}/{owner}/packages/container/{package}',
        headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
                 'Accept': 'application/vnd.github+json'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)['visibility']
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def main():
    with open(os.environ['GITHUB_EVENT_PATH'], encoding='utf-8') as source:
        event = json.load(source)
    repository = os.environ['GITHUB_REPOSITORY'].lower()
    state = visibility(event, repository)
    if state not in (None, 'private'):
        raise RuntimeError('Refusing publication: the existing GHCR package is not private.')
    if sys.argv[1] == 'verify':
        if state != 'private':
            raise RuntimeError('Could not verify that the published package is private.')
        print('Verified: container package is private.')
        sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
        image = f'ghcr.io/{repository}:sha-{sha[:12]}'
        manifest = json.loads(subprocess.check_output(
            ['docker', 'buildx', 'imagetools', 'inspect', image, '--raw'], text=True))
        platforms = {(m.get('platform', {}).get('os'), m.get('platform', {}).get('architecture'))
                     for m in manifest['manifests']}
        if not {('linux', 'amd64'), ('linux', 'arm64')} <= platforms:
            raise RuntimeError('Published manifest does not include both supported platforms.')
        subprocess.run(['docker', 'pull', image], check=True)
        subprocess.run(['docker', 'run', '--rm', '--network', 'none', image, '--help'], check=True)
        print('Verified: both image platforms and authenticated private pull.')
        return
    sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    version = 'sha-' + sha[:12]
    tags = [f'ghcr.io/{repository}:{version}']
    if os.environ['GITHUB_EVENT_NAME'] == 'release':
        version = event['release']['tag_name']
        if not re.fullmatch(r'v\d+\.\d+(?:\.\d+)?(?:-[\w.-]+)?', version):
            raise RuntimeError('Release image tags must use vMAJOR.MINOR[.PATCH][-PRERELEASE].')
        tags.append(f'ghcr.io/{repository}:{version}')
        if not event['release']['prerelease']:
            tags.append(f'ghcr.io/{repository}:latest')
    elif os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise RuntimeError('Manual publication is allowed only from main.')
    # GHCR creates new packages privately by default; the source label connects
    # this package to the private repository. Never change visibility here.
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        output.write('tags<<TAGS\n' + '\n'.join(tags) + '\nTAGS\nversion=' + version + '\n')
    print('Will publish: ' + ', '.join(tags))


if __name__ == '__main__':
    main()
