#!/usr/bin/env bash
# Permesi quickstart verifier (DEVELOPMENT ONLY).
#
# Exercises the real dependencies installed by install.sh: PostgreSQL schema,
# ownership and grants; OpenBao mounts, key types, PKI issuance limits; and
# split-trust denials using tokens from the actual Kubernetes auth roles (or,
# before the application ServiceAccounts exist, tokens carrying exactly the
# roles' policies). Never prints Secret data, tokens or private keys.
set -euo pipefail

CONTEXT=""
NAMESPACE="permesi-quickstart"
RELEASE="permesi"
HELPER_RELEASE=""
HELPER_FULLNAME=""
DEPS_ONLY=false
RUNTIME_ARGS=()

usage() {
  cat <<'EOF'
Usage: bash scripts/quickstart/verify.sh --context <kube-context> \
         [--namespace <ns>] [--release <name>] [--deps-only]
         [--helper-release <name>] [--helper-fullname <name>]
         [--exercise-lifecycle] [--rotation-timeout SECONDS]
Requires python3; full mode also needs curl and Cargo (or QS_ADMISSION_BIN).
Helper release defaults to <release>-quickstart, fullname to helper release.
Umbrella example: --release permesi --helper-release permesi --helper-fullname permesi-quickstart
Lifecycle mode revokes application DB leases, requires fail-closed restart and
admission recovery, restarts/scales backend pods, and verifies leaf rotation.
EOF
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --context) CONTEXT="${2:?}"; shift 2 ;;
    --namespace) NAMESPACE="${2:?}"; shift 2 ;;
    --release) RELEASE="${2:?}"; shift 2 ;;
    --helper-release) HELPER_RELEASE="${2:?}"; shift 2 ;;
    --helper-fullname) HELPER_FULLNAME="${2:?}"; shift 2 ;;
    --deps-only) DEPS_ONLY=true; shift ;;
    --exercise-lifecycle) RUNTIME_ARGS+=(--exercise-lifecycle); shift ;;
    --rotation-timeout) RUNTIME_ARGS+=(--rotation-timeout "${2:?}"); shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; echo "verify.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -n "${CONTEXT}" ]] || { usage >&2; echo "verify.sh: --context is required" >&2; exit 2; }

K=(kubectl --context "${CONTEXT}" -n "${NAMESPACE}")
H=(helm --kube-context "${CONTEXT}" -n "${NAMESPACE}")
fullname() { if [[ "$1" == *"$2"* ]]; then echo "$1"; else echo "$1-$2"; fi; }
QS_RELEASE="${HELPER_RELEASE:-${RELEASE}-quickstart}"
QS_FULLNAME="${HELPER_FULLNAME:-${QS_RELEASE}}"
PERMESI_NAME="$(fullname "${RELEASE}" permesi)"
GENESIS_NAME="$(fullname "${RELEASE}-genesis" genesis)"
helper_settings="$("${H[@]}" get values "$QS_RELEASE" --all -o json \
  | python3 "$(dirname "${BASH_SOURCE[0]}")/settings.py" --fullname "$QS_FULLNAME" --namespace "$NAMESPACE" --lines)" \
  || { echo 'verify.sh: cannot resolve effective helper settings' >&2; exit 1; }
mapfile -t helper_fields <<< "$helper_settings"
PG_STATEFULSET="${helper_fields[0]}"
OPENBAO_DEPLOY="${helper_fields[3]}"
PG_POD="${PG_STATEFULSET}-0"
OIDC_ENABLED="${helper_fields[5]}"
HELPER_STATUS="$("${H[@]}" status "$QS_RELEASE" -o json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["info"]["status"])')" \
  || { echo 'verify.sh: cannot inspect helper release status' >&2; exit 1; }

FAILURES=0
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAILURES=$((FAILURES + 1)); }
check() { local desc="$1"; shift; if "$@" >/dev/null 2>&1; then pass "${desc}"; else fail "${desc}"; fi; }
section() { echo; echo "== $* =="; }

# Root-token OpenBao CLI inside the dev OpenBao pod (token comes from the pod env).
vroot() { "${K[@]}" exec "deploy/${OPENBAO_DEPLOY}" -c openbao -- bao "$@"; }
# OpenBao CLI with a caller-supplied token passed on stdin (never in argv).
vas() { local token="$1"; shift; printf '%s' "${token}" | "${K[@]}" exec -i "deploy/${OPENBAO_DEPLOY}" -c openbao -- \
  sh -c 'BAO_TOKEN="$(cat)" exec bao "$@"' bao "$@"; }
