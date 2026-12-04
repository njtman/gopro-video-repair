# syntax=docker/dockerfile:1
# SPDX-License-Identifier: MIT
# See BUILD-LICENSE for scope and copyright.
ARG PYTHON_IMAGE=python:3.15.2-slim-trixie@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928
FROM ${PYTHON_IMAGE} AS build
# Change monthly to refresh OS packages without discarding normal build caches.
ARG REFRESH=2026-11
RUN echo "OS dependency refresh: ${REFRESH}" && apt-get update \
    && apt-get install --no-install-recommends -y \
       build-essential pkg-config nasm cmake curl ca-certificates gnupg xz-utils \
    && rm -rf /var/lib/apt/lists/*
COPY docker/build-ci-x265.sh /build-ci-x265.sh
COPY BUILD-LICENSE /BUILD-LICENSE
RUN sh /build-ci-x265.sh
ENV PKG_CONFIG_PATH=/opt/x265/lib/pkgconfig \
    LD_LIBRARY_PATH=/opt/x265/lib:/opt/ffmpeg/lib GOPRO_CI_BUILD=1
COPY docker/build-ffmpeg.sh /build-ffmpeg.sh
RUN sh /build-ffmpeg.sh
COPY docker/bundle-ci-tools.py /bundle-ci-tools.py
RUN python3 /bundle-ci-tools.py
COPY docker/ci.Dockerfile BUILD-LICENSE /opt/ci-tools/source/

FROM ${PYTHON_IMAGE}
COPY --from=build /opt/ci-tools /opt/ci-tools
ENV PATH="/opt/ci-tools/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONOPTIMIZE=0
USER 10001:10001
WORKDIR /workspace
CMD ["python3", "--version"]
LABEL org.opencontainers.image.title="GoPro recovery CI toolchain" \
      org.opencontainers.image.source="https://github.com/njtman/gopro-video-repair" \
      org.opencontainers.image.licenses="MIT AND GPL-2.0-or-later"
