#!/bin/sh
set -eu
exec python3 /app/apps/server/server.py --data-dir /data --port 8080 \
  --listen 0.0.0.0 --public-origin "${GOPRO_WEB_ORIGIN:-http://127.0.0.1:8080}" \
  --max-upload-bytes "${GOPRO_MAX_UPLOAD_BYTES:-21474836480}" \
  --max-storage-bytes "${GOPRO_MAX_STORAGE_BYTES:-107374182400}" "$@"
