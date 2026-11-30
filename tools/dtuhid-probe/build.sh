#!/bin/sh
# Build dtuhid-probe into $1 (default: ./build). SPIKE CODE for #249.
#
# Two passes: the first links, `nm -u` then lists the CoreDevice symbols the
# binary imports, and the second compiles that list in so `preflight` can look
# each one up before anything calls through a weak import that resolved to 0.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
out=${1:-$here/build}
mkdir -p "$out/mod"
PF=/Library/Developer/PrivateFrameworks

xcrun swiftc -emit-module -enable-library-evolution -parse-as-library -module-name CoreDevice \
    "$here/coredevice/CoreDevice.swift" -o "$out/mod/CoreDevice.swiftmodule"

build() {
    xcrun swiftc -O -I "$out/mod" "$here/main.swift" "$out/symbols.swift" -o "$out/dtuhid-probe" \
        -F "$PF" \
        -Xlinker -weak_framework -Xlinker CoreDevice \
        -Xlinker -weak_framework -Xlinker CoreDeviceUtilities \
        -Xlinker -rpath -Xlinker "$PF"
}

echo 'let importedSymbols: [String] = []' > "$out/symbols.swift"
build
{
    echo 'let importedSymbols: [String] = ['
    xcrun nm -u "$out/dtuhid-probe" | grep -E '^_\$s10CoreDevice' | sed 's/.*/    "&",/'
    echo ']'
} > "$out/symbols.swift"
build
echo "built $out/dtuhid-probe ($(grep -c '"' "$out/symbols.swift") CoreDevice imports)"
