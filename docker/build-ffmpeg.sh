#!/bin/sh
# SPDX-License-Identifier: MIT
# See BUILD-LICENSE for scope and copyright.
set -eu
version=8.1.2
checksum=464beb5e7bf0c311e68b45ae2f04e9cc2af88851abb4082231742a74d97b524c
key=FCF986EA15E6E293A5644F10B4322F04D67658D8
mkdir -p /opt/ffmpeg/source /tmp/ffmpeg-build /tmp/gopro-gpg
chmod 700 /tmp/gopro-gpg
cd /opt/ffmpeg/source
curl -fsSLO "https://ffmpeg.org/releases/ffmpeg-$version.tar.xz"
echo "$checksum  ffmpeg-$version.tar.xz" | sha256sum -c -
curl -fsSLO "https://ffmpeg.org/releases/ffmpeg-$version.tar.xz.asc"
curl -fsSL https://ffmpeg.org/ffmpeg-devel.asc -o ffmpeg-devel.asc
gpg --homedir /tmp/gopro-gpg --batch --import ffmpeg-devel.asc
gpg --homedir /tmp/gopro-gpg --batch --status-fd 1 \
  --verify "ffmpeg-$version.tar.xz.asc" "ffmpeg-$version.tar.xz" > signature-status.txt
grep '^\[GNUPG:\] VALIDSIG ' signature-status.txt | grep -F "$key"
tar -xJf "ffmpeg-$version.tar.xz" -C /tmp/ffmpeg-build --strip-components=1
cd /tmp/ffmpeg-build
# The runtime uses no GPL/nonfree components. The separate CI target adds x265
# and synthetic fixture inputs; its source and GPL license ship separately.
set --
if [ "${GOPRO_CI_BUILD:-0}" = 1 ]; then
  set -- --enable-gpl --enable-libx265 --enable-encoder=libx265,aac \
    --enable-decoder=pcm_s16le,rawvideo,wrapped_avframe --enable-indev=lavfi \
    --enable-filter=testsrc2,sine
fi
./configure --prefix=/opt/ffmpeg --enable-shared --disable-static \
  --disable-debug --disable-doc --disable-ffplay --disable-autodetect \
  --disable-network --disable-everything \
  --enable-ffmpeg --enable-ffprobe \
  --enable-decoder=hevc,aac --enable-parser=hevc,aac \
  --enable-encoder=wrapped_avframe,pcm_s16le \
  --enable-demuxer=mov,hevc,aac --enable-muxer=mp4,mov,hevc,adts,data,null \
  --enable-protocol=file,pipe \
  --enable-bsf=hevc_mp4toannexb,aac_adtstoasc,setts \
  --enable-filter=null,anull,format,aformat,aresample,scale "$@"
make -j"$(getconf _NPROCESSORS_ONLN)"
make install
cp COPYING.LGPLv2.1 LICENSE.md /opt/ffmpeg/source/
if [ "${GOPRO_CI_BUILD:-0}" = 1 ]; then
  cp COPYING.GPLv2 /opt/ffmpeg/source/
fi
cp /build-ffmpeg.sh /opt/ffmpeg/source/build-ffmpeg.sh
cp ffbuild/config.log /opt/ffmpeg/source/config.log
cp /BUILD-LICENSE /opt/ffmpeg/source/BUILD-LICENSE
