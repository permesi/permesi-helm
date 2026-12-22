#!/usr/bin/env bash
# Bump the chart version in a temporary worktree, test it, then commit it to this branch.
set -euo pipefail
kind=${1:?Usage: release-bump.sh patch|minor|major}
fail() { printf '%s\n' "$*" >&2; exit 1; }

checkout="$(git rev-parse --show-toplevel)"
cd "$checkout"
branch="$(git symbolic-ref --quiet --short HEAD)" || fail "Switch to a working branch before bumping."
[[ "$branch" != main && "$branch" != develop ]] ||
    fail "Bump from a working branch such as sandbox (current branch: $branch)."
start="$(git rev-parse HEAD)"
unchanged() {
    [[ "$(git -C "$checkout" symbolic-ref --quiet --short HEAD)" == "$branch" &&
       "$(git -C "$checkout" rev-parse HEAD)" == "$start" &&
       -z "$(git -C "$checkout" status --porcelain)" ]]
}
unchanged || fail "Commit or stash your changes before bumping."

git fetch --quiet --tags origin
for base in main develop; do
    if git rev-parse --verify --quiet "refs/remotes/origin/$base" >/dev/null; then
        git merge-base --is-ancestor "origin/$base" HEAD ||
            fail "$branch lacks commits from origin/$base. Update it before bumping."
    fi
done
current="$(bash .github/scripts/chart-version.sh)"
IFS=. read -r major minor patch <<<"$current"
case "$kind" in
    patch) version="$major.$minor.$((patch + 1))" ;;
    minor) version="$major.$((minor + 1)).0" ;;
    major) version="$((major + 1)).0.0" ;;
    *) fail "Expected patch, minor or major." ;;
esac
git tag --list 'v*' | bash .github/scripts/next-version.sh "$version"

scratch="$(mktemp -d)"
cleanup() {
    cd "$checkout"
    [[ ! -d "$scratch/candidate" ]] || git worktree remove --force "$scratch/candidate"
    rmdir "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
git worktree add --quiet --detach "$scratch/candidate" "$start"
cd "$scratch/candidate"
bash scripts/bump-release.sh --chart-only "$version"
git add --update
bump="$(git write-tree)"
echo "Checking the release candidate ($version)..."
just test
[[ -z "$(git status --porcelain | grep -v '^M  ' || true)" && "$(git write-tree)" == "$bump" ]] ||
    fail "The checks changed files in the candidate."
unchanged || fail "The starting checkout changed during the bump. Inspect git status."
git commit --quiet -S -m "Bump version to $version"
candidate="$(git rev-parse HEAD)"
git -C "$checkout" merge --quiet --ff-only "$candidate"
echo "Prepared $version at $candidate. Push the commit and wait for CI OK."
