#!/usr/bin/env python3
"""Real quickstart proof. Called by verify.sh after dependency checks.

No mocks, TLS bypasses, Secret dumps or token/key diagnostics. --exercise-lifecycle
mutates only this quickstart's backend Deployments/pods; requires short leaf TTLs
(install.sh --pki-ttl 2m). Admission client is built with Cargo, or supplied with
QS_ADMISSION_BIN (use a musl build when running inside the Alpine hc container).
"""
from contextlib import closing
from functools import partial
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import selectors
import smtplib
import socket
import ssl
import subprocess
import tempfile
import time


MAIL = runpy.run_path(str(Path(__file__).with_name("tests") / "captured_mail.py"))
KUBECTL = []  # set by main, for the summary after a failure

def run(args, **kwargs):
    result = subprocess.run(args, text=True, capture_output=True, **kwargs)
    if result.returncode:
        # Never echo command output: OpenBao/API failures can contain credentials.
        raise RuntimeError(f"{Path(args[0]).name} failed (exit {result.returncode})")
    return result.stdout.strip()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)
    print(f"PASS: {message}", flush=True)


def warn(message):
    print(('::warning::' if os.environ.get('GITHUB_ACTIONS') else 'WARN: ') + message, flush=True)


def pod_summary():
    """After a failure, show which containers restarted or are not ready. No logs, environment or messages."""
    print(time.strftime('INFO: pods at %H:%M:%SZ', time.gmtime()), flush=True)
    for pod in json.loads(run(KUBECTL + ['get', 'pods', '-o', 'json'], timeout=30))['items']:
        leaving = ', terminating' if 'deletionTimestamp' in pod['metadata'] else ''
        print(f"INFO: {pod['metadata']['name']} {pod['status'].get('phase')}{leaving}")
        for item in pod['status'].get('initContainerStatuses', []) + pod['status'].get('containerStatuses', []):
            state, detail = next(iter(item.get('state', {}).items()), ('unknown', {}))
            text = f"{item['name']}: ready={item['ready']} restarts={item['restartCount']} {state}"
            text += ''.join(f' {key}={detail[key]}' for key in ('startedAt', 'exitCode', 'reason') if key in detail)
            last = item.get('lastState', {}).get('terminated')
            if last:
                text += f"; before: exitCode={last.get('exitCode')} reason={last.get('reason')} finishedAt={last.get('finishedAt')}"
            print('INFO:   ' + text, flush=True)


def fullname(release, chart):
    return release if chart in release else f"{release}-{chart}"


