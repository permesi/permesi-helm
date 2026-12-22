#!/usr/bin/env bash
# Require CI OK from the Charts CI push to develop at the requested SHA.
set -euo pipefail
repo=${1:?Usage: ci-ok-status.sh OWNER/REPO SHA}
sha=${2:?Usage: ci-ok-status.sh OWNER/REPO SHA}
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "Expected a full commit SHA." >&2; exit 1; }
actions="repos/$repo/actions"

run="$(gh api --hostname github.com -X GET "$actions/workflows/charts-ci.yml/runs" \
    -f branch=develop -f event=push -f "head_sha=$sha" -F per_page=1 |
    jq -r --arg sha "$sha" '
        .workflow_runs[0] // empty |
        select(.head_sha == $sha and .head_branch == "develop" and .event == "push") |
        [.id, .html_url] | @tsv
    ')"
[[ -n "$run" ]] || {
    echo "No Charts CI push on develop for $sha. Check https://github.com/$repo/actions/workflows/charts-ci.yml" >&2
    exit 1
}
read -r id url <<<"$run"
verdict="$(gh api --hostname github.com --paginate --slurp "$actions/runs/$id/jobs?filter=latest&per_page=100" |
    jq -r '
        [.[].jobs[] | select(.name == "CI OK")] |
        if length == 0 then "missing or pending"
        elif length != 1 then "ambiguous"
        elif .[0].status != "completed" then "pending"
        else .[0].conclusion // "missing" end
    ')"
[[ "$verdict" == success ]] || {
    echo "CI OK is $verdict for $sha on develop ($url). Wait for CI or rerun the failed jobs." >&2
    exit 1
}
echo "CI OK passed for $sha on develop ($url)."
