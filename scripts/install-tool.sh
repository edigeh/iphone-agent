#!/usr/bin/env bash
# Install iphone-agent as a global uv tool, pinned to the runtime versions in uv.lock.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

uv export --frozen --no-dev --no-hashes --no-emit-project \
  --format requirements-txt --output-file constraints.txt >/dev/null
uv tool install --force --constraints constraints.txt "$root"

bin="$(uv tool dir --bin)/iphone-agent"
version="$(uv tool list | awk '$1 == "iphone-agent" { print $2; exit }')"
echo "Installed iphone-agent ${version:-unknown} at $bin"
