#!/usr/bin/env bash
set -eu
# A handled child interrupt must stop the batch instead of starting another clip.
trap 'exit 130' INT
trap 'exit 143' TERM

output_dir=
if [[ ${1:-} == --output-dir ]]; then
  if (( $# < 4 )); then
    echo "Usage: bash recover_gopro_batch.sh [--output-dir DIRECTORY] VIDEO_DIRECTORY GXxxxxxx.MP4 [...]" >&2
    exit 2
  fi
  output_dir=$2
  shift 2
fi
if (( $# < 2 )); then
  echo "Usage: bash recover_gopro_batch.sh [--output-dir DIRECTORY] VIDEO_DIRECTORY GXxxxxxx.MP4 [...]" >&2
  exit 2
fi
video_dir=$1
output_dir=${output_dir:-$video_dir}
shift
[[ -d "$output_dir" && -w "$output_dir" ]] || { echo "Missing writable output directory: $output_dir" >&2; exit 1; }
reference="$video_dir/good.MP4"
for tool in python3 ffmpeg ffprobe; do
  command -v "$tool" >/dev/null || { echo "Missing tool: $tool" >&2; exit 1; }
done
[[ -f "$reference" && -r "$reference" ]] || { echo "Missing readable reference: $reference" >&2; exit 1; }

invalid=0
seen=" "
for name in "$@"; do
  if [[ ! $name =~ ^GX[0-9]{6}\.MP4$ || $seen == *" $name "* ]]; then
    echo "Invalid or duplicate filename: $name" >&2
    invalid=1
    continue
  fi
  seen+="$name "
  stem=${name%.MP4}
  proxy="GL${stem#GX}.LRV"
  output="$output_dir/$stem-fixed.MP4"
  input="$video_dir/$name"
  if [[ ! -f "$input" || ! -r "$input" ]]; then
    echo "Missing readable input: $input" >&2
    invalid=1
  fi
  if [[ -e "$video_dir/$proxy" || -L "$video_dir/$proxy" ]]; then
    if [[ ! -f "$video_dir/$proxy" || ! -r "$video_dir/$proxy" ]]; then
      echo "Unreadable proxy: $video_dir/$proxy" >&2
      invalid=1
    fi
  fi
  if [[ -e "$output" || -L "$output" ]]; then
    echo "Output already exists: $output" >&2
    invalid=1
  fi
done
if (( invalid )); then
  echo "Preflight failed. No recoveries started." >&2
  exit 1
fi

succeeded=0
failed=0
for name in "$@"; do
  stem=${name%.MP4}
  proxy="$video_dir/GL${stem#GX}.LRV"
  telemetry_args=()
  if [[ -f "$proxy" && -r "$proxy" ]]; then
    telemetry_args=(--lrv "$proxy")
  else
    echo "No matching LRV for $name; recovering without telemetry."
  fi
  echo "Recovering $name"
  if python3 -m gopro_video_repair "$reference" "$video_dir/$name" \
    "$output_dir/$stem-fixed.MP4" ${telemetry_args[@]+"${telemetry_args[@]}"}; then
    succeeded=$((succeeded + 1))
  else
    failed=$((failed + 1))
    echo "Recovery failed: $name" >&2
  fi
done
echo "Batch summary: $succeeded succeeded, $failed failed"
(( failed == 0 ))