# psql as the PostgreSQL superuser over the in-pod Unix socket.
psql_q() { "${K[@]}" exec "${PG_POD}" -c postgresql -- psql -X -v ON_ERROR_STOP=1 -U postgres -tA "$@"; }
sql_is() { local want="$1" db="$2" q="$3"; [[ "$(psql_q -d "${db}" -c "${q}" 2>/dev/null)" == "${want}" ]]; }

# Always clean this invocation's leases/tokens, including on an early failure.
# Cleanup errors must change the result; never turn a failed revoke into success.
PT="" GT=""
LEASES=()
revoke_test_token() {
  printf '%s' "$1" | "${K[@]}" exec -i "deploy/${OPENBAO_DEPLOY}" -c openbao -- bao write auth/token/revoke token=- >/dev/null 2>&1
}
cleanup() {
  local status=$? lease tok
  trap - EXIT
  for lease in "${LEASES[@]}"; do
    if ! vroot lease revoke -sync "${lease}" >/dev/null 2>&1; then
      echo "FAIL: temporary database lease cleanup" >&2
      status=1
    fi
  done
  for tok in "${PT}" "${GT}"; do
    [[ -n "${tok}" ]] || continue
    if ! revoke_test_token "${tok}"; then
      echo "FAIL: temporary service token cleanup" >&2
      status=1
    fi
  done
  exit "${status}"
}
trap cleanup EXIT

echo "verify.sh: context=${CONTEXT} namespace=${NAMESPACE} release=${RELEASE}"

section "Dependencies"
check "helper Helm release deployed" test "$HELPER_STATUS" = deployed
check "PostgreSQL StatefulSet ready" test "$("${K[@]}" get statefulset "${PG_STATEFULSET}" -o jsonpath='{.status.readyReplicas}')" = 1
check "dev OpenBao Deployment ready" test "$("${K[@]}" get deployment "${OPENBAO_DEPLOY}" -o jsonpath='{.status.readyReplicas}')" = 1
if boot_status="$("${K[@]}" get jobs -l "app.kubernetes.io/instance=${QS_RELEASE},app.kubernetes.io/component=bootstrap" \
  --sort-by=.metadata.creationTimestamp -o json | python3 -c '
import json,sys
jobs=json.load(sys.stdin)["items"]
status=jobs[-1].get("status", {}) if jobs else {}
failed=any(c.get("type")=="Failed" and c.get("status")=="True" for c in status.get("conditions", []))
print("collected" if not jobs else "succeeded" if status.get("succeeded")==1 and not failed else "incomplete")')"; then
  if [[ "$boot_status" == collected ]]; then
    echo 'INFO: bootstrap Job collected; all durable PostgreSQL/OpenBao checks below remain required'
  else
    check "latest bootstrap Job succeeded" test "$boot_status" = succeeded
  fi
else
  fail "cannot inspect bootstrap Jobs (not evidence of normal collection)"
fi
check "only ClusterIP Services" test -z "$("${K[@]}" get svc -l "app.kubernetes.io/instance=${QS_RELEASE}" -o jsonpath='{range .items[?(@.spec.type!="ClusterIP")]}{.metadata.name}{end}')"

section "PostgreSQL schema, ownership and grants"
check "databases genesis/permesi owned by openbao_genesis/openbao_permesi" sql_is "genesis:openbao_genesis,permesi:openbao_permesi" postgres \
  "SELECT string_agg(datname||':'||pg_get_userbyid(datdba), ',' ORDER BY datname) FROM pg_database WHERE datname IN ('genesis','permesi')"
check "openbao_* owners: LOGIN CREATEROLE, not superuser" sql_is "2" postgres \
  "SELECT count(*) FROM pg_roles WHERE rolname IN ('openbao_genesis','openbao_permesi') AND rolcanlogin AND rolcreaterole AND NOT rolsuper AND NOT rolcreatedb"
if "${K[@]}" exec "${PG_POD}" -c postgresql -- sh -c 'cd /tmp && PGPASSWORD=change-me psql -X -U "$1" -d permesi -h 127.0.0.1 -c "select 1"' sh "openbao_permesi" >/dev/null 2>&1; then
  fail "openbao_permesi must not accept the change-me placeholder password"
else
  pass "openbao_permesi rejects the change-me placeholder password"
fi
check "runtime roles NOLOGIN, not superuser" sql_is "2" postgres \
  "SELECT count(*) FROM pg_roles WHERE rolname IN ('genesis_runtime','permesi_runtime') AND NOT rolcanlogin AND NOT rolsuper AND NOT rolcreaterole"
