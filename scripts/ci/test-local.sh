#!/usr/bin/env bash
# Run every chart and release check that needs no cluster. Changes no tracked file.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
grep -q '^unittest' <<<"$(helm plugin list)" || {
    echo "Install helm-unittest: helm plugin install https://github.com/helm-unittest/helm-unittest --version v0.8.2" >&2
    exit 1
}
python3 scripts/ci/check-release-fixture.py
python3 scripts/ci/release-notes.py check
# An ignored Chart.lock from an older version would stop the build, so resolve again.
helm dependency update --skip-refresh charts/permesi-stack >/dev/null
helm unittest charts/permesi charts/genesis charts/web charts/permesi-stack scripts/quickstart/chart
for overlay in "" isolated approle; do
    helm template permesi charts/permesi-stack -n permesi --kube-version 1.32.2 \
        -f docs/examples/openbao-shared.yaml ${overlay:+-f "docs/examples/openbao-$overlay.yaml"} >/dev/null
done
python3 scripts/ci/test-chart-contracts.py
python3 -m unittest discover -s scripts/ci -p 'test_*.py'
python3 scripts/ci/test-release.py
python3 -m unittest discover -s scripts/quickstart/tests -p 'test_*.py'
bash scripts/ci/test-release-bump.sh
bash scripts/ci/test-release-develop.sh
echo "Local checks passed."
