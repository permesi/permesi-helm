#!/usr/bin/env python3
"""Verify the candidate chart upgrade and workload restart with real browser credentials.

Owns an absent qv-browser-* namespace and rootless Podman test containers. A
quickstart frontend serves its actual HTTPS origin; Chromium trusts the public
test CA in its disposable container, with no host trust or cookie-policy changes.
Mailbox links and private material stay in memory or private temporary files.
"""
import argparse
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import tempfile
import time
import uuid

import yaml

QUICKSTART = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("verify_runtime", QUICKSTART / "verify-runtime.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


def run(command, **kwargs):
    result = subprocess.run(command, capture_output=True, text=True, **kwargs)
    if result.returncode:
        if Path(command[0]).name == "helm" and result.stderr:
            # This fixture passes only public settings/Secret references to Helm.
            raise RuntimeError("Helm qualification failed: " + result.stderr.splitlines()[0])
        raise RuntimeError(f"{Path(command[0]).name} failed (exit {result.returncode}); diagnostics withheld")
    return result.stdout.strip()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)
    print("PASS: " + message, flush=True)


def wait_for_authority(kube, pod_names, ca, revision):
    """Allow the exact core replicas to load the operator-published admission signer."""
    for name in pod_names:
        with closing(runtime.PortForward(kube, "pod/" + name)) as forward:
            url = f"https://api.localhost:{forward.port}/health"
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                health = json.loads(run(["curl", "--noproxy", "*", "--cacert", str(ca),
                                         "--resolve", f"api.localhost:{forward.port}:127.0.0.1",
                                         "-fsS", "--max-time", "4", url]))
                if health["status"] == "ok" and health["commit"] == revision:
                    break
                time.sleep(1)
            else:
                raise RuntimeError("Candidate replica did not observe the published admission authority")
    print("PASS: candidate core replicas have observed the published admission authority", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--app-source", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--browser-image", default="localhost/permesi-scenario-browser:1")
    args = parser.parse_args()
    require(args.namespace.startswith("qv-browser-"), "browser namespace is explicitly disposable")
    k = ["kubectl", "--context", args.context, "-n", args.namespace]
    h = ["helm", "--kube-context", args.context, "-n", args.namespace]
    require(not run(k + ["get", "namespace", args.namespace, "--ignore-not-found", "-o", "name"]),
            "browser namespace does not already exist")
    helper = "permesi-quickstart"
    root = k + ["exec", "-i", "deploy/" + helper + "-openbao", "-c", "openbao", "--", "bao"]
    revision = run(["git", "-C", str(args.app_source), "rev-parse", "HEAD"])
    lock = json.loads((args.fixture / "scripts/quickstart/lock.json").read_text())
    require(revision == lock["appRevision"] and not run(["git", "-C", str(args.app_source), "status", "--porcelain", "--", "db/sql"]),
            "candidate SQL matches the qualified application revision")
    candidate = lock["images"]
    unique = uuid.uuid4().hex[:10]
    browser_name = "permesi-browser-" + unique
    browser = None
    forwards = {}
    origin = runtime.MAIL["ORIGIN"]

    def browser_forwards():
        # The two public origins are compiled/configured for these ports. The
        # kubectl children own their binds and fail if either port is occupied.
        for name, service, remote, local in (("frontend", helper + "-frontend", 7443, 7443),
                                            ("genesis", "permesi-genesis", 8080, 9443)):
            forwards[name] = runtime.PortForward(k, "svc/" + service, remote, local_port=local)

    def sql(query):
        return run(k + ["exec", helper + "-postgresql-0", "-c", "postgresql", "--",
                        "psql", "-X", "-U", "postgres", "-d", "permesi", "-tAc", query])

    def deployed_pods():
        pods = json.loads(run(k + ["get", "pods", "-o", "json"]))["items"]
        observed = {service: {} for service in ("permesi", "genesis", "web")}
        for pod in pods:
            if pod["metadata"].get("deletionTimestamp"):
                continue
            for container in pod["spec"]["containers"]:
                service = container["name"]
                if service not in observed:
                    continue
                identity = candidate[service]
                wanted = identity["repository"] + "@" + identity["digest"]
                status = next(s for s in pod["status"]["containerStatuses"] if s["name"] == service)
                require(container["image"] == wanted and identity["digest"] in status["imageID"] and status["ready"],
                        service + ": running image ID matches selected manifest")
                observed[service][pod["metadata"]["uid"]] = pod["metadata"]["name"]
        require(all(len(pods) == 2 for pods in observed.values()), "two active replicas use each candidate image")
        return observed

    run(k + ["create", "namespace", args.namespace])
    try:
        run(k + ["label", "namespace", args.namespace, "pod-security.kubernetes.io/enforce=restricted"])
        sql_maps = []
        for index, path in enumerate(sorted((args.app_source / "db/sql").glob("*.sql"))):
            require(path.is_file() and not path.is_symlink() and path.stat().st_size < 524288,
                    "canonical SQL file fits the bootstrap ConfigMap")
            name = "qualification-sql-" + str(index)
            run(k + ["create", "configmap", name, "--from-file=" + str(path)])
            sql_maps.append(name)
        require(bool(sql_maps), "candidate SQL is present")
        with tempfile.TemporaryDirectory(prefix="browser-upgrade-") as directory:
            directory = Path(directory)
            public = directory / "public"
            public.mkdir()
            charts = args.fixture / "charts"
            profile = yaml.safe_load((charts / "permesi-stack/examples/quickstart.yaml").read_text()
                                     .replace(".permesi-quickstart", "." + args.namespace))
            profile["quickstart"]["bootstrap"]["schema"] = {
                "sourceUrl": "", "sha256": "", "revision": revision, "existingConfigMaps": sql_maps}
            for service in ("permesi", "genesis", "web"):
                image = candidate[service]
                profile[service]["image"] = {**image, "pullPolicy": "Never" if image["repository"].startswith("localhost/") else "IfNotPresent"}
            values_path = directory / "values.json"
            values_path.write_text(json.dumps(profile))
            run(["helm", "dependency", "build", str(charts / "permesi-stack")])
            run(["helm", "package", str(charts / "permesi-stack"), "-d", str(directory)])
            package = next(directory.glob("permesi-stack-*.tgz"))
            install = h + ["upgrade", "--install", "permesi", str(package), "--reset-values",
                           "-f", str(values_path), "--wait", "--wait-for-jobs", "--timeout", "600s"]
            run(install)
            initial_pods = deployed_pods()
            # This disposable installation publishes only its own Genesis public verification key.
            metadata = json.loads(run(root + ["read", "-format=json", "transit/genesis/keys/genesis-signing"]))["data"]
            require(metadata["type"] == "ed25519", "the fixture owns the Ed25519 admission signer")
            authority = {"minimum_version": 1, "keys": {"1": metadata["keys"]["1"]["public_key"]}}
            run(root + ["kv", "put", "-mount=secret/permesi", "-cas=0", "admission-authority", "-"],
                input=json.dumps(authority))
            (public / "root.pem").write_text(run(root + ["read", "-field=certificate", "pki-root/cert/ca"]) + "\n")
            # /ready is intentionally independent of admission. Wait for both
            # core replicas to observe the operator-published signing authority.
            wait_for_authority(k, initial_pods["permesi"].values(), public / "root.pem", revision)
            browser_forwards()
            run(["curl", "--noproxy", "*", "--retry", "10", "--retry-connrefused", "--retry-delay", "1",
                 "--cacert", str(public / "root.pem"), "-fsS", origin + "/config.js"])
            shutil.copyfile(QUICKSTART / "tests/browser-upgrade.mjs", public / "browser-upgrade.mjs")
            command = ['mkdir -p /root/.pki/nssdb',
                       'certutil -N --empty-password -d sql:/root/.pki/nssdb',
                       'certutil -A -d sql:/root/.pki/nssdb -n qualification-root -t "C,," -i /qualification/root.pem',
                       'exec node /qualification/browser-upgrade.mjs']
            browser = subprocess.Popen(["podman", "run", "--rm", "-i", "--name", browser_name,
                "--network", "host", "--entrypoint", "sh", "-e", "QS_BROWSER_ORIGIN=" + origin,
                "-v", f"{public}:/qualification:ro", args.browser_image, "-ec", "\n".join(command)],
                text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def message():
                with selectors.DefaultSelector() as selector:
                    selector.register(browser.stdout, selectors.EVENT_READ)
                    require(bool(selector.select(180)), "browser stage completed within its deadline")
                line = browser.stdout.readline()
                if not line:
                    diagnostic = browser.stderr.read()
                    match = re.search(r"browser timed out waiting for ([A-Za-z0-9 '\-]{1,65}):", diagnostic)
                    if match:
                        raise RuntimeError("Browser timed out at the fixture step: " + match.group(1))
                    raise RuntimeError("Browser exited before the expected stage; private output withheld")
                return json.loads(line)

            account = message()
            email = account.get("email", "")
            require(account.get("event") == "account-created" and bool(re.fullmatch(r"browser-[a-f0-9]+@example.test", email)),
                    "real browser performed OPAQUE signup against the candidate images")
            capture = runtime.PortForward(k, "deploy/" + helper + "-mailpit", 8025)
            try:
                link = runtime.MAIL["captured_link"](capture.port, email)
                browser.stdin.write(json.dumps({"verifyUrl": link}) + "\n")
                browser.stdin.flush()
            finally:
                capture.close()
            require(message().get("event") == "baseline-ready", "captured mail, password, MFA and stored passkey flows succeed")
            record_query = ("SELECT md5(u.opaque_registration_record::text || string_agg(p.credential_id::text || p.passkey_data::text,',' ORDER BY p.credential_id)),count(*) "
                            "FROM users u JOIN passkeys p ON p.user_id=u.id WHERE u.email='" + email + "' GROUP BY u.id")
            before = sql(record_query)
            require(before.endswith("|1"), "baseline contains exactly one persisted browser passkey")
            previous_revision = json.loads(run(h + ["status", "permesi", "-o", "json"]))["version"]
            for forward in forwards.values():
                forward.close()
            forwards.clear()
            run(install)
            require(json.loads(run(h + ["status", "permesi", "-o", "json"]))["version"] == previous_revision + 1,
                    "the same candidate chart completed a new Helm revision")
            workloads = ["deploy/permesi", "deploy/permesi-genesis", "deploy/permesi-web"]
            run(k + ["rollout", "restart", *workloads])
            for deployment in workloads:
                run(k + ["rollout", "status", deployment, "--timeout=180s"])
            replacement = deployed_pods()
            require(all(replacement[service].keys().isdisjoint(pods) for service, pods in initial_pods.items()),
                    "every application replica was replaced with the qualified candidate")
            require(sql(record_query) == before, "Helm upgrade and restart preserve OPAQUE and passkey records byte-for-byte")
            wait_for_authority(k, replacement["permesi"].values(), public / "root.pem", revision)
            browser_forwards()
            run(["curl", "--noproxy", "*", "--retry", "10", "--retry-all-errors", "--retry-delay", "1",
                 "--cacert", str(public / "root.pem"), "-fsS", origin + "/login"])
            browser.stdin.write('{"upgraded":true}\n')
            browser.stdin.flush()
            require(message().get("event") == "password-upgrade-passed", "existing OPAQUE account signs in with MFA after image upgrade")
            require(message().get("event") == "passkey-upgrade-passed", "existing browser passkey authenticates after the restart")
            require(browser.wait(timeout=15) == 0, "browser upgrade qualification exits successfully")
    finally:
        run(["podman", "rm", "-f", "--ignore", browser_name])
        if browser:
            browser.wait(timeout=15)
        for forward in forwards.values():
            forward.close()
        run(h + ["uninstall", "permesi", "--ignore-not-found"])
        run(h + ["uninstall", helper, "--ignore-not-found"])
        run(k + ["delete", "namespace", args.namespace, "--ignore-not-found", "--wait=true"])


if __name__ == "__main__":
    main()