check "owners hold runtime roles WITH ADMIN OPTION (canonical grant)" sql_is "2" postgres \
  "SELECT count(*) FROM pg_auth_members m WHERE m.admin_option AND (pg_get_userbyid(m.roleid),pg_get_userbyid(m.member)) IN (('genesis_runtime','openbao_genesis'),('permesi_runtime','openbao_permesi'))"
check "credential managers may not end sessions of the whole server" sql_is "0" postgres \
  "SELECT count(*) FROM pg_auth_members WHERE roleid='pg_signal_backend'::regrole AND pg_get_userbyid(member) IN ('openbao_genesis_manager','openbao_permesi_manager')"
check "permesi_runtime has no CREATE on schema public" sql_is "f" permesi "SELECT has_schema_privilege('permesi_runtime','public','CREATE')"
check "genesis_runtime has no CREATE on schema public" sql_is "f" genesis "SELECT has_schema_privilege('genesis_runtime','public','CREATE')"
check "no cross-database CONNECT for the other owner" sql_is "false,false" postgres \
  "SELECT has_database_privilege('openbao_genesis','permesi','CONNECT')::text||','||has_database_privilege('openbao_permesi','genesis','CONNECT')::text"
check "Genesis test client 00000000-0000-0000-0000-000000000000 seeded" sql_is "1" genesis \
  "SELECT count(*) FROM clients WHERE uuid='00000000-0000-0000-0000-000000000000'"
check "no trust authentication for TCP connections" sql_is "0" postgres \
  "SELECT count(*) FROM pg_hba_file_rules WHERE type LIKE 'host%' AND auth_method='trust'"
if "${K[@]}" exec "${PG_POD}" -c postgresql -- sh -c 'cd /tmp && psql -X -U "$1" -d permesi -h 127.0.0.1 -w -c "select 1"' sh "openbao_permesi" >/dev/null 2>&1; then
  fail "TCP login without a password must fail"
else
  pass "TCP login without a password fails"
fi
echo "INFO: verify_permesi.sql ran as openbao_permesi in the bootstrap Job; check.sql (pg_cron) is NOT exercised by the quickstart"

section "OpenBao mounts, keys and PKI"
mount_type() { vroot read -field=type "sys/mounts/$1" 2>/dev/null; }
check "auth/kubernetes enabled" test "$(vroot read -field=type sys/auth/kubernetes 2>/dev/null)" = kubernetes
check "secret/permesi is KV v2" sh -c "test '$(mount_type secret/permesi)' = kv && test '$(vroot read -field=options sys/mounts/secret/permesi 2>/dev/null)' = 'map[version:2]'"
for m in transit/permesi:transit transit/genesis:transit database:database pki-root:pki pki-int:pki; do
  check "${m%%:*} is ${m##*:}" test "$(mount_type "${m%%:*}")" = "${m##*:}"
done
check "dev-mode default secret/ mount removed" test -z "$(mount_type secret)"
for k in transit/permesi/keys/totp:chacha20-poly1305 transit/permesi/keys/identity-providers:chacha20-poly1305 transit/genesis/keys/genesis-signing:ed25519 transit/permesi/keys/oidc-signing:rsa-2048; do
  # Disabled mode may retain a prior key; the permission-denial check below is mandatory.
  [[ "$k" != transit/permesi/keys/oidc-signing:* || "$OIDC_ENABLED" == true ]] || continue
  key="${k%%:*}"
  check "${key} type ${k##*:}" test "$(vroot read -field=type "${key}" 2>/dev/null)" = "${k##*:}"
  period=2592000
  if [[ "$key" == transit/genesis/keys/genesis-signing ]]; then period=0; fi
  check "${key} non-exportable, no plaintext backup, configured rotation" test \
    "$(vroot read -field=exportable "${key}")/$(vroot read -field=allow_plaintext_backup "${key}")/$(vroot read -field=auto_rotate_period "${key}")" = "false/false/${period}"
done
seed_fp="$(vroot kv get -mount=secret/permesi -field=opaque_server_seed config 2>/dev/null | sha256sum | cut -c1-12 || true)"
pepper_len="$(vroot kv get -mount=secret/permesi -field=mfa_recovery_pepper config 2>/dev/null | base64 -d 2>/dev/null | wc -c || true)"
seed_len="$(vroot kv get -mount=secret/permesi -field=opaque_server_seed config 2>/dev/null | base64 -d 2>/dev/null | wc -c || true)"
check "opaque_server_seed and mfa_recovery_pepper are 32-byte standard base64" test "${seed_len}/${pepper_len}" = "32/32"
check "database/config/{permesi,genesis} restricted to their own role" test \
  "$(vroot read -field=allowed_roles database/config/permesi)/$(vroot read -field=allowed_roles database/config/genesis)" = "[permesi]/[genesis]"
