#!/usr/bin/env bash
# Builds the npack package (https://github.com/imattau/npack) for this repo.
# Usage: packaging/npk/build.sh VERSION PUBLISHER OUTPUT_DIR
set -euo pipefail
version="${1:?usage: $0 VERSION PUBLISHER OUTPUT_DIR}"
publisher="${2:?usage: $0 VERSION PUBLISHER OUTPUT_DIR}"
out="$(mkdir -p "${3:?usage: $0 VERSION PUBLISHER OUTPUT_DIR}" && cd "$3" && pwd)"
repo="$(cd "$(dirname "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
root="$work/root"

# Self-contained: a relocatable CPython (via uv) with the server and its dependencies,
# so the package does not depend on the host's Python version.
# It lives under lib/, because share/polypack-mcp is the default memory store when
# installed into ~/.local.
UV_PYTHON_INSTALL_DIR="$work/python" uv python install 3.12
src="$(find "$work/python" -mindepth 1 -maxdepth 1 -type d -name 'cpython-*' | head -1)"
test -n "$src"
mkdir -p "$root/bin" "$root/lib/polypack-mcp"
cp -a "$src" "$root/lib/polypack-mcp/python"
py="$root/lib/polypack-mcp/python/bin/python3"
uv pip install --python "$py" --target "$root/lib/polypack-mcp/lib" "$repo[polypack]"
find "$root/lib/polypack-mcp" -name __pycache__ -type d -prune -exec rm -rf {} +
rm -rf -- "$root/lib/polypack-mcp/lib/bin"

for cmd in polypack-mcp:polypack_mcp.server polypack-board:polypack_mcp.board.cli \
  polypack-dispatch:polypack_mcp.board.dispatcher; do
  cat > "$root/bin/${cmd%%:*}" <<LAUNCHER
#!/bin/sh
set -e
base="\$(dirname "\$(readlink -f "\$0")")/../lib/polypack-mcp"
export PYTHONPATH="\$base/lib\${PYTHONPATH:+:\$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
exec "\$base/python/bin/python3" -m ${cmd#*:} "\$@"
LAUNCHER
  chmod 0755 "$root/bin/${cmd%%:*}"
done
mkdir -p "$root/share/icons/hicolor/scalable/apps"
cp "$repo/docs/assets/logo-mark.svg" "$root/share/icons/hicolor/scalable/apps/polypack-mcp.svg"

artifact="polypack-mcp-$version-linux-x86_64.npk"
mkdir -p "$root/.npack"
jq -n --arg publisher "$publisher" --arg version "$version" --arg artifact "$artifact" \
  --arg date "$(date -u +%F)" \
  '{publisher:$publisher,name:"polypack-mcp",version:$version,artifact:$artifact,sha256:"",
    dependencies:[],conflicts:[],os:"linux",arch:"x86_64",format:"npk",runtime_requires:[],provides:[],
    app:({summary:"Persistent adaptive memory MCP server",description:"Polypack memory server for MCP clients such as Codex and Claude.",homepage:"https://github.com/imattau/polypack-mcp",license:"MIT",categories:["Development","AI"],support_url:"https://github.com/imattau/polypack-mcp/issues",icon:"share/icons/hicolor/scalable/apps/polypack-mcp.svg"} + {release_date:$date})}' > "$root/.npack/manifest.json"

npack pack "$root" --output "$out/$artifact"
npack manifest "$out/$artifact" --output "$out/${artifact%.npk}.manifest.json"
npack verify "$out/${artifact%.npk}.manifest.json"
echo "packed $out/$artifact"
