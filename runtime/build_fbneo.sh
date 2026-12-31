#!/bin/sh
set -eu

out=$1
src_tar=$2
sysroot=/tmp/forky
. /in/build_sysroot.sh
trap 'teardown_forky_sysroot "$sysroot"' EXIT
setup_forky_sysroot "$sysroot" /in/debs

chroot "$sysroot" /usr/bin/env -i \
    PATH=/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/tmp \
    LC_ALL=C \
    TZ=UTC \
    SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" \
    SRC_TAR="$src_tar" \
    /bin/sh -eu -c '
        mkdir -p /tmp/src
        tar -xzf "$SRC_TAR" -C /tmp/src
        srcdir=""
        for d in /tmp/src/FBNeo-*; do
            if [ -d "$d" ]; then srcdir=$d; break; fi
        done
        [ -n "$srcdir" ] || { echo "no FBNeo-* top-level dir in source tar; top level is:" >&2; ls /tmp/src >&2; exit 1; }
        # Locate src/burner/libretro under the FBNeo-* root. It should sit
        # directly beneath it; search a few levels deep so an unexpected
        # repository prefix left behind by the repack does not break the build.
        libretro=$(find "$srcdir" -maxdepth 6 -type d -path "*/src/burner/libretro" 2>/dev/null | head -n 1)
        [ -n "$libretro" ] || { echo "missing FBNeo source dir: no src/burner/libretro under $srcdir; layout:" >&2; find "$srcdir" -maxdepth 3 -type d | head -40 >&2; exit 1; }
        cd "$libretro"

        # Match the libretro buildbot version string ("v1.0.0.03 YYMMDD GIT<hash>")
        # so RetroArch shows the same core version on every netplay peer and the
        # "different core versions" warning does not fire. The libretro frontend
        # formats library_version from GIT_DATE / GIT_VERSION, which default to
        # "" unless passed as -D flags. The short hash comes from the source
        # directory name (FBNeo-<7-char commit>); the date is the commit date.
        short=$(cd "$libretro/../../.." && basename "$(pwd)" | sed -n "s/^FBNeo-\([0-9a-f]\{7,\}\)\$/\1/p")
        [ -n "$short" ] || { echo "cannot derive commit from source dir name" >&2; exit 1; }
        git_date=${FBNEO_GIT_DATE:-261230}

        jobs=$(nproc 2>/dev/null || echo 4)
        make -j"$jobs" \
            platform=unix \
            USE_CYCLONE=0 \
            HAVE_NEON=0 \
            EXTERNAL_ZLIB=1 \
            INCLUDE_7Z_SUPPORT=1 \
            INCLUDE_CHD_SUPPORT=1 \
            PLATFORM_DEFINES="-march=armv8-a -mtune=cortex-a35 -DGIT_DATE=\\\"$git_date\\\" -DGIT_VERSION=\\\"GIT$short\\\"" > /tmp/make.log 2>&1 || {
                tail -80 /tmp/make.log >&2
                exit 1
            }

        [ -f fbneo_libretro.so ] || { echo "missing fbneo_libretro.so" >&2; exit 1; }
        strip --strip-unneeded fbneo_libretro.so
        echo "fbneo_libretro.so version: $(grep -aoE "v1\.0\.0\.[0-9]{2} [0-9]{6} GIT[0-9a-f]+" fbneo_libretro.so | head -n 1)"

        readelf -h fbneo_libretro.so | grep -q "Machine:.*AArch64"
        for sym in retro_api_version retro_get_system_info retro_init retro_run retro_load_game; do
            nm -D --defined-only fbneo_libretro.so | grep -Eq "[[:space:]]$sym\$" || {
                echo "fbneo_libretro.so missing exported symbol $sym" >&2
                exit 1
            }
        done

        needed=$(readelf -dW fbneo_libretro.so | sed -n "s/.*(NEEDED).*\[\(.*\)\]/\1/p")
        echo "fbneo_libretro.so DT_NEEDED:"
        echo "$needed"
        for lib in $needed; do
            case "$lib" in
                libc.so.6|libm.so.6|libmvec.so.1|libstdc++.so.6|libgcc_s.so.1|libz.so.1|libpthread.so.0|ld-linux-aarch64.so.1) ;;
                *) echo "unexpected DT_NEEDED $lib in fbneo_libretro.so" >&2; exit 1 ;;
            esac
        done

        mkdir -p /tmp/stage/usr/lib/aarch64-linux-gnu/libretro /tmp/stage/usr/share/doc/libretro-fbneo
        install -m 0644 fbneo_libretro.so /tmp/stage/usr/lib/aarch64-linux-gnu/libretro/fbneo_libretro.so
        install -m 0644 "$libretro/../../license.txt" /tmp/stage/usr/share/doc/libretro-fbneo/copyright
    '

mkdir -p "$(dirname "/out/$out")"
tar --sort=name --owner=0 --group=0 --numeric-owner \
    --mtime="@$SOURCE_DATE_EPOCH" -I 'gzip -n' -cf "/out/$out" -C "$sysroot/tmp/stage" usr
