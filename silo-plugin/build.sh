#!/bin/sh
# Builds the plugin and zips it for Silo's "Install from a file", one zip for each kind of processor, in dist/.
# Needs Go, jq and zip. SDK: https://github.com/Silo-Server/silo-plugin-sdk
set -eu
cd "$(dirname "$0")"
rm -rf dist
for arch in amd64 arm64; do
  work="dist/linux-$arch"
  mkdir -p "$work"
  CGO_ENABLED=0 GOOS=linux GOARCH="$arch" go build -trimpath -ldflags="-s -w" -o "$work/plugin" .
  # Silo checks the binary against this, and that the running plugin reports the same manifest
  jq --arg sum "$(sha256sum "$work/plugin" | cut -d ' ' -f 1)" --arg arch "$arch" \
    '.checksum = $sum | .supported_platforms = [{os: "linux", arch: $arch}]' manifest.json > "$work/manifest.json"
  zip -q -X -j "dist/pod-block-silo-plugin-linux-$arch.zip" "$work/plugin" "$work/manifest.json"
done
ls -l dist/*.zip
