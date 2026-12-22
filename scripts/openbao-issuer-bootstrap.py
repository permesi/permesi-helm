#!/usr/bin/env python3
"""Give waiting SecretID issuers a wrapped bootstrap credential, then exit.

Run this every minute from a host outside the cluster, for example with a systemd
timer. Pods that use openbao.agent.auth.method=approle wait in Init until it runs.
A pod needs it when it starts, after its issuer Agent restarts, and when the issuer
token reaches its 24-hour cap. The script asks every pod each time, because a pod
that waits for a later wrapper stays Ready and keeps serving.

`bao` uses its normal environment (BAO_ADDR, BAO_CACERT, BAO_TOKEN or its token
file). Its identity needs only the <service>-agent-secret-id-issuer-bootstrap
policy. The Kubernetes identity needs `get` on the Deployments, `list` on pods and
`create` on pods/exec. Anyone who can create pods with the Deployment's labels can
receive a wrapper, so restrict that permission in the namespace.

Wrappers pass between the two commands through pipes. They never appear in
arguments, files on this host, or output.
"""
import argparse
import json
import subprocess
import sys

CONTAINER = "openbao-issuer-agent"
RECEIVER = ["sh", "/openbao/config/receive-bootstrap.sh"]
TIMEOUT = 30


class BootstrapError(Exception):
    """Report a failure without command output, which could hold a credential."""


def run(command, step, **kwargs):
    """Run a command and withhold its output on failure."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT, **kwargs)
    except (OSError, subprocess.TimeoutExpired):
        raise BootstrapError(f"{step}: {command[0]} did not run or timed out") from None
    if result.returncode:
        raise BootstrapError(f"{step}: {command[0]} exited with status {result.returncode}")
    return result.stdout


def needs_bootstrap(kubectl, pod):
    """Ask a pod whose issuer container runs whether it waits for a wrapper."""
    statuses = pod.get("status", {}).get("initContainerStatuses", [])
    if pod["metadata"].get("deletionTimestamp") or not any(
            status["name"] == CONTAINER and "running" in status.get("state", {}) for status in statuses):
        return False
    return run([*kubectl, "exec", pod["metadata"]["name"], "-c", CONTAINER, "--", *RECEIVER, "status"],
               "asking the pod for its state").strip() == "waiting"


def bootstrap(kubectl, service, pod):
    """Mint one wrapper and send it to exactly this pod instance."""
    path = f"auth/approle/role/{service}-agent-secret-id-issuer/secret-id"
    wrapper = run(["bao", "write", "-wrap-ttl=10m", "-field=wrapping_token", "-f", path],
                  "minting a bootstrap wrapper").strip()
    if not wrapper:
        raise BootstrapError("minting a bootstrap wrapper: OpenBao returned no wrapper")
    run([*kubectl, "exec", "-i", pod["metadata"]["name"], "-c", CONTAINER, "--",
         *RECEIVER, pod["metadata"]["uid"]],
        "delivering the bootstrap wrapper", input=wrapper)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--context", required=True, help="kubectl context")
    parser.add_argument("--namespace", required=True)
    for service in ("permesi", "genesis"):
        parser.add_argument(f"--{service}-deployment", metavar="NAME")
    args = parser.parse_args()
    deployments = {service: getattr(args, f"{service}_deployment") for service in ("permesi", "genesis")
                   if getattr(args, f"{service}_deployment")}
    if not deployments:
        parser.error("name at least one Deployment")
    kubectl = ["kubectl", "--context", args.context, "--namespace", args.namespace]
    failed = False
    for service, name in deployments.items():
        try:
            deployment = json.loads(run([*kubectl, "get", "deployment", name, "-o", "json"],
                                        "reading the Deployment"))
            labels = ",".join(f"{key}={value}" for key, value in
                              deployment["spec"]["selector"]["matchLabels"].items())
            pods = json.loads(run([*kubectl, "get", "pods", "-l", labels, "-o", "json"], "listing pods"))["items"]
        except BootstrapError as error:
            print(f"{service}: {error}", file=sys.stderr)
            failed = True
            continue
        for pod in pods:
            try:
                if not needs_bootstrap(kubectl, pod):
                    continue
                bootstrap(kubectl, service, pod)
                print(f"{service}: delivered a bootstrap wrapper to {pod['metadata']['name']}")
            except BootstrapError as error:
                print(f"{service}: {pod['metadata']['name']}: {error}", file=sys.stderr)
                failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
