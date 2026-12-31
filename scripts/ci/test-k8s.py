#!/usr/bin/env python3
"""Run the live OpenBao Agent login tests on a disposable Kind cluster.

Creates a cluster with its own kubeconfig, runs the scenarios of
scripts/quickstart/tests/real-agent-approle.py in parallel, each in its own namespace,
and deletes the cluster again, also after a failure or Ctrl-C.

By default it tests the released images with the application revision they were built
from, fetched from GitHub. To test application changes before a release, build and tag
the images, then for example:

  just test-k8s --app-source ../permesi --app-revision HEAD \\
    --image permesi=localhost/permesi:dev --image genesis=localhost/genesis:dev

Only committed files of the application checkout are used.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "scripts/quickstart/tests/real-agent-approle.py"
APPLICATION = "https://github.com/permesi/permesi.git"
SCENARIOS = ("kubernetes", "renewal", "restarts", "relogin", "outage", "cap", "instances", "upgrade", "cleanup")
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
RUNNING = set()
STOP = {"signal": 0, "hold": False}


class Interrupted(Exception):
    pass


def interrupt(number, _frame):
    """Raise once. just, mise and uv can pass the same signal on again during the cleanup."""
    first, STOP["signal"] = not STOP["signal"], STOP["signal"] or number
    if first and not STOP["hold"]:
        raise Interrupted


def say(message):
    try:
        print(message, flush=True)
    except OSError:
        pass  # A closed terminal or pipe must not stop the cleanup.


def start(command, **kwargs):
    """Start a command in its own process group, so that only this script handles Ctrl-C."""
    held, STOP["hold"] = STOP["hold"], True  # A signal must not come between start and registration.
    try:
        process = subprocess.Popen([str(part) for part in command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True,
                                   **kwargs)
        RUNNING.add(process)
    finally:
        STOP["hold"] = held
    if STOP["signal"] and not held:
        raise Interrupted
    return process


def run(*command, check=True, timeout=None, **kwargs):
    process = start(command, **kwargs)
    try:
        output = process.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise RuntimeError(f"{command[0]} did not finish in {timeout} seconds") from None
    finally:
        if process.returncode is not None:
            RUNNING.discard(process)
    if check and process.returncode:
        raise RuntimeError(f"{command[0]} failed (exit {process.returncode}):\n{output[-3000:]}")
    return output.strip()


def stop_all():
    for number in (signal.SIGTERM, signal.SIGKILL):
        for process in RUNNING:
            try:
                os.killpg(process.pid, number)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 5
        while any(process.poll() is None for process in RUNNING) and time.monotonic() < deadline:
            time.sleep(.1)


class Cluster:
    def __init__(self, runtime, work):
        self.runtime = runtime
        self.name = "permesi-test-k8s-" + uuid.uuid4().hex[:12]
        self.kubeconfig = work / "kubeconfig"
        # Helm's own variables would take precedence over the kubeconfig.
        self.env = {**{key: value for key, value in os.environ.items() if not key.startswith("HELM_KUBE")},
                    "KIND_EXPERIMENTAL_PROVIDER": runtime, "KUBECONFIG": str(self.kubeconfig)}

    def create(self):
        # Rootless Podman may need its cgroup controllers delegated.
        scope = ["systemd-run", "--user", "--scope", "--quiet", "-p", "Delegate=yes"]
        if self.runtime != "podman" or os.geteuid() == 0 or not shutil.which(scope[0]) or \
                subprocess.run([*scope, "true"], capture_output=True).returncode:
            scope = []
        run(*scope, "kind", "create", "cluster", "--name", self.name, "--wait", "5m", env=self.env)

    def leftovers(self):
        return run(self.runtime, "ps", "-aq", "--filter", f"label=io.x-k8s.kind.cluster={self.name}",
                   timeout=60)

    def delete(self):
        # An interrupted creation can still add its container late, so look twice.
        empty = 0
        for _ in range(8):
            try:
                run("kind", "delete", "cluster", "--name", self.name, env=self.env, check=False, timeout=120)
                empty = 0 if self.leftovers() else empty + 1
            except RuntimeError as error:
                say(f"error: {error}")
                empty = 0
            if empty == 2:
                return True
            time.sleep(1)
        return False

    def load(self, service, reference, work):
        """Load a local image and return chart values that pin the manifest in the node."""
        repository, tag = f"localhost/permesi-test-k8s/{service}", self.name
        name, archive = f"{repository}:{tag}", work / f"{service}.tar"
        try:
            run(self.runtime, "tag", reference, name)
            run(self.runtime, "save", *(["--format", "oci-archive"] if self.runtime == "podman" else []),
                "-o", archive, name)
        finally:
            # The image keeps its own tag, so this removes only the extra name, also after Ctrl-C.
            held, STOP["hold"] = STOP["hold"], True
            try:
                run(self.runtime, "rmi", name, check=False, timeout=60)
            finally:
                STOP["hold"] = held
        run("kind", "load", "image-archive", "--name", self.name, archive, env=self.env)
        archive.unlink()
        node = [self.runtime, "exec", self.name + "-control-plane"]
        images = [*node, "ctr", "-n", "k8s.io", "images"]
        rows = [line.split() for line in run(*images, "ls", f"name=={name}").splitlines()]
        digest, = [row[2] for row in rows if row[0] == name]
        # The charts require a digest, and the archive import records only the tag.
        run(*images, "tag", "--force", name, f"{repository}@{digest}")
        for _ in range(30):
            listed = json.loads(run(*node, "crictl", "images", "-o", "json"))["images"]
            if any(f"{repository}@{digest}" in (image.get("repoDigests") or []) for image in listed):
                return {"repository": repository, "tag": tag, "digest": digest, "pullPolicy": "Never"}
            time.sleep(1)
        raise RuntimeError(f"the node does not offer the local {service} image")


def application(args, work):
    """Fetch one application revision and install the module's providers once for all scenarios."""
    source, revision = args.app_source, args.app_revision
    if source:
        source = Path(source).resolve()
        revision = run("git", "-C", source, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
        if run("git", "-C", source, "status", "--porcelain"):
            say(f"Note: uncommitted changes in {source} are not tested.")
        source = source.as_uri()
    checkout = work / "application"
    run("git", "init", "--quiet", checkout)
    run("git", "-C", checkout, "fetch", "--quiet", "--depth", "1", "--", source or APPLICATION, revision)
    commit = run("git", "-C", checkout, "rev-parse", "FETCH_HEAD")
    run("git", "-C", checkout, "-c", "advice.detachedHead=false", "checkout", "--quiet", commit)
    module = checkout / "openbao/contrib/opentofu"
    if not (module / "auth_kubernetes.tf").is_file():
        raise RuntimeError("the application revision must be 0.6.6 or later: its module has no Kubernetes roles")
    clean = {key: value for key, value in os.environ.items() if not key.startswith(("BAO_", "VAULT_", "TF_"))}
    run("tofu", "init", "-input=false", "-lockfile=readonly", "-backend=false", "-no-color", cwd=module, env=clean)
    return checkout, commit


def follow(name, process):
    for line in process.stdout:
        say(f"{name + ':':12}{line.rstrip()}")


def scenarios(args, cluster, work, checkout, commit, images):
    started, workers = time.monotonic(), {}
    for name in args.scenarios:
        command = [sys.executable, DRIVER, "--context", "kind-" + cluster.name, "--namespace", "qv-approle-" + name,
                   "--scenario", name, "--app-source", checkout, "--app-revision", commit,
                   "--node-runtime", args.runtime, *(["--keep"] if args.keep else [])]
        if images:
            command += ["--images", json.dumps(images)]
        if name == "instances":
            command += ["--admission-bin", work / "admission/release/quickstart-admission"]
        # Scenarios put root tokens and keys here; it is removed with the work directory.
        temporary = work / name
        temporary.mkdir()
        process = start(command, env={**cluster.env, "TMPDIR": str(temporary)})
        reader = threading.Thread(target=follow, args=(name, process), daemon=True)
        reader.start()
        workers[name] = process, reader
    failed = []
    for name, (process, reader) in workers.items():
        if process.wait():
            failed.append(name)
        reader.join(5)
        RUNNING.discard(process)
    say(f"\nResults after {time.monotonic() - started:.0f} seconds:")
    for name in workers:
        say(f"  {'FAIL' if name in failed else 'PASS'}  {name}")
    return 1 if failed else 0


def arguments():
    parser = argparse.ArgumentParser(prog="just test-k8s", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenarios", nargs="*", metavar="SCENARIO", help=f"{', '.join(SCENARIOS)} (default: all)")
    parser.add_argument("--app-source", help="application Git checkout (default: fetch from GitHub)")
    parser.add_argument("--app-revision", help="application commit, or any revision of --app-source"
                                               " (default: the revision of the released images)")
    parser.add_argument("--image", action="append", default=[], metavar="SERVICE=NAME:TAG",
                        help="use a local permesi or genesis image; repeat for both")
    parser.add_argument("--runtime", choices=("podman", "docker"), default=os.environ.get("KIND_EXPERIMENTAL_PROVIDER"),
                        help="container runtime (default: podman if it works, otherwise docker)")
    parser.add_argument("--keep", action="store_true", help="keep the cluster for inspection")
    args = parser.parse_intermixed_args()
    unknown = set(args.scenarios) - set(SCENARIOS)
    if unknown:
        parser.error(f"unknown scenario: {', '.join(sorted(unknown))}; choose from {', '.join(SCENARIOS)}")
    args.scenarios = list(dict.fromkeys(args.scenarios)) or list(SCENARIOS)
    if any(not re.fullmatch(r"(permesi|genesis)=[^@\s]*[^/@\s]:[^:/@\s]+", image) for image in args.image):
        parser.error("--image needs permesi=NAME:TAG or genesis=NAME:TAG")
    args.images = dict(image.split("=", 1) for image in args.image)
    if len(args.images) != len(args.image):
        parser.error("give each service one --image")
    if os.pathsep in tempfile.gettempdir():
        parser.error("TMPDIR must not contain a colon: KUBECONFIG would become a list of files")
    if not args.app_revision:
        args.app_revision = json.loads((ROOT / "scripts/quickstart/lock.json").read_text())["appRevision"]
    missing = [tool for tool in ("bao", "git", "helm", "kind", "kubectl", "openssl", "tofu") if not shutil.which(tool)]
    if "instances" in args.scenarios and not shutil.which("cargo"):
        missing.append("cargo")
    if missing:
        parser.error(f"missing tools: {', '.join(missing)}")
    for runtime in [args.runtime] if args.runtime else ["podman", "docker"]:
        if shutil.which(runtime) and subprocess.run([runtime, "info"], capture_output=True).returncode == 0:
            args.runtime = runtime
            return args
    parser.error("no working container runtime: start Podman or Docker")


def main():
    args = arguments()
    for number in SIGNALS:
        signal.signal(number, interrupt)
    work = Path(tempfile.mkdtemp(prefix="permesi-test-k8s-"))
    cluster, created, code = Cluster(args.runtime, work), False, 1
    try:
        try:
            for reference in args.images.values():
                run(args.runtime, "image", "inspect", reference)
            checkout, commit = application(args, work)
            for name, since in (("upgrade", (0, 7, 3)), ("cleanup", (0, 7, 6))):
                if name not in args.scenarios or (checkout / f"openbao/contrib/opentofu/{name}.tf").is_file():
                    continue
                # A released application older than the one that brought it cannot have it.
                version = re.search(r'^version = "(\d+)\.(\d+)\.(\d+)', (checkout / "Cargo.toml").read_text(), re.M)
                if not version or tuple(map(int, version.groups())) >= since:
                    raise RuntimeError(f"the application revision has no login for the {name} Job")
                say(f"SKIP {name}: the application revision has no login for the Job")
                args.scenarios.remove(name)
            if not args.scenarios:
                return 0
            if "instances" in args.scenarios:  # signs in with a real OPAQUE client
                run("cargo", "build", "--quiet", "--locked", "--release", "--manifest-path",
                    ROOT / "scripts/quickstart/admission/Cargo.toml", "--target-dir", work / "admission")
            say(f"Creating Kind cluster {cluster.name} with {args.runtime}; application {commit[:12]}")
            if cluster.leftovers():
                raise RuntimeError(f"a cluster named {cluster.name} already exists")
            created = True
            cluster.create()
            images = {service: cluster.load(service, name, work) for service, name in args.images.items()}
            code = scenarios(args, cluster, work, checkout, commit, images)
        except RuntimeError as error:
            say(f"error: {error}")
        STOP["hold"] = True  # From here on a signal only changes the exit code.
    except Interrupted:
        say("\nInterrupted.")
    finally:
        STOP["hold"] = True
        stop_all()
        if created and args.keep:
            for path in work.iterdir():
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
            say(f"Kept. Inspect: KUBECONFIG={cluster.kubeconfig} kubectl get pods -A\n"
                f"Remove:  KIND_EXPERIMENTAL_PROVIDER={args.runtime} KUBECONFIG={cluster.kubeconfig}"
                f" kind delete cluster --name {cluster.name} && rm -r {work}")
        else:
            if created:
                say(f"Deleting Kind cluster {cluster.name}")
                if not cluster.delete():
                    say(f"error: containers of {cluster.name} remain; remove them with {args.runtime}")
                    code = code or 1
            shutil.rmtree(work, ignore_errors=True)
    return 128 + STOP["signal"] if STOP["signal"] else code


if __name__ == "__main__":
    raise SystemExit(main())
