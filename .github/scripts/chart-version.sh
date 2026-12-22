#!/usr/bin/env bash
# Print the one stable version that every chart shares.
set -euo pipefail
versions="$(awk '/^version:/{print $2}' charts/*/Chart.yaml | sort -u)"
[[ "$versions" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] ||
    { echo "Expected one stable X.Y.Z version across the charts, got: ${versions//$'\n'/ }" >&2; exit 1; }
echo "$versions"
