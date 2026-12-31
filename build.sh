#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [[ $# -gt 1 || ( $# -eq 1 && ! "${1:-}" =~ ^v[0-9]{4}\.(0|[1-9][0-9]?)\.(0|[1-9][0-9]*)$ ) ]]; then
  echo "Usage: ./build.sh [vYYYY.M.P]" >&2
  exit 1
fi

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
component=custom_components/kawasaki

if (( $# == 1 )); then
  # Export only tracked files. The tag may predate the release workflow.
  # Use the runner's file modes so local builds reproduce its checksum.
  umask 022
  commit=$(git rev-parse --verify "refs/tags/$1^{commit}")
  git archive "$commit" "$component" hacs.json tests | tar -x -C "$tmp"
  (
    cd "$tmp"
    python3 -B -m unittest discover -s tests
    jq -e '.zip_release == true and .filename == "kawasaki.zip"' hacs.json >/dev/null
    manifest="$component/manifest.json"
    jq -e --arg version "${1#v}" 'select(.domain == "kawasaki") | .version = $version' \
      "$manifest" > manifest.json
    touch -r "$manifest" manifest.json
    mv manifest.json "$manifest"
  )
else
  # Preserve the local build command for testing working tree changes.
  mkdir -p "$tmp/custom_components"
  cp -R "$component" "$tmp/$component"
fi

(
  cd "$tmp/$component"
  test -s manifest.json
  test -s __init__.py
  find . -type f ! -path '*/__pycache__/*' ! -name '*.py[co]' ! -name '.*' -print \
    | LC_ALL=C sort | TZ=UTC zip -Xq "$tmp/kawasaki.zip" -@
)
unzip -tq "$tmp/kawasaki.zip"
mv "$tmp/kawasaki.zip" kawasaki.zip
echo "Built kawasaki.zip"
