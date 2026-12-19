#!/usr/bin/env bash
# 还原三个大文件（通过 GitHub API 提交时受单文件大小限制，故以 xz+base64 分片存放）
set -euo pipefail
cd "$(dirname "$0")"
EXPECTED="d64c1b561bea829977bd86a32559531d34d5981b65c2890787cef47d0fec526f"
OUT="${TMPDIR:-/tmp}/autofarm_big.tar.xz"
cat autofarm_big.tar.xz.b64.part* | base64 -d > "$OUT"
if command -v sha256sum >/dev/null 2>&1; then
  echo "$EXPECTED  $OUT" | sha256sum -c -
else
  echo "$EXPECTED  $OUT" | shasum -a 256 -c -
fi
tar -xJf "$OUT"
echo "已还原 wb_autofarm.py / autofarm_ui.py / test_wb_autofarm.py"
