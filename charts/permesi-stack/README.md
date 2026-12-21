# permesi-stack chart

Umbrella chart that installs platform components via subcharts:

- `permesi`
- `genesis`
- `web`

Each component can be enabled/disabled with:

- `permesi.enabled`
- `genesis.enabled`
- `web.enabled`

To configure runtime behavior, set nested values under each component key.

Example:

```yaml
permesi:
  database:
    dsn:
      existingSecret: permesi-db
      secretKey: dsn

genesis:
  database:
    dsn:
      existingSecret: genesis-db
      secretKey: dsn

web:
  runtimeConfig:
    apiBaseUrl: https://auth.permesi.example.com
    tokenBaseUrl: https://genesis.permesi.example.com
    clientId: 00000000-0000-0000-0000-000000000000
    opaqueServerId: auth.permesi.example.com
```

## Quickstart mode

The optional `permesi-quickstart` dependency is disabled by default:
`quickstart.enabled=false`, `quickstart.acknowledgeDevelopment=false`.
Enable both deliberately. `examples/quickstart.yaml` is the complete packaged
profile for **release `permesi`, namespace `permesi-quickstart`**, not a values
fragment that can be installed under arbitrary names:

```bash
kubectl --context kind-permesi-helm-test create namespace permesi-quickstart
kubectl --context kind-permesi-helm-test label namespace permesi-quickstart \
  pod-security.kubernetes.io/enforce=restricted
helm dependency build charts/permesi-stack
helm --kube-context kind-permesi-helm-test upgrade --install permesi charts/permesi-stack \
  --namespace permesi-quickstart -f charts/permesi-stack/examples/quickstart.yaml \
  --set quickstart.enabled=true --set quickstart.acknowledgeDevelopment=true \
  --wait --wait-for-jobs --timeout 12m
```

Use a namespace you own; if it already exists, inspect it rather than treating it
as disposable. By default Helm needs cluster-scoped reviewer RBAC creation
permission; a pregranted OpenBao-only binding supports a namespaced installer
(set `quickstart.rbac.createTokenReviewBinding=false`; see the installation guide).
Kubernetes ≥1.29 with native sidecars and Linux/amd64 are the
tested requirements. The profile configures Agent, canonical SQL bootstrap,
service identities, DSNs, exact SANs, admission trust, capture-only SMTP and restricted `example.test`
signup and public browser URLs. No sibling-value mutation is used.

The parent rejects enabled quickstart without a complete coherent application
profile, mismatched service/SA/OpenBao/DB/PKI/admission wiring and unsafe overrides.
Helper schema rejects unsupported persistence, production mode, replicas and
public infrastructure settings. Bootstrap Jobs are ordinary resources, not
post-install hooks; **`--wait --wait-for-jobs` is required** so failed SQL/archive/
OpenBao bootstrap fails the Helm operation. Do not infer success from web/dependency
readiness alone.

Other releases/namespaces require a complete explicit override of component and
helper names/SAs, namespace-qualified DSNs, OpenBao addresses and PKI CN/SANs.
Changing only `-n` or the release name is not sufficient.
`tests/alternate-values.yaml` demonstrates release `atlas` in `uq-alt` with
custom Services and SAs; it is a source-tree test fixture, not packaged guidance.

### Browser, verification and teardown

For the fixed profile, `connect.sh` uses the same object names:

```bash
bash scripts/quickstart/connect.sh --context kind-permesi-helm-test \
  --namespace permesi-quickstart --release permesi --ca-out quickstart-ca.pem
```

