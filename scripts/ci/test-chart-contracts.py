#!/usr/bin/env python3
"""Exercise real chart consumers, including discovery values Helm's CLI normalizes."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
PROFILE = ROOT / "docs/examples/openbao-shared.yaml"
APPROLE = ROOT / "docs/examples/openbao-approle.yaml"
# scripts/openbao-agent-secret-id-issuer.py at application release 0.7.0.
DELIVERY_HELPER_SHA256 = "eb50f270cbc7c6b417ee952b61003b136e620987107890941dbbb077ca2cc159"


class ChartContracts(unittest.TestCase):
    def test_passthrough_profile_does_not_trust_forwarded_headers(self):
        """An encrypted TCP proxy cannot establish HTTP header provenance."""
        with tempfile.TemporaryDirectory() as directory:
            values = Path(directory) / "values.yaml"
            values.write_text(yaml.safe_dump(yaml.safe_load(PROFILE.read_text())["permesi"]))
            result = subprocess.run(
                ["helm", "template", "permesi", str(ROOT / "charts/permesi"),
                 "-n", "permesi", "-f", str(values), "--kube-version", "1.30.0"],
                capture_output=True, text=True, check=True,
            )
        objects = list(yaml.safe_load_all(result.stdout))
        ingress = next(obj for obj in objects if obj and obj["kind"] == "Ingress")
        self.assertEqual(ingress["metadata"]["annotations"][
            "nginx.ingress.kubernetes.io/ssl-passthrough"], "true")
        deployment = next(obj for obj in objects if obj and obj["kind"] == "Deployment")
        app = next(c for c in deployment["spec"]["template"]["spec"]["containers"]
                   if c["name"] == "permesi")
        self.assertFalse(any(e["name"] in ("PERMESI_AUTH_TRUSTED_PROXIES",
                                         "PERMESI_AUTH_TRUST_UNIX_PROXY")
                             for e in app.get("env", [])))

    def test_discovery_minor_suffix_preserves_supported_version_check(self):
        """Invoke actual validation with discovery-shaped capabilities, not --kube-version."""
        profile = yaml.safe_load(PROFILE.read_text())
        with tempfile.TemporaryDirectory() as directory:
            for service in ("permesi", "genesis"):
                chart = Path(directory) / service
                (chart / "templates").mkdir(parents=True)
                source = ROOT / "charts" / service
                for name in ("Chart.yaml", "values.yaml", "values.schema.json"):
                    shutil.copyfile(source / name, chart / name)
                for template in (source / "templates").glob("*.tpl"):
                    shutil.copyfile(template, chart / "templates" / template.name)
                values = chart / "effective.yaml"
                values.write_text(yaml.safe_dump(profile[service]))
                for minor, supported in (("29", True), ("29+", True), ("30+", True),
                                         ("28", False), ("28+", False), ("invalid", False)):
                    with self.subTest(service=service, minor=minor):
                        context = ('dict "Values" .Values "Chart" .Chart "Release" .Release '
                                   '"Capabilities" (dict "KubeVersion" (dict "Major" "1" '
                                   '"Minor" ' + json.dumps(minor) + '))')
                        (chart / "templates/probe.yaml").write_text(
                            '{{- include "' + service + '.validateValues" (' + context + ') -}}\n'
                            'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\n')
                        result = subprocess.run(
                            ["helm", "template", "probe", str(chart), "-n", "permesi",
                             "-f", str(values)], capture_output=True, text=True,
                        )
                        if supported:
                            self.assertEqual(result.returncode, 0, result.stderr)
                        else:
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("requires Kubernetes >= 1.29", result.stderr)

    def test_kubernetes_login_is_the_default_without_approle_parts(self):
        """No method and an explicit kubernetes method render the same, with no AppRole parts."""
        for service in ("permesi", "genesis"):
            values = yaml.safe_load(PROFILE.read_text())[service]
            self.assertNotIn("method", values["openbao"]["agent"]["auth"])
            renders = []
            for method in (None, "kubernetes"):
                if method:
                    values["openbao"]["agent"]["auth"]["method"] = method
                result = subprocess.run(
                    ["helm", "template", "permesi", str(ROOT / "charts" / service), "-n", "permesi",
                     "-f", "-", "--kube-version", "1.32.2"],
                    input=yaml.safe_dump(values), capture_output=True, text=True, check=True)
                renders.append(result.stdout)
            with self.subTest(service=service):
                self.assertEqual(*renders)
                self.assertIn("serviceAccountToken:", renders[0])
                self.assertNotRegex(renders[0], r"(?i)approle|secret-id|issuer-agent|openbao-issuer|library/python")

    def test_cleanup_templates_are_the_same_in_both_charts(self):
        """Each chart stands alone, so what the database Jobs share exists twice."""
        for name in ("_database_job.tpl", "cleanup.yaml"):
            permesi, genesis = ((ROOT / "charts" / service / "templates" / name).read_text()
                                for service in ("permesi", "genesis"))
            with self.subTest(template=name):
                self.assertEqual(permesi.replace("permesi", "genesis"), genesis.replace("permesi", "genesis"))

    def test_approle_example_isolates_the_issuer_in_the_umbrella(self):
        """Render both services through permesi-stack and check who can reach each credential."""
        with tempfile.TemporaryDirectory() as directory:
            charts = Path(directory) / "charts"
            shutil.copytree(ROOT / "charts", charts, ignore=shutil.ignore_patterns("Chart.lock", "*.tgz"))
            stack = charts / "permesi-stack"
            # Only the component charts matter here, so skip building the quickstart dependency.
            metadata = yaml.safe_load((stack / "Chart.yaml").read_text())
            metadata["dependencies"] = [d for d in metadata["dependencies"] if d["name"] in ("permesi", "genesis")]
            (stack / "Chart.yaml").write_text(yaml.safe_dump(metadata))
            shutil.rmtree(stack / "templates")
            (stack / "charts").mkdir(exist_ok=True)
            for service in ("permesi", "genesis"):
                shutil.copytree(charts / service, stack / "charts" / service)
            result = subprocess.run(
                ["helm", "template", "permesi", str(stack), "-n", "permesi", "-f", str(PROFILE),
                 "-f", str(APPROLE), "--kube-version", "1.32.2"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("serviceAccountToken:", result.stdout)
        self.assertNotIn('method "kubernetes"', result.stdout)
        objects = [obj for obj in yaml.safe_load_all(result.stdout) if obj]
        private = {"openbao-secret-id", "openbao-issuer", "openbao-issuer-role-id", "openbao-agent-role-id"}
        for service in ("permesi", "genesis"):
            with self.subTest(service=service):
                pod = next(o for o in objects if o["kind"] == "Deployment"
                           and o["metadata"]["labels"]["app.kubernetes.io/name"] == service)["spec"]["template"]["spec"]
                self.assertIs(pod["automountServiceAccountToken"], False)
                mounts = {c["name"]: {m["name"]: m for m in c["volumeMounts"]}
                          for c in pod["initContainers"] + pod["containers"]}
                self.assertEqual(private & mounts[service].keys(), set())
                self.assertEqual(private & mounts["openbao-agent"].keys(),
                                 {"openbao-secret-id", "openbao-agent-role-id"})
                self.assertIs(mounts["openbao-agent"]["openbao-secret-id"]["readOnly"], True)
                self.assertEqual(private & mounts["openbao-secret-id"].keys(),
                                 {"openbao-secret-id", "openbao-issuer"})
                self.assertIs(mounts["openbao-secret-id"]["openbao-issuer"]["readOnly"], True)
                self.assertEqual(private & mounts["openbao-issuer-agent"].keys(),
                                 {"openbao-issuer", "openbao-issuer-role-id"})
                data = next(o for o in objects if o["kind"] == "ConfigMap"
                            and o["metadata"]["name"].endswith("openbao-agent")
                            and o["metadata"]["labels"]["app.kubernetes.io/name"] == service)["data"]
                helper = data["openbao-agent-secret-id-issuer.py"].encode()
                self.assertEqual(hashlib.sha256(helper).hexdigest(), DELIVERY_HELPER_SHA256)
                self.assertIn(f"auth/approle/role/{service}-agent/secret-id", data["agent.hcl"])


if __name__ == "__main__":
    unittest.main()
