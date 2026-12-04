#!/bin/sh
# SPDX-License-Identifier: MIT
# See BUILD-LICENSE for scope and copyright.
set -eu
version=4.3
checksum=83c53e4c8bbb8f1e33ed59e10a7d621d1d7801ca853910c3eb41f038b8ffb121
mkdir -p /opt/x265/source /tmp/x265-build
cd /opt/x265/source
curl -fsSLO "https://github.com/Multicorewareinc/x265/releases/download/$version/x265_$version.tar.gz"
echo "$checksum  x265_$version.tar.gz" | sha256sum -c -
tar -xzf "x265_$version.tar.gz" -C /tmp/x265-build --strip-components=1
cmake -S /tmp/x265-build/source -B /tmp/x265-build/build \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/opt/x265 \
  -DENABLE_SHARED=ON -DENABLE_CLI=OFF -DENABLE_LIBNUMA=OFF \
  -DENABLE_ASSEMBLY=OFF
# Synthetic 320x180 fixtures do not need SIMD; bound memory use on small VMs.
cmake --build /tmp/x265-build/build --parallel 2
cmake --install /tmp/x265-build/build
cp /tmp/x265-build/COPYING /opt/x265/source/
cp /build-ci-x265.sh /opt/x265/source/
cp /BUILD-LICENSE /opt/x265/source/BUILD-LICENSE
