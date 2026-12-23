#!/usr/bin/env python3
"""Import the exact OCI manifests and prepare an isolated chart qualification record."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--application-only", action="store_true", help="Import only the current images for Charts CI")
parser.add_argument("--cluster", default="containment", help="Name of the disposable Kind cluster")
args = parser.parse_args()
current = os.environ["APP_SHA"]
if subprocess.check_output(["git", "-C", "application", "rev-parse", "HEAD"], text=True).strip() != current:
    raise ValueError("application checkout differs from requested image revision")
sources = [("application", ("permesi", "genesis", "web"), current)]
if not args.application_only:
    sources.append(("previous", ("permesi",), os.environ["PREVIOUS_SHA"]))
destination = Path(os.environ["RUNNER_TEMP"]) / "fixture"
prepare = ["python3", "scripts/ci/prepare-application-fixture.py", "--app-source", "application",
           "--destination", str(destination)]
with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as environment:
    nodes = subprocess.check_output(["kind", "get", "nodes", "--name", args.cluster], text=True).split()
    if not nodes:
        raise ValueError("no Kind nodes available for image identity checks")
    for checkout, services, revision in sources:
        for svc in services:
            archive = Path("archives") / f"{checkout}-{svc}.tar"
            with tarfile.open(archive) as source:
                index = json.load(source.extractfile("index.json"))
                manifest, = index["manifests"]
                reference = manifest["annotations"]["org.opencontainers.image.ref.name"]
                repo = "localhost/permesi-candidate/" + svc
                if reference != repo + ":" + revision:
                    raise ValueError("archive repository or build revision mismatch")
                digest = manifest["digest"]
                body = source.extractfile("blobs/sha256/" + digest.removeprefix("sha256:")).read()
                if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
                    raise ValueError("manifest checksum mismatch")
            subprocess.run(["kind", "load", "image-archive", "--name", args.cluster, str(archive)], check=True)
            # CRI must resolve the repository@digest used by a Never-pull Pod.
            # OCI archive import can leave only a tagged alias in containerd.
            for node in nodes:
                runtime = [os.environ.get("KIND_EXPERIMENTAL_PROVIDER", "docker"), "exec", node]
                ctr = runtime + ["ctr", "-n", "k8s.io", "images"]
                pinned = repo + "@" + digest
                def target_digest(name):
                    lines = subprocess.check_output(ctr + ["ls", "name==" + name], text=True).splitlines()
                    rows = [line.split() for line in lines if line.split()[:1] == [name]]
                    if len(rows) != 1:
                        raise ValueError("containerd lacks one exact image target")
                    return rows[0][2]
                if target_digest(reference) != digest:
                    raise ValueError("imported containerd target differs from verified archive manifest")
                if pinned not in subprocess.check_output(ctr + ["ls", "-q"], text=True).splitlines():
                    subprocess.run(ctr + ["tag", reference, pinned], check=True)
                if target_digest(pinned) != digest:
                    raise ValueError("pinned repository alias resolves to an unexpected manifest")
                # CRI learns about the new alias from a containerd event, shortly after the tag.
                for attempt in range(30):
                    if attempt:
                        time.sleep(1)
                    cri = subprocess.run(runtime + ["crictl", "inspecti", pinned], stdout=subprocess.PIPE)
                    if cri.returncode == 0 and pinned in json.loads(cri.stdout)["status"]["repoDigests"]:
                        break
                else:
                    raise ValueError("candidate manifest unavailable through CRI")
            if checkout == "application":
                prepare.extend(["--image", svc + "=" + reference + "@" + digest])
            if svc == "permesi":
                print(("CURRENT_IMAGE" if checkout == "application" else "PREVIOUS_IMAGE") + "=" + repo + "@" + digest,
                      file=environment)
subprocess.run(prepare, check=True)
