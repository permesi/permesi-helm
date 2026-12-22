#!/usr/bin/env bash
# Publish dist/ as release v$VERSION through a verified draft, or verify the published one.
set -euo pipefail
tag="v$VERSION"
releases="repos/$GITHUB_REPOSITORY/releases"
marker="<!-- Release run $GITHUB_RUN_ID at $GITHUB_SHA -->"
fail() { echo "::error::$*"; exit 1; }

find_release() {
    gh api --paginate --slurp "$releases?per_page=100" |
        jq -c --arg tag "$tag" '
            [.[][] | select(.tag_name == $tag)] |
            if length <= 1 then .[0] else error("Multiple releases for this version") end
        '
}
owned_draft() {
    jq -e --arg sha "$GITHUB_SHA" --arg marker "$marker" '
        .draft == true and .target_commitish == $sha and (.body | contains($marker))
    ' <<<"$1" >/dev/null
}
next_version() {
    gh api --paginate "repos/$GITHUB_REPOSITORY/tags?per_page=100" --jq '.[].name' |
        bash .github/scripts/next-version.sh "$VERSION"
}

existing="$(find_release)"
if [[ "$existing" == null ]] || jq -e '.draft == true' <<<"$existing" >/dev/null; then
    next_version
    if [[ "$existing" != null ]]; then
        owned_draft "$existing" || fail "An unrelated draft already exists for $tag. Inspect it first."
        gh api -X DELETE "$releases/$(jq -er .id <<<"$existing")"
    fi
    printf '\n%s\n' "$marker" >>"$RUNNER_TEMP/notes.md"
    gh release create "$tag" dist/* --draft --target "$GITHUB_SHA" \
        --title "permesi-helm $VERSION" --notes-file "$RUNNER_TEMP/notes.md"
    draft="$(find_release)"
    owned_draft "$draft" || fail "The draft changed during upload."
    expected="$(cd dist && sha256sum -- * | awk '{print $2, "sha256:" $1}' | LC_ALL=C sort)"
    actual="$(jq -er '.assets[] | if .state == "uploaded" and (.digest | type == "string")
        then "\(.name) \(.digest)" else error("Incomplete draft asset") end' <<<"$draft" | LC_ALL=C sort)"
    [[ "$actual" == "$expected" ]] || fail "The uploaded draft assets differ from the packaged charts."
    next_version
    gh api -X PATCH "$releases/$(jq -er .id <<<"$draft")" -F draft=false -f make_latest=true >/dev/null
else
    echo "Verifying the already published release $tag."
fi

tag_sha="$(gh api "repos/$GITHUB_REPOSITORY/git/ref/tags/$tag" --jq '.object | select(.type == "commit").sha')"
[[ "$tag_sha" == "$GITHUB_SHA" ]] || fail "Tag $tag points at $tag_sha instead of $GITHUB_SHA."
published="$(mktemp -d -p "$RUNNER_TEMP")"
gh release download "$tag" --dir "$published"
diff <(cd dist && sha256sum -- *) <(cd "$published" && sha256sum -- *) ||
    fail "The published assets differ from the packaged charts."
echo "Verified release $tag at $GITHUB_SHA."
