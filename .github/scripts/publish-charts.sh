#!/usr/bin/env bash
# Push dist/*.tgz to the registry. A version it already holds must have the same bytes.
set -euo pipefail
version=${1:?Usage: publish-charts.sh X.Y.Z}
registry=oci://ghcr.io/permesi/charts

# Print the checksum the registry holds, or "absent".
held() {
    local output directory
    directory="$(mktemp -d -p "$RUNNER_TEMP")"
    if output="$(helm pull "$registry/$1" --version "$version" --destination "$directory" 2>&1)"; then
        sha256sum -- "$directory/$1-$version.tgz" | cut -d ' ' -f 1
    elif [[ "$output" == *"/$1:$version: not found"* ]]; then
        echo absent
    else
        echo "$output" >&2
        return 1
    fi
}

for chart in genesis permesi permesi-stack web; do
    package="dist/$chart-$version.tgz"
    expected="$(sha256sum -- "$package" | cut -d ' ' -f 1)"
    actual="$(held "$chart")"
    # GHCR can briefly answer 404 for a manifest it has just accepted.
    for delay in 0 5 10 15 20; do
        [[ "$actual" == absent ]] || break
        sleep "$delay"
        helm push "$package" "$registry" || true
        actual="$(held "$chart")"
    done
    [[ "$actual" == "$expected" ]] ||
        { echo "::error::$registry/$chart $version is $actual, expected $expected."; exit 1; }
    echo "Verified $chart $version in $registry."
done
