# Needs mise and the helm-unittest plugin. See RELEASING.md for the release flow.
default:
    @just --list

# Check the charts and the release scripts locally, without a cluster
test:
    mise x helm@3.16.4 uv@latest -- uv run --no-project --python 3.12 --with-requirements scripts/ci/requirements.txt bash scripts/ci/test-local.sh

# Bump the patch version, test it and commit it
bump: (_bump "patch")

# Bump the minor version, test it and commit it
bump-minor: (_bump "minor")

# Bump the major version, test it and commit it
bump-major: (_bump "major")

_bump kind:
    @bash .github/scripts/release-bump.sh {{quote(kind)}}

# Release the tested develop commit and fast-forward main
release:
    @bash .github/scripts/release-develop.sh
