#!/bin/bash
# SPDX-License-Identifier: MIT
# See BUILD-LICENSE for scope and copyright.
# Native macOS runtime defaults to LGPL; CI passes extra fixture-only options.
set -euo pipefail
source_dir=${1:?missing extracted source}
prefix=${2:?missing install prefix}
shift 2
cd "$source_dir"
export MACOSX_DEPLOYMENT_TARGET=${MACOSX_DEPLOYMENT_TARGET:-27.0}
./configure --prefix="$prefix" --enable-shared --disable-static \
  --disable-debug --disable-doc --disable-ffplay --disable-autodetect \
  --disable-network --disable-everything \
  --enable-ffmpeg --enable-ffprobe \
  --enable-decoder=hevc,aac --enable-parser=hevc,aac \
  --enable-encoder=wrapped_avframe,pcm_s16le \
  --enable-demuxer=mov,hevc,aac --enable-muxer=mp4,mov,hevc,adts,data,null \
  --enable-protocol=file,pipe \
  --enable-bsf=hevc_mp4toannexb,aac_adtstoasc,setts \
  --enable-filter=null,anull,format,aformat,aresample,scale "$@"
make -j2
make install
mkdir -p "$prefix/source"
cp COPYING.LGPLv2.1 LICENSE.md ffbuild/config.log "$prefix/source/"
