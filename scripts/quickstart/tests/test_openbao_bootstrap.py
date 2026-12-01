"""Exercise the quickstart's credential boundaries without a live cluster."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

FILES = Path(__file__).resolve().parents[1] / 'chart' / 'files'


class OpenBaoBootstrap(unittest.TestCase):
    def test_capture_roles_bind_only_their_own_hostname_workload_and_issuer(self):
        script = (FILES / 'openbao-bootstrap.sh').read_text()
        definitions = [re.search(rf"^{name}\(\) \{{.*?^\}}$", script, re.M | re.S).group()
                       for name in ('pki_role', 'k8s_role')]
        capture = script[script.index('case "$CAPTURE_ENABLED"'):script.index('# --- 7.')]
        with tempfile.TemporaryDirectory() as directory:
            calls = Path(directory) / 'calls'
            shell = 'set -eu\nbao() { echo "$*" >>"$CALLS"; }\ndie() { exit 7; }\n' + '\n'.join(definitions) + '\n' + capture
            env = dict(os.environ, CAPTURE_ENABLED='true', CAPTURE_MAILPIT_HOST='mailpit.fixture.svc',
                       CAPTURE_MAILPIT_SA='capture-mail', CAPTURE_FRONTEND_SA='capture-web', NAMESPACE='fixture',
                       AUDIENCE='private-bao', PERMESI_SA='app', GENESIS_SA='edge', ROLE_TTL='10m',
                       ROLE_MAX_TTL='30m', PKI_TTL='10m', PKI_MAX_TTL='1h', CALLS=str(calls))
            subprocess.run(['sh', '-c', shell], check=True, env=env)
            commands = calls.read_text().splitlines()
            for name, dns, sa in [('capture-mailpit', 'mailpit.fixture.svc', 'capture-mail'),
                                  ('capture-frontend', 'localhost', 'capture-web')]:
                def arguments(path):
                    line, = [cmd for cmd in commands if cmd.startswith(f'write {path}/{name} ')]
                    return dict(arg.split('=', 1) for arg in line.split()[2:])
                pki = arguments('pki-int/roles')
                self.assertEqual(pki['allowed_domains'], dns)
                for option in ('allow_subdomains', 'allow_glob_domains', 'allow_wildcard_certificates',
                               'allow_any_name', 'allow_localhost', 'allow_ip_sans', 'client_flag'):
                    self.assertEqual(pki[option], 'false')
                role = arguments('auth/kubernetes/role')
                self.assertEqual([role[k] for k in ('bound_service_account_names', 'bound_service_account_namespaces',
                                                    'audience', 'token_policies', 'token_no_default_policy')],
                                 [sa, 'fixture', 'private-bao', name, 'true'])
                self.assertEqual((FILES / 'policies' / f'{name}.hcl').read_text().strip(),
                                 f'path "pki-int/issue/{name}" {{ capabilities = ["update"] }}')
            for setting in ({'CAPTURE_MAILPIT_SA': 'app'}, {'CAPTURE_MAILPIT_HOST': '*.fixture.svc'}):
                self.assertNotEqual(subprocess.run(['sh', '-c', shell], env={**env, **setting}).returncode, 0)

    def test_outbox_identity_creation_and_retained_state(self):
        script = (FILES / 'openbao-bootstrap.sh').read_text()
        identity = script[script.index('retained="$(cat'):script.index('# --- 3.')]
        mock = """
set -eu
die() { exit 7; }
log() { :; }
bao() {
    case "$1" in
      read)
        record=${3##*/}
        if [ "${READ_FAIL:-}" = "$record" ]; then echo 'permission denied' >&2; return 2; fi
        if [ -f "$STATE_DIR/$record" ]; then echo 1; return; fi
        echo "No value found at $3" >&2; return 2 ;;
      kv)
        case "$2" in
          get) test -s "$STATE_DIR/$5" ;;
          put)
            test "$#" -eq 6 && test "$4" = -cas=0 && test "$6" = - &&
              test ! -e "$STATE_DIR/$5" || return 9
            cat > "$STATE_DIR/$5" ;;
          *) return 9 ;;
        esac ;;
      *) return 9 ;;
    esac
}
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            retained = root / 'retained-database-count'
            ring = root / 'email-outbox'
            def run(**env):
                return subprocess.run(['sh', '-c', mock + identity], capture_output=True, text=True,
                                      env=dict(os.environ, STATE_DIR=directory, **env))
            retained.write_text('0')
            self.assertEqual(run().returncode, 0)
            current = json.loads(ring.read_text())
            key = current['keys'][current['active_kid']]
            self.assertEqual(len(base64.b64decode(key, validate=True)), 32)
            retained.write_text('2')
            rotated = {'active_kid': 'next', 'keys': {**current['keys'], 'next': base64.b64encode(os.urandom(32)).decode()}}
            ring.write_text(json.dumps(rotated))
            again = run()
            self.assertEqual(again.returncode, 0)
            self.assertFalse(key in again.stdout or key in again.stderr)
            self.assertEqual(json.loads(ring.read_text()), rotated)
            ring.unlink()
            self.assertNotEqual(run().returncode, 0)
            self.assertFalse(ring.exists())
            retained.write_text('0')
            self.assertNotEqual(run(READ_FAIL='email-outbox').returncode, 0)
            self.assertFalse(ring.exists())


if __name__ == '__main__':
    unittest.main()