for svc in permesi genesis; do
  check "database/config/${svc} initial manager rotation completed" test \
    "$(vroot kv get -mount=secret/permesi -field=state "bootstrap/manager-rotation/${svc}")/$(vroot kv get -mount=secret/permesi -field=manager "bootstrap/manager-rotation/${svc}")" \
    = "completed/openbao_${svc}_manager"
done
ca_chain="$(vroot read -field=certificate pki-int/cert/ca_chain 2>/dev/null || true)"
check "pki-int CA chain = intermediate + root (2 certificates)" test "$(grep -c 'BEGIN CERTIFICATE' <<<"${ca_chain}")" = 2
ca_fp="$(printf '%s' "${ca_chain}" | sha256sum | cut -c1-12)"
svc_fqdn="${PERMESI_NAME}.${NAMESPACE}.svc"
check "permesi-runtime issues exact Service DNS (${svc_fqdn})" vroot write -field=serial_number pki-int/issue/permesi-runtime common_name="${svc_fqdn}" ttl=5m
for bad in "evil.${svc_fqdn}" "*.${NAMESPACE}.svc" "${GENESIS_NAME}.${NAMESPACE}.svc" "localhost" "example.com"; do
  if vroot write -field=serial_number pki-int/issue/permesi-runtime common_name="${bad}" ttl=5m >/dev/null 2>&1; then
    fail "permesi-runtime must refuse ${bad}"
  else
    pass "permesi-runtime refuses ${bad}"
  fi
done
if vroot write -field=serial_number pki-int/issue/permesi-runtime common_name="${svc_fqdn}" ip_sans=127.0.0.1 ttl=5m >/dev/null 2>&1; then
  fail "permesi-runtime must refuse IP SANs"
else
  pass "permesi-runtime refuses IP SANs"
fi

section "Kubernetes auth roles"
for svc in permesi:"${PERMESI_NAME}" genesis:"${GENESIS_NAME}"; do
  role="${svc%%:*}" sa="${svc##*:}"
  check "role ${role} bound to SA ${sa} in ${NAMESPACE} only, audience openbao" test \
    "$(vroot read -field=bound_service_account_names "auth/kubernetes/role/${role}")|$(vroot read -field=bound_service_account_namespaces "auth/kubernetes/role/${role}")|$(vroot read -field=audience "auth/kubernetes/role/${role}")" \
    = "[${sa}]|[${NAMESPACE}]|openbao"
done

# role_token <role> <sa>: real Kubernetes-auth login when the application
# ServiceAccount exists, otherwise a short-lived token with exactly the role's
# policies. Prints the token (captured, never echoed).
token_source() {
  if "${K[@]}" get serviceaccount "$1" >/dev/null 2>&1; then echo "kubernetes auth login (SA $1)"; else echo "policy-equivalent token (SA $1 not created yet)"; fi
}
role_token() {
  local role="$1" sa="$2"
  if "${K[@]}" get serviceaccount "${sa}" >/dev/null 2>&1; then
    "${K[@]}" create token "${sa}" --audience openbao --duration 10m \
      | "${K[@]}" exec -i "deploy/${OPENBAO_DEPLOY}" -c openbao -- \
          bao write -field=token auth/kubernetes/login role="${role}" jwt=-
  else
    local p args=()
    for p in $(vroot read -field=token_policies "auth/kubernetes/role/${role}" | tr -d '[]'); do args+=("-policy=${p}"); done
    vroot token create -field=token -ttl=10m -no-default-policy "${args[@]}"
  fi
}

section "Split trust (real requests with service tokens)"
PT="$(role_token permesi "${PERMESI_NAME}" || true)"; echo "INFO: permesi token: $(token_source "${PERMESI_NAME}")"
GT="$(role_token genesis "${GENESIS_NAME}" || true)"; echo "INFO: genesis token: $(token_source "${GENESIS_NAME}")"
[[ -n "${PT}" && -n "${GT}" ]] || fail "could not obtain service tokens"

