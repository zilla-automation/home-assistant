#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
model=sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01
checksum=f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a
temp_dir=$(mktemp -d)
trap 'rm -rf "$temp_dir"' EXIT

curl -fsSL "https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/$model.tar.bz2" \
    -o "$temp_dir/model.tar.bz2"
printf '%s  %s\n' "$checksum" "$temp_dir/model.tar.bz2" | shasum -a 256 -c
mkdir -p voice-models
tar -xjf "$temp_dir/model.tar.bz2" -C voice-models