class PortForward:
    """A loopback listener owned by one kubectl child, never a probed old port."""

    def __init__(self, kubectl, target, remote_port=8080, timeout=20, local_port=None):
        self.process = subprocess.Popen(
            kubectl + ['port-forward', '--address', '127.0.0.1', target, f'{local_port or ""}:{remote_port}'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.port = None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout, selectors.EVENT_READ)
                pending = b''
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    self.check()
                    for key, _ in selector.select(min(.2, max(0, deadline - time.monotonic()))):
                        data = os.read(key.fd, 4096)
                        if not data:
                            raise RuntimeError('port-forward closed stdout before becoming ready')
                        pending += data
                        while b'\n' in pending:
                            line, pending = pending.split(b'\n', 1)
                            match = re.fullmatch(rb'Forwarding from 127\.0\.0\.1:(\d+) -> \d+\r?', line)
                            if match and (local_port is None or int(match.group(1)) == local_port):
                                self.check()
                                self.port = int(match.group(1))
                                return
                raise RuntimeError('port-forward never announced its own loopback listener')
        except BaseException:
            self.close()
            raise

    def check(self):
        if self.process.poll() is not None:
            raise RuntimeError('owned port-forward exited')

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process.stdout.close()


def capture_leaf(forward, tls, hostname, smtp=False):
    """Read the peer certificate from a new verified HTTPS or SMTP STARTTLS handshake."""
    forward.check()
    if smtp:
        with closing(smtplib.SMTP("127.0.0.1", forward.port, timeout=5)) as relay:
            relay.ehlo()
            if not relay.has_extn("starttls") or relay.docmd("STARTTLS")[0] != 220:
                raise RuntimeError("capture relay did not agree to STARTTLS")
            with tls.wrap_socket(relay.sock, server_hostname=hostname) as stream:
                return stream.getpeercert()
    with socket.create_connection(("127.0.0.1", forward.port), timeout=5) as sock:
        with tls.wrap_socket(sock, server_hostname=hostname) as stream:
            return stream.getpeercert()


def capture_pod_leaf(kube, target, port, tls, hostname, smtp):
    """Pin each connection to the original pod. Mailpit may briefly close its sockets while reopening."""
    deadline = time.monotonic() + 10
    while True:
        try:
            with closing(PortForward(kube, target, port)) as owned:
                return capture_leaf(owned, tls, hostname, smtp)
        except (ConnectionError, TimeoutError, ssl.SSLEOFError, smtplib.SMTPServerDisconnected):
            if not smtp or time.monotonic() >= deadline:
                raise
            time.sleep(.25)


def verify_rotation_pod(service, original, current):
    """Require the same pod UID and all application and sidecar container restart counts."""
    def lifetime(pod):
        statuses = pod['status']['containerStatuses'] + pod['status']['initContainerStatuses']
        return pod['metadata']['uid'], {s['name']: s['restartCount'] for s in statuses}
    require(lifetime(original) == lifetime(current), f"{service}: original pod and containers stayed up across leaf rotation")


def verify_signup(kube, helper, output, tls, api_port, genesis_port, *, postgres_pod=None):
    """Verify the original delivery with its cookie and check protected state before and after redemption."""
    postgres_pod = postgres_pod or helper + "-postgresql-0"
    email, binding = MAIL["signup_account"](output)
    with closing(PortForward(kube, "deploy/" + helper + "-mailpit", 8025)) as capture:
        link = MAIL["captured_link"](capture.port, email)
    token = link.partition("#token=")[2]

    def request(host, port, method, path, body=None, headers=None):
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            with tls.wrap_socket(sock, server_hostname=host) as stream:
                with closing(http.client.HTTPConnection(host, timeout=10)) as conn:
                    conn.sock = stream
                    conn.request(method, path, body, {"Origin": MAIL["ORIGIN"], **(headers or {})})
                    response = conn.getresponse()
                    return response.status, response.read()

    def redeem(cookie, expected):
        status, response = request("genesis.localhost", genesis_port, "GET",
                                   "/token?client_id=00000000-0000-0000-0000-000000000000&purpose=signup")
        if status != 200:
            raise RuntimeError("Genesis did not issue admission for signup verification")
        headers = {"Content-Type": "application/json", "X-Permesi-Zero-Token": json.loads(response)["token"]}
        if cookie:
            headers["Cookie"] = cookie
        status, _ = request("api.localhost", api_port, "POST", "/v1/auth/verify-email",
                            json.dumps({"token": token}), headers)
        if status != expected:
            raise RuntimeError(f"Signup verification returned {status}; expected {expected}")

    def state():
        query = ("SELECT u.status::text, (u.email_verified_at IS NOT NULL), e.status::text, "
                 "e.outcome, (e.sealed_payload IS NULL) FROM users u JOIN email_outbox e ON "
                 "e.user_id=u.id AND e.to_email=u.email WHERE e.purpose='verify_email' AND u.email='" + email + "'")
        return run(kube + ["exec", postgres_pod, "-c", "postgresql", "--", "psql", "-X", "-v", "ON_ERROR_STOP=1",
                           "-U", "postgres", "-d", "permesi", "-tAc", query])

    pending = "pending_verification|f|sent|smtp_accepted|t"
    deadline = time.monotonic() + 15
    while state() != pending:
        if time.monotonic() >= deadline:
            raise RuntimeError("Missing pending account or durable SMTP acceptance for original signup")
        time.sleep(.2)
    redeem(None, 409)
    if state() != pending:
        raise RuntimeError("Unbound verification changed protected account state")
    redeem(binding, 204)
    redeem(binding, 400)
    if state() != "active|t|sent|smtp_accepted|t":
        raise RuntimeError("Original verification did not activate the account")
    return email


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context', required=True)
    parser.add_argument('--namespace', required=True)
    parser.add_argument('--release', default='permesi')
    parser.add_argument('--helper-fullname', help='Dependency object prefix; defaults to <release>-quickstart')
    parser.add_argument('--openbao-deployment', help='OpenBao workload name resolved from effective helper values')
    parser.add_argument('--postgres-pod', help='PostgreSQL pod resolved from effective helper values')
    parser.add_argument('--exercise-lifecycle', action='store_true')
    parser.add_argument('--rotation-timeout', type=int, default=240)
    a = parser.parse_args()
    k = ['kubectl', '--context', a.context, '-n', a.namespace]
    KUBECTL[:] = k
    locked = json.loads(Path(__file__).with_name('lock.json').read_text())
    def kj(*args):
        return json.loads(run(k + list(args) + ['-o', 'json']))
    def ready(name):
        run(k + ['rollout', 'status', f'deploy/{name}', '--timeout=180s'])
        dep = kj('get', 'deploy', name)
        # After a scale-down, rollout status can return while the removed pod still counts.
        deadline = time.monotonic() + 60
        while dep['status'].get('readyReplicas', 0) > dep['spec']['replicas'] and time.monotonic() < deadline:
            time.sleep(1)
            dep = kj('get', 'deploy', name)
        require(dep['status'].get('readyReplicas') == dep['spec']['replicas'] == 2,
                f'{name}: two Ready replicas')
    def pods(name):
        selector = kj('get', 'deploy', name)['spec']['selector']['matchLabels']
        labels = ','.join(f'{key}={value}' for key, value in selector.items())
        return [pod for pod in kj('get', 'pods', '-l', labels)['items']
                if 'deletionTimestamp' not in pod['metadata']]
    def agent(pod, *args, invalid=False):
        cmd = k + ['exec', pod, '-c', 'openbao-agent', '--', 'env',
                   f'BAO_TOKEN={"invalid-operator-token" if invalid else ""}',
                   'bao', *args]
        return subprocess.run(cmd, text=True, capture_output=True)
    def proxy(pod, *args, invalid=False):
        # CLI global address belongs after the operation, before its arguments.
        return agent(pod, args[0], '-address=unix:///var/run/secrets/openbao/agent.sock',
                     *args[1:], invalid=invalid)

    ns = kj('get', 'namespace', a.namespace)
    require(ns['metadata'].get('labels', {}).get('pod-security.kubernetes.io/enforce') == 'restricted',
            f'{a.namespace}: Restricted PSA enforced')
    qs = a.helper_fullname or a.release + '-quickstart'
    openbao_deployment = a.openbao_deployment or qs + '-openbao'
    postgres_pod = a.postgres_pod or qs + '-postgresql-0'
    names = {'permesi': fullname(a.release, 'permesi'),
             'genesis': fullname(a.release + '-genesis', 'genesis')}
    web = fullname(a.release + '-web', 'web')
    selected = {}
    def image_identity(pod, service):
        identity = locked['images'][service]
        app = next(c for c in pod['spec']['containers'] if c['name'] == service)
        status = next(c for c in pod['status']['containerStatuses'] if c['name'] == service)
        require(app['image'] == identity['repository'] + '@' + identity['digest'] and
                status['imageID'].removeprefix('docker-pullable://').split('@')[-1] == identity['digest'],
                f'{service}: actual running image matches the locked manifest')
    for svc, name in names.items():
        ready(name)
        for pod in pods(name):
            image_identity(pod, svc)
            version = run(k + ['exec', pod['metadata']['name'], '-c', svc, '--', f'/app/{svc}', '--version'])
            require(locked['appRevision'] in version, f'{svc}: build identity matches the qualified SQL revision')
            spec = pod['spec']
            app = next(c for c in spec['containers'] if c['name'] == svc)
            sidecar = next(c for c in spec['initContainers'] if c['name'] == 'openbao-agent')
            require(sidecar.get('restartPolicy') == 'Always' and not spec.get('automountServiceAccountToken', True),
                    f"{pod['metadata']['name']}: native Agent; no automatic SA token")
            volumes = {v['name']: v for v in spec['volumes']}
            mounts = app.get('volumeMounts', [])
            require(not any('projected' in volumes[m['name']] or 'secret' in volumes[m['name']] for m in mounts),
                    f"{pod['metadata']['name']}: backend mounts no JWT/Secret volumes")
            require(not any(e['name'].endswith(('_ROLE_ID', '_SECRET_ID', '_WRAPPED_TOKEN')) for e in app.get('env', [])),
                    f"{pod['metadata']['name']}: no AppRole credentials")
            require(all(m.get('readOnly') for m in mounts), f"{pod['metadata']['name']}: backend artifact mounts read-only")
            pod_name = pod['metadata']['name']
            mode = run(k + ['exec', pod_name, '-c', 'openbao-agent', '--', 'stat', '-c', '%a:%u:%g',
                            '/var/run/secrets/openbao/agent.sock'])
            require(mode == '600:10001:10001', f'{pod_name}: socket mode/owner 600:10001:10001')
            count = run(k + ['exec', pod_name, '-c', 'openbao-agent', '--', 'sh', '-c',
                f"grep -c 'BEGIN .*PRIVATE KEY' /var/run/{svc}/tls/bundle.pem; grep -c 'BEGIN CERTIFICATE' /var/run/{svc}/tls/bundle.pem"])
            require(count.splitlines() == ['1', '3'], f'{pod_name}: bundle has one key + leaf/intermediate/root')
            result = proxy(pod_name, 'read', '-field=display_name', 'auth/token/lookup-self')
            require(result.returncode == 0 and f'kubernetes-{a.namespace}-' in result.stdout,
                    f'{pod_name}: tokenless authenticated proxy lookup')
            result = proxy(pod_name, 'read', 'auth/token/lookup-self', invalid=True)
            require(result.returncode != 0 and 'permission denied' in result.stderr,
                    f'{pod_name}: supplied invalid operator token is not overwritten')
        selected[svc] = pods(name)[0]

    for svc, pod in selected.items():
        other = 'genesis' if svc == 'permesi' else 'permesi'
        pod_name = pod['metadata']['name']
        denials = [('read', f'database/creds/{other}'),
                   ('write', f'pki-int/issue/{other}-runtime', f'common_name={names[other]}.{a.namespace}.svc')]
        if svc == 'permesi':
            denials.append(('write', 'transit/genesis/sign/genesis-signing', 'input=cXVpY2tzdGFydA=='))
        else:
            denials.extend([('read', 'secret/permesi/data/email-outbox'), ('read', 'secret/permesi/data/smtp'),
                            ('read', 'secret/permesi/data/avatar-s3'),
                            ('read', 'secret/permesi/data/config'),
                            ('write', 'transit/permesi/sign/oidc-signing', 'input=cXVpY2tzdGFydA==')])
        for args in denials:
            result = proxy(pod_name, *args)
            require(result.returncode != 0 and 'permission denied' in result.stderr,
                    f'{svc} proxy denies {args[1]}')

    require(not any(s['type'] != 'helm.sh/release.v1' and s['metadata']['name'] != qs + '-bootstrap-credentials'
                    for s in kj('get', 'secrets')['items']), 'no application TLS/DB/AppRole Secrets')
    ready(web)
    for pod in pods(web):
        image_identity(pod, 'web')
    binary = os.environ.get('QS_ADMISSION_BIN')
    if not binary:
        manifest = Path(__file__).parent / 'admission' / 'Cargo.toml'
        target = Path(os.environ.get('CARGO_TARGET_DIR', tempfile.gettempdir() + '/permesi-quickstart-admission'))
        run(['cargo', 'build', '--locked', '--release', '--manifest-path', str(manifest), '--target-dir', str(target)])
        binary = str(target / 'release' / 'quickstart-admission')

    forwards = []
    with tempfile.TemporaryDirectory(prefix='permesi-verify-') as tmp:
        tmp = Path(tmp)
        ca = tmp / 'root.pem'
        ca.write_text(run(k + ['exec', f'deploy/{openbao_deployment}', '-c', 'openbao', '--', 'bao',
                              'read', '-field=certificate', 'pki-root/cert/ca']) + '\n')
        wrong_ca = tmp / 'wrong-ca.pem'
        wrong_ca.write_text(kj('get', 'configmap', 'kube-root-ca.crt')['data']['ca.crt'])
        tls = ssl.create_default_context(cafile=str(ca))
        def forward(target, remote_port=8080):
            owned = PortForward(k, target, remote_port)
            forwards.append(owned)
            return owned
        ports = {}
        backend_forwards = {}
        def check_forward(svc):
            backend_forwards[svc].check()
        def cert(svc, context=tls, hostname=None):
            check_forward(svc)
            with socket.create_connection(('127.0.0.1', ports[svc]), timeout=5) as sock:
                with context.wrap_socket(sock, server_hostname=hostname or ('api.localhost' if svc == 'permesi' else 'genesis.localhost')) as conn:
                    return conn.getpeercert()
        def https(svc, path):
            check_forward(svc)
            host = 'api.localhost' if svc == 'permesi' else 'genesis.localhost'
            port = ports[svc]
            return run(['curl', '--noproxy', '*', '--silent', '--show-error', '--fail', '--max-time', '20',
                        '--cacert', str(ca), '--resolve', f'{host}:{port}:127.0.0.1', f'https://{host}:{port}{path}'])
        def admission(expect_rejected=False, genesis_port=None):
            for svc in names:
                check_forward(svc)
            env = dict(os.environ, QS_API_PORT=str(ports['permesi']),
                       QS_GENESIS_PORT=str(genesis_port if genesis_port is not None else ports['genesis']))
            cmd = [binary, str(ca), '--expect-rejected' if expect_rejected else '--report-private-account']
            output = run(cmd, env={**env, 'QS_ORIGIN': MAIL['ORIGIN']})
            if expect_rejected:
                require('wrong issuer/audience token rejected' in output, 'wrong admission profile rejected')
            else:
                recipient = verify_signup(k, qs, output, tls, ports['permesi'], ports['genesis'], postgres_pod=postgres_pod)
                require(True, 'real OPAQUE signup/finish 201; captured verification requires the registering browser and rejects replay')
                return recipient
        def reopen(svc, pod):
            backend_forwards[svc].close()
            backend_forwards[svc] = forward('pod/' + pod)
            ports[svc] = backend_forwards[svc].port
        def application_state(svc, pod, restarts):
            """Say whether the application restarted, naming only known exit reasons from its log."""
            now = next(s for s in kj('get', 'pod', pod)['status']['containerStatuses'] if s['name'] == svc)
            state = f"ready={now['ready']}, restarts since the Agent stopped={now['restartCount'] - restarts}"
            if now['restartCount'] == restarts:
                return state
            log = subprocess.run(k + ['logs', pod, '-c', svc, '--previous'], text=True, capture_output=True).stdout
            reasons = [reason for reason in ('openbao_agent_token_replaced', 'openbao_token_max_ttl_reached',
                                             'openbao_token_renewal_failed', 'openbao_db_lease_renewal_failed',
                                             'openbao_db_lease_max_ttl_reached', 'database_healthcheck_failed')
                       if reason in log]
            exit_code = now.get('lastState', {}).get('terminated', {}).get('exitCode')
            return f"{state}, exit={exit_code}, reason={', '.join(reasons) or 'none known'}"
        try:
            for svc, p in selected.items():
                backend_forwards[svc] = forward('pod/' + p['metadata']['name'])
                ports[svc] = backend_forwards[svc].port
                for path in ['/live', '/ready'] + (['/paserk.json'] if svc == 'genesis' else []):
                    https(svc, path)
                    require(True, f'{svc} HTTPS {path}: trusted root and correct hostname')
                for context, host, label in [(ssl.create_default_context(cafile=str(wrong_ca)), None, 'wrong CA'),
                                             (tls, 'wrong.localhost', 'wrong hostname')]:
                    try:
                        cert(svc, context, host)
                    except ssl.SSLCertVerificationError:
                        require(True, f'{svc}: {label} rejected by TLS validation')
                    else:
                        raise RuntimeError(f'{svc}: {label} unexpectedly accepted')
            web_forward = forward('svc/' + qs + '-frontend', 7443)
            web_forward.check()
            config = run(['curl', '--noproxy', '*', '--cacert', str(ca), '--connect-to',
                          f'localhost:7443:127.0.0.1:{web_forward.port}', '-fsS', MAIL['ORIGIN'] + '/config.js'])
            config = json.loads(config.split('=', 1)[1].strip().rstrip(';'))
            require(config == dict(api_base_url=MAIL['ORIGIN'], token_base_url='https://genesis.localhost:9443',
                                   client_id='00000000-0000-0000-0000-000000000000', opaque_server_id='api.localhost'),
                    'web /config.js contains intended browser URLs, client UUID and OPAQUE ID')
            recipient = admission()

            if a.exercise_lifecycle:
                # Correctly signed Genesis tokens with wrong claims must fail
                # admission. Clone a real Genesis pod (same Agent/DB/TLS), alter
                # exactly one public claim, and never route it through the main
                # Service. The production profile remains untouched.
                for env_name, wrong_value in [('GENESIS_ADMISSION_ISS', 'https://wrong.localhost'),
                                               ('GENESIS_ADMISSION_AUD', 'wrong-audience')]:
                    specimen = json.loads(json.dumps(selected['genesis']['spec']))
                    specimen.pop('nodeName', None)
                    app = next(c for c in specimen['containers'] if c['name'] == 'genesis')
                    next(e for e in app['env'] if e['name'] == env_name)['value'] = wrong_value
                    body = {'apiVersion': 'v1', 'kind': 'Pod',
                            'metadata': {'generateName': 'qs-claims-', 'namespace': a.namespace},
                            'spec': specimen}
                    test_pod = json.loads(run(k + ['create', '-f', '-', '-o', 'json'], input=json.dumps(body)))['metadata']['name']
                    claim_forward = None
                    try:
                        run(k + ['wait', '--for=condition=Ready', 'pod/' + test_pod, '--timeout=180s'])
                        claim_forward = forward('pod/' + test_pod)
                        admission(expect_rejected=True, genesis_port=claim_forward.port)
                        require(True, f'{env_name}: real signed token rejected with only this claim changed')
                    finally:
                        if claim_forward:
                            claim_forward.close()
                        run(k + ['delete', 'pod', test_pod, '--wait=false'])
                # Bind observations to one pod per service. A different replica can
                # already have a different serial without any listener reloading.
                rotation_pods = {svc: kj('get', 'pod', pod['metadata']['name']) for svc, pod in selected.items()}
                read_leaf = {svc: partial(cert, svc) for svc in names}
                for fixture, port, host in [('mailpit', 1025, qs + '-mailpit'), ('frontend', 7443, 'localhost')]:
                    pod, = pods(qs + '-' + fixture)
                    rotation_pods[fixture] = pod
                    target = 'pod/' + pod['metadata']['name']
                    read_leaf[fixture] = partial(capture_pod_leaf, k, target, port, tls, host, fixture == 'mailpit')
                before = {svc: read()['serialNumber'] for svc, read in read_leaf.items()}
                changed = set()
                deadline = time.monotonic() + a.rotation_timeout
                while time.monotonic() < deadline and len(changed) != len(read_leaf):
                    time.sleep(10)
                    for svc, read in read_leaf.items():
                        if svc in changed:
                            continue
                        if svc in names:
                            https(svc, '/ready')
                        current = read()
                        if current['serialNumber'] != before[svc]:
                            original = rotation_pods[svc]
                            verify_rotation_pod(svc, original, kj('get', 'pod', original['metadata']['name']))
                            require(True, f"{svc}: same pod served a new trusted leaf; expires {current['notAfter']}")
                            changed.add(svc)
                require(changed == read_leaf.keys(), 'all backend and capture listeners served a new trusted leaf before rotation deadline')
                with closing(PortForward(k, 'deploy/' + qs + '-mailpit', 8025)) as inbox:
                    MAIL['captured_link'](inbox.port, recipient, timeout=10)
                require(True, 'the original captured message survived SMTP listener renewal')
                for svc, p in selected.items():
                    pod = p['metadata']['name']
                    baseline = kj('get', 'pod', pod)['status']
                    old = next(s['restartCount'] for s in baseline['initContainerStatuses'] if s['name'] == 'openbao-agent')
                    old_app = next(s['restartCount'] for s in baseline['containerStatuses'] if s['name'] == svc)
                    failed = False
                    # Restart ONLY the Agent. Shared TLS/socket emptyDirs survive.
                    subprocess.run(k + ['exec', pod, '-c', 'openbao-agent', '--', 'kill', '-TERM', '1'], capture_output=True)
                    deadline = time.monotonic() + 120
                    while time.monotonic() < deadline:
                        state = kj('get', 'pod', pod)['status']['initContainerStatuses']
                        s = next(s for s in state if s['name'] == 'openbao-agent')
                        if s['restartCount'] > old and s.get('ready'):
                            result = proxy(pod, 'read', '-field=display_name', 'auth/token/lookup-self')
                            if result.returncode == 0:
                                try:
                                    if failed:
                                        reopen(svc, pod)  # it does not survive an application restart
                                    https(svc, '/ready')
                                except RuntimeError as error:
                                    failed = True
                                    time.sleep(5)  # Kubernetes reports a container restart a little later
                                    warn(f'{svc}: HTTPS after the Agent restart: {error}; '
                                         + application_state(svc, pod, old_app))
                                else:
                                    require(True, f'{svc}: Agent-only restart recovered authenticated socket and HTTPS readiness')
                                    break
                        time.sleep(2)
                    else:
                        raise RuntimeError(f'{svc}: Agent-only restart did not recover')
                admission()
                # These are actual application pool identities, observed by pod
                # IP in PostgreSQL, not a verifier-issued credential. Prefix
                # revocation is deliberately confined to this owned namespace.
                def pool_users(svc, pod):
                    ip = pod['status']['podIP']
                    query = ("SELECT DISTINCT a.usename FROM pg_stat_activity a JOIN pg_roles r ON r.rolname=a.usename "
                             f"WHERE a.datname='{svc}' AND a.client_addr='{ip}'::inet "
                             f"AND pg_has_role(r.oid,'{svc}_runtime','MEMBER') ORDER BY a.usename")
                    return set(run(k + ['exec', postgres_pod, '-c', 'postgresql', '--',
                                       'psql', '-X', '-U', 'postgres', '-d', svc, '-tAc', query]).splitlines())
                for svc, p in selected.items():
                    pod = p['metadata']['name']
                    before_pod = kj('get', 'pod', pod)
                    old_status = next(s for s in before_pod['status']['containerStatuses'] if s['name'] == svc)
                    old_users = pool_users(svc, before_pod)
                    require(bool(old_users), f'{svc}: identified active application DB pool credentials privately')
                    run(k + ['exec', f'deploy/{openbao_deployment}', '-c', 'openbao', '--',
                             'bao', 'lease', 'revoke', '-sync', '-prefix', f'database/creds/{svc}'])
                    quoted = ','.join("'" + user.replace("'", "''") + "'" for user in old_users)
                    remaining = run(k + ['exec', postgres_pod, '-c', 'postgresql', '--',
                                         'psql', '-X', '-U', 'postgres', '-d', svc, '-tAc',
                                         f'SELECT count(*) FROM pg_roles WHERE rolname IN ({quoted})'])
                    require(remaining == '0', f'{svc}: revoked actual pool roles are absent')
                    deadline = time.monotonic() + 180
                    while time.monotonic() < deadline:
                        current = kj('get', 'pod', pod)
                        require_same_pod = current['metadata']['uid'] == before_pod['metadata']['uid']
                        if not require_same_pod:
                            raise RuntimeError(f'{svc}: pod replacement cannot prove an application-only restart')
                        status = next(s for s in current['status']['containerStatuses'] if s['name'] == svc)
                        if status['restartCount'] > old_status['restartCount'] and status.get('ready'):
                            terminated = status.get('lastState', {}).get('terminated', {})
                            previous = run(k + ['logs', pod, '-c', svc, '--previous'])
                            require(terminated.get('exitCode', 0) != 0 and
                                    any(reason in previous for reason in
                                        ('database_healthcheck_failed', 'openbao_db_lease_renewal_failed')),
                                    f'{svc}: revoked pool triggered fail-closed app exit and container restart')
                            new_users = pool_users(svc, current)
                            require(bool(new_users) and old_users.isdisjoint(new_users),
                                    f'{svc}: restarted application uses new DB pool credentials')
                            # Reopen only our own forward after the app restart.
                            backend_forwards[svc].close()
                            backend_forwards[svc] = forward('pod/' + pod)
                            ports[svc] = backend_forwards[svc].port
                            https(svc, '/ready')
                            require(True, f'{svc}: HTTPS readiness restored after actual pool lease revocation')
                            break
                        time.sleep(2)
                    else:
                        raise RuntimeError(f'{svc}: actual pool lease revocation did not recover within 180s')
                    ready(names[svc])
                admission()
        finally:
            for owned in forwards:
                owned.close()

    if a.exercise_lifecycle:
        for svc, name in names.items():
            old = selected[svc]['metadata']['name']
            run(k + ['delete', 'pod', old, '--wait=true'])
            ready(name)
            require(all(p['metadata']['name'] != old for p in pods(name)), f'{svc}: deleted backend pod replaced and two replicas Ready')
            run(k + ['scale', 'deploy/' + name, '--replicas=3'])
            run(k + ['rollout', 'status', 'deploy/' + name, '--timeout=180s'])
            require(kj('get', 'deploy', name)['status'].get('readyReplicas') == 3, f'{svc}: scales 2 -> 3 with independent Kubernetes-auth identities')
            run(k + ['scale', 'deploy/' + name, '--replicas=2'])
            ready(name)
        # Re-run non-mutating proof against replacement pods, including actual
        # admission, not just Deployment status.
        cmd = ['python3', __file__, '--context', a.context, '--namespace', a.namespace,
               '--release', a.release, '--helper-fullname', qs,
               '--openbao-deployment', openbao_deployment, '--postgres-pod', postgres_pod]
        # Its output is as safe as this one's, and says what failed.
        if subprocess.run(cmd, env=dict(os.environ, QS_ADMISSION_BIN=binary)).returncode:
            raise RuntimeError('runtime verification of the replacement pods failed')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(f'FAIL: {error}', flush=True)
        try:
            if KUBECTL:
                pod_summary()
        except Exception as problem:
            print(f'INFO: no pod summary ({type(problem).__name__})', flush=True)
        raise SystemExit(1)
