#!/bin/bash
# Builds build/e1-driver and build/E1Sink.app (executable: build/E1Sink.app/Contents/MacOS/e1-sink).
set -euo pipefail
cd "$(dirname "$0")"
[[ ! -L build ]] || { echo "refusing symlink build directory: build" >&2; exit 1; }

if [[ "${1:-}" == "--typeless" ]]; then
  build_target=build/typeless
  [[ ! -L "$build_target" ]] || { echo "refusing symlink build target: $build_target" >&2; exit 1; }
  mkdir -p build
  mkdir -p "$build_target"
  [[ -d "$build_target" && ! -L "$build_target" ]] || { echo "unsafe build target: $build_target" >&2; exit 1; }
  temp="$build_target/.build-$PPID-$RANDOM"
  (umask 077 && mkdir "$temp")
  cleanup() { [[ -d "$temp" && ! -L "$temp" ]] && rm -rf -- "$temp"; }
  trap cleanup EXIT
  flags=(-O -swift-version 5 -D TYPELESS_ONLY -module-cache-path "$temp/module-cache")
  include_dir="$(cd "$(dirname "$(xcrun --find swiftc)")/../include/swift" 2>/dev/null && pwd || true)"
  if [[ -n "$include_dir" && -f "$include_dir/module.modulemap" && -f "$include_dir/bridging.modulemap" ]]; then
    : > "$temp/empty.modulemap"
    cat > "$temp/vfsoverlay.yaml" <<EOF
{"version": 0, "case-sensitive": "false", "roots": [{"type": "directory", "name": "$include_dir",
  "contents": [{"type": "file", "name": "module.modulemap", "external-contents": "$PWD/$temp/empty.modulemap"}]}]}
EOF
    flags+=(-vfsoverlay "$temp/vfsoverlay.yaml")
  fi
  driver_sources=()
  sink_sources=()
  while read -r target source; do
    [[ -n "$target" && -n "$source" ]] || continue
    case "$target" in
      driver) driver_sources+=("$source") ;;
      sink) sink_sources+=("$source") ;;
      both) driver_sources+=("$source"); sink_sources+=("$source") ;;
      *) echo "invalid source target in typeless-swift-sources.txt: $target" >&2; exit 1 ;;
    esac
  done < typeless-swift-sources.txt
  swiftc "${flags[@]}" "${driver_sources[@]}" -o "$temp/e1-driver"
  mkdir -p "$temp/E1Sink.app/Contents/MacOS"
  swiftc "${flags[@]}" "${sink_sources[@]}" -o "$temp/E1Sink.app/Contents/MacOS/e1-sink"
  cat > "$temp/E1Sink.app/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>local.e1.sink</string>
  <key>CFBundleName</key><string>E1 Sink</string>
  <key>CFBundleExecutable</key><string>e1-sink</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>2.0</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
EOF
  final_app="$build_target/E1Sink.app"
  for path in "$build_target/e1-driver" "$final_app" "$final_app/Contents" "$final_app/Contents/MacOS"; do
    [[ ! -L "$path" ]] || { echo "refusing symlink build artifact: $path" >&2; exit 1; }
    if [[ -e "$path" && "$path" != "$build_target/e1-driver" && ! -d "$path" ]]; then
      echo "unsafe build artifact: $path" >&2; exit 1
    fi
  done
  mkdir -p "$final_app/Contents/MacOS"
  for path in "$final_app/Contents/MacOS/e1-sink" "$final_app/Contents/Info.plist"; do
    [[ ! -L "$path" ]] || { echo "refusing symlink build artifact: $path" >&2; exit 1; }
    if [[ -e "$path" && ! -f "$path" ]]; then echo "unsafe build artifact: $path" >&2; exit 1; fi
  done
  chmod 700 "$temp/e1-driver" "$temp/E1Sink.app/Contents/MacOS/e1-sink"
  chmod 600 "$temp/E1Sink.app/Contents/Info.plist"
  mv -f "$temp/e1-driver" "$build_target/e1-driver"
  mv -f "$temp/E1Sink.app/Contents/MacOS/e1-sink" "$final_app/Contents/MacOS/e1-sink"
  mv -f "$temp/E1Sink.app/Contents/Info.plist" "$final_app/Contents/Info.plist"
  echo "built $build_target/e1-driver and $final_app"
  exit 0
fi

if [[ $# -gt 0 ]]; then
  echo "usage: bash build.sh [--typeless]" >&2
  exit 64
fi

mkdir -p build
[[ -d build && ! -L build ]] || { echo "unsafe build directory: build" >&2; exit 1; }

flags=(-O -swift-version 5 -module-cache-path "$PWD/build/module-cache")

# Some Command Line Tools installs keep a stale usr/include/swift/module.modulemap next to
# bridging.modulemap; both define SwiftBridging and every import fails. A VFS overlay hides
# the stale file from this build without touching the toolchain.
include_dir="$(cd "$(dirname "$(xcrun --find swiftc)")/../include/swift" 2>/dev/null && pwd || true)"
if [[ -n "$include_dir" && -f "$include_dir/module.modulemap" && -f "$include_dir/bridging.modulemap" ]]; then
  : > build/empty.modulemap
  cat > build/vfsoverlay.yaml <<EOF
{"version": 0, "case-sensitive": "false", "roots": [{"type": "directory", "name": "$include_dir",
  "contents": [{"type": "file", "name": "module.modulemap", "external-contents": "$PWD/build/empty.modulemap"}]}]}
EOF
  flags+=(-vfsoverlay build/vfsoverlay.yaml)
fi

swiftc "${flags[@]}" Sources/Common/*.swift Sources/Driver/*.swift -o build/e1-driver

app=build/E1Sink.app/Contents
mkdir -p "$app/MacOS"
swiftc "${flags[@]}" Sources/Common/*.swift Sources/Sink/*.swift -o "$app/MacOS/e1-sink"
cat > "$app/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>local.e1.sink</string>
  <key>CFBundleName</key><string>E1 Sink</string>
  <key>CFBundleExecutable</key><string>e1-sink</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
EOF
echo "built build/e1-driver and build/E1Sink.app"
