#!/usr/bin/env bash
# Exercise `just bump` in disposable repositories with a throwaway signing key.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
temp=$(mktemp -d)
trap 'rm -rf -- "${temp:?}"' EXIT
export GIT_CONFIG_GLOBAL=/dev/null SSH_AUTH_SOCK=
ssh-keygen -q -t ed25519 -N '' -f "$temp/key"
mkdir "$temp/bin"
# Stands in for `just test` in the candidate worktree.
cat > "$temp/bin/just" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
echo tested >> "$LOG.tests"
case "$MODE" in
    fail) exit 1 ;;
    rewrite) echo changed >> README.md ;;
    stage) echo changed >> README.md; git add README.md ;;
    edit) echo changed >> "$EDITOR_REPO/README.md" ;;
esac
STUB
chmod +x "$temp/bin/just"

# fixture NAME: a sandbox checkout at chart version 0.7.4, tagged v0.7.4 on origin/main.
fixture() {
    repo="$temp/$1"
    git init -q --bare "$repo.origin"
    git init -q -b main "$repo"
    cd "$repo"
    mkdir -p .github scripts
    cp -R "$root/.github/scripts" .github/
    cp "$root/scripts/bump-release.sh" scripts/
    cp "$root/README.md" .
    for chart in permesi genesis web permesi-stack; do
        mkdir -p "charts/$chart"
        cp "$root/charts/$chart/Chart.yaml" "$root/charts/$chart/values.yaml" "charts/$chart/"
        sed -E -i 's/^version: .*/version: 0.7.4/' "charts/$chart/Chart.yaml"
    done
    git config user.name Test
    git config user.email test@example.org
    git config gpg.format ssh
    git config user.signingkey "$temp/key"
    git add .
    git commit -qm initial
    git tag v0.7.4
    git remote add origin "$repo.origin"
    git push -q origin main v0.7.4
    git switch -qc sandbox
}
# bump KIND MODE: run the recipe; sets $status.
bump() {
    start=$(git rev-parse HEAD)
    status=0
    MODE=$2 LOG="$repo.log" EDITOR_REPO=$repo PATH="$temp/bin:$PATH" \
        bash .github/scripts/release-bump.sh "$1" >"$repo.log" 2>&1 || status=$?
}
fail() { cat "$repo.log" >&2; echo "Failed: $1" >&2; exit 1; }
refused() { # WHAT: no commit and no leftover worktree.
    [[ "$status" != 0 && "$(git rev-parse HEAD)" == "$start" && "$(git worktree list | wc -l)" == 1 ]] || fail "$1"
    echo "Passed: $1"
}

for expected in "patch 0.7.5" "minor 0.8.0" "major 1.0.0"; do
    read -r kind version <<<"$expected"
    fixture "$kind"
    bump "$kind" pass
    [[ "$status" == 0 && "$(git log -1 --format=%s)" == "Bump version to $version" &&
       "$(git rev-parse HEAD^)" == "$start" && "$(bash .github/scripts/chart-version.sh)" == "$version" &&
       -z "$(git status --porcelain)" && "$(git worktree list | wc -l)" == 1 ]] || fail "$kind bump"
    grep -q '^gpgsig ' <<<"$(git cat-file commit HEAD)" || fail "$kind bump is signed"
    [[ "$(grep -c "^    version: $version$" charts/permesi-stack/Chart.yaml)" == 3 ]] || fail "$kind dependencies"
    echo "Passed: a $kind bump commits $version, signed and tested"
done
bump patch pass
refused "a second bump of an unreleased version is refused"

for mode in fail rewrite stage; do
    fixture "$mode"
    bump patch "$mode"
    refused "checks that $mode leave the branch unchanged"
done
fixture edit
bump patch edit
refused "an edit made during the bump stops it"
grep -q changed README.md || fail "the edit is kept"

fixture dirty
echo note > note
bump patch pass
refused "uncommitted work is refused"
[[ ! -e "$repo.log.tests" ]] || fail "refusals come before the tests"

fixture reserved
git switch -q main
bump patch pass
refused "main is reserved"

fixture behind
git switch -q main
git commit -q --allow-empty -m "App release"
git push -q origin main
git switch -q sandbox
bump patch pass
refused "a branch without the latest main is refused"
