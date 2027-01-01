#!/usr/bin/env python3
"""Qualify both Agent login methods with real services on a disposable kind cluster.

`just test-k8s` creates the cluster and runs these scenarios; see scripts/ci/test-k8s.py.

The quickstart OpenBao has no TLS, which the delivery helper refuses. This driver
therefore creates its own PostgreSQL and TLS OpenBao, applies the application's
OpenTofu module unchanged, and installs both service charts with two replicas.

Scenarios are independent and may run at the same time in separate namespaces:
  kubernetes  default login with the module's roles and custom hostnames: first start,
              Agent restart, pod replacement and refused logins
  renewal     Agents renew past the expiry of a 10-minute login token (13 minutes)
  restarts  first start, container restarts and pod replacement, production TTLs
  relogin   re-login at the token cap and certificate renewal
  outage    delivery stops until Agents need a login, then returns
  cap       the issuer token reaches its cap; installs through permesi-stack
  instances two instances with their own hostnames on one PostgreSQL and one OpenBao: sign in
            to both, and neither reaches the data, keys or secrets of the other
  upgrade   the chart's Job upgrades a used database of the previous release: it waits for a
            connected session, fails once, succeeds, and changes nothing when it runs again
  cleanup   the CronJobs of two instances clean up a PostgreSQL without pg_cron, over verified TLS;
            their logins open nothing else, and a run that cannot work is a failed Job
The first two, upgrade, cleanup and the first instance use Kubernetes auth and one temporary ClusterRoleBinding, the others AppRole.
All but kubernetes and restarts shorten TTLs on their own OpenBao only.

Needs kubectl, helm, bao, tofu, openssl and podman or docker on the kind host. Only
this invocation's namespace and ClusterRoleBinding are removed. Credentials are never printed.
"""
import argparse
import base64
import copy
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts/ci"))
from release_fixture import write_upgrade_sql

SERVICES = ("permesi", "genesis")
HOSTS = {"permesi": "auth.permesi.localhost", "genesis": "genesis.permesi.localhost"}
APPLICATION = "https://github.com/permesi/permesi.git"
SPENT = "error looking up wrapped secret ID"
START = time.monotonic()
FAILED = []


def run(command, check=True, **kwargs):
    result = subprocess.run([str(part) for part in command], capture_output=True, text=True, **kwargs)
    if check and result.returncode:
        raise RuntimeError(f"{Path(str(command[0])).name} {command[1]} failed (exit {result.returncode}); output withheld")
    return result if not check else result.stdout.strip()


def report(kind, message):
    print(f"[{time.monotonic() - START:4.0f}s] {kind}: {message}", flush=True)


def check(ok, message):
    report("PASS" if ok else "FAIL", message)
    if not ok:
        FAILED.append(message)


def wait(probe, seconds, message):
    """Record a check that must become true in time, and return its value."""
    deadline = time.monotonic() + seconds
    while True:
        value = probe()
        if value or time.monotonic() > deadline:
            check(bool(value), message)
            return value
        time.sleep(1)