allow() { local desc="$1" tok="$2"; shift 2; if vas "${tok}" "$@" >/dev/null 2>&1; then pass "allowed: ${desc}"; else fail "should be allowed: ${desc}"; fi; }
deny()  { local desc="$1" tok="$2"; shift 2; local out; if out="$(vas "${tok}" "$@" 2>&1)"; then fail "should be denied: ${desc}"; elif grep -q 'permission denied' <<<"${out}"; then pass "denied: ${desc}"; else fail "unexpected error (not a permission denial): ${desc}"; fi; }

allow "permesi reads secret/permesi/data/config" "${PT}" kv get -mount=secret/permesi -field=opaque_server_seed config
allow "permesi generates a TOTP data key (transit/permesi/datakey/plaintext/totp)" "${PT}" write -f -field=ciphertext transit/permesi/datakey/plaintext/totp
allow "permesi encrypts a provider secret (transit/permesi/encrypt/identity-providers)" "${PT}" write -field=ciphertext transit/permesi/encrypt/identity-providers plaintext=cXVpY2tzdGFydA==
if [[ "$OIDC_ENABLED" == true ]]; then
  allow "permesi signs with transit/permesi/sign/oidc-signing" "${PT}" write -field=signature transit/permesi/sign/oidc-signing input=cXVpY2tzdGFydA==
else
  deny "OIDC-disabled permesi -> transit/permesi/sign/oidc-signing" "${PT}" write -field=signature transit/permesi/sign/oidc-signing input=cXVpY2tzdGFydA==
fi
allow "permesi issues its listener certificate" "${PT}" write -field=serial_number pki-int/issue/permesi-runtime common_name="${svc_fqdn}" ttl=5m
allow "permesi reads pki-int/cert/ca_chain" "${PT}" read -field=certificate pki-int/cert/ca_chain
allow "genesis signs with transit/genesis/sign/genesis-signing" "${GT}" write -field=signature transit/genesis/sign/genesis-signing input=cXVpY2tzdGFydA== key_version=1
allow "genesis issues its listener certificate" "${GT}" write -field=serial_number pki-int/issue/genesis-runtime common_name="${GENESIS_NAME}.${NAMESPACE}.svc" ttl=5m
deny "permesi -> transit/genesis/sign/genesis-signing" "${PT}" write transit/genesis/sign/genesis-signing input=cXVpY2tzdGFydA== key_version=1
deny "permesi -> database/creds/genesis" "${PT}" read database/creds/genesis
deny "permesi -> pki-int/issue/genesis-runtime" "${PT}" write pki-int/issue/genesis-runtime common_name="${GENESIS_NAME}.${NAMESPACE}.svc"
deny "permesi -> transit/permesi/keys/oidc-signing/rotate" "${PT}" write -f transit/permesi/keys/oidc-signing/rotate
deny "permesi -> token creation" "${PT}" token create -ttl=5m
deny "genesis -> secret/permesi/data/config" "${GT}" read secret/permesi/data/config
# Scoped workload tokens do not have sys/capabilities-self. The verifier sends
# the token on stdin to its existing bootstrap operator and accepts exactly read.
read_only_path() {
  local token="$1" path="$2"
  printf '%s' "$token" | "${K[@]}" exec -i "deploy/${OPENBAO_DEPLOY}" -c openbao -- \
    bao write -format=json sys/capabilities token=- path="$path" \
    | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["data"]["capabilities"] != ["read"])'
}
allow "permesi reads its outbox key ring" "${PT}" kv get -mount=secret/permesi -field=active_kid email-outbox
for path in secret/permesi/data/email-outbox secret/permesi/data/smtp; do
  check "permesi has read-only access to ${path}" read_only_path "${PT}" "${path}"
  deny "genesis -> ${path}" "${GT}" read "${path}"
done
deny "genesis -> database/creds/permesi" "${GT}" read database/creds/permesi
deny "genesis -> transit/permesi/decrypt/totp" "${GT}" write transit/permesi/decrypt/totp ciphertext=vault:v1:AAAA
deny "genesis -> transit/permesi/decrypt/identity-providers" "${GT}" write transit/permesi/decrypt/identity-providers ciphertext=vault:v1:AAAA
deny "genesis -> transit/permesi/sign/oidc-signing" "${GT}" write transit/permesi/sign/oidc-signing input=cXVpY2tzdGFydA==
deny "genesis -> pki-int/issue/permesi-runtime" "${GT}" write pki-int/issue/permesi-runtime common_name="${svc_fqdn}"
deny "genesis -> sys/mounts" "${GT}" read sys/mounts

