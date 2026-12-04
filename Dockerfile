# syntax=docker/dockerfile:1
# SPDX-License-Identifier: MIT
# See BUILD-LICENSE for scope and copyright.
ARG PYTHON_IMAGE=python:3.15.2-slim-trixie@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928
FROM ${PYTHON_IMAGE} AS ffmpeg
RUN apt-get update && apt-get install --no-install-recommends -y \
    build-essential pkg-config nasm curl ca-certificates gnupg xz-utils \
    && rm -rf /var/lib/apt/lists/*
COPY docker/build-ffmpeg.sh /build-ffmpeg.sh
COPY BUILD-LICENSE /BUILD-LICENSE
RUN sh /build-ffmpeg.sh

FROM ${PYTHON_IMAGE} AS python-package
WORKDIR /build
COPY pyproject.toml LICENSE BUILD-LICENSE README.md ./
COPY src/ ./src/
RUN python3 -m pip wheel --no-deps --wheel-dir /wheels .

FROM ${PYTHON_IMAGE} AS runtime-base
ENV PATH="/opt/ffmpeg/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONOPTIMIZE=0
RUN apt-get update && apt-get install --no-install-recommends -y tini \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /app /output \
    && chown 10001:10001 /output
COPY --from=ffmpeg /opt/ffmpeg/bin/ /opt/ffmpeg/bin/
COPY --from=ffmpeg /opt/ffmpeg/lib/ /opt/ffmpeg/lib/
COPY --from=ffmpeg /opt/ffmpeg/source/ /opt/ffmpeg/source/
RUN echo /opt/ffmpeg/lib > /etc/ld.so.conf.d/gopro-ffmpeg.conf && ldconfig
WORKDIR /app
COPY --from=python-package /wheels/ /wheels/
RUN python3 -m pip install --no-cache-dir --no-deps /wheels/*.whl && rm -rf /wheels

# Full web app: the Python service serves both UI assets and the API.
FROM runtime-base AS web
COPY requirements/reporting.txt ./requirements/reporting.txt
RUN python3 -m pip install --no-cache-dir -r requirements/reporting.txt \
    && mkdir -p /data && chown 10001:10001 /data && chmod 700 /data
COPY LICENSE BUILD-LICENSE README.md ./
COPY apps/server/ ./apps/server/
COPY apps/ui/ ./apps/ui/
COPY --chmod=755 docker/web-entrypoint.sh docker/web-healthcheck.py ./docker/
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "/app/docker/web-healthcheck.py"]
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/app/docker/web-entrypoint.sh"]
LABEL org.opencontainers.image.title="GoPro Video Repair web" \
      org.opencontainers.image.source="https://github.com/njtman/gopro-video-repair" \
      org.opencontainers.image.licenses="PolyForm-Noncommercial-1.0.0 AND MIT AND LGPL-2.1-or-later"

# Keep the existing CLI image as the default final target.
FROM runtime-base AS runtime
COPY tools/recover_gopro_batch.sh LICENSE README.md ./
COPY --chmod=755 docker/entrypoint.sh /app/docker-entrypoint.sh
USER 10001:10001
WORKDIR /output
# Forward stop signals to the whole process group, including FFmpeg children.
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/app/docker-entrypoint.sh"]
CMD ["--help"]
ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.title="GoPro recovery" \
      org.opencontainers.image.source="https://github.com/njtman/gopro-video-repair" \
      org.opencontainers.image.licenses="PolyForm-Noncommercial-1.0.0 AND MIT AND LGPL-2.1-or-later" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"
