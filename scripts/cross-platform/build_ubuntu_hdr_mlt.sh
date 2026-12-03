#!/usr/bin/env bash
set -euo pipefail

if (( $# > 1 )); then
    echo "Usage: $0 [install-directory]" >&2
    exit 2
fi

version=7.38.0
checksum=6bd35edeca27a80e66ba881228fb1c4216d766996752b46ffdf953423bc3cdcb
prefix=$(realpath -m "${1:-build/ubuntu-hdr-mlt}")
work=$(mktemp -d -t editroom-mlt.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
archive="$work/mlt.tar.gz"

if [[ -n "${EDITROOM_MLT_SOURCE_ARCHIVE:-}" ]]; then
    cp -- "$EDITROOM_MLT_SOURCE_ARCHIVE" "$archive"
else
    curl --fail --location --retry 2 --output "$archive" \
        "https://codeload.github.com/mltframework/mlt/tar.gz/refs/tags/v$version"
fi
printf '%s  %s\n' "$checksum" "$archive" | sha256sum --check --status
tar -xzf "$archive" -C "$work"

source="$work/mlt-$version"
# FFmpeg 6 carries this metadata on AVFrame. Its buffer filter lacks these two options.
patch --directory "$source" -p1 <<'PATCH'
--- a/src/modules/avformat/filter_avfilter.c
+++ b/src/modules/avformat/filter_avfilter.c
@@ -504,12 +504,12 @@
         goto fail;
     }
     ret = av_opt_set_int(pdata->avbuffsrc_ctx, "colorspace", avcolorspace, AV_OPT_SEARCH_CHILDREN);
-    if (ret < 0) {
+    if (ret < 0 && ret != AVERROR_OPTION_NOT_FOUND) {
         mlt_log_error(filter, "Cannot set src colorspace %d\n", avcolorspace);
         goto fail;
     }
     ret = av_opt_set_int(pdata->avbuffsrc_ctx, "range", color_range, AV_OPT_SEARCH_CHILDREN);
-    if (ret < 0) {
+    if (ret < 0 && ret != AVERROR_OPTION_NOT_FOUND) {
         mlt_log_error(filter, "Cannot set src range %d\n", color_range);
         goto fail;
     }
PATCH

# Keep the same media runtime usable from the build tree and the installed package.
patch --directory "$source" -p1 <<'PATCH'
--- a/CMakeLists.txt
+++ b/CMakeLists.txt
@@ -88,7 +88,7 @@
 # https://gitlab.kitware.com/cmake/community/-/wikis/doc/cmake/RPATH-handling
 set(CMAKE_SKIP_BUILD_RPATH FALSE)
 set(CMAKE_BUILD_WITH_INSTALL_RPATH FALSE)
-set(CMAKE_INSTALL_RPATH "${CMAKE_INSTALL_PREFIX}/lib")
-set(CMAKE_INSTALL_RPATH_USE_LINK_PATH TRUE)
+set(CMAKE_INSTALL_RPATH "$ORIGIN/../lib;$ORIGIN/..")
+set(CMAKE_INSTALL_RPATH_USE_LINK_PATH FALSE)
 list(FIND CMAKE_PLATFORM_IMPLICIT_LINK_DIRECTORIES "${CMAKE_INSTALL_PREFIX}/lib" isSystemDir)
 if(NOT "${isSystemDir}" STREQUAL "-1")
PATCH

cmake -S "$source" -B "$work/build" \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$prefix" \
    -DCMAKE_INSTALL_LIBDIR=lib \
    -DRELOCATABLE=ON \
    -DCLANG_FORMAT=OFF -DUSE_LV2=OFF \
    -DMOD_DECKLINK=OFF -DMOD_FREI0R=OFF -DMOD_JACKRACK=OFF -DMOD_MOVIT=OFF \
    -DMOD_OPENFX=OFF -DMOD_RTAUDIO=OFF -DMOD_SDL2=OFF -DMOD_SOX=OFF \
    -DMOD_VIDSTAB=OFF -DMOD_VORBIS=OFF -DMOD_XINE=OFF
cmake --build "$work/build" --parallel "${CMAKE_BUILD_PARALLEL_LEVEL:-4}"
cmake --install "$work/build"
install -D -m 0644 "$source/COPYING" "$prefix/share/doc/editroom-mlt/COPYING"
install -m 0644 "$archive" "$prefix/share/doc/editroom-mlt/mlt-source.tar.gz"

"$prefix/bin/melt" --version
