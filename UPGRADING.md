# Upgrading the charts

What to change in your values, by the chart version you upgrade from. If you skip versions, follow every
section from yours on. A version without a section needs no change. Each chart release repeats its section
under "Before you upgrade", together with the SQL and the OpenBao module that its Permesi version needs.

Contributors: when a change breaks values that work with the latest release, add the section
`## Upgrading from X.Y.Z` with that release's version. `just test` and CI refuse the change without it.

## Upgrading from 0.7.19

- The containers ask for less memory: Permesi for 128 MiB instead of 256 MiB, Genesis for 32 MiB instead of 256 MiB.
  The limits stay at 512 MiB. The README of each chart says what was measured.
- If `autoscaling.enabled` is on and you did not set `resources`, check `targetMemoryUtilizationPercentage`. It is a
  share of the request, so new replicas start earlier.

## Upgrading from 0.7.18

- Permesi 0.7.3 does not start with `PERMESI_EMAIL_METRICS_ADDR`. If you have it in `extraEnv`, remove it and use the
  `metrics` values, which also cover the mail numbers. The chart refuses it.
- The charts also refuse `PERMESI_PORT`, `GENESIS_PORT`, `PERMESI_METRICS_ADDR` and `GENESIS_METRICS_ADDR` in
  `extraEnv`. Use `config.port` and the `metrics` values.

## Upgrading from 0.7.15

The charts no longer assume the names of an instance. Set yours:

| Chart | Value | Meaning |
| --- | --- | --- |
| `permesi` | `auth.oidcIssuer` | Public origin of Permesi, such as `https://auth.example.com` |
| `permesi` | `auth.frontendBaseUrl` | Public origin of the web application |
| `permesi` | `auth.opaqueServerId` | Keep the value you use now: another one invalidates every password. The old default was `auth.permesi.dev` |
| `permesi`, `genesis` | `admission.issuer` | Public origin of Genesis, the same in both charts |

- Move `PERMESI_OIDC_ISSUER`, `PERMESI_FRONTEND_BASE_URL` and `PERMESI_OPAQUE_SERVER_ID` from `extraEnv` of the
  `permesi` chart to the values above; the chart refuses them there.
- `ingress.hosts` has no default. Set it in every chart where `ingress.enabled` is true.
- `web`: `runtimeConfig.allowBuildDefaults` is gone. Set all four `runtimeConfig` addresses and IDs, or
  use `runtimeConfig.existingConfigMap`.
