"""Exercise the quickstart's credential boundaries without a live cluster."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

FILES = Path(__file__).resolve().parents[1] / 'chart' / 'files'


class SqlBootstrap(unittest.TestCase):
    def test_canonical_sql_sees_mounted_owner_env_and_seed_runs_as_genesis_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            passwords = dict(zip(('postgres-admin-password', 'openbao-permesi-password',
                                  'openbao-genesis-password'), ("admin:'value", 'core\\value', 'edge:value')))
            for name, value in passwords.items():
                (root / name).write_text(value)
            (root / 'pg_isready').write_text('#!/bin/sh\nexit 0\n')
            (root / 'psql').write_text('''#!/usr/bin/env python3
import os, sys
from pathlib import Path
base = Path(os.environ['CRED_DIR'])
for spec in ('postgres-admin-password', 'openbao-permesi-password', 'openbao-genesis-password'):
    assert all(base.joinpath(spec).read_text() not in arg for arg in sys.argv)
if '00_init.sql' in sys.argv:
    for svc in ('permesi', 'genesis'):
        assert os.environ[svc.upper() + '_DB_OWNER_PASSWORD'] == (base / ('openbao-' + svc + '-password')).read_text()
    (base / 'canonical').touch()
if 'seed_test_client.sql' in sys.argv:
    assert sys.argv[sys.argv.index('-U') + 1] == 'openbao_genesis'
    assert sys.argv[sys.argv.index('-d') + 1] == 'genesis'
    (base / 'seeded').touch()
''')
            for tool in ('psql', 'pg_isready'):
                (root / tool).chmod(0o700)
            script = (FILES / 'sql-bootstrap.sh').read_text().replace('cd /db/sql', 'cd "$CRED_DIR"')
            run = subprocess.run(['bash', '-xc', script], capture_output=True, text=True,
                                 env=dict(os.environ, CRED_DIR=directory, STATE_DIR=directory, PG_HOST='postgres',
                                          PATH=directory + os.pathsep + os.environ['PATH']))
            for value in passwords.values():
                self.assertFalse(value in run.stdout or value in run.stderr, 'an owner credential was exposed')
            self.assertEqual(run.returncode, 0)
            self.assertTrue((root / 'canonical').exists())
            self.assertTrue((root / 'seeded').exists())


if __name__ == '__main__':
    unittest.main()
