#!/usr/bin/env bash
# Read tag names on stdin and check that VERSION is the next patch, minor or major release.
set -euo pipefail
version=${1:?Usage: next-version.sh X.Y.Z}
stable='^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'
[[ "$version" =~ $stable ]] || { echo "Invalid release version $version." >&2; exit 1; }
latest="$(sed -nE 's/^v((0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))$/\1/p' | LC_ALL=C sort -t. -k1,1n -k2,2n -k3,3n | tail -n 1)"
[[ -n "$latest" ]] || exit 0
IFS=. read -r major minor patch <<<"$latest"
for allowed in "$major.$minor.$((patch + 1))" "$major.$((minor + 1)).0" "$((major + 1)).0.0"; do
    [[ "$version" != "$allowed" ]] || exit 0
done
echo "After v$latest, the next release must be the next patch, minor or major version (got $version)." >&2
exit 1