It forwards the HTTPS frontend to `https://localhost:7443`, API HTTPS to `api.localhost:8443`,
Genesis HTTPS to `genesis.localhost:9443`. Resolve both `.localhost` names to
loopback and explicitly import only the exported public CA into a disposable
browser profile. No `-k`, silent trust change or automatic public HTTPS web edge.
See the [connection guide](../../docs/install-guide.md#verify-and-connect).

Use the complete verifier with explicit umbrella helper mapping (requires Python
3, curl and Cargo or a compatible `QS_ADMISSION_BIN`):

```bash
bash scripts/quickstart/verify.sh --context kind-permesi-helm-test \
  --namespace permesi-quickstart --release permesi \
  --helper-release permesi --helper-fullname permesi-quickstart
```

`--helper-release` selects the helper Helm-label identity; `--helper-fullname`
selects its object-name prefix. Split installs default both to
`<release>-quickstart`; umbrella Jobs belong to release `permesi` but use object
prefix `permesi-quickstart`, so pass both overrides. The corrected complete
wrapper was runtime-qualified with these options. The direct Python verifier
also accepts `--helper-fullname permesi-quickstart`.

Verifier forwards use dynamic child-owned loopback ports; they do not attach to
an unrelated existing listener. `connect.sh` intentionally retains the fixed
browser ports above. `--exercise-lifecycle` additionally revokes application DB
leases, checks fail-closed container restart/new pool identities and real
admission recovery; run it only against a disposable installation.

This is **development only**: single ephemeral PostgreSQL and in-memory HTTP dev
OpenBao, no HA/backups/pg_cron/production support. Bootstrap administrator/owner/root
credentials use a retained, narrowly mounted Kubernetes Secret; application
TLS/DB/AppRole secrets are not synchronized to Kubernetes. The helper filters
root-token/unseal-key dev banner lines without hiding other OpenBao diagnostics.
When a retained database has pending mail, restore the original full OpenBao mail key ring. Replacing a lost key would make its queued links unreadable. The quickstart creates the ring only on fresh bootstrap.
Signup mail goes to the private capture service over verified STARTTLS. The verifier checks the captured message and redeems its single-use link with the signup binding. See [current quickstart qualifications](../../docs/operations.md#11-quickstart-qualification-and-known-boundaries).

Stop owned forwards, then remove **only your disposable installation**:

```bash
helm --kube-context kind-permesi-helm-test uninstall permesi -n permesi-quickstart
kubectl --context kind-permesi-helm-test delete namespace permesi-quickstart
```

Uninstall first to remove Helm-owned cluster-scoped reviewer RBAC; pregranted
operator-owned grants need separate administrator cleanup from
[the pregrant procedure](../../docs/install-guide.md#namespaced-installer-with-pregranted-reviewer).
Namespace deletion removes the retained bootstrap Secret and ephemeral state.
Remove imported development CA trust from the browser when finished. Never delete
an unrelated namespace/cluster.

## Image digest precedence

The umbrella-managed image blocks (`permesi.image`, `genesis.image`, `web.image`)
take a `digest` (`sha256:<64 hex>`), rendered as `repository@digest`; a tag change
does not override it. Permesi and Genesis refuse to render without one (only `web`
may fall back to `repository:tag`), so update tag and digest together. Backend
`openbao.agent.image.digest` is pinned independently and is also required. See
[release procedures](../../docs/operations.md#10-release-and-image-identity) for
independent app/chart version handling.

## Production profile and runbook

A tested, internally consistent production profile is provided at
[`docs/examples/production-stack.yaml`](../../docs/examples/production-stack.yaml);
see [`docs/operations.md`](../../docs/operations.md) for the matching operational
runbook (OpenBao, TLS, split trust, HA, NetworkPolicy, upgrades). An OpenBao Agent
profile (Kubernetes auth + PKI, no TLS/AppRole Secrets) is at
[`docs/examples/openbao-shared.yaml`](../../docs/examples/openbao-shared.yaml),
with the step-by-step manual guide at
[`docs/install-guide.md`](../../docs/install-guide.md).

## Admission trust and Genesis signing version

Permesi reads the approved Genesis public keys and the minimum accepted version
from the core OpenBao authority record (`secret/permesi/admission-authority`), not
from a Genesis URL, so there is no keyset URL to wire between the components.
Genesis requires an explicit `genesis.admissionSigningVersion`: the core operator
publishes that key version to the authority before Genesis switches to it, and
rendering fails without it. The Genesis `Service` and `Deployment` names still
include the release name (a release `permesi` in namespace `permesi` creates
`permesi-genesis`), which matters for its TLS SANs and browser hostname.
