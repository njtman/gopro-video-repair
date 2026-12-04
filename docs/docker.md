# Docker CLI

The runtime image includes Python and FFmpeg/ffprobe for Linux amd64/arm64,
including Docker Desktop on Apple Silicon. It runs single-file/batch recovery,
with a separate web target. The host needs Docker with Buildx.

For the **web interface and backend in one container**, use
[`docker compose up --build -d`](web-service.md#start-with-docker-compose).
Compose builds the `web` target; the default build and published image remain
the CLI. The web image is currently built locally, not published to the registry.

## Build and run

```sh
docker build --load -t gopro-recovery:local .
docker run --rm --network none gopro-recovery:local --help
```

Place `good.MP4` and damaged clips in `footage`, then run from its parent directory:

```sh
mkdir -p recovered
docker run --rm --name gopro-recovery-run --network none --read-only \
  --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$PWD/footage,dst=/input,readonly" \
  --mount "type=bind,src=$PWD/recovered,dst=/output" \
  gopro-recovery:local single /input/good.MP4 /input/GX000001.MP4 /output/recovered.MP4
```

Add `--lrv /input/GL000001.LRV` for telemetry. For batch recovery, replace the
image command with:

```text
gopro-recovery:local batch --output-dir /output /input GX000001.MP4 GX000002.MP4
```

Batch LRVs are detected per clip; missing proxies are allowed. See
[reference/input limits](recovery.md) before starting.

The default container user is UID/GID 10001:10001. The Unix `--user` example
matches your host ownership; output storage must be writable by that user.
On Windows, choose writable Docker Desktop mounts; container paths still use
Linux syntax. Recovery works offline after building/pulling.

Temporary files use the output mount. Allow roughly three times the damaged
clip size in additional free space, with margin. Existing outputs are refused.
`docker stop --time 30 gopro-recovery-run` signals recovery and its FFmpeg children;
a stopped/failed batch returns nonzero. Normal handled errors clean temporary
work; abrupt kills can leave `.recover-gopro-*` directories. Remove those only
when no recovery uses them.

## Private registry

Published images currently remain private. Use a classic GitHub token with
`read:packages` and package access at Docker's password prompt:

```sh
docker login ghcr.io -u YOUR_GITHUB_USERNAME
docker pull ghcr.io/njtman/gopro-video-repair:YOUR_PUBLISHED_TAG
```

Use the published image name in place of `gopro-recovery:local`. Manual builds
publish a `sha-<12-character-commit>` tag. Pin a digest for an immutable image.

The Container workflow publishes only on manual dispatch from main with
`publish=true`, after native amd64 and arm64 tests. It verifies package privacy,
platforms and authenticated pulls.

## Dependencies and notices

The base image and FFmpeg sources are pinned; authoritative versions/digests live
in `Dockerfile` and `docker/`. Runtime FFmpeg uses shared LGPL libraries without
GPL/nonfree components or x265 encoding. Corresponding source, signature,
configuration, license and recipe ship at `/opt/ffmpeg/source`.

```sh
docker run --rm --entrypoint cat gopro-recovery:local /opt/ffmpeg/source/COPYING.LGPLv2.1
```

Use `docker create` / `docker cp` to extract source materials and the included
recipe to rebuild/replace FFmpeg. Keep base-component notices too, including
Debian `/usr/share/doc`, Python `/usr/local` notices and Tini's MIT license.
Application code uses [PolyForm Noncommercial](../LICENSE); dependencies retain
their own licenses. The build context excludes footage, credentials and Git history.

## Test the runtime

With host Python 3.15 and fixture-capable FFmpeg/libx265 installed:

```sh
GOPRO_DOCKER_IMAGE=gopro-recovery:local python3 -B tests/run_ci.py
```

Tests use the actual entrypoint with synthetic footage, read-only inputs,
non-root ownership and disabled networking. End users do not need fixture tools.