class Stack:
    def __init__(self, args, work):
        self.args, self.work = args, work
        self.k = ["kubectl", "--context", args.context, "-n", args.namespace]
        self.root_token = secrets.token_hex(16)
        self.forwards = []
        self.instance = ""
        # The services whose Agent logs in with Kubernetes auth; the others use AppRole.
        self.kubernetes = SERVICES if args.scenario in ("kubernetes", "renewal", "instances", "upgrade", "cleanup") else ()
        self.replicas = 2
        self.reviewer = args.namespace + "-reviewer"
        self.hosts = {service: [host] for service, host in HOSTS.items()}
        self.names = {"issuer": "https://genesis.permesi.localhost", "oidc": "https://auth.permesi.localhost",
                      "web": "https://permesi.localhost"}
        if self.kubernetes:
            self.hosts = {"permesi": ["auth.permesi.example.com", f"permesi.{args.namespace}.svc.cluster.local"],
                          "genesis": ["genesis.permesi.example.com", f"genesis.{args.namespace}.svc.cluster.local"]}

    def rename(self, instance, domain):
        """Give the stack the names of one instance; an empty name is the first one."""
        self.instance = instance
        self.hosts = {"permesi": ["auth." + domain], "genesis": ["genesis." + domain]}
        self.names = {"issuer": "https://genesis." + domain, "oidc": "https://auth." + domain, "web": "https://" + domain}

    def further(self, instance, domain):
        """A second instance on the same PostgreSQL and OpenBao, with its own names and passwords."""
        other = copy.copy(self)
        other.rename(instance, domain)
        other.owners = {service: secrets.token_hex(16) for service in SERVICES}
        return other

    def object(self, name):
        return f"{self.instance}-{name}" if self.instance else name

    def releases(self, service):
        """The Helm releases whose pods are this instance's; one scenario installs both as "permesi"."""
        return (self.object(service),) if self.instance else (service, "permesi")

    def database(self, service):
        return f"{self.instance}_{service}" if self.instance else service

    def kube(self, *arguments, **kwargs):
        return run([*self.k, *arguments], **kwargs)

    def get(self, *arguments):
        return json.loads(self.kube("get", *arguments, "-o", "json"))

    def bao(self, *arguments, token=None, check=True, **kwargs):
        return run(["bao", *arguments], check=check, env=self.environment(token or self.root_token), **kwargs)

    def environment(self, token):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("BAO_", "VAULT_", "TF_"))}
        clean["HOME"] = str(self.work)  # no operator token file
        for prefix in ("BAO", "VAULT"):
            clean.update({f"{prefix}_ADDR": self.address, f"{prefix}_TOKEN": token,
                          f"{prefix}_CACERT": str(self.work / "ca.pem")})
        if self.instance:
            clean["BAO_NAMESPACE"] = self.instance
        return clean

    def apply(self, *objects):
        # A client-side apply would copy the SQL into an annotation, which may hold only 256 KiB.
        self.kube("apply", "--server-side", "--force-conflicts", "-f", "-",
                  input=json.dumps({"apiVersion": "v1", "kind": "List", "items": list(objects)}))

    # --- fixture ---------------------------------------------------------------

    def certificates(self):
        ca, key = self.work / "ca.pem", self.work / "ca.key"
        run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-days", "2", "-subj", "/CN=fixture", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
             "-keyout", key, "-out", ca])
        run(["openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-subj",
             "/CN=openbao", "-keyout", self.work / "tls.key", "-out", self.work / "tls.csr"])
        extensions = self.work / "ext"
        extensions.write_text("subjectAltName=DNS:openbao,DNS:postgres,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n"
                              "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
        run(["openssl", "x509", "-req", "-in", self.work / "tls.csr", "-CA", ca, "-CAkey", key, "-CAcreateserial",
             "-days", "2", "-extfile", extensions, "-out", self.work / "tls.crt"])

    def dependencies(self):
        """Start PostgreSQL and OpenBao with synthetic credentials."""
        self.certificates()
        source = self.work / "source"
        source.mkdir()
        archive = self.work / "source.tar"
        run(["git", "-C", self.args.app_source, "archive", "-o", archive, self.args.app_revision,
             "db/sql", "openbao/contrib/opentofu", "scripts/admission-authority",
             "scripts/openbao-agent-secret-id-issuer.py"])
        with tarfile.open(archive) as tar:
            tar.extractall(source, filter="data")
        self.source = source
        self.owners = {service: secrets.token_hex(16) for service in SERVICES}
        files = {path.name: path.read_text() for path in (source / "db/sql").glob("*.sql")}
        if self.args.scenario == "upgrade":
            if self.args.images:
                # An application before its release: the chart gets its SQL the way the release does it.
                charts = self.work / "application/charts"
                shutil.copytree(self.args.charts_dir, charts, ignore=shutil.ignore_patterns("Chart.lock", "*.tgz"))
                write_upgrade_sql(charts.parent, {name: content.encode() for name, content in files.items()})
                self.args.charts_dir = charts
            files = self.previous_sql()
        init = (source / "openbao/contrib/opentofu/tests/live_postgres_init.sh").read_text()
        images = {name: f"{image['repository']}@{image['digest']}" for name, image in json.loads(
            (ROOT / "scripts/quickstart/openbao-images.json").read_text()).items()}

        def meta(name):
            return {"name": name, "labels": {"app": name}}

        def service(name, port):
            return {"apiVersion": "v1", "kind": "Service", "metadata": meta(name),
                    "spec": {"selector": {"app": name}, "ports": [{"port": port}]}}

        def config(name, data):
            return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta(name), "data": data}

        def secret(name, data):
            return {"apiVersion": "v1", "kind": "Secret", "metadata": meta(name), "stringData": data}

        def pod(name, container, volumes):
            return {"apiVersion": "v1", "kind": "Pod", "metadata": meta(name), "spec": {
                # Only OpenBao, as the token reviewer, gets a service-account token.
                "automountServiceAccountToken": name == "openbao" and bool(self.kubernetes),
                "terminationGracePeriodSeconds": 1,
                "containers": [{"name": name, **container}], "volumes": volumes}}

        openbao_config = (
            'listener "tcp" {\n  address = "0.0.0.0:8200"\n  tls_cert_file = "/tls/tls.crt"\n'
            '  tls_key_file = "/tls/tls.key"\n}\n'
            'audit "file" "file" {\n  options {\n    file_path = "/tmp/audit.log"\n  }\n}\n')
        self.apply(
            config("sql", files), config("sql-init", {"00-init.sh": init}),
            config("openbao-config", {"server.hcl": openbao_config}),
            config("openbao-ca", {"ca.crt": (self.work / "ca.pem").read_text()}),
            secret("openbao-tls", {name: (self.work / name).read_text() for name in ("tls.crt", "tls.key")}),
            secret("fixture", {"root": self.root_token, "admin": secrets.token_hex(16), **self.owners}),
            service("postgres", 5432), service("openbao", 8200),
            pod("postgres", {"image": images["postgresql"], "env": [
                {"name": env, "valueFrom": {"secretKeyRef": {"name": "fixture", "key": key}}} for env, key in (
                    ("POSTGRES_PASSWORD", "admin"), ("PERMESI_DB_OWNER_PASSWORD", "permesi"),
                    ("GENESIS_DB_OWNER_PASSWORD", "genesis"))] + [
                {"name": "PGDATA", "value": "/tmp/data"}],
                "readinessProbe": {"periodSeconds": 1, "exec": {"command": [
                    "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "permesi", "-c", "select 1"]}},
                "volumeMounts": [{"name": "sql", "mountPath": "/db/sql"},
                                 {"name": "init", "mountPath": "/docker-entrypoint-initdb.d"}]},
                [{"name": "sql", "configMap": {"name": "sql"}}, {"name": "init", "configMap": {"name": "sql-init"}}]),
            pod("openbao", {"image": images["openbao"], "env": [{"name": "BAO_DEV_ROOT_TOKEN_ID", "valueFrom": {
                "secretKeyRef": {"name": "fixture", "key": "root"}}}],
                # Development mode prints the root token, so its output is discarded.
                "command": ["sh", "-c", "exec bao server -dev -dev-no-store-token -dev-listen-address=127.0.0.1:8300"
                            " -config=/config/server.hcl >/dev/null 2>&1"],
                "readinessProbe": {"periodSeconds": 1, "tcpSocket": {"port": 8200}},
                "volumeMounts": [{"name": "config", "mountPath": "/config"}, {"name": "tls", "mountPath": "/tls"}]},
                [{"name": "config", "configMap": {"name": "openbao-config"}},
                 {"name": "tls", "secret": {"secretName": "openbao-tls"}}]))
        if self.args.scenario == "cleanup":
            self.database_tls()
        self.kube("wait", "--for=condition=Ready", "pod/postgres", "pod/openbao", "--timeout=240s")
        # Readiness reaches the Service after a short delay.
        self.kube("exec", "openbao", "--", "sh", "-c",
                  "for i in $(seq 60); do nc -z -w 1 postgres 5432 && exit 0; sleep 1; done; exit 1")
        self.address = f"https://127.0.0.1:{self.forward('pod/openbao', 8200)}"
        for _ in range(60):
            if self.bao("status", check=False).returncode == 0:
                return
            time.sleep(.5)
        raise RuntimeError("OpenBao did not become reachable")

    def database_tls(self):
        """Give PostgreSQL the test certificate. Its server refuses a key that others can read."""
        self.kube("wait", "--for=condition=Ready", "pod/postgres", "--timeout=240s")
        for name in ("tls.crt", "tls.key"):
            self.kube("exec", "-i", "postgres", "--", "sh", "-c",
                      'umask 077; cat >"/tmp/data/$1"; chown postgres "/tmp/data/$1"', "sh", name,
                      input=(self.work / name).read_text())
        self.psql("postgres", "-c", "ALTER SYSTEM SET ssl_cert_file = 'tls.crt'", "-c", "ALTER SYSTEM SET ssl_key_file = 'tls.key'",
                  "-c", "ALTER SYSTEM SET ssl = on", "-c", "SELECT pg_reload_conf()")

    def previous_sql(self):
        """Read the SQL of the last release with an older schema, from the list of the application's own upgrade tests."""
        git = ["git", "-C", self.args.app_source]
        def show(path):
            return run([*git, "show", f"{self.args.app_revision}:{path}"])
        target = int(re.search(r"permesi_target\D+(\d+)", show("db/sql/preflight.sql"))[1])
        releases = re.findall(r"^([0-9.]+) (\d+)$", show("services/permesi/tests/integration_server/upgrade/releases.txt"), re.M)
        release = [name for name, revision in releases if int(revision) < target][-1]
        run([*git, "fetch", "--quiet", "--depth", "1", "--", APPLICATION, f"refs/tags/{release}"])
        commit = run([*git, "rev-parse", "FETCH_HEAD^{commit}"])
        names = run([*git, "ls-tree", "--name-only", commit, "db/sql/"]).split()
        return {Path(name).name: run([*git, "show", f"{commit}:{name}"]) + "\n" for name in names if name.endswith(".sql")}

    def forward(self, target, port):
        """Forward a free local port; kubectl picks it, so scenarios that run together cannot collide."""
        log = self.work / f"port-forward-{len(self.forwards)}.log"
        with log.open("w") as output:
            process = subprocess.Popen([*self.k, "port-forward", target, f":{port}"],
                                       stdout=output, stderr=subprocess.DEVNULL)
        self.forwards.append(process)
        for _ in range(60):
            local = re.search(r"127\.0\.0\.1:(\d+)", log.read_text())
            if local:
                return int(local[1])
            if process.poll() is not None:
                break
            time.sleep(.5)
        raise RuntimeError(f"no port-forward to {target}")

    def bootstrap_databases(self):
        """Create the databases of a further instance the way its guide does."""
        script = ('IFS= read -r PERMESI_DB_OWNER_PASSWORD; IFS= read -r GENESIS_DB_OWNER_PASSWORD\n'
                  'export PERMESI_DB_OWNER_PASSWORD GENESIS_DB_OWNER_PASSWORD\n'
                  'umask 077; PGPASSFILE=$(mktemp); export PGPASSFILE; trap \'rm -f "$PGPASSFILE"\' EXIT\n'
                  'printf "*:*:*:postgres:%s\\n*:*:*:openbao_$1_permesi:%s\\n*:*:*:openbao_$1_genesis:%s\\n"'
                  ' "$POSTGRES_PASSWORD" "$PERMESI_DB_OWNER_PASSWORD" "$GENESIS_DB_OWNER_PASSWORD" >"$PGPASSFILE"\n'
                  'psql -X -w -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -v instance="$1" -f /db/sql/00_init.sql')
        self.kube("exec", "-i", "postgres", "--", "sh", "-c", script, "sh", self.instance,
                  input="".join(self.owners[service] + "\n" for service in SERVICES))

    def psql(self, database, *arguments, **kwargs):
        return self.kube("exec", "-i", "postgres", "--", "psql", "-X", "-U", "postgres", "-d", database,
                         "-v", "ON_ERROR_STOP=1", "-tA", *arguments, **kwargs)

    def provision(self):
        """Apply the released module, then the records that operators create."""
        if self.instance:
            root = {key: value for key, value in self.environment(self.root_token).items() if key != "BAO_NAMESPACE"}
            run(["bao", "namespace", "create", self.instance], env=root)
        else:
            self.bao("secrets", "disable", "secret/")
        self.bao("secrets", "enable", "-path=transit/opentofu", "transit")
        self.bao("write", "-f", "transit/opentofu/keys/permesi-state")
        module = self.source / "openbao/contrib/opentofu"
        env = self.environment(self.root_token)
        env.update({"TF_VAR_database_host": "postgres", "TF_VAR_database_sslmode": "disable"})
        env.update({f"TF_VAR_{name}_database_password": password for name, password in self.owners.items()})
        if self.kubernetes:
            self.enable_kubernetes_auth()  # the module adds its roles to an existing mount
            for service in self.kubernetes:
                env[f"TF_VAR_{service}_kubernetes_agent"] = json.dumps(
                    {"namespace": self.args.namespace, "service_account": self.object(service)})
            for service in SERVICES:
                env[f"TF_VAR_{service}_dns_sans"] = json.dumps(self.hosts[service])
        if self.args.scenario == "upgrade":
            env["TF_VAR_permesi_kubernetes_upgrade"] = json.dumps(
                {"namespace": self.args.namespace, "service_account": "permesi-upgrade"})
        if self.args.scenario == "cleanup":
            for service in SERVICES:
                env[f"TF_VAR_{service}_kubernetes_cleanup"] = json.dumps(
                    {"namespace": self.args.namespace, "service_account": self.object(service) + "-cleanup"})
        providers = Path(self.args.app_source) / "openbao/contrib/opentofu/.terraform/providers"
        plugins = [f"-plugin-dir={providers.resolve()}"] if providers.is_dir() else []
        if self.instance:
            env["TF_VAR_instance"] = self.instance
            # Before init, which would read the state of the first instance with the wrong key.
            run(["tofu", "workspace", "new", self.instance], cwd=module, env=env)
        run(["tofu", "init", "-input=false", "-lockfile=readonly", *plugins], cwd=module, env=env)
        run(["tofu", "apply", "-auto-approve", "-input=false"], cwd=module, env=env)
        key = run(["openssl", "rand", "-base64", "32"])
        self.bao("kv", "put", "-mount=secret/permesi", "email-outbox", "-",
                 input=json.dumps({"active_kid": "test", "keys": {"test": key}}))
        run([self.source / "scripts/admission-authority", "initialize", "1"], env=env)
        for service in SERVICES:
            role = f"{service}-agent"
            ids = {name: self.bao("read", "-field=role_id", f"auth/approle/role/{path}/role-id")
                   for name, path in (("agent", role), ("issuer", role + "-secret-id-issuer"))}
            self.apply({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": self.object(f"{service}-openbao-role-ids")},
                        "stringData": ids})
        policies = [f"-policy={service}-agent-secret-id-issuer-bootstrap" for service in SERVICES]
        self.operator = self.bao("token", "create", "-orphan", "-no-default-policy", "-ttl=2h", "-field=token", *policies)

    def enable_kubernetes_auth(self):
        """Create the mount and reviewer from the installation guide, section 3.1."""
        if not self.instance:
            self.kube("create", "clusterrolebinding", self.reviewer, "--clusterrole=system:auth-delegator",
                      f"--serviceaccount={self.args.namespace}:default")
        self.bao("auth", "enable", "kubernetes")
        self.bao("write", "auth/kubernetes/config", "kubernetes_host=https://kubernetes.default.svc:443")

    def kubernetes_login(self, role, account, audience="openbao"):
        """Try one login with a new ServiceAccount token and say how OpenBao answered."""
        token = self.kube("create", "token", account, f"--audience={audience}", "--duration=10m")
        login = self.bao("write", "-format=json", "auth/kubernetes/login", "-", check=False,
                         input=json.dumps({"role": role, "jwt": token}))
        if login.returncode == 0:
            return "accepted"
        return "refused" if "Code: 403" in login.stderr else "error"

    # --- charts ----------------------------------------------------------------

    def helm(self, release, chart, values):
        path = self.work / f"{release}.json"
        path.write_text(json.dumps(values))
        run(["helm", "--kube-context", self.args.context, "-n", self.args.namespace, "upgrade", "--install",
             release, chart, "-f", path])

    def install(self, ttl="24h", umbrella=False, kubernetes=None, services=SERVICES, permesi=None, every=None):
        components = {}
        for service in services:
            source = {"existingSecret": self.object(f"{service}-openbao-role-ids")}
            values = {
                "fullnameOverride": self.object(service), "replicaCount": self.replicas, "serviceAccount": {"automount": False},
                "database": {"allowUnverifiedTls": True, "dsn": {
                    "value": f"postgres://placeholder@postgres:5432/{self.database(service)}?sslmode=disable"}},
                "admission": {"issuer": self.names["issuer"], "audience": "permesi"},
                "openbao": {"namespace": self.instance, "agent": {
                    "enabled": True, "address": "https://openbao:8200", "ca": {"existingConfigMap": "openbao-ca"},
                    "auth": {"method": "approle", "approle": {
                        "roleId": {**source, "key": "agent"}, "issuer": {"roleId": {**source, "key": "issuer"}}}},
                    "pki": {"role": f"{service}-runtime", "commonName": self.hosts[service][0],
                            "dnsNames": self.hosts[service], "ttl": ttl}}}}
            if service in self.kubernetes:
                # No method: this is the chart's default login.
                values["openbao"]["agent"]["auth"] = {"role": f"{service}-agent", **(kubernetes or {}).get(service, {})}
            if service in self.args.images:
                values["image"] = self.args.images[service]
            if service == "permesi":
                values["smtp"] = {"host": "mail.example.test", "from": "signup@example.test"}
                values["auth"] = {"oidcIssuer": self.names["oidc"], "frontendBaseUrl": self.names["web"],
                                  "opaqueServerId": self.names["oidc"].removeprefix("https://")}
                values["extraEnv"] = [{"name": "PERMESI_SIGNUP_" + name, "value": value} for name, value in (
                    ("MODE", "restricted"), ("ALLOWED_DOMAINS", "example.test"), ("DEVELOPMENT_DOMAINS", "example.test"))]
                values |= permesi or {}
            else:
                values["admissionSigningVersion"] = 1
            components[service] = values | (every or {}).get(service, {})
        if not umbrella:
            for service, values in components.items():
                self.helm(self.object(service), self.args.charts_dir / service, values)
            return
        # Build the dependencies in a copy, away from the checkout's lock file.
        charts = self.work / "stack"
        shutil.copytree(self.args.charts_dir, charts / "charts", ignore=shutil.ignore_patterns("Chart.lock", "*.tgz"))
        shutil.copytree(ROOT / "scripts/quickstart/chart", charts / "scripts/quickstart/chart")
        run(["helm", "dependency", "build", charts / "charts/permesi-stack"])
        self.helm("permesi", charts / "charts/permesi-stack", {**components, "web": {"enabled": False}})

    def pods(self, service):
        return [pod for pod in self.get("pods", "-l", f"app.kubernetes.io/name={service}")["items"]
                if not pod["metadata"].get("deletionTimestamp")
                and pod["metadata"]["labels"]["app.kubernetes.io/instance"] in self.releases(service)]

    def all_pods(self):
        return {pod["metadata"]["name"]: pod for service in SERVICES for pod in self.pods(service)}

    def bootstrap(self):
        return run([ROOT / "scripts/openbao-issuer-bootstrap.py", "--context", self.args.context, "--namespace",
                    self.args.namespace, "--permesi-deployment", self.object("permesi"),
                    "--genesis-deployment", self.object("genesis")],
                   check=False, env=self.environment(self.operator))

    def inside(self, pod, container, script, check=True):
        return self.kube("exec", pod, "-c", container, "--", "sh", "-c", script, check=check)

    def login(self, pod):
        """Identify the Agent's current login. The proxy hides the token's ID and accessor."""
        namespace = f" -namespace={self.instance}" if self.instance else ""
        result = self.inside(pod, "openbao-agent", f"bao token lookup{namespace} -format=json"
                             " -address=unix:///var/run/secrets/openbao/agent.sock", check=False)
        return json.loads(result.stdout)["data"]["issue_time"] if result.returncode == 0 else ""

    def login_token_life(self, pod):
        """Return how many seconds Kubernetes issued the Agent's login token for."""
        mounts = next(c for c in pod["spec"]["initContainers"] if c["name"] == "openbao-agent")["volumeMounts"]
        path = next(m["mountPath"] for m in mounts if m["name"] == "openbao-agent-token")
        payload = self.inside(pod["metadata"]["name"], "openbao-agent", f"cat {path}/token").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims["exp"] - claims["iat"]

    def logins(self):
        names = list(self.all_pods())
        with ThreadPoolExecutor() as pool:
            return dict(zip(names, pool.map(self.login, names)))

    def waiting(self):
        """Name the pods whose issuer Agent waits for a bootstrap wrapper."""
        names = [name for name, pod in self.all_pods().items()
                 if "running" in status(pod, "openbao-issuer-agent").get("state", {})]
        ask = lambda name: self.inside(name, "openbao-issuer-agent",
                                       "sh /openbao/config/receive-bootstrap.sh status", check=False).stdout.strip()
        with ThreadPoolExecutor() as pool:
            return {name for name, answer in zip(names, pool.map(ask, names)) if answer == "waiting"}

    def certificates_served(self, *fields):
        """Read each pod's leaf certificate from the bundle that the Agent wrote."""
        out = {}
        for name, pod in self.all_pods().items():
            service = pod["metadata"]["labels"]["app.kubernetes.io/name"]
            bundle = self.inside(name, "openbao-agent", f"sed -n '/BEGIN CERT/,/END CERT/p;/END CERT/q'"
                                 f" /var/run/{service}/tls/bundle.pem", check=False).stdout
            if "BEGIN CERT" in bundle:
                out[name] = run(["openssl", "x509", "-noout", *(fields or ["-serial"])], input=bundle)
        return out

    def kill(self, pod, container):
        """Stop one container through the node runtime; the service images have no shell."""
        run([self.args.node_runtime, "exec", pod["spec"]["nodeName"], "crictl", "stop", "--timeout", "10",
             status(pod, container)["containerID"].split("//")[1]])

    def audit(self):
        lines = self.kube("exec", "openbao", "--", "cat", "/tmp/audit.log").splitlines()
        return [json.loads(line) for line in lines]

    def database_users(self, service):
        query = f"select r.rolname from pg_roles r join pg_auth_members m on m.member=r.oid where m.roleid='{service}_runtime'::regrole and r.rolcanlogin and r.rolname like 'v-%'"
        return set(self.kube("exec", "postgres", "--", "psql", "-U", "postgres", "-tAc", query).split())


def status(pod, container):
    group = pod.get("status", {})
    return next((item for item in group.get("containerStatuses", []) + group.get("initContainerStatuses", [])
                 if item["name"] == container), {})


def restarts(pod, container):
    return status(pod, container).get("restartCount", 0)


def ready(pod):
    return any(c["type"] == "Ready" and c["status"] == "True" for c in pod.get("status", {}).get("conditions", []))


def application(pod):
    return pod["spec"]["containers"][0]["name"]


def all_ready(stack, count=4):
    current = stack.all_pods().values()
    return len(current) == count and all(map(ready, current))


def first_start(stack, ttl="24h", umbrella=False):
    stack.install(ttl, umbrella)
    wait(lambda: len(stack.waiting()) == 4, 240, "four pods run their issuer Agent and wait for a bootstrap wrapper")
    time.sleep(4)
    check(all(not status(pod, name).get("started") and "running" not in status(pod, name).get("state", {})
              for pod in stack.all_pods().values() for name in ("openbao-secret-id", "openbao-agent", application(pod))),
          "delivery, workload Agent and application do not start before bootstrap")
    check(stack.bootstrap().returncode == 0, "the bootstrap script serves all four pods with a bootstrap-only token")
    wait(lambda: all_ready(stack), 180, "both services become Ready with two replicas each")


def scenario_kubernetes(stack):
    stack.install()
    wait(lambda: all_ready(stack), 180, "both services become Ready with Kubernetes login and no bootstrap")
    pods = stack.all_pods()
    check(all([c["name"] for c in pod["spec"]["initContainers"]] == ["openbao-agent"] and
              not any(v["name"] in ("openbao-secret-id", "openbao-issuer", "openbao-issuer-scratch",
                                    "openbao-issuer-role-id", "openbao-agent-role-id") for v in pod["spec"]["volumes"])
              for pod in pods.values()), "Kubernetes mode runs no AppRole container and mounts no AppRole volume")
    served = {name: sorted(re.findall(r"DNS:([^,\s]+)", text))
              for name, text in stack.certificates_served("-ext", "subjectAltName").items()}
    check(served == {name: sorted(stack.hosts[pod["metadata"]["labels"]["app.kubernetes.io/name"]])
                     for name, pod in pods.items()}, "every certificate carries exactly its service's custom hostnames")
    # OpenBao checks the login token at every renewal, and Kubernetes replaces it only after 80% of
    # its life. The last fifth covers two terms of an OpenBao token, as the install guide asks for;
    # after that the Agent logs in again, and nothing restarts.
    for service in SERVICES:
        term = int(stack.bao("read", "-field=token_ttl", f"auth/kubernetes/role/{service}-agent"))
        check(term >= 3600 and all(stack.login_token_life(pod) / 5 >= 2 * term for pod in stack.pods(service)),
              f"the module's token_ttl for {service} is an hour or more, and the last fifth of the login token's life covers two")
    victims = [stack.pods(service)[0] for service in SERVICES]
    names, logins = [pod["metadata"]["name"] for pod in victims], stack.logins()
    for pod in victims:
        stack.kill(pod, "openbao-agent")
    wait(lambda: all(stack.login(n) not in ("", logins[n]) for n in names) and all_ready(stack), 90,
         "a restarted Agent logs in again with its projected token")
    stack.kube("delete", "pod", *names, "--wait=false")
    wait(lambda: all_ready(stack) and not set(names) & set(stack.all_pods()), 120, "replacement pods become Ready")
    paths = [e["request"]["path"] for e in stack.audit() if e["type"] == "response" and not e.get("error")]
    check(paths.count("auth/kubernetes/login") >= 8 and "auth/approle/login" not in paths,
          "every Agent login used Kubernetes auth")
    for service, other in (SERVICES, SERVICES[::-1]):
        role = f"{service}-agent"
        # Without an accepted login, a broken reviewer would pass every refusal below.
        check(stack.kubernetes_login(role, service) == "accepted", f"{role} accepts its own ServiceAccount")
        check(stack.kubernetes_login(role, other) == "refused", f"{role} refuses the {other} ServiceAccount")
        check(stack.kubernetes_login(role, "default") == "refused", f"{role} refuses another ServiceAccount")
        check(stack.kubernetes_login(role, service, "other") == "refused", f"{role} refuses another audience")


def scenario_renewal(stack):
    """Permesi gets the shortest login token Kubernetes issues, Genesis the chart's default."""
    for service in SERVICES:
        stack.bao("write", f"auth/kubernetes/role/{service}-agent", "token_ttl=60s", "token_max_ttl=4h")
    began = time.monotonic()
    stack.install(kubernetes={"permesi": {"tokenExpirationSeconds": 600}})
    wait(lambda: all_ready(stack), 180, "both services become Ready with 60-second OpenBao tokens")
    settled = time.monotonic()
    logins, before = stack.logins(), stack.all_pods()
    names = {service: [pod["metadata"]["name"] for pod in stack.pods(service)] for service in SERVICES}
    check(len(logins) == 4 and all(logins.values()), "recorded every Agent login")
    time.sleep(max(0, began + 570 - time.monotonic()))
    check(stack.logins() == logins, "every Agent renews while its login token is valid")
    # Token checks allow a minute of clock skew, and the last renewal adds one OpenBao TTL.
    wait(lambda: all(stack.login(n) not in ("", logins[n]) for n in names["permesi"]), settled + 840 - time.monotonic(),
         "Agents with an expired 10-minute login token have to log in again")
    refused = [e for e in stack.audit() if e["type"] == "response" and e.get("error")
               and e["request"]["path"] == "auth/token/renew-self"]
    check(bool(refused), "OpenBao refused their renewals")
    # Genesis has the same OpenBao TTL, so its login only lasts if it still renews.
    time.sleep(max(0, settled + 600 + 75 - time.monotonic()))
    now, after = stack.logins(), stack.all_pods()
    check(all(now.get(n) == logins[n] for n in names["genesis"]),
          "Agents with the default login token still renew the same login")
    check(all(n in after and restarts(after[n], "genesis") == restarts(before[n], "genesis") for n in names["genesis"]),
          "their service did not restart")
    report("INFO", "Permesi restarts after the new logins: "
           + str(sum(restarts(after[n], "permesi") - restarts(before[n], "permesi") for n in names["permesi"] if n in after)))


def scenario_restarts(stack):
    first_start(stack)
    pods = stack.all_pods()
    check(all(not any("projected" in volume for volume in pod["spec"]["volumes"]) for pod in pods.values()),
          "no pod has a projected service-account token")
    check("kubernetes/" not in json.loads(stack.bao("auth", "list", "-format=json")),
          "OpenBao has no Kubernetes auth mount")
    again = stack.bootstrap()
    check(again.returncode == 0 and not again.stdout, "a repeated bootstrap run changes nothing")
    victims = [stack.pods(service)[0] for service in SERVICES]
    names = [pod["metadata"]["name"] for pod in victims]
    refused = stack.kube("exec", "-i", names[0], "-c", "openbao-issuer-agent", "--", "sh",
                         "/openbao/config/receive-bootstrap.sh", "another-uid", input="x", check=False)
    check(refused.returncode == 3, "a pod refuses a wrapper meant for another pod UID")

    def restarted(container, before, count=1):
        now = stack.all_pods()
        return all(restarts(now[name], container) >= restarts(before[name], container) + count for name in names)

    before, logins = stack.all_pods(), stack.logins()
    for pod in victims:
        stack.kill(pod, application(pod))
    wait(lambda: all(restarts(stack.all_pods()[n], application(before[n])) > restarts(before[n], application(before[n]))
                     for n in names) and all_ready(stack), 120, "application-only restart recovers without a bootstrap")
    check(stack.logins() == logins, "application-only restart keeps every Agent token")

    before = stack.all_pods()
    for pod in victims:
        stack.kill(pod, "openbao-agent")
    wait(lambda: restarted("openbao-agent", before) and all(stack.login(n) not in ("", logins[n]) for n in names),
         90, "Agent-only restart logs in with a new wrapped SecretID and no bootstrap")
    now = stack.all_pods()
    check(all(restarts(now[n], application(now[n])) == restarts(before[n], application(now[n])) for n in names),
          "Agent-only restart does not restart the application")

    before, logins = stack.all_pods(), stack.logins()
    for pod in victims:
        stack.kill(pod, "openbao-issuer-agent")
    wait(lambda: restarted("openbao-issuer-agent", before), 60, "a stopped issuer Agent restarts")
    wait(lambda: stack.waiting() == set(names), 20, "a restarted issuer Agent waits for a new bootstrap wrapper")
    wait(lambda: all_ready(stack), 10, "pods stay Ready while their issuer Agent waits")
    check(stack.logins() == logins, "workload Agents keep their tokens while the issuer waits")
    check(stack.bootstrap().returncode == 0, "bootstrap serves the restarted issuer Agents")
    check(not stack.waiting() and all_ready(stack), "restarted issuer Agents accept their wrappers")

    stack.kube("delete", "pod", *names, "--wait=false")
    wait(lambda: len(stack.waiting() - set(names)) == 2, 120,
         "replacement pods wait for their own bootstrap wrapper")
    survivors = [p for n, p in stack.all_pods().items() if n in before]
    check(len(survivors) == 2 and all(map(ready, survivors)), "the other replica stays Ready during replacement")
    check(stack.bootstrap().returncode == 0, "bootstrap serves the replacement pods")
    wait(lambda: all_ready(stack), 120, "replaced pods become Ready")
    audit(stack)


def shorten_agent_cap(stack):
    """Cap Agent logins at 40 seconds. Database leases stay at one hour, so a lease
    that ends early was ended by its token."""
    for service in SERVICES:
        stack.bao("write", f"auth/approle/role/{service}-agent", "token_ttl=20s", "token_max_ttl=40s")


def scenario_relogin(stack):
    shorten_agent_cap(stack)
    first_start(stack, ttl="100s")
    logins, leaves = stack.logins(), stack.certificates_served()
    users = {service: stack.database_users(service) for service in SERVICES}
    began, before = time.monotonic(), stack.all_pods()
    check(all(users.values()) and len(leaves) == 4, "recorded database users and served certificates")
    wait(lambda: all(now and now != logins[name] for name, now in stack.logins().items()), 90,
         "all four Agents log in again at the token cap")
    after = stack.all_pods()
    check(all(restarts(after[n], "openbao-agent") == restarts(before[n], "openbao-agent") for n in before),
          "re-login happens inside the running Agent")
    # permesi#59 is observed, not judged.
    while time.monotonic() - began < 60:
        time.sleep(1)
    gone = {service: len(users[service] - stack.database_users(service)) for service in SERVICES}
    leases = {s: json.loads(stack.bao("list", "-format=json", f"sys/leases/lookup/database/creds/{s}", check=False).stdout or "[]")
              for s in SERVICES}
    now = stack.all_pods()
    report("INFO", "permesi#59: after the re-login, database users revoked "
           + ", ".join(f"{s} {gone[s]} of {len(users[s])}" for s in SERVICES)
           + "; application restarts " + ", ".join(f"{s} {sum(restarts(p, s) for p in now.values())}" for s in SERVICES)
           + "; leases now " + ", ".join(f"{s} {len(leases[s])}" for s in SERVICES))
    markers = ("database_healthcheck_failed", "openbao_db_lease_renewal_failed", "openbao_token_renewal_failed",
               "openbao_db_lease_max_ttl_reached", "openbao_token_max_ttl_reached")
    for name, pod in now.items():
        logs = stack.kube("logs", name, "-c", application(pod), "--previous", "--tail=300", check=False)
        state = status(pod, application(pod)).get("lastState", {}).get("terminated", {})
        report("INFO", f"permesi#59: {application(pod)} previous exit {state.get('exitCode', 'none')}, reason "
               + (", ".join(m for m in markers if m in logs.stdout) or "none logged"))
    wait(lambda: all(leaf != leaves.get(name) for name, leaf in stack.certificates_served().items())
         and time.monotonic() - began > 45, 100, "every certificate is renewed after a re-login")


def failed_logins(stack):
    return sum(1 for entry in stack.audit()
               if entry["request"]["path"] == "auth/approle/login" and entry.get("error"))


def scenario_outage(stack):
    shorten_agent_cap(stack)
    first_start(stack)
    refused = failed_logins(stack)
    # Revoke the issuer tokens and restart their Agents without a bootstrap. The
    # workload Agents can still use the last wrapper, then must stop before login.
    for accessor in json.loads(stack.bao("list", "-format=json", "auth/token/accessors")):
        lookup = stack.bao("token", "lookup", "-format=json", "-accessor", accessor, check=False)
        if lookup.returncode == 0 and any(p.endswith("-secret-id-issuer") for p in json.loads(lookup.stdout)["data"]["policies"]):
            stack.bao("token", "revoke", "-accessor", accessor)
    for pod in stack.all_pods().values():
        stack.kill(pod, "openbao-issuer-agent")
    wait(lambda: len(stack.waiting()) == 4, 60, "every issuer Agent asks for a bootstrap")
    before = stack.all_pods()
    outage = lambda s: sum(restarts(p, "openbao-agent") - restarts(before.get(n, {}), "openbao-agent")
                           for n, p in stack.all_pods().items() if application(p) == s)
    # Five failed logins would lock a role, so wait for at least six failed Agent starts.
    wait(lambda: all(outage(s) >= 6 for s in SERVICES), 240, "without delivery, Agents exit at least six times per service")
    current = stack.all_pods()
    # The current container may have just started, so read the previous one as well.
    logs = {n: "".join(stack.kube("logs", n, "-c", "openbao-agent", *previous, check=False).stdout
                       for previous in ([], ["--previous"])) for n in current}
    check(all(SPENT in text for text in logs.values()), "every Agent log names the spent wrapper")
    check(not all_ready(stack), "the outage is visible as pods that are not Ready")
    check(all(restarts(p, name) == restarts(before.get(n, {}), name) for n, p in current.items()
              for name in ("openbao-secret-id", "openbao-issuer-agent")),
          "the delivery sidecars keep running while OpenBao refuses them")
    check(failed_logins(stack) == refused, "the outage caused no failed AppRole login")
    for service in SERVICES:
        role = f"auth/approle/role/{service}-agent"
        secret = stack.bao("write", "-f", "-field=secret_id", role + "/secret-id")
        role_id = stack.bao("read", "-field=role_id", role + "/role-id")
        login = stack.bao("write", "-format=json", "auth/approle/login", "-", check=False,
                          input=json.dumps({"role_id": role_id, "secret_id": secret}))
        check(login.returncode == 0, f"the {service} role is not locked after the outage")

    for service in SERVICES:
        stack.bao("write", f"auth/approle/role/{service}-agent", "token_ttl=1h", "token_max_ttl=4h")
    check(stack.bootstrap().returncode == 0, "bootstrap serves every issuer Agent")
    wait(lambda: all_ready(stack), 400, "both services recover after delivery returns")
    audit(stack)


def scenario_cap(stack):
    for service in SERVICES:
        # In place of 24 hours.
        stack.bao("write", f"auth/approle/role/{service}-agent-secret-id-issuer",
                  "token_explicit_max_ttl=60s", "token_period=20s")
    first_start(stack, umbrella=True)
    logins, before = stack.logins(), stack.all_pods()
    wait(lambda: len(stack.waiting()) == 4, 120, "at its cap, every issuer Agent stops and waits again")
    time.sleep(5)
    check(all_ready(stack), "pods stay Ready past the issuer cap")
    check(stack.bootstrap().returncode == 0 and not stack.waiting(), "bootstrap renews the issuers after the cap")
    after = stack.all_pods()
    check(stack.logins() == logins and all(restarts(after[n], c["name"]) == restarts(before[n], c["name"])
          for n in before for c in after[n]["spec"]["initContainers"] + after[n]["spec"]["containers"]),
          "the issuer cap restarts no container and changes no Agent login")
    audit(stack)


class Site:
    """The public side of one instance, reached with its own hostnames and its own CA."""

    def __init__(self, stack):
        self.stack = stack
        authority = stack.work / f"{stack.object('site')}-ca.pem"
        authority.write_text(stack.bao("read", "-field=certificate", "pki-root/cert/ca"))
        self.ports = {service: stack.forward(f"deploy/{stack.object(service)}", 8080) for service in SERVICES}
        self.tls = ssl.create_default_context(cafile=authority)
        self.client = {**os.environ, "QS_API_HOST": stack.hosts["permesi"][0], "QS_API_PORT": str(self.ports["permesi"]),
                       "QS_GENESIS_HOST": stack.hosts["genesis"][0], "QS_GENESIS_PORT": str(self.ports["genesis"]),
                       "QS_ORIGIN": stack.names["web"]}
        self.authority = authority

    def request(self, service, method, path, data=None, headers=None):
        host = self.stack.hosts[service][0]
        with socket.create_connection(("127.0.0.1", self.ports[service]), timeout=10) as raw, \
                self.tls.wrap_socket(raw, server_hostname=host) as stream:
            connection = http.client.HTTPConnection(host, timeout=10)
            connection.sock = stream
            connection.request(method, path, None if data is None else json.dumps(data),
                               {"Host": host, "Origin": self.stack.names["web"], "Content-Type": "application/json",
                                **(headers or {})})
            answer = connection.getresponse()
            return answer.status, answer.read().decode(), answer.headers

    def admission(self):
        status, body, _ = self.request("genesis", "GET", "/token?client_id=00000000-0000-0000-0000-000000000000&purpose=login")
        if status != 200:
            raise RuntimeError(f"Genesis answered {status}")
        return json.loads(body)["token"]

    def sign_in(self):
        """Register a new account, confirm its address in the database, sign in and return its cookie."""
        output = run([self.stack.args.admission_bin, self.authority], env=self.client)
        email = re.search(r"pending-account email=(\S+)$", output, re.MULTILINE)[1]
        self.stack.psql(self.stack.database("permesi"), "-v", "email=" + email, input=(
            "UPDATE users SET status = 'active', email_verified_at = now() WHERE email = :'email';"))
        headers = {"X-Permesi-Zero-Token": self.admission()}
        proof = subprocess.Popen([self.stack.args.admission_bin, "--login-proof", email], env=self.client, text=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            blinded = proof.stdout.readline().strip()
            status, body, _ = self.request("permesi", "POST", "/v1/auth/opaque/login/start",
                                           {"email": email, "credential_request": blinded}, headers)
            if status != 200:
                raise RuntimeError(f"login start answered {status}")
            final = proof.communicate(body + "\n", timeout=20)[0].strip()
        finally:
            proof.kill()
            proof.wait()
        status, _, answer = self.request("permesi", "POST", "/v1/auth/opaque/login/finish", {
            "email": email, "login_id": json.loads(body)["login_id"], "credential_finalization": final}, headers)
        if status != 204:
            raise RuntimeError(f"login finish answered {status}")
        return next(value.split(";")[0] for value in answer.get_all("Set-Cookie") if "permesi_session=" in value)

    def session(self, cookie):
        """Return the account that a session cookie stands for, or nothing."""
        status, body, _ = self.request("permesi", "GET", "/v1/auth/session", headers={"Cookie": cookie})
        return json.loads(body)["user_id"] if status == 200 else None


def scenario_instances(stack):
    shop = stack.further("shop", "shop.example.test")
    shop.kubernetes = ("permesi",)  # Genesis uses AppRole, so both logins run in a namespace.
    shop.bootstrap_databases()
    shop.provision()
    both = {"the first instance": stack, "the second instance": shop}
    for one in both.values():
        one.psql(one.database("genesis"), "-f", "/db/sql/seed_test_client.sql")
        one.install()
    wait(lambda: len(shop.waiting()) == 1, 240, "the issuer Agent of the second Genesis waits for a wrapper")
    check(shop.bootstrap().returncode == 0, "the bootstrap script serves it with BAO_NAMESPACE set")
    for name, one in both.items():
        wait(lambda: all_ready(one, 2), 240, f"{name} becomes Ready")
    if FAILED:
        return

    sites = {name: Site(one) for name, one in both.items()}
    cookies = {name: site.sign_in() for name, site in sites.items()}
    for (name, site), (_, other) in zip(sites.items(), reversed(sites.items())):
        check(bool(site.session(cookies[name])), f"somebody signs in to {name}")
        check(other.session(cookies[name]) is None, f"the session of {name} is worth nothing in the other")
        status, body, _ = other.request("permesi", "POST", "/v1/auth/opaque/login/start",
                                        {"email": "a@example.test", "credential_request": "AA=="},
                                        {"X-Permesi-Zero-Token": site.admission()})
        check(status == 400 and "Invalid token" in body, f"the other refuses an admission token of {name}")

    # What each Agent's token opens at its own place must stay closed at the other's.
    def ask(one, service, namespace, *command):
        pod = one.pods(service)[0]["metadata"]["name"]
        place = f"-namespace={namespace} " if namespace else ""
        return one.inside(pod, "openbao-agent", f"bao {command[0]} {place}-format=json"
                          f" -address=unix:///var/run/secrets/openbao/agent.sock {command[1]}", check=False)

    paths = {"permesi": [("read", "secret/permesi/data/admission-authority"), ("read", "secret/permesi/data/email-outbox"),
                         ("write", "transit/permesi/encrypt/identity-providers plaintext=eA=="),
                         ("write", "transit/permesi/sign/oidc-signing input=eA=="), ("read", "database/creds/permesi")],
             "genesis": [("write", "transit/genesis/sign/genesis-signing input=eA== key_version=1"), ("read", "database/creds/genesis")]}
    for name, one in both.items():
        foreign = "" if one.instance else shop.instance
        for service in SERVICES:
            own = [ask(one, service, one.instance, *command) for command in paths[service]]
            check(all(answer.returncode == 0 for answer in own), f"{service} of {name} reaches its own secrets and keys")
            refused = [ask(one, service, foreign, *command) for command in paths[service]]
            check(all(answer.returncode and "Code: 403" in answer.stderr for answer in refused),
                  f"{service} of {name} is refused every secret and key of the other")
            login = json.loads(own[-1].stdout)["data"]
            reached = {}
            for database in ("permesi", "genesis", "shop_permesi", "shop_genesis"):
                result = one.kube("exec", "-i", "postgres", "--", "sh", "-c",
                                  'IFS= read -r PGPASSWORD; export PGPASSWORD; exec psql -X -h 127.0.0.1 -U "$1" -d "$2" -c "SELECT 1"',
                                  "sh", login["username"], database, input=login["password"] + "\n", check=False)
                reached[database] = result.returncode == 0
                if result.returncode and "permission denied for database" not in result.stderr:
                    reached[database] = "error"
            check(reached == {database: database == one.database(service) for database in reached},
                  f"the database login of {service} of {name} opens only its own database")


def scenario_upgrade(stack):
    revision = lambda: int(stack.psql("permesi", "-c", "SELECT max(revision) FROM schema_revisions"))
    target = int(re.search(r"target CONSTANT INTEGER := (\d+);", (stack.source / "db/sql/upgrade_permesi.sql").read_text())[1])
    before = revision()
    check(before < target, f"the database starts with revision {before}, before {target}")
    stack.psql("permesi", "-c", "INSERT INTO users (email, opaque_registration_record, status) VALUES ('a@example.test', '\\x01', 'active')")
    stack.psql("permesi", "-f", "-", input=(stack.source / "db/sql/separate_owner.sql").read_text())

    def session(user, password, sql):
        """Keep one database session open, as `user` or as the administrator."""
        script = 'IFS= read -r PGPASSWORD; export PGPASSWORD; exec psql -X -h 127.0.0.1 -U "$1" -d permesi -c "$2"'
        process = subprocess.Popen([*stack.k, "exec", "-i", "postgres", "--", "sh", "-c", script, "sh", user, sql],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
        process.stdin.write(password + "\n")
        process.stdin.close()
        stack.forwards.append(process)

    def end(marker):
        stack.psql("permesi", "-c", "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                   f"WHERE query LIKE '%{marker}%' AND pid <> pg_backend_pid()")

    def install(**changes):
        stack.install(services=("permesi",), permesi={"schemaUpgrade": {
            "enabled": True, "database": {"host": "postgres", "sslmode": "disable"}, **changes}})
        job, = [item for item in stack.get("jobs")["items"]]
        return job["metadata"]["name"]

    def said(job):
        return stack.kube("logs", "-l", f"job-name={job}", "-c", "upgrade", "--tail=-1", check=False).stdout

    def finished(job, field):
        return stack.get("job", job)["status"].get(field, 0)

    # A replica of the old version that is still connected.
    login = json.loads(stack.bao("read", "-format=json", "database/creds/permesi"))["data"]
    session(login["username"], login["password"], "SELECT pg_sleep(600) AS old_replica")
    # Locks a table the upgrade changes. An administrator does not count as Permesi.
    session("postgres", base64.b64decode(stack.get("secret", "fixture")["data"]["admin"]).decode(),
            "BEGIN; LOCK TABLE users; SELECT pg_sleep(600) AS table_lock")
    job = install()
    wait(lambda: "still connected" in said(job), 120, "the Job waits while a Permesi is connected")
    check(revision() == before and not any(map(ready, stack.pods("permesi"))), "nothing has changed and no new pod is Ready")
    end("old_replica")
    wait(lambda: finished(job, "failed"), 120, "an attempt that cannot finish fails")
    check(revision() == before, "the failed attempt left the old schema in place")
    end("table_lock")
    wait(lambda: finished(job, "succeeded"), 180, "the next attempt upgrades the schema")
    check(revision() == target, f"the schema has revision {target}")
    check(stack.psql("permesi", "-c", "SELECT count(*) FROM users WHERE email = 'a@example.test'") == "1", "the data is still there")
    wait(lambda: len(stack.pods("permesi")) == 2 and all(map(ready, stack.pods("permesi"))), 360, "Permesi becomes Ready with two replicas")
    leftover = "SELECT count(*) FROM pg_auth_members WHERE roleid = 'permesi_schema_owner'::regrole AND member::regrole::text LIKE '%v-%'"
    # The login of the failed attempt lasts until its token expires.
    check(int(stack.psql("permesi", "-c", leftover)) <= finished(job, "failed"), "the successful Job ended its database login")

    pods = {pod["metadata"]["name"] for pod in stack.pods("permesi")}
    again = install(timeoutSeconds=600)
    wait(lambda: finished(again, "succeeded"), 120, "the Job runs again while Permesi is connected")
    check(again != job and "nothing to do" in said(again), "it finds the schema up to date")
    check(pods == {pod["metadata"]["name"] for pod in stack.pods("permesi")}, "Permesi keeps running")
    served = {address["targetRef"]["name"] for part in stack.get("endpoints", "permesi").get("subsets", [])
              for address in part.get("addresses", []) + part.get("notReadyAddresses", [])}
    check(served == pods, "the Service sends requests only to Permesi")
    for role, account, answer in (("permesi-upgrade", "permesi-upgrade", "accepted"), ("permesi-upgrade", "permesi", "refused"),
                                  ("permesi-agent", "permesi-upgrade", "refused")):
        check(stack.kubernetes_login(role, account) == answer, f"the role {role}: the ServiceAccount {account} is {answer}")


def scenario_cleanup(stack):
    check(stack.psql("postgres", "-c", "SELECT count(*) FROM pg_available_extensions WHERE name = 'pg_cron'") == "0",
          "PostgreSQL has no pg_cron")
    stack.kube("create", "configmap", "database-ca", f"--from-file=ca.pem={stack.work / 'ca.pem'}")
    shop = stack.further("shop", "shop.example.test")
    shop.bootstrap_databases()
    shop.provision()
    both = {"the first instance": stack, "the second instance": shop}
    for one in both.values():
        one.replicas = 1
        for service in SERVICES:
            one.psql(one.database(service), "-f", "/db/sql/cleanup_role.sql")

    def install(one, **changes):
        one.install(every={service: {"cleanup": {"enabled": True, "database": {
            "host": "postgres", "name": one.database(service), "ca": {"existingConfigMap": "database-ca"}},
            **changes.get(service, {})}} for service in SERVICES})

    def start(one, service, name):
        """Run the CronJob now, the way the installation guide says."""
        job = f"{one.object(service)}-{name}"
        stack.kube("create", "job", job, f"--from=cronjob/{one.object(service)}-cleanup")
        return job

    def finished(job, field):
        return stack.get("job", job)["status"].get(field, 0)

    old = "to_char(now() AT TIME ZONE 'UTC' - interval '30 days', 'YYYY_MM_DD')"
    days = ("SELECT string_agg((to_date(right(inhrelid::regclass::text, 10), 'YYYY_MM_DD') - (now() AT TIME ZONE 'UTC')::date)::text, ',' "
            "ORDER BY inhrelid::regclass::text) FROM pg_inherits WHERE inhparent = 'public.tokens'::regclass "
            "AND inhrelid::regclass::text ~ '[0-9]$'")
    accounts = "SELECT string_agg(email::text, ',' ORDER BY email::text) FROM users"

    def fill(one):
        """Leave work for both: an abandoned account, an old day of Genesis, and no tables for the next days."""
        one.psql(one.database("permesi"), "-c", "INSERT INTO users (email, opaque_registration_record, status, created_at) VALUES "
                 "('gone@example.test', '\\x01', 'pending_verification', now() - interval '40 days'), "
                 "('stays@example.test', '\\x01', 'active', now() - interval '40 days') ON CONFLICT DO NOTHING")
        one.psql(one.database("genesis"), "-c", f"""DO $$ DECLARE day text; BEGIN
            FOR day IN SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = 'public.tokens'::regclass
                AND inhrelid::regclass::text ~ '[0-9]$' LOOP EXECUTE 'DROP TABLE ' || day; END LOOP;
            EXECUTE format('CREATE TABLE %I PARTITION OF tokens FOR VALUES FROM (%L) TO (%L)', 'tokens_' || {old},
                date_trunc('day', now() - interval '30 days', 'UTC'), date_trunc('day', now() - interval '29 days', 'UTC'));
            END $$""")

    def state(one):
        return one.psql(one.database("permesi"), "-c", accounts), one.psql(one.database("genesis"), "-c", days)

    dirty, clean = ("gone@example.test,stays@example.test", "-30"), ("stays@example.test", "0,1,2")
    for name, one in both.items():
        fill(one)
        check(state(one) == dirty, f"{name} has work for both CronJobs")
        install(one)
    for name, one in both.items():
        before = {other: state(rest) for other, rest in both.items() if other != name}
        jobs = [start(one, service, "now") for service in SERVICES]
        for job in jobs:
            wait(lambda: finished(job, "succeeded"), 240, f"the Job {job} succeeds")
        check(state(one) == clean, f"the abandoned account and the old day of {name} are gone, and the next two days are there")
        check(all(state(both[other]) == value for other, value in before.items()), "the other instance is unchanged")
    leftover = ("SELECT count(*) FROM pg_auth_members WHERE roleid::regrole::text LIKE '%\\_cleanup' "
                "AND member::regrole::text NOT LIKE '%openbao\\_%'")
    wait(lambda: stack.psql("postgres", "-c", leftover) == "0", 30, "the Jobs ended their database logins")

    for name, one in both.items():
        for service, other in zip(SERVICES, reversed(SERVICES)):
            role, account = f"{service}-cleanup", f"{one.object(service)}-cleanup"
            for caller, wanted in ((account, "accepted"), (one.object(service), "refused"), (f"{one.object(other)}-cleanup", "refused")):
                check(one.kubernetes_login(role, caller) == wanted, f"the role {role} of {name}: {caller} is {wanted}")
            check(one.kubernetes_login(f"{service}-agent", account) == "refused", f"{account} is refused as the service")
            token = one.bao("write", "-field=token", "auth/kubernetes/login", f"role={role}",
                            f"jwt={stack.kube('create', 'token', account, '--audience=openbao', '--duration=10m')}")
            for path in (f"database/creds/{service}", f"database/creds/{other}-cleanup", f"secret/{service}/data/config"):
                answer = one.bao("read", path, token=token, check=False)
                check(answer.returncode and "Code: 403" in answer.stderr, f"{account} may not read {path}")
            login = json.loads(one.bao("read", "-format=json", f"database/creds/{role}", token=token))["data"]

            def ask(database, sql):
                return stack.kube("exec", "-i", "postgres", "--", "sh", "-c",
                                  'IFS= read -r PGPASSWORD; export PGPASSWORD; exec psql -X -h 127.0.0.1 -U "$1" -d "$2" -c "$3"',
                                  "sh", login["username"], database, sql, input=login["password"] + "\n", check=False)

            for database in ("permesi", "genesis", "shop_permesi", "shop_genesis"):
                answer = ask(database, "SELECT 1")
                wanted = database == one.database(service)
                check(answer.returncode == 0 if wanted else "permission denied for database" in answer.stderr,
                      f"its database login {'opens' if wanted else 'does not open'} {database}")
            for sql in {"permesi": ("SELECT cleanup_expired_tokens()", "SELECT * FROM users", "DELETE FROM user_sessions", "CREATE TABLE mine ()"),
                        "genesis": ("SELECT genesis_tokens_rollover(7, 2)", "SELECT * FROM tokens", "DROP TABLE tokens", "CREATE TABLE mine ()")}[service]:
                answer = ask(one.database(service), sql)
                check(answer.returncode and re.search("permission denied|must be owner", answer.stderr), f"it may not {sql}")
            one.bao("token", "revoke", token)

    served = [address["targetRef"]["name"] for item in stack.get("endpoints")["items"] for part in item.get("subsets", [])
              for address in part.get("addresses", []) + part.get("notReadyAddresses", []) if "targetRef" in address]
    check(bool(served) and not any("-now" in name for name in served), "no Service sends requests to a Job")

    # A run that cannot work is visible, changes nothing and is repeated on its own. Then the schedule itself.
    fill(stack)
    stack.psql("genesis", "-c", "REVOKE EXECUTE ON FUNCTION daily_cleanup() FROM genesis_cleanup")
    job = start(stack, "genesis", "broken")
    wait(lambda: any(item["type"] == "Failed" for item in stack.get("job", job)["status"].get("conditions", [])), 300,
         "a run that cannot work ends as a failed Job")
    check(finished(job, "failed") == 3, "after three attempts")
    check("permission denied for function" in stack.kube("logs", "-l", f"job-name={job}", "-c", "cleanup", "--tail=-1"), "its log says why")
    check(state(stack) == dirty, "nothing has changed")
    stack.psql("genesis", "-c", "GRANT EXECUTE ON FUNCTION daily_cleanup() TO genesis_cleanup")
    holder = subprocess.Popen([*stack.k, "exec", "postgres", "--", "psql", "-X", "-U", "postgres", "-d", "genesis", "-c",
                               "SELECT pg_advisory_lock(hashtext('genesis_tokens_rollover')), pg_sleep(600) AS other_cleanup"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    stack.forwards.append(holder)
    wait(lambda: stack.psql("genesis", "-c", "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted") == "1", 30,
         "another cleanup is running")
    job = start(stack, "genesis", "busy")
    wait(lambda: finished(job, "failed"), 120, "a run that finds it fails")
    said = stack.kube("logs", "-l", f"job-name={job}", "-c", "cleanup", "--tail=-1")
    check("Another cleanup of this database is still running" in said and "The cleanup is done" not in said, "its log says so")
    stack.psql("genesis", "-c", "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE query LIKE '%other_cleanup%' AND pid <> pg_backend_pid()")
    wait(lambda: finished(job, "succeeded"), 120, "the next attempt works")
    check(state(stack)[1] == clean[1], "and cleans up")
    fill(stack)
    install(stack, **{service: {"schedule": "* * * * *"} for service in SERVICES})
    wait(lambda: state(stack) == clean, 240, "the schedule starts both CronJobs on its own")


def audit(stack):
    """Check the server's record of every SecretID request, and the pod logs."""
    entries = [e for e in stack.audit() if e["type"] == "response" and not e.get("error")
               and re.search(r"-agent(-secret-id-issuer)?/secret-id$", e["request"]["path"])
               and "root" not in (e["auth"].get("policies") or [])]
    check(bool(entries) and all(e.get("response", {}).get("wrap_info") for e in entries),
          "OpenBao wrapped every SecretID issued outside the root test probes")
    private = set()
    logs = ""
    for name, pod in stack.all_pods().items():
        for script, container in (("cat /var/run/openbao-issuer/token", "openbao-issuer-agent"),
                                  ("cat /var/run/openbao-secret-id/wrapped", "openbao-agent")):
            private.add(stack.inside(name, container, script, check=False).stdout.strip())
        for container in pod["spec"]["initContainers"] + pod["spec"]["containers"]:
            for previous in ([], ["--previous"]):
                logs += stack.kube("logs", name, "-c", container["name"], *previous, check=False).stdout
    private.discard("")
    described = json.dumps([stack.get(kind) for kind in ("pods", "secrets", "configmaps", "events")])
    check(bool(private) and not any(value in logs or value in described for value in private),
          "no issuer token or wrapper appears in logs or Kubernetes objects")


SCENARIOS = {"kubernetes": scenario_kubernetes, "renewal": scenario_renewal, "restarts": scenario_restarts, "relogin": scenario_relogin,
             "outage": scenario_outage, "cap": scenario_cap, "instances": scenario_instances, "upgrade": scenario_upgrade,
             "cleanup": scenario_cleanup}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--context", required=True)
    parser.add_argument("--namespace", required=True, help="absent namespace that starts with qv-approle-")
    parser.add_argument("--scenario", required=True, choices=tuple(SCENARIOS))
    parser.add_argument("--app-source", required=True, help="application Git checkout")
    parser.add_argument("--app-revision", required=True, help="application tag that matches the charts")
    parser.add_argument("--charts-dir", type=Path, default=ROOT / "charts")
    parser.add_argument("--node-runtime", default="podman", choices=("podman", "docker"))
    parser.add_argument("--images", type=json.loads, default={},
                        help="JSON chart image values per service (default: the charts' images)")
    parser.add_argument("--admission-bin", type=Path, help="built scripts/quickstart/admission client, for instances")
    parser.add_argument("--keep", action="store_true", help="keep the namespace for inspection")
    args = parser.parse_args()
    if not args.namespace.startswith("qv-approle-") or not args.context.startswith("kind-"):
        parser.error("use a kind context and a qv-approle-* namespace")
    if args.scenario == "instances" and not (args.admission_bin and args.admission_bin.is_file()):
        parser.error("the instances scenario needs --admission-bin")
    for tool in (["bao", "version"], ["tofu", "version"], ["helm", "version"], ["openssl", "version"]):
        run(tool)
    work = Path(tempfile.mkdtemp(prefix="agent-approle-", dir=os.environ.get("TMPDIR")))
    stack = Stack(args, work)
    if stack.kube("get", "namespace", args.namespace, "--ignore-not-found", "-o", "name"):
        parser.error("the namespace already exists")
    stack.kube("create", "namespace", args.namespace)
    try:
        if args.scenario == "instances":
            stack.rename("", "first.example.test")
            stack.replicas = 1
        stack.dependencies()
        stack.provision()
        stack.kube("label", "namespace", args.namespace, "pod-security.kubernetes.io/enforce=restricted")
        report("INFO", "fixture ready")
        SCENARIOS[args.scenario](stack)
    finally:
        for forward in stack.forwards:
            forward.terminate()
            forward.wait()
        shutil.rmtree(work)
        if not args.keep:
            stack.kube("delete", "namespace", args.namespace, "--wait=false")
        if stack.kubernetes:
            stack.kube("delete", "clusterrolebinding", stack.reviewer, "--ignore-not-found")
    report("RESULT", f"{len(FAILED)} failed checks")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
