#!/bin/sh
# Rebuild pkstream-mipsel from pkstream.c, in this directory.
# Needs Zig: a `zig` on PATH, or `pip install ziglang==0.17.1` and
#   ZIG="python -m ziglang" ./build-pkstream.sh
# Static musl, soft-float, MIPS32r2 little-endian: the Ingenic T41 in a T6.
set -eu
cd "$(dirname "$0")"
${ZIG:-zig} cc -target mipsel-linux-musleabi -mcpu=mips32r2 -static -Os -s \
    -o pkstream-mipsel pkstream.c
sha256sum pkstream-mipsel
