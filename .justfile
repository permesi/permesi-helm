# Needs mise and the helm-unittest plugin. See RELEASING.md for the release flow.
default:
    @just --list

# Check the charts and the release scripts locally, without a cluster
test:
    mise x helm@3.16.4 uv@latest -- uv run --no-project --python 3.12 --with-requirements scripts/ci/requirements.txt bash scripts/ci/test-local.sh

# Run the live Agent login tests on a disposable Kind cluster (try --help)
[positional-arguments]
test-k8s *args:
    @mise x kind@0.33.0 kubectl@1.37.3 helm@3.16.4 openbao@2.7.4 opentofu@1.13.10 uv@latest -- uv run --no-project --python 3.12 --with-requirements scripts/ci/requirements.txt scripts/ci/test-k8s.py "$@"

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