# Retain the exact issued identity privately. Other application roles cannot
# satisfy this proof. Do not print OpenBao JSON, usernames, passwords or lease IDs.
for pair in permesi:"${PT}" genesis:"${GT}"; do
  svc="${pair%%:*}" tok="${pair#*:}"
  if credentials="$(vas "${tok}" read -format=json "database/creds/${svc}" 2>/dev/null)" &&
     identity="$(printf '%s' "${credentials}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["lease_id"]); print(d["data"]["username"])')" ; then
    lease="${identity%%$'\n'*}"
    username="${identity#*$'\n'}"
    unset credentials identity
    if [[ -z "${lease}" || -z "${username}" || "${username}" == *$'\n'* ]]; then
      fail "database/creds/${svc} returned an invalid identity"
      continue
    fi
    LEASES+=("${lease}")
    # SQL literal quoting, even though the normal OpenBao username is generated.
    quoted_user="${username//\'/\'\'}"
    lookup_privilege="has_table_privilege(oid,'users','SELECT')"
    if [[ "$svc" == genesis ]]; then
      lookup_privilege="has_column_privilege(oid,'clients','uuid','SELECT')"
      lookup_privilege+=" AND NOT has_table_privilege(oid,'clients','SELECT') AND rolconnlimit=10"
    fi
    check "database/creds/${svc}: exact issued identity has only its runtime role and required privileges" \
      sql_is "t" "${svc}" \
      "SELECT pg_has_role(oid,'${svc}_runtime','MEMBER') AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb AND rolcanlogin
       AND (SELECT count(*) FROM pg_auth_members WHERE member=pg_roles.oid)=1
       AND has_database_privilege(oid,'${svc}','CONNECT')
       AND NOT has_database_privilege(oid,'$([[ "${svc}" == permesi ]] && echo genesis || echo permesi)','CONNECT')
       AND has_schema_privilege(oid,'public','USAGE') AND NOT has_schema_privilege(oid,'public','CREATE')
       AND $lookup_privilege
       FROM pg_roles WHERE rolname='${quoted_user}'"
    if vroot lease revoke -sync "${lease}" >/dev/null 2>&1; then
      LEASES=("${LEASES[@]:0:${#LEASES[@]}-1}")
      check "database/creds/${svc}: exact issued role is absent after successful lease revocation" \
        sql_is "0" postgres "SELECT count(*) FROM pg_roles WHERE rolname='${quoted_user}'"
    else
      fail "database/creds/${svc}: lease revocation failed"
    fi
    unset username quoted_user lease
  else
    fail "database/creds/${svc} not issued for ${svc}"
  fi
done
for token_var in PT GT; do
  if revoke_test_token "${!token_var}"; then
    printf -v "${token_var}" ''
    pass "temporary ${token_var} service token revoked"
  else
    fail "temporary ${token_var} service token revocation failed"
  fi
done

section "Identity fingerprints (compare across reruns; no secret material)"
echo "INFO: opaque_server_seed sha256[:12]=${seed_fp}"
ring_fp="$(vroot kv get -format=json -mount=secret/permesi email-outbox | python3 -c '
import hashlib, json, sys
record = json.load(sys.stdin)["data"]["data"]
print(hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12])')"
echo "INFO: email-outbox ring sha256[:12]=${ring_fp}"
echo "INFO: pki-int ca_chain sha256[:12]=${ca_fp}"
echo "INFO: transit genesis-signing latest_version=$(vroot read -field=latest_version transit/genesis/keys/genesis-signing)"
echo "INFO: transit genesis-signing public keys sha256[:12]=$(vroot read -field=keys transit/genesis/keys/genesis-signing | sha256sum | cut -c1-12)"

if [[ "$DEPS_ONLY" != true && "${FAILURES}" -eq 0 ]]; then
  section "Real application runtime (temporary verifier credentials already revoked)"
  python3 "$(dirname "${BASH_SOURCE[0]}")/verify-runtime.py" \
    --context "$CONTEXT" --namespace "$NAMESPACE" --release "$RELEASE" --helper-fullname "$QS_FULLNAME" \
    --openbao-deployment "$OPENBAO_DEPLOY" --postgres-pod "$PG_POD" "${RUNTIME_ARGS[@]}" \
    || fail "application runtime verification"
fi

echo
if [[ ${FAILURES} -eq 0 ]]; then
  echo "verify.sh: ALL CHECKS PASSED"
else
  echo "verify.sh: ${FAILURES} CHECK(S) FAILED"
  exit 1
fi
