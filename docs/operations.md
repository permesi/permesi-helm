# Permesi operations runbook

Concise operational runbook for the `permesi-stack` umbrella chart. The
production example (`docs/examples/production-stack.yaml`) demonstrates a
working release/namespace/Service/TLS profile; this document explains the
prerequisites and day-2 procedures behind it.

Component charts: `charts/permesi`, `charts/genesis`, `charts/web`. Application
source paths below are relative to the application repository (`permesi/`).

## 1. Prerequisites

1. **Production external PostgreSQL with backups.** Production charts do not
   provision database storage. The opt-in quickstart is disposable, not a
   production database. Helm rollback does **not** roll back schema or data.
2. **Apply canonical SQL before rollout.** Follow the [fresh database
   bootstrap](install-guide.md#21-prepare-the-bootstrap-credentials) with
   separate owner passwords and an authenticated passfile. Run the matching
   application's `00_init.sql` to create the databases, owners, and runtime
   roles and load both schemas. The applications expect that schema at startup
   and run no migrations. Review schema changes before using existing data.
3. **OpenBao** with the service-specific transit/KV/database/PKI mounts and exact
   SA/namespace/audience Kubernetes bindings for Agent or optional native login.
   Follow the [OpenBao provisioning guide](install-guide.md) using separate
   database credential managers. Agent can authenticate with Kubernetes, and
   AppRole is available as another deployment mode.
4. **Trust and TLS.** Agent renders backend bundles into memory volumes, not
   Kubernetes Secrets. Admission trust needs no CA: Permesi reads the approved
   Genesis public keys from the core OpenBao authority record. OpenBao/DB public
   trust anchors and operator-managed edge TLS are separate. Secret/ESO inputs
   remain supported. See §3 and the [manual guide](install-guide.md).

## 2. OpenBao setup

### 2.1 AppRole URL semantics (F-01)

Both services accept either an OpenBao origin or the full login endpoint: an
origin with an empty or `/` path is completed to `/v1/auth/approle/login`, and any
other URL (a reverse-proxy prefix or a custom auth mount) is used verbatim
(`crates/openbao_client/src/lib.rs`, `approle_login_url`). Agent socket mode is
passed through unchanged.

```yaml
permesi:
  openbao:
    url: https://openbao.example.com:8200/v1/auth/approle/login
genesis:
  openbao:
    url: https://openbao.example.com:8200
```

### 2.2 Restart-safe authentication (F-02)

The application logs in on every startup and cannot reuse a consumed one-use
credential. The application's OpenTofu module
(`openbao/contrib/opentofu/approle.tf`) sets `secret_id_num_uses = 1` and a
one-hour SecretID TTL (`secret_id_ttl = 3600`). The token of a login without the
Agent has a period of two hours and no maximum age, so the running service keeps
it by renewing it. When renewing keeps failing, the process stops one minute
before its credentials end, so that it can log in again.

Credentials must therefore remain valid for **every future pod start**, not just
the current rollout: restarts, rescheduling, scale-out, and the re-login that
follows a renewal failure. Pick **one** of:

- **OpenBao Agent (recommended).** Use the chart-managed Agent sidecar
  (`openbao.agent.enabled: true`). It authenticates via Kubernetes auth, or AppRole
  with `openbao.agent.auth.method: approle`, and renders
  the TLS bundle; set `openbao.url` to the Unix socket it listens on. The agent
  re-authenticates and renews independently of the application, so replicas and
  restarts always have a live token. The agent socket must already exist when the
  transport is constructed. See §2.4.
- **Long-lived SecretID plus a rotation procedure.** Provision the AppRole with a
  `secret_id_num_uses`/`secret_id_ttl` policy that covers the Secret's whole
  service life, and rotate it *before* expiry: update the Secret, then
  `kubectl rollout restart` the Deployment so every replica re-logs-in with the
  new SecretID. A SecretID whose TTL merely outlives the current rollout is not
  enough — a later restart, scale-out, or re-login after a renewal failure would
  hit an expired or exhausted credential.

**Without the Agent, per-replica one-use credentials do not survive restarts.** With
`secret_id_num_uses = 1`, each SecretID can be consumed once, so replicas beyond
the first (and any later restart) fail; distributing a distinct one-use SecretID
per replica still breaks on rescheduling or restart.

**Wrapped tokens are bootstrap-only.** A response-wrapping token can be consumed
exactly once, even if the underlying SecretID allows multiple logins. Use wrapped
tokens only for a single initial bootstrap, never as steady-state HA credentials.

### 2.3 Dynamic database credentials

The application always replaces DSN credentials with OpenBao-issued ones from
fixed paths `/v1/database/creds/permesi` and `/v1/database/creds/genesis`
(`crates/service_utils/src/openbao/database.rs`). It renews them and
replaces them while running; only when both keep failing does the pod restart
to acquire fresh ones. The DSN Secret can
therefore carry a placeholder username/password; only host/port/database and TLS
options matter.

### 2.4 Managed OpenBao Agent operations

The recommended path is the chart-managed Agent sidecar (`openbao.agent.enabled:
true`): a native sidecar (`initContainers[].restartPolicy: Always`, container
`openbao-agent`) running the pinned `docker.io/openbao/openbao` image with
Kubernetes auto-auth, a local Unix-socket proxy
(`api_proxy { use_auto_auth_token = true }`, **no cache block**), and a PKI
template rendering the TLS bundle. Kubernetes ≥ 1.29 with `SidecarContainers` is
required in this mode. See `docs/install-guide.md` §4 and
`docs/examples/openbao-shared.yaml`.

- **Leaf reissue/reload vs CA rollout.** OpenBao Agent renders a replacement leaf
  as expiry approaches. OpenBao 2.7.4 uses its own certificate lifetime calculation
  for `pkiCert` and ignores `openbao.agent.pki.renewalThreshold`
  ([details](install-guide.md#43-startup-gate)). Allow time for issuance, rendering and the backend's one-second
  poll. Mount the bundle directory so the application can see replacements.
  For CA or intermediate rotation, deploy overlapping trusted roots before an issuer
  change, then run `kubectl rollout restart` on the backends.
- **Agent restart.** The startup probe checks authenticated proxy access and
  nonempty required files before initial backend startup; existence alone is not
  sufficient. `pkiCert` may reuse a valid cached bundle after restart, so a probe
  success does not prove fresh certificate issuance. An independent sidecar
  restart does not re-run the initial startup gate for the already-running
  backend. Verify socket access and application requests after restart. The M-QS
  local driver reports Agent-only restart recovery; natural projected-JWT
  expiry/rotation is not qualified by that scenario. The native sidecar
  outlives the app container during graceful shutdown.
- **AppRole login.** Every new pod, issuer Agent restart and 24-hour issuer cap needs a
  bootstrap wrapper from automation outside the chart. Monitor that automation; see
  the [installation guide](install-guide.md#45-approle-login-for-the-agent).
- **JWT rotation (Kubernetes login).** The Agent re-reads the projected service-account JWT, so
  service-account token rotation (audience `openbao` by default) is absorbed
  without pod changes. The Kubernetes auth role's
  `bound_service_account_names`/`namespaces` must match the rendered SA name and
  exact namespace, and its audience must match `openbao.agent.auth.audience`; a
  mismatched audience/role denies login.
- **DB lease fail-closed recovery.** The application, not Agent, owns DB lease
  renewal. The corrected verifier synchronously revoked each service's real pool
  leases, observed exact old roles disappear, a nonzero application exit and
  same-pod restart with new pool identities, then trusted HTTPS/admission
  recovery. Restore OpenBao/DB connectivity and allow the Deployment to restart
  the app; do not assume Agent repairs a live pool. This DB-lease proof does not
  qualify revocation of the Agent workload auth token itself.
- **No exposed TCP proxy / no cache / no quit endpoint.** The socket proxy is the
  only listener; it preserves an explicitly supplied operator `X-Vault-Token`
  header (OpenBao keeps the upstream header name; never
  `use_auto_auth_token = "force"`), and Unix requests do not set
  `X-Vault-Request`, so `require_request_header` must stay off.
- **Issuer chains.** The TLS template writes one private key, the leaf, then the
  issuer chain read from the PKI mount's `cert/ca_chain`. Import the complete
  chain into the issuing mount; a partial import yields a partial served chain.

### 2.5 Optional native Kubernetes login

`openbao.authMethod=auto` preserves socket→Agent and TCP→AppRole; `approle`
explicitly selects TCP AppRole; `kubernetes` selects direct application login
using `openbao.kubernetes.*` and requires Agent disabled plus
`serviceAccount.automount=false`. See the component READMEs for exact defaults.
Native mode projects its audience-scoped JWT only into the app, grants no RBAC,
and does not render TLS/PKI files. OpenBao's reviewer, never the app SA, needs
TokenReview.

Remove known AppRole/wrapped-token/ESO credential inputs before cutover. Permesi requires named `extraEnv` entries, including for Secret or ConfigMap
references. Genesis supports `extraEnvFrom`; remove AppRole credential variables
from any Genesis imports before cutover. The application rejects
native-mode credential conflicts rather than falling back.

The process logs in again while it runs, with the latest projected JWT, before its
token reaches the maximum age or when renewing it keeps failing. If that fails until
its credentials are about to end, the process drains and stops. Once OpenBao/reviewer/DB
dependencies are healthy, let the Deployment restart the process or explicitly
roll the affected Deployment; it reads the latest projected JWT and reacquires
credentials. A revoked token or DB login still needs that restart. Standalone native login/renewal was exercised in the application milestone;
full native-auth supervisor/DB recovery is not claimed by the Agent quickstart.

## 3. TLS

- **Inbound backend TLS** is one combined PEM bundle — private key followed by
  certificate chain — mounted at `tls.pemBundlePath`. In the legacy path it comes
  from a Secret; in Agent mode the Agent renders it from the PKI role into the
  same path. No client certificate authentication is performed
  (`crates/service_utils/src/tls.rs`).
- **Certificate reload** checks the bundle once per second. On Unix it detects
  an atomic replacement even if the replacement preserves the timestamp.
  Mount the Secret as a directory (the chart default) so projected updates are
  observed; do **not** switch to `subPath` mounts, which pin the old file.
- **Admission trust needs no outbound TLS.** Permesi verifies admission tokens
  offline against the public keys in the core OpenBao authority record; it does not
  fetch keys from Genesis, so there is no admission CA to supply.
- **OpenBao trust** uses the image's root bundle (`SSL_CERT_FILE`, default
  `/etc/ssl/certs/ca-certificates.crt`). There is no dedicated OpenBao CA flag; add
  your private CA to the image trust bundle or use a CA that chains to public
  roots. In Agent mode the application talks to OpenBao over the Unix socket and
  the **Agent** holds the OpenBao CA (`openbao.agent.ca.existingConfigMap`); the
  backend image needs no OpenBao CA.
- **PostgreSQL TLS** is controlled by the DSN. Use `sslmode=verify-full` plus
  `sslrootcert=<path>` where `<path>` points at a CA mounted via
  `extraVolumes`/`extraVolumeMounts` (see the example). Application images newer
  than 0.6.1 refuse a DSN whose connection is not local unless it sets
  `sslmode=verify-full` or `verify-ca`, and a plain `http://` OpenBao URL to a host
  that is not loopback. The 0.6.1 images, which the charts pin until the next
  application release, do not check either, so until then the DSN and URL you
  configure are the only protection. The chart
  values `database.allowUnverifiedTls` and `openbao.allowInsecureHttp` switch those
  refusals off; the quickstart sets the first because its PostgreSQL has no TLS.
  Neither belongs in production.

## 4. Split trust and admission verification

- Genesis signs admission tokens with the OpenBao transit Ed25519 key
  `genesis-signing`, using the explicitly activated version
  (`genesis.admissionSigningVersion`); private signing material is never
  distributed.
- Permesi verifies tokens offline against the **public** keys and minimum
  accepted version in the core OpenBao authority record
  (`secret/permesi/data/admission-authority`), refreshed periodically
  (`PERMESI_ADMISSION_REFRESH_SECONDS`, bounded by
  `PERMESI_ADMISSION_MAX_AGE_SECONDS`). It does not fetch keys from Genesis.
  Operators publish and withdraw versions with the application's
  `scripts/admission-authority`.
- The issuer and audience must match on **both** sides:
  `permesi.admission.issuer`/`audience` (verifier) must equal
  `genesis.admission.issuer`/`audience` (signer). A mismatch fails
  verification for every token.
- Do not confuse Permesi's `/jwks.json` and
  `/.well-known/openid-configuration` (its OIDC authority, signed by the separate
  `oidc-signing` key) with Genesis admission verification.

## 5. Probes and shutdown

- **Liveness** `/live` is dependency-free (both services).
- **Readiness** `/ready` checks PostgreSQL — not general OpenBao health — and
  deliberately survives an admission-authority outage so existing sessions and
  OAuth traffic keep working. DB authentication failure can drive a fail-closed
  shutdown so a replacement pod fetches fresh OpenBao credentials.
- **Web** `/healthz` is nginx-only; it does not prove valid runtime config or a
  working API/Genesis.
- **Graceful shutdown budget:** SIGTERM triggers a bounded 30 s request drain,
  then Permesi allows ~10 s for email-worker shutdown and ~5 s for pool close
  (`crates/service_utils/src/shutdown.rs:21-77`,
  `services/permesi/src/api/mod.rs:208-238`). Keep
  `terminationGracePeriodSeconds` at **60 s** (the backends' default) so the pod
  is not SIGKILLed mid-drain; sidecars must also finish within the same budget.

### Logs

Permesi and Genesis write one JSON object per line, so a log collector keeps a message
and its `request_id` together. To read them in a terminal, set `config.logFormat: pretty`
for the service; that format is coloured and uses several lines per event. If you already
set `PERMESI_LOG_FORMAT` or `GENESIS_LOG_FORMAT` in `extraEnv`, move it to
`config.logFormat` when you upgrade, so the variable is not listed twice. The setting needs
application 0.6.8 or newer; older images ignore it. The Agent containers and the web
server keep their own log formats.

## 6. High availability

- Run `replicaCount: 2` (or more) with a PDB (`minAvailable: 1`) and HPA
  (`minReplicas: 2`). `replicas` is omitted from the Deployment when HPA is
  enabled.
- Budget the database connections for the **most replicas during a rolling update**, not
  for the usual number: Kubernetes starts a quarter more, rounded up, so 6 replicas become
  8 for a while. Pods that are still ending come on top. Each replica opens up to `db-max-connections`
  (default 10), and one more for a moment while it replaces its login, about once a day.
  The database itself has a limit for all replicas together, set by the bootstrap SQL:
  48 for Permesi and 32 for Genesis. So keep
  `(maxReplicas + maxReplicas / 4, rounded up) × (db-max-connections + 1)` below it, with some room for OpenBao.
  With the defaults that fits 3 replicas of Permesi (44) and 1 of Genesis (22), if each
  uses all its connections. Before you let the HPA add more, either lower
  `PERMESI_DB_MAX_CONNECTIONS` and `GENESIS_DB_MAX_CONNECTIONS` in `extraEnv`, or raise the
  limits: `ALTER DATABASE … CONNECTION LIMIT …`, and the variables
  `permesi_connection_limit` and `genesis_connection_limit` when you run the bootstrap SQL
  again. The sum must stay below the `max_connections` of PostgreSQL. The
  [metrics](#metrics) show how many connections are in use.
- Topology spread and affinity are exposed but opt-in; the example sets zone/host
  spread constraints.

## 7. NetworkPolicy

Enabling `networkPolicy` sets `policyTypes: [Ingress, Egress]` and renders empty
`ingress`/`egress` lists when no rules are supplied — i.e. **deny-all** semantics.
Turning policy on without allow-lists will cut off all traffic. It covers the Permesi pods, not the
[upgrade Job](install-guide.md#75-upgrade-the-database-with-a-job). The example lists
the required flows: DNS, PostgreSQL, OpenBao, SMTP and the ingress controller
namespace; Permesi does not call Genesis. Permesi also needs HTTPS (port 443) for what you turn on:

| Feature | Hosts |
|---|---|
| Sign in with Google | `oauth2.googleapis.com` |
| Sign in with Microsoft | `login.microsoftonline.com` |
| Sign in with GitHub | `github.com`, `api.github.com` |
| Sign in with GitLab | `gitlab.com` |
| Sign in with Discord | `discord.com` |
| Sign in with another Permesi | the host of its issuer |
| Sign in with a server in your own network (`auth.providers.privateHosts`) | its private address and its port, in a rule of its own |
| Human check at sign-up | `challenges.cloudflare.com` |
| Profile images | the S3 endpoint |
| Telling applications that access ended | the host of each client's sign-out address |

A NetworkPolicy knows addresses, not host names, and these addresses change. Either allow
port 443 to public addresses, as the example shows in a comment, or use an egress proxy or
a policy engine that understands host names. Web pods need only DNS egress (the browser, not
nginx, calls the backends). Adjust namespace labels and `ipBlock` CIDRs to your
environment.

### Metrics

Permesi and Genesis can report requests, response times, sign-ins, database connections and the state of
their OpenBao credentials for Prometheus; the
[metrics guide](https://github.com/permesi/permesi/blob/main/docs/metrics.md) explains each number and has a
Grafana dashboard and alerts. It is off by default:

```yaml
metrics:
  enabled: true
  from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: monitoring
  podMonitor:
    enabled: true  # Needs the Prometheus Operator.
```

In the `permesi-stack` chart this goes under `permesi:` and under `genesis:`.

The metrics have a port of their own, 9899 for Permesi and 9900 for Genesis, without TLS or a password. Neither the
Service nor the Ingress publishes it, and a NetworkPolicy lets only `metrics.from` reach it. The policy works only if the
network of the cluster enforces policies: test it from a pod in another namespace. Without
`networkPolicy.enabled` it covers nothing else, and the service stays reachable as before.

## 8. Rotation and rollout

- **Env secrets require a restart.** The DSN and OpenBao credentials are injected
  via `secretKeyRef` (environment variables), which are read only when the pod
  starts. Rotate the Secret, then `kubectl rollout restart deployment <fullname>
  -n permesi`.
- **Inbound TLS bundle auto-reloads.** Only the directory-mounted inbound TLS
  bundle is re-read when its file changes (watched every ~10 s); do **not**
  switch it to a `subPath` mount, which pins the old file.
- **Web runtime config:** the chart-managed ConfigMap is checksummed into the pod
  template, so a runtime-config-only upgrade rolls pods. With
  `existingConfigMap`, Helm cannot hash external data — run
  `kubectl rollout restart deployment <name>` after editing it.
- A generic rollout restart for any pod:
  `kubectl rollout restart deployment <fullname> -n permesi`.

## 9. Upgrade checklist

1. Back up PostgreSQL and OpenBao state (including the core admission authority).
2. Apply/reapply schema as the owner (`permesi/db/sql/README.md`), or turn on the
   [upgrade Job](install-guide.md#75-upgrade-the-database-with-a-job) for step 5.
3. Confirm OpenBao roles/keys and dynamic-cred paths still exist; rotate SecretIDs
   if they were one-use.
4. Diff rendered manifests:
   `helm template permesi charts/permesi-stack -n permesi -f <values>.yaml > /tmp/manifests.yaml`
5. `helm upgrade --install permesi ... -f <values>.yaml`.
6. Verify readiness and that admission token verification still works
   (issuer/audience unchanged).
7. If the upgrade only changed chart-managed web runtime config, pods roll
   automatically (checksum); otherwise use `kubectl rollout restart`.

## 10. Release and image identity

The Permesi and Genesis charts require `image.digest` and, with the Agent
enabled, `openbao.agent.image.digest` on an `*/openbao` repository (the Agent
default is the pinned OpenBao 2.7.4). A `sha256:<64 lowercase hex>` digest wins
over `tag` and renders `repository@digest`, so changing a tag while keeping a
digest does not change the deployed image; update both together. The web chart
still falls back to `repository:tag` without a digest. Agent image identity is
independent of app-release automation.

### Independent application and chart versions

Run these mutation commands only when preparing an authorized local release
change; they do not push, tag, publish or dispatch:

```bash
# App release, exact digests for all services (set these from trusted metadata).
bash scripts/bump-release.sh --chart-version "$CHART_VERSION" \
  --digest "permesi=$PERMESI_DIGEST" --digest "genesis=$GENESIS_DIGEST" \
  --digest "web=$WEB_DIGEST" "$APP_VERSION"

# Chart-only release: preserves appVersion and all image values byte-for-byte.
bash scripts/bump-release.sh --chart-only "$CHART_VERSION"
```

Tag-only bumps (`--tag-only`, or a bare `<version>` without digests) are refused:
the OpenBao charts require pinned images, so clearing digests would publish charts
that cannot render. Without `--chart-version`, app version becomes chart version only if it
advances every current chart; otherwise the maximum chart version advances one
patch. Explicit chart versions must strictly advance. No version regression is
permitted (current charts may be ahead of appVersion).

App releases update standalone and umbrella tags/digests together. Chart-only
updates change chart/dependency versions, not appVersion or image identities.
Rebuild dependency packages after component/version changes:

```bash
helm dependency update charts/permesi-stack
helm dependency build charts/permesi-stack
```

`update` refreshes a stale ignored Chart.lock after version changes; `build` alone
does not repair a lock that references old dependency versions.

### Release event boundary

`.github/workflows/release-bump-pr.yml` invokes
`scripts/ci/release-event.sh`, which parses `GITHUB_EVENT_PATH` with jq, never
interpolating payload fields as executable shell. Repository dispatch requires:

- `client_payload.version` (`X.Y.Z` or `vX.Y.Z`);
- `source_repo: permesi/permesi`, a 40-lowercase-hex `source_sha`, matching
  `source_tag`;
- `images.{permesi,genesis,web}.{repository,tag,digest}`, expected
  `ghcr.io/permesi/<service>` repositories and normalized version tags;
- either three valid digests, or all three explicit empty digest strings plus
  **JSON boolean** `client_payload.tag_only: true`. Missing fields, partial sets,
  string `"true"`, null and other nonboolean acknowledgement values fail closed.
  Omitted acknowledgement defaults false. `tag_only=true` with digests is rejected.

Manual workflow dispatch exposes `version`, optional `chart_version`, the three
`<service>_digest` inputs and an explicit `tag_only` acknowledgement. Workflow
input normalization is separate from the repository-dispatch JSON boolean rule.
The application sender explicitly acknowledges tag-only mode; all-empty inputs
never infer consent. PR metadata records app/chart versions, source identity and
digest/tag-only mode.

Local regression command (Git, Bash, jq, Python 3 and PyYAML required):

```bash
python3 scripts/ci/test-release.py
```

It invokes the actual parser and bump script in unique disposable worktrees;
synthetic digest fixtures prove validation/render contracts, not registry
existence or signatures. `hc` may not have jq: run the release suite where its
dependencies exist. No GitHub dispatch/publish/signing execution is implied.
`Charts CI` also runs this command in its independent `release-contracts` job
(13 tests; Python 3.12 and PyYAML 6.0.3). This local suite is distinct from
the real-dependencies cluster driver and from remote release execution.

## 11. Quickstart qualification and known boundaries

The quickstart bootstrap keeps the static schema owners `openbao_permesi` and
`openbao_genesis` separate from the non-owner credential managers
`openbao_permesi_manager` and `openbao_genesis_manager`. A manager gets only its
matching runtime role's ADMIN option with INHERIT and SET disabled, CONNECT on
its own database and CREATEROLE. `createrole_self_grant` lets it end the sessions
of the logins it creates when a lease is revoked. OpenBao rotates the manager
password immediately after first configuration and never resets it on a rerun.
Schema-owner passwords stay stable for authenticated schema bootstrap and
maintenance.

A configuration in which the schema owner is also the credential manager fails
explicitly: restore a manager-separated configuration or reset only the
disposable namespace. Do not reset the schema-owner password or migrate an
unknown configuration automatically.

The verifier tracks each issued role and lease, checks its privileges,
propagates synchronous revocation errors and verifies that the role disappears.
Its runtime forwards use dynamic loopback ports, so simultaneous verifiers do
not collide; those ports are separate from the fixed browser ports in
`connect.sh`.

The quickstart does not cover natural projected-JWT expiry and rotation, CA-root
rotation, production durability, high availability and TLS, NetworkPolicy
enforcement or external mail-provider delivery. The private relay verifies SMTP submission and browser redemption. It has no pg_cron scheduler; production scheduler
execution and external reviewer provisioning are procedures of the
[installation guide](install-guide.md). The containment suite covers more of the
running system; see
[release and sandbox qualification](#release-and-sandbox-qualification).

### CI driver and external qualifications

The full CI driver defaults to the disposable namespace **`qv-ci`**. Its
fault-injection harness requires `qv-*`; the driver rejects other namespace
prefixes before installing resources. This restriction applies to the CI driver,
not ordinary `install.sh`. Use an isolated context and a matching locked app SQL
checkout; the admission helper must be compatible with the tooling environment:

```bash
QS_CONTEXT=kind-permesi-helm-test QS_NAMESPACE=qv-ci \
  QS_APP_SOURCE=/path/to/locked/permesi QS_CHARTS_DIR=charts \
  QS_ADMISSION_BIN=/path/to/compatible/quickstart-admission \
  bash scripts/ci/real-dependencies.sh
```

The driver installs, verifies and reinstalls the quickstart. It injects a missing
GRANT and a broken revocation, which must both fail verification, and it checks
both services' pool-lease recovery, leaf reload, Agent restart, replacement,
scaling and reinstall preservation. It does not wait for a projected JWT or a
token to reach its maximum TTL.

Initial manager-config creation and first root rotation are distinct steps.
Treat an interruption between them as incomplete provisioning: require successful
authorized manager rotation before enabling workloads. Nothing repairs that
interruption automatically.

### Sandbox qualification

Charts CI uses the application commit in `scripts/ci/development-app-revision`
for sandbox pushes and pull requests. Update this full SHA when a chart requires a
new application or SQL contract. The commit must be available in `permesi/permesi`.
CI builds all three OCI images from that clean checkout, checks their manifest
digests through Kind's container runtime and installs a temporary chart copy with
those images and the same revision's SQL. The live Agent login test uses the same commit.
`develop` and `main` use the published release lock.

The packaged install verifies both backend replicas,
their build commits and the running manifest digests, then repeats installation
and checks the existing OPAQUE records. Release qualification pins the SQL source
archive checksum and commit alongside all three application manifests in
`scripts/quickstart/lock.json`. Refresh them together with
`scripts/ci/refresh-release-fixture.py` and a clean checkout of the release.

### Admission containment with the OpenBao application contract

Pin the backend and Agent image digests and set `genesis.admissionSigningVersion`. A production isolated installation uses independently constrained existing endpoints. Set each backend's database DSN and Agent address to its own PostgreSQL and OpenBao services. Reserve network access to the core database, the operator API and the authority writer for their respective principals.

The core operator initializes the versioned authority record outside the release, using the version currently authorized to sign. Set `genesis.admissionSigningVersion` to that version. For separate OpenBao installations, place a dedicated Agent on the operator side, grant it only read access to `transit/genesis/keys/genesis-signing`, and pass its local socket to the application's `scripts/admission-authority` publisher. Publish the public key into core KV before activating a new signer version. Check `/health` for `ok` on every serving core pod and complete real signup before declaring rollout success. During an admission outage `/ready` can stay healthy for existing sessions and OAuth traffic.

Install the output of `scripts/ci/core-image-policy.py` separately from Helm using the protected namespace, Deployment and ServiceAccount names. Supply each qualified application digest with `--image` and each approved Agent or companion digest with `--companion-image`. Restrict changes to these cluster-scoped policies and namespace workloads to authorized operators. The policy covers Deployment writes, Pod creation and ephemeral container updates. Drain existing legacy replicas. After a rollback, verify the configured signer version against the current floor. On every serving replica, verify a fresh token from the active signer succeeds and the same unexpired withdrawn token fails. The protected Pod policy denies ephemeral debug containers.

For instance-specific eviction, provision separate revocable bootstrap identities or maintain an operator inventory of token accessors, dynamic SQL leases, issued certificates and pod or host identities. Fence reissuance before revoking issued credentials. An installation sharing one bootstrap role across all replicas may need to fence the entire role and reenroll healthy siblings. For node compromise, quarantine the node and its reachable egress, revoke node and bootstrap credentials with their issuing authorities, and reprovision on a trusted host. Apply the new withdrawal floor beyond every Transit version the old signer could reach.

The candidate workflow writes the application revision, chart revision, SQL archive checksum, previous core image and running dependency manifests to the fixture’s `qualification.json`. The release fixture lock continues to describe the published binaries. The two profiles use separate dependency deployments and two serving cores. The Genesis-outage check runs a session lookup, an authorization-code grant with interactive consent and a PKCE exchange, a refresh and a UserInfo call several times in turn against each serving core replica, first with Genesis serving and then with it scaled to zero, and requires every call to succeed in both phases. It is a functional gate: an established session and its grants must not depend on Genesis. It does not pace, sample or time requests, so it says nothing about capacity or latency. Kubelet CPU measures the whole sampled container interval, including readiness work. The SQL and signing counters measure only the selected issuance operations. Results describe the tested replica count, dependency limits and fault.

The [November 2026 qualification record](engineering/containment-qualification-2026-11-22.json) includes both offered loads, per-flow outcomes, manifest identities, SQL checksums, withdrawal timings and test boundaries. It predates the functional check: it was produced by a fixed-load measurement of 50 operations per flow over two 15-minute phases with throughput and p95 gates. That measurement was removed from qualification because its throughput gate could not fail independently of the success gate and its p95 comparison was decided by three samples on a shared runner; the rate-limit window rollover it crossed is covered by the application's `rate_limiter_window_rollover_restores_the_budget_without_extending_it` test.

## Release and sandbox qualification

Application CI archives the three built OCI images on sandbox. Its successful
test, coverage, browser and scenario gates invoke the qualification actions
from the exact chart commit, passing the artifact ID and SHA-256 of the ZIP. A chart push resolves the
successful application build for the current sandbox head. Missing or expired
artifacts fail qualification. Each profile imports the same three manifest
digests into its own KinD cluster and checks the running binaries. The distinct
rollback trial builds a previous core revision and records its own digest. That
revision is recorded in `scripts/ci/rollback-baseline.json`. Use a distinct
earlier implementation that supports the database schema, sealed email payloads
and SMTP deployment contract under test. The baseline is the
first revision with applications instead of organizations; anything older needs another database schema. A Helm rollback changes
the serving binary while retaining the database, key ring and signer withdrawal
floor. `excludedCore` identifies an older image the admission policy must refuse.

A successful matrix records a commit status scoped to the originating run and
attempt after rechecking both sandbox heads. Each status links to its evidence.
Run `python3 scripts/ci/last-qualified.py` with authenticated GitHub CLI access
to read the newest successful pair. Failed attempts produce no success record.
When artifact retention expires, start a fresh application sandbox build.

A run of `Candidate containment` started by hand with `extended` set adds the
trials too slow for every push. The shared profile installs with two-minute
backend leaf certificates and runs the verifier's lifecycle mode: leaf rotation
without a restart, an Agent restart, revocation of every database lease with a
fail-closed restart, and signed admission tokens with the wrong issuer or
audience. The plain reinstall that follows restores the chart's leaf lifetime
before any trial pauses an Agent or OpenBao. The isolated profile then runs
`real-auth-modes.py` against the candidate images: Agent to native Kubernetes
authentication, a wrong audience that must fail closed, revoked native tokens,
AppRole, and back to the Agent. Start it with
`gh workflow run containment-ci.yml --ref sandbox -f extended=true`. It records
the same status as an ordinary run when it passes.

The existing `permesi-release` event and manual release workflow resolve the
application tag, verify each published manifest and its source attestation, then
use `refresh-release-fixture.py` to bind the canonical SQL archive and bootstrap
schema to the same commit. An explicitly acknowledged tag-only event resolves
the release tags to immutable digests. Identical replays preserve the chart
version. A chart version can advance independently of the application version.

Every bump writes the OpenBao and PostgreSQL pins from
`scripts/quickstart/openbao-images.json` into `scripts/quickstart/lock.json`. The
fixture check requires both files to agree, so change a dependency pin in both in
the same commit. The release
gate installs the package with its pinned source archive, initializes public
authority once with CAS zero, completes OPAQUE login, and verifies a full session.
For a Helm-only disposable install, initialize the authority through the
application's `scripts/admission-authority initialize 1` with the development
core OpenBao operator environment. The standalone installer performs this
one-time initialization. Preserve the core KV mount across application rollbacks.

Use `docs/examples/openbao-shared.yaml` for production, adding
`docs/examples/openbao-isolated.yaml` last for isolated Genesis dependencies.
Set site-specific CA, network CIDRs, database DSNs, PKI SANs and the approved
signing version. The isolated operator's edge reader receives only read access
to `transit/genesis/keys/genesis-signing` through its dedicated Agent socket.
Only the operator may write core authority. Application pods receive their own
service Agent sockets. Publish a new public version before switching Genesis.
