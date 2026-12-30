#!/usr/bin/env python3
"""Prove release pins advance together and invalid sources cannot rewrite fixtures."""
import hashlib
import io
import os
import runpy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml

from release_fixture import ROOT, SERVICES, refresh, validate


class ReleaseFixtureTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / "helm"
        for name in ("scripts/quickstart/lock.json", "scripts/quickstart/openbao-images.json",
                     "scripts/quickstart/chart/values.yaml",
                     "charts/permesi-stack/values.yaml", "charts/permesi-stack/Chart.yaml",
                     *[f"charts/{s}/{n}" for s in SERVICES for n in ("Chart.yaml", "values.yaml")]):
            destination = self.root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, destination)
        self.version = "0.4.9"
        self.digests = {name: "sha256:" + char * 64 for name, char in zip(SERVICES, "abc")}
        for service in SERVICES:
            chart_path = self.root / "charts" / service / "Chart.yaml"
            chart = yaml.safe_load(chart_path.read_text())
            chart["appVersion"] = self.version
            chart_path.write_text(yaml.safe_dump(chart))
            for path in (self.root / "charts" / service / "values.yaml", self.root / "charts/permesi-stack/values.yaml"):
                values = yaml.safe_load(path.read_text())
                image = values["image"] if path.parent.name == service else values[service]["image"]
                image.update(tag=self.version, digest=self.digests[service])
                path.write_text(yaml.safe_dump(values))
        stack_chart_path = self.root / "charts/permesi-stack/Chart.yaml"
        stack_chart = yaml.safe_load(stack_chart_path.read_text())
        stack_chart["appVersion"] = self.version
        stack_chart_path.write_text(yaml.safe_dump(stack_chart))
        self.app = Path(scratch.name) / "app"
        (self.app / "db/sql").mkdir(parents=True)
        self.sql = {"00_init.sql": b"SELECT 1;\n", "upgrade_permesi.sql": b"-- \\ir unused.sql\n\\ir 02_permesi.sql\n",
                    "02_permesi.sql": b"SELECT 2;\n"}
        for name, content in self.sql.items():
            (self.app / "db/sql" / name).write_bytes(content)
        (self.app / "Cargo.toml").write_text(f'[workspace.package]\nversion = "{self.version}"\n')
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.app), *args], text=True).strip()
        git("init", "-q")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.test")
        git("add", "db/sql", "Cargo.toml")
        git("-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Create fixture schema")
        self.revision = git("rev-parse", "HEAD")
        self.archive = Path(scratch.name) / "source.tar.gz"
        self.make_archive()

    def make_archive(self, body=b"SELECT 1;\n", revision=None):
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, content in {**self.sql, "00_init.sql": body}.items():
                info = tarfile.TarInfo(f"permesi-{revision or self.revision}/db/sql/{name}")
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))

    def snapshot(self):
        return {str(path): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def update(self, **overrides):
        args = dict(root=self.root, app_source=self.app, archive=self.archive, version=self.version,
                    revision=self.revision, digests=self.digests)
        args.update(overrides)
        refresh(**args)

    def test_refresh_advances_exact_release_images_sql_revision_and_archive_checksum(self):
        old = json.loads((self.root / "scripts/quickstart/lock.json").read_text())
        self.update()
        lock = validate(self.root)
        self.assertEqual(lock["appRevision"], self.revision)
        self.assertEqual(lock["appArchiveSha256"], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        for service in SERVICES:
            self.assertEqual(lock["images"][service]["digest"], self.digests[service])
            self.assertEqual(lock["images"][service]["tag"], self.version)
        for dependency in old["images"].keys() - set(SERVICES):
            self.assertEqual(lock["images"][dependency], old["images"][dependency])

    def test_refresh_gives_the_chart_exactly_the_upgrade_files_of_the_release(self):
        directory = self.root / "charts/permesi/files/db"
        directory.mkdir(parents=True)
        (directory / "of_an_older_release.sql").write_text("SELECT 0;\n")
        self.update()
        self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir()},
                         {name: self.sql[name] for name in ("upgrade_permesi.sql", "02_permesi.sql")})

    def test_charts_ci_selects_one_pinned_application_and_always_checks_published_pins(self):
        self.update()
        pin = self.root / "scripts/ci/development-app-revision"
        pin.parent.mkdir(exist_ok=True)
        output = self.root.parent / "output"
        command = [sys.executable, ROOT / "scripts/ci/check-release-fixture.py", "--root", self.root,
                   "--github-output", output]
        development = "b" * 40
        for args, value, expected in (([], "malformed", self.revision),
                                      (["--development"], development, development),
                                      (["--development"], "sandbox", None),
                                      (["--development"], development[:7], None)):
            with self.subTest(args=args, value=value):
                pin.write_text(value + "\n")
                result = subprocess.run(command + args, capture_output=True, text=True)
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text(), f"app_revision={expected}\n")
                    output.unlink()
        pin.write_text(development + "\n")
        lock = self.root / "scripts/quickstart/lock.json"
        broken = json.loads(lock.read_text())
        broken["images"]["permesi"]["digest"] = "sha256:" + "0" * 64
        lock.write_text(json.dumps(broken))
        result = subprocess.run(command + ["--development"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("release image and test fixture disagree", result.stderr)
        self.assertFalse(output.exists())

    def test_application_import_requires_the_requested_sql_revision_and_a_real_node(self):
        stage = self.root.parent
        (stage / "application").symlink_to(self.app)
        kind = stage / "kind"
        kind.write_text('#!/bin/sh\ntest "$*" = "get nodes --name pair"\n')
        kind.chmod(0o700)
        output = stage / "env"
        env = dict(os.environ, PATH=str(stage) + ":" + os.environ["PATH"],
                   GITHUB_ENV=str(output), RUNNER_TEMP=str(stage))
        command = [sys.executable, ROOT / "scripts/ci/load-candidate-archives.py",
                   "--application-only", "--cluster", "pair"]
        for sha, error in (("b" * 40, "application checkout differs from requested image revision"),
                           (self.revision, "no Kind nodes")):
            with self.subTest(sha=sha):
                result = subprocess.run(command, cwd=stage, env={**env, "APP_SHA": sha},
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse((stage / "fixture").exists())
                self.assertFalse(output.exists() and output.read_text())

    def test_packaged_quickstart_mounts_development_sql_and_images_with_release_checks_enabled(self):
        select = runpy.run_path(str(ROOT / "scripts/quickstart/tests/real-packaged-stack.py"))["select_packaged_inputs"]
        self.update()
        lock = validate(self.root)
        for name in SERVICES:
            lock["images"][name].update(repository="localhost/permesi-candidate/" + name, tag=self.revision)
        values = {**{name: {} for name in SERVICES}, "quickstart": {"bootstrap": {}}}
        select(values, lock, ["candidate-sql"], release_openbao=True)
        self.assertEqual(values["quickstart"]["bootstrap"], {})
        lock["chartRevision"] = "a" * 40
        select(values, lock, ["candidate-sql"], release_openbao=True)
        self.assertEqual(values["quickstart"]["bootstrap"]["schema"], {
            "sourceUrl": "", "sha256": "", "revision": self.revision, "existingConfigMaps": ["candidate-sql"]})
        for name in SERVICES:
            self.assertEqual(values[name]["image"], {**lock["images"][name], "pullPolicy": "Never"})

    def test_revision_digest_and_archive_mismatch_leave_all_files_unchanged(self):
        for overrides in ({"revision": "d" * 40}, {"digests": {"permesi": self.digests["permesi"]}},
                          {"version": "$(touch sentinel)"}, {"version": "0.4.8"}):
            with self.subTest(overrides=overrides):
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    self.update(**overrides)
                self.assertEqual(self.snapshot(), before)
        self.make_archive(b"SELECT 2;\n")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.update()
        self.assertEqual(self.snapshot(), before)

    def test_stale_fixture_and_dirty_sql_checkout_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "disagree"):
            validate(self.root)
        before = self.snapshot()
        (self.app / "db/sql/00_init.sql").write_text("SELECT 3;\n")
        with self.assertRaisesRegex(ValueError, "clean"):
            self.update()
        self.assertEqual(self.snapshot(), before)

    def test_unsafe_and_duplicate_sql_archive_members_are_rejected_before_mutation(self):
        for member_name, duplicate in ((f"permesi-{self.revision}/db/sql/../00_init.sql", False),
                                       (f"permesi-{'f' * 40}/db/sql/00_init.sql", False),
                                       (f"permesi-{self.revision}/db/sql/00_init.sql", True)):
            with self.subTest(member_name=member_name, duplicate=duplicate):
                with tarfile.open(self.archive, "w:gz") as archive:
                    for _ in range(2 if duplicate else 1):
                        info = tarfile.TarInfo(member_name)
                        info.size = 10
                        archive.addfile(info, io.BytesIO(b"SELECT 1;\n"))
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    self.update()
                self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
