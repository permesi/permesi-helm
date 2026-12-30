#!/usr/bin/env bash
# Build all candidate OCI archives from the pinned, clean CI checkout. The local
# tags name only this revision; the importer binds the actual manifests to Kind.
set -euo pipefail
root=$(pwd -P)
cd application
[[ "$APP_SHA" =~ ^[a-f0-9]{40}$ && "$(git rev-parse HEAD)" == "$APP_SHA" && -z "$(git status --porcelain)" ]] || {
  echo 'Development build requires the exact clean application revision' >&2
  exit 1
}
export BUILD_GIT_COMMIT_HASH="$APP_SHA"
# Do not qualify pre-existing untracked build outputs, including ignored files.
for path in dist-bin apps/web/dist; do
  [[ ! -e "$path" ]] || { echo "Development build requires fresh $path" >&2; exit 1; }
done
work=$(mktemp -d "${RUNNER_TEMP:?}/development-app.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
# Charts CI restores Cargo dependencies here. Keep the staged binaries and web output fresh.
export CARGO_TARGET_DIR="${DEVELOPMENT_CARGO_TARGET:-$work/target}"
cargo build --locked --release --target x86_64-unknown-linux-musl \
  --features telemetry -p permesi -p genesis --bin permesi --bin genesis
mkdir dist-bin
install -m 0755 "$CARGO_TARGET_DIR"/x86_64-unknown-linux-musl/release/{permesi,genesis} dist-bin/
./scripts/install-trunk
(cd apps/web && npm ci && trunk build --release)
mkdir "$root/archives"
for service in permesi genesis web; do
  dockerfile="services/$service/Dockerfile"
  if [[ "$service" == web ]]; then dockerfile=apps/web/Dockerfile; fi
  ref="localhost/permesi-candidate/$service:$APP_SHA"
  podman build --platform linux/amd64 --pull=always --format oci -f "$dockerfile" -t "$ref" .
  podman save --format oci-archive -o "$root/archives/application-$service.tar" "$ref"
done
[[ "$(git rev-parse HEAD)" == "$APP_SHA" && -z "$(git status --porcelain)" ]] || {
  echo 'Application sources changed during the development build' >&2
  exit 1
}
