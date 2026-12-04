#!/bin/bash
# Run on the native Linux runner, never inside the runtime container.
set -euo pipefail
image=${1:?usage: use-ci-tools.sh IMAGE NEW_DIRECTORY [--local]}
destination=${2:?missing destination}
[[ $(uname -s) == Linux ]] || { echo 'CI tools require a Linux host.' >&2; exit 1; }
[[ ! -e "$destination" ]] || { echo 'Destination must not exist.' >&2; exit 1; }
start=$SECONDS
if [[ ${3:-} != --local ]]; then
  docker pull "$image"
fi
pulled=$SECONDS
case $(uname -m) in
  x86_64) expected=amd64 ;;
  aarch64) expected=arm64 ;;
  *) echo 'Unsupported Linux architecture.' >&2; exit 1 ;;
esac
[[ $(docker image inspect --format '{{.Architecture}}' "$image") == "$expected" ]]
container=$(docker create --network none "$image")
trap 'docker rm "$container" >/dev/null' EXIT
mkdir -p "$destination"
docker cp "$container:/opt/ci-tools/." "$destination"
"$destination/bin/ffmpeg" -version
"$destination/bin/ffprobe" -version
finished=$SECONDS
if [[ -n ${GITHUB_PATH:-} ]]; then
  echo "$destination/bin" >> "$GITHUB_PATH"
fi
message="CI tools: pull $((pulled-start))s; extract/verify $((finished-pulled))s; total $((finished-start))s."
echo "$message"
if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
  printf '### Linux dependency setup\n\n`%s`\n\n%s\n\n' "$image" "$message" >> "$GITHUB_STEP_SUMMARY"
fi
echo "For this shell: export PATH=\"$destination/bin:\$PATH\""
