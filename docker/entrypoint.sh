#!/bin/sh
set -eu
command=${1:---help}
case "$command" in
  single)
    shift
    exec python3 -m gopro_video_repair "$@"
    ;;
  batch)
    shift
    exec bash /app/recover_gopro_batch.sh "$@"
    ;;
  --help|-h)
    cat <<'USAGE'
GoPro recovery container

  single GOOD.MP4 DAMAGED.MP4 OUTPUT.MP4 [--lrv MATCHING.LRV]
  batch [--output-dir DIRECTORY] VIDEO_DIRECTORY GXxxxxxx.MP4 [...]

Mount inputs read-only and a separate writable output directory.
For example: single /input/good.MP4 /input/GX000001.MP4 /output/recovered.MP4
Use --user with your host UID:GID for writable, correctly owned output files.
Recovery works offline; use --network none after pulling the image.
USAGE
    ;;
  *) echo "Unknown command: $command. Use --help, single, or batch." >&2; exit 2 ;;
esac
