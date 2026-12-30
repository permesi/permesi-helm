#!/usr/bin/env bash
set -euo pipefail

for attempt in 1 2 3; do
    if helm plugin install https://github.com/helm-unittest/helm-unittest --version v0.8.2; then
        exit 0
    fi
    if (( attempt == 3 )); then
        exit 1
    fi
    echo "::warning::helm-unittest installation failed on attempt $attempt; retrying."
    sleep "$((attempt * 5))"
done
