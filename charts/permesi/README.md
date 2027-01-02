# permesi chart

Production-oriented Helm chart for the permesi IAM service. The service takes
its secrets from OpenBao.

## What it exposes

This chart maps runtime configuration to the same environment variables used by
`permesi --help`, including:

- server mode (`PERMESI_PORT` or `PERMESI_SOCKET_PATH`)
- DB and TLS inputs (`PERMESI_DSN`, `PERMESI_TLS_PEM_BUNDLE`)
- admission verifier settings (`PERMESI_ADMISSION_*`)
- OpenBao auth and KV paths (`PERMESI_OPENBAO_*`)
- auth/session/outbox/OPAQUE/admin settings

An optional CronJob (`cleanup`) does the daily cleanup of a database without `pg_cron`. Prepare it as the
[installation guide](../../docs/install-guide.md#cleanup-without-pg_cron) says.

## Secret handling

For sensitive fields you can use either:

- inline value (`*.value`) for local/dev
- Kubernetes Secret reference (`*.existingSecret` + `*.secretKey`) for production
- ExternalSecret (ESO) synthesis by enabling `externalSecret` and setting the
  item's `externalSecret.remoteKey`

This applies to `database.dsn`, `tls` and `openbao` (role_id/secret_id).

Application images newer than 0.6.1 refuse a `database.dsn` whose connection is not local unless it sets `sslmode=verify-full` or `verify-ca`, and a plain `http://` `openbao.url` to a host that is not loopback. `database.allowUnverifiedTls: true` and `openbao.allowInsecureHttp: true` switch those refusals off for a development cluster; leave both `false` in production. The chart sets both variables to `false` by default and rejects either name in `extraEnv`. The default DSN uses `sslmode=verify-full`.

Those images also accept only the DSN query parameters the driver acts on (`sslmode`, `sslrootcert`, `sslcert`, `sslkey`, `host`, `hostaddr`, `port`, `dbname`, `application_name`, `options`, `statement-cache-capacity`) and refuse `user`, `password` and anything else, `connect_timeout` included.

The 0.6.1 images, which this chart still pins by default, do none of this: they accept any DSN and any OpenBao address and ignore both settings. The checks take effect when the image digests move to the next application release.

### ExternalSecret precedence

Each source resolves to one effective Secret name used consistently by both the
Deployment and any generated ExternalSecret:

1. An explicit `*.existingSecret` wins.
2. Otherwise, when `externalSecret.enabled` is true and that item's
   `externalSecret.remoteKey` is set, the chart uses the generated default
   target name (`<fullname>-db`, `<fullname>-tls`, `<fullname>-openbao`).
3. Otherwise the value is used inline / the volume is not mounted, as before.

OpenBao ESO writes `role_id` and `secret_id` into a single Secret; the Deployment
reads both from that same Secret. Setting `openbao.roleId.existingSecret` and
`openbao.secretId.existingSecret` to different names while OpenBao ESO is active
fails rendering. Any `externalSecret.remoteKey` also requires a non-empty
`externalSecret.store`.

## OpenBao authentication

`openbao.authMethod: auto` (default) preserves socket→Agent and TCP→AppRole.
`approle` explicitly requires TCP. `kubernetes` selects native application login
and is mutually exclusive with managed Agent (which requires `auto`).

For direct AppRole, an origin URL (empty path or `/`, no query) is completed to
`/v1/auth/approle/login`; any other path, such as a proxy prefix or a custom auth
mount, is used verbatim:

```yaml
openbao:
  url: https://openbao.example.com:8200/v1/auth/approle/login
```

Agent socket mode is passed through unchanged.

A static one-use SecretID or a response-wrapped token is bootstrap-only: the
application logs in on every startup, so a shared one-use credential cannot
survive replicas or restarts. For multi-replica, restart-safe deployments prefer
the OpenBao Agent socket (auto-auth) or provision a SecretID with suitable
`secret_id_num_uses`/TTL rather than sharing a one-use credential.

## Native Kubernetes OpenBao login

`openbao.authMethod: kubernetes` logs the application in with a projected
service-account token. Native login does not supply PKI or inbound TLS; the Agent
remains recommended when certificate rendering is required.

| Key | Default | Native-mode contract |
|---|---|---|
| `openbao.authMethod` | `auto` | `auto`, `approle`, `kubernetes` |
| `openbao.kubernetes.authMount` | `kubernetes` | relative mount, nested paths allowed; no `auth/` or `/v1/auth/` prefix |
| `openbao.kubernetes.role` | `""` | required service-specific OpenBao Kubernetes role |
| `openbao.kubernetes.tokenPath` | `/var/run/secrets/openbao-native/token` | normalized absolute file path in a dedicated non-root directory |
| `openbao.kubernetes.audience` | `openbao` | nonblank; must match the OpenBao role |
| `openbao.kubernetes.tokenExpirationSeconds` | `86400` | requested JWT lifetime, integer `600..86400`; at least ten times the role's `token_ttl` |

```yaml
openbao:
  url: https://openbao.example.com:8200
  authMethod: kubernetes
  agent:
    enabled: false
  kubernetes:
    role: permesi
serviceAccount:
  automount: false
tls:
  existingSecret: permesi-tls
```

Native mode requires an OpenBao HTTP(S) origin without credentials, path (except
`/`), query or fragment. It emits `PERMESI_OPENBAO_AUTH_METHOD` and
`PERMESI_OPENBAO_KUBERNETES_{AUTH_MOUNT,ROLE,TOKEN_PATH}`. A `0400` audience-scoped
JWT projection is mounted read-only into the application only. No Agent or
TokenReview RBAC is created; only OpenBao's reviewer identity needs TokenReview.
Supply the TLS bundle separately through Secret/ESO or external volume mounts.

Inline/Secret AppRole credentials, wrapped tokens, OpenBao ESO credential sources
and conflicting authentication `extraEnv` entries are rejected. Set individual
permitted variables with `extraEnv[].valueFrom` to read a Secret or ConfigMap.
Permesi rejects bulk `extraEnvFrom` imports because Helm cannot validate which
authentication or SMTP trust settings they supply. Before its token reaches
the maximum age, or when renewing it keeps failing, the service re-reads the JWT, logs in
and replaces its token and DB credentials while running. If that fails too, it drains and
stops, and its supervisor restarts it. There is no auth-mode fallback.

## OpenBao Agent (managed sidecar, opt-in)

Set `openbao.agent.enabled: true` to render a chart-managed OpenBao Agent native
sidecar (Kubernetes ≥ 1.29 with `SidecarContainers`). It authenticates via
Kubernetes auth and renders the TLS bundle, so the backend needs no AppRole or TLS
Secrets. It reuses `openbao.url` (Unix socket) and `tls.pemBundlePath` as
destinations.

| Key | Default | Contract |
|---|---|---|
| `openbao.agent.enabled` | `false` | opt-in native sidecar |
| `openbao.agent.address` | `""` | required HTTP(S) OpenBao origin when enabled |
| `openbao.agent.image.{repository,tag,digest,pullPolicy}` | `docker.io/openbao/openbao`, `2.7.4`, pinned digest, `IfNotPresent` | must be an `*/openbao` repository with a digest |
| `openbao.agent.auth.method` | `kubernetes` | `kubernetes` (recommended) or `approle` (optional) |
| `openbao.agent.auth.{mount,role,audience,tokenExpirationSeconds}` | `kubernetes`, required role, `openbao`, `86400` | `kubernetes` only; projected token audience must match the OpenBao role, and the lifetime must be at least ten times its `token_ttl` |
| `openbao.agent.auth.approle.roleId.{existingSecret,existingConfigMap,key}` | `""` / `""` / `role_id` | RoleID of `permesi-agent`; set exactly one source |
| `openbao.agent.auth.approle.issuer.roleId.{existingSecret,existingConfigMap,key}` | `""` / `""` / `role_id` | RoleID of `permesi-agent-secret-id-issuer`; set exactly one source |
| `openbao.agent.auth.approle.delivery.image.{repository,tag,digest,pullPolicy}` | `docker.io/library/python`, `3.14-alpine`, pinned digest, `IfNotPresent` | needs `sh` and Python 3 |
| `openbao.agent.auth.approle.{issuer,delivery}.resources` | see `values.yaml` | account for them in pod sizing |
| `openbao.agent.ca.{existingConfigMap,key}` | `""` / `ca.crt` | public OpenBao CA; optional for public-root OpenBao |
| `openbao.agent.pki.{mount,role,commonName,dnsNames,ttl}` | `pki-int`, required role, required CN/SAN, `[]`, `24h` | service-specific PKI role |
| `openbao.agent.pki.renewalThreshold` | `0.8` | strict `0 < x < 1`; sets `lease_renewal_threshold`, which has no effect on the TLS certificate |
| `openbao.agent.resources` | requests `{cpu: 20m, memory: 64Mi}`, limits `{cpu: 100m, memory: 128Mi}` | account for them in pod sizing |
| `openbao.agent.startupProbe.{periodSeconds,timeoutSeconds,failureThreshold}` | `5` / `15` / `120` | bounded startup budget |

When enabled, the chart requires a Unix-socket `openbao.url`, an Agent
`address`/`auth.role`, nonroot `runAsUser`/`runAsGroup` + `fsGroup`, and
`serviceAccount.automount=false`; in TCP-serving mode it also requires
`pki.role`/`pki.commonName` and at least one `pki.dnsNames`. It rejects
AppRole/wrapped-token/ESO OpenBao credentials, TLS Secret/ESO (when the Agent
renders the bundle), Vault Agent injector (`vault.hashicorp.com/agent-*`)
annotations, duplicate chart-owned env entries, and reserved volume names.
`config.socketPath` omits the inbound PKI template but keeps the OpenBao socket.

Managed socket and TLS files need absolute paths inside dedicated directories,
not directly under `/`. After path normalization, active mount directories must
be disjoint (neither equal nor ancestors/descendants), including `extraVolumeMounts`
and the Agent's `/openbao/config`, `/var/run/secrets/openbao-token`, `/tmp`, and
optional `/openbao/ca` mounts. An inactive TLS destination does not reserve a
mount; a legacy Secret mount still does.

`kubernetes` is the default and recommended method. With the optional
`method: approle` the pod has no service-account token for OpenBao. It logs in
with wrapped, single-use SecretIDs from two extra sidecars, `openbao-issuer-agent`
and `openbao-secret-id`. **Each new pod stays in `Init` until automation outside the
chart delivers a bootstrap wrapper, and each issuer needs another within 24 hours.** Read
[section 4.5 of the installation guide](../../docs/install-guide.md#45-approle-login-for-the-agent)
before you use it. This mode needs an `https://` address without a path and a
`securityContext.runAsUser` other than `10002`. SecretIDs have no chart value, and
`openbao.roleId`, `secretId` and `wrappedToken` stay rejected with the Agent.

The bundle contains one private key, the leaf, then the issuer chain read from the
PKI mount's `cert/ca_chain`. Import the complete issuer chain into OpenBao; the
Agent cannot reconstruct missing intermediates. A valid cached bundle may be reused
on Agent restart.

## Image digests

OpenBao workloads require pinned images: rendering fails without `image.digest`
(`sha256:<64 hex>`), and, with the Agent enabled, without
`openbao.agent.image.digest` on an `*/openbao` repository. The chart renders
`repository@digest`, so a tag change does not override a digest; update both
together. App release bumps set `image.digest` and do not change the Agent pin.

## Termination grace

`terminationGracePeriodSeconds` defaults to 60 to cover the application's
bounded shutdown budget: up to 30s of request drain, 10s of email-worker
shutdown, 5s of database-pool close, plus telemetry flush.

## Example (stack-style override)

```yaml
permesi:
  replicaCount: 2
  smtp:
    host: smtp.example.com
    port: 587
    from: signup@example.com
    tls: starttls
    credentialSource: openbao
  database:
    dsn:
      existingSecret: permesi-db
      secretKey: dsn
  tls:
    existingSecret: permesi-tls
    secretKey: bundle.pem
  admission:
    issuer: https://genesis.permesi.example.com
    audience: permesi
  # The names of this instance. Permesi refuses to start with another issuer while
  # applications exist, and another OPAQUE ID invalidates every password.
  auth:
    oidcIssuer: https://auth.permesi.example.com
    frontendBaseUrl: https://permesi.example.com
    opaqueServerId: auth.permesi.example.com
  openbao:
    url: https://openbao.example.com:8200/v1/auth/approle/login
    roleId:
      existingSecret: permesi-openbao
      secretKey: role_id
    secretId:
      existingSecret: permesi-openbao
      secretKey: secret_id
```

## SMTP and authentication email

Set `smtp.host` and `smtp.from` for every installation. The default port is 587 with mandatory STARTTLS. Relays on port 465 typically use `smtp.tls: implicit`. Both modes verify the hostname and certificate chain. For a private relay CA, set `smtp.ca.existingConfigMap` to the public CA ConfigMap and `smtp.ca.key` to its PEM entry (default `ca.pem`). The chart mounts it read-only in Permesi.

Provision the `email-outbox` KV v2 record under the service's configured OpenBao mount before startup. It contains the sealing key ring for links awaiting submission. Read access belongs to Permesi. For authenticated SMTP, set `smtp.credentialSource: openbao` and provision the sibling `smtp` record with the relay username and password. Preserve the ring on restarts and upgrades. See the application's [record shapes and rotation procedure](https://github.com/permesi/permesi/blob/sandbox/openbao/contrib/opentofu/README.md#5-provision-the-mail-key-ring-and-relay-credentials).

This chart requires the durable-SMTP application and its canonical SQL. The previously published 0.6.1 images predate that contract. Use matching candidate images in development, then promote compatible immutable release digests together. The application receives public relay settings as explicit CLI options so an incompatible image fails startup.

This is a breaking configuration change. The outbox persists every accepted mail intent for the SMTP worker. The old delivery-mode selector, inline SMTP credentials and fixed attempt cutoff are obsolete. Temporary failures retry within the original link lifetime. Kubernetes readiness continues to reflect IAM availability during a relay outage.

## Operational options via extraEnv

The chart maps the common settings directly; the remaining CLI options are
available through `extraEnv`. Production-relevant examples:

```yaml
extraEnv:
  # Trusted reverse-proxy CIDRs. Never use 0.0.0.0/0: list only the ingress
  # peers that are allowed to overwrite client-IP headers. Behind an ingress this is
  # needed before opening sign-up: without it all visitors count as one client and
  # share its request, sign-in and daily sign-up mail limits.
  - name: PERMESI_AUTH_TRUSTED_PROXIES
    value: "10.0.0.0/8,192.168.0.0/16"
```

### Database pool budget

The per-process database pool is per pod. Budget connections across the maximum
replica count plus rollout surge (`autoscaling.maxReplicas` when enabled,
otherwise `replicaCount`), not just steady-state replicas. Tune
`PERMESI_DB_MIN_CONNECTIONS` / `PERMESI_DB_MAX_CONNECTIONS` via `extraEnv`.

## Memory

The container requests 128 MiB and is limited to 512 MiB. Measured with Permesi 0.7.4 before its release, one replica
at half a CPU core, driven until it refused further work. The numbers include about 22 MiB for the program file:

| Load | Peak |
| --- | --- |
| None | 31 MiB |
| Sign-ins, or exchanging codes for tokens | 50 MiB |
| Wrong client secrets, two hashed at once (`PERMESI_OAUTH_CLIENT_SECRET_HASH_WORKERS`) | 83 MiB |
| Four avatars of 2048×2048 pixels at once | 237 MiB |
| All of it together | 306 MiB |

The memory of a finished upload or hash is given back at once. Raise the limit before you raise the number of hash
workers or `PERMESI_OAUTH_CLIENT_SECRET_MEMORY_KIB`: each worker needs that much on top.

With `autoscaling.enabled`, `targetMemoryUtilizationPercentage` is a share of the requests of all containers in the
pod. A lower request therefore starts new replicas earlier. Steady avatar uploads can pass the target.

## Validation rules

The chart enforces these invariants at render time:

- `service.enabled` must be `false` when `config.socketPath` is set.
- `openbao.secretId` and `openbao.wrappedToken` are mutually exclusive.
- In TCP `auto`/`approle` mode, `openbao.roleId` and one of `openbao.secretId` or
  `openbao.wrappedToken` must be configured. Native mode uses its Kubernetes role
  instead and rejects those AppRole credentials.
- `autoscaling.minReplicas` must not exceed `autoscaling.maxReplicas`.
- Any `externalSecret.remoteKey` requires a non-empty `externalSecret.store`.
- `openbao.roleId.existingSecret` and `openbao.secretId.existingSecret` must name
  the same Secret when OpenBao ESO is active.
- The application image (and, when enabled, the OpenBao Agent image) must be
  pinned by digest.
- `admission.issuer`, `auth.oidcIssuer`, `auth.frontendBaseUrl` and
  `auth.opaqueServerId` are required.
- `openbao.namespace` requires an OpenBao Agent socket as `openbao.url`.
- `ingress.enabled` requires `ingress.hosts`.
- `auth.providers.privateHosts` takes at most 64 exact host names with an optional port, and not together with
  `PERMESI_PROVIDER_PRIVATE_ADDRESSES`. Set the hosts and `auth.providers.ca` there, not in `extraEnv`.
- `extraEnv` must not set `PERMESI_OPENBAO_*`, `GENESIS_OPENBAO_*`,
  `PERMESI_ADMISSION_ISS`, `PERMESI_ADMISSION_AUD`, `PERMESI_OIDC_ISSUER`,
  `PERMESI_FRONTEND_BASE_URL` or `PERMESI_OPAQUE_SERVER_ID`; use the chart values
  instead. `PERMESI_ADMISSION_REFRESH_SECONDS` and
  `PERMESI_ADMISSION_MAX_AGE_SECONDS` may be tuned there.
