# Releasing the charts

Prepare the version on `sandbox`, promote the same commit to `develop`, and publish
with `just release`. The workflow creates the version tag when it publishes the
verified draft, and `main` moves only after that.

You need Bash, Git, jq, [mise](https://mise.jdx.dev) and its `just`, the
`helm-unittest` plugin, a GitHub CLI login, and a Git signing key that GitHub knows.

## Upgrade notes

Every chart release starts with **Before you upgrade**: the values to change, whether the Permesi SQL and the
OpenBao module must be applied, and a link to the Permesi release notes. `scripts/ci/release-notes.py` writes it
for both kinds of release. It compares the SQL and the module of both Permesi versions itself; the values come from
[UPGRADING.md](UPGRADING.md).

If values that worked with the latest release fail now, or a value was removed or lost its default, `just test`
and CI fail until `UPGRADING.md` has the section `## Upgrading from X.Y.Z` with that release's version. They try the
values files of the charts' own tests and examples, so describe a change that only other values notice
yourself. If a new release comes out before yours, rename the section to its version.

## A chart release

1. Push your work to `sandbox` and wait for **CI OK** in Charts CI (about 35 minutes).

2. Bump the version and push the signed commit. Use `bump-minor` or `bump-major` for
   a larger step.

   ```sh
   git switch sandbox
   just bump && git push origin sandbox
   ```

   The bump works in a temporary worktree. It changes the chart versions, runs
   `just test`, commits, and fast-forwards your branch. If a check fails, your
   checkout stays as it was. Image tags and digests do not change.

3. Fast-forward `develop` to that commit.

   ```sh
   git push origin sandbox:develop
   ```

   On `develop`, CI tests the published application images. On `sandbox` it tests
   the application revision in `scripts/ci/development-app-revision`. `develop` also
   runs every `just test-k8s` scenario, not only `kubernetes`. The run on `develop` is
   the one that gates the release.

   Charts CI builds the smoke client once. On `sandbox` it reuses the verified Permesi images for
   the pinned application revision when available. Other development runs and sandbox runs without
   that artifact build the three images once. The quickstart, custom configuration and packaged
   stack each run on a separate Kind cluster with the same application revision. Agent scenarios
   use the same development images. Only pushes save Rust caches. **CI OK** requires the build and
   every test job to succeed.

4. Wait for **CI OK** on `develop`, then publish.

   ```sh
   just release
   ```

`just release` takes the remote `develop` commit, requires its **CI OK**, and starts
the [Release workflow](.github/workflows/release.yml) for exactly that commit. The
workflow packages the charts, attests them, publishes the GitHub release and its tag
`vX.Y.Z`, then pushes the charts to `oci://ghcr.io/permesi/charts`. After it succeeds,
the recipe fast-forwards `main`.

Each version must be the next patch, minor or major version after the latest tag.

**First release only:** GitHub starts a workflow only when its file is on `main`. Once
`develop` has **CI OK**, run `git push origin origin/develop:refs/heads/main` before
`just release`. This publishes nothing.

## An application release

This stays automatic. Permesi's release starts
[Release Bump PR](.github/workflows/release-bump-pr.yml), which updates the image
digests on `main`, publishes the charts, and fast-forwards `develop`. It waits for a
running chart release, and the reverse. Afterwards, update `sandbox`:

```sh
git fetch origin && git switch sandbox
git merge --ff-only origin/main && git push origin sandbox
```

Rebase onto `origin/main` instead if `sandbox` has new work.

- **Do not run `just release` here while Permesi's own release is running.** That
  release qualifies its images with this repository's `main` and does not start the
  chart update if `main` moves meanwhile. If it happens, run Permesi's
  `dispatch-helm-release.yml` by hand.
- **If `develop` held unreleased commits**, the charts are still published, but
  `develop` stays behind `main`. Rebase `sandbox` onto `origin/main`, bump again if
  its version is now taken, and replace `develop` with
  `git push --force-with-lease origin sandbox:develop`.

## When something fails

- **The application bump merged and chart publication never started.** After
  Charts CI passes on that exact `main` commit, dispatch `auto-release.yml` on
  `main` with `head_sha` set to the tested commit. If the GitHub chart release
  already exists, dispatch `publish-charts.yml` on `main` with its chart version.
  Once the charts are published, fast-forward `develop` if it is behind `main`.
- **CI failed.** Rerun the failed jobs for a passing fault. Otherwise fix it on
  `sandbox` and repeat from step 3. Keep the bump while its version has no tag.
- **The Release workflow failed.** Fix the cause and run `just release` again. It
  retries the failed jobs of the same run. Charts that are already published are
  compared, never replaced.
- **The command stopped, or the push to `main` failed.** Run `just release` again. It
  finds the run for that commit and continues.
- **A fix needs a new commit after the tag exists.** Release it as the next version.
  Leave the published tag in place.

## Verify a chart

```sh
helm pull oci://ghcr.io/permesi/charts/permesi --version X.Y.Z
gh attestation verify permesi-X.Y.Z.tgz --repo permesi/permesi-helm \
  --signer-workflow permesi/permesi-helm/.github/workflows/release.yml
```

Charts from an application release have no attestation.

## Repository settings

- Keep `main` as the default branch. The operator needs permission to push to it
  directly.
- Require signed commits and linear history on `main` and `develop`, and refuse
  deletions. Refuse force pushes to `main`.
- Protect `v*` tags from updates and deletion.
