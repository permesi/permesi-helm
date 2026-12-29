"""Check that the upgrade notes name what an upgrade needs, on real releases and on a small application."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("release_notes", ROOT / "scripts/ci/release-notes.py")
notes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notes)
PERMESI, GENESIS = notes.SCHEMAS["Permesi"], notes.SCHEMAS["Genesis"]


class ChartChanges(unittest.TestCase):
    def test_required_removed_and_emptied_values_are_found(self):
        """0.7.16 required names of the instance, which its notes did not say."""
        found = "\n".join(notes.required_changes(ROOT, "v0.7.15", "v0.7.16"))
        for expected in ("permesi: permesi: admission.issuer is required", "web: runtimeConfig.allowBuildDefaults was removed",
                         "permesi: auth.opaqueServerId has no default any more",
                         "web: ingress.hosts has no default any more"):
            self.assertIn(expected, found)

    def test_a_version_update_needs_no_change(self):
        self.assertEqual(notes.required_changes(ROOT, "v0.7.16", "v0.7.17"), [])

    def test_a_release_without_its_section_is_refused(self):
        original = notes.required_changes, notes.section
        self.addCleanup(lambda: (setattr(notes, "required_changes", original[0]), setattr(notes, "section", original[1])))
        notes.required_changes = lambda *_: ["permesi: auth.oidcIssuer is required"]
        notes.section = lambda *_: ""
        with self.assertRaisesRegex(ValueError, "Upgrading from 0.7.15"):
            notes.check(ROOT, "0.7.15")
        notes.section = lambda *_: "Set it."
        self.assertEqual(notes.check(ROOT, "0.7.15"), "Set it.")

    def test_unreleased_work_is_compared_with_the_newest_release(self):
        with tempfile.TemporaryDirectory() as directory:
            commit = ("-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
                      "commit", "-q", "--allow-empty", "-m", "change")
            notes.git(directory, "init", "-q")
            for tag in ("v0.7.9", "v0.7.10"):
                notes.git(directory, *commit)
                notes.git(directory, "tag", "--no-sign", tag)
            self.assertEqual(notes.latest_release(directory), "0.7.10")
            self.assertEqual(notes.latest_release(directory, before_this_commit=True), "0.7.9")
            notes.git(directory, *commit)
            self.assertEqual(notes.latest_release(directory, before_this_commit=True), "0.7.10")

    def test_a_section_belongs_to_one_version_and_needs_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "UPGRADING.md").write_text(
                "# Upgrading\n\n## Upgrading from 0.7.1\n\n## Upgrading from 0.7.15\n\nSet `a`.\n\n### More\n\nb\n")
            self.assertEqual(notes.section(root, "0.7.1"), "")
            self.assertEqual(notes.section(root, "0.7.15"), "Set `a`.\n\n### More\n\nb")
            self.assertEqual(notes.section(root, "0.7"), "")


class ApplicationChanges(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name)
        notes.git(self.app, "init", "-q")
        self.first = self.commit({PERMESI: self.schema(4), GENESIS: "-- no revision yet\n", "db/sql/cron_jobs.sql": "a",
                                  f"{notes.MODULE}/main.tf": "a", f"{notes.MODULE}/README.md": "a"})

    @staticmethod
    def schema(revision):
        return f"IF EXISTS (SELECT FROM schema_revisions WHERE revision > {revision}) THEN\n"

    def commit(self, files):
        for name, text in files.items():
            (self.app / name).parent.mkdir(parents=True, exist_ok=True)
            (self.app / name).write_text(text)
        notes.git(self.app, "add", ".")
        notes.git(self.app, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                  "-c", "commit.gpgsign=false", "commit", "-qm", "change")
        return notes.git(self.app, "rev-parse", "HEAD").strip()

    def changes(self, files):
        second = self.commit(files)
        return "\n".join(notes.app_changes(self.app, ("0.7.1", self.first), ("0.7.2", second)))

    def test_a_new_schema_revision_needs_the_sql_first(self):
        text = self.changes({PERMESI: self.schema(5)})
        self.assertIn("**Apply the Permesi SQL before the new version starts**", text)
        self.assertIn("from revision 4 to 5", text)
        self.assertIn("/blob/0.7.2/SETUP.md#upgrading-the-database", text)
        self.assertIn("The OpenBao module did not change", text)
        self.assertIn("No Genesis SQL is needed: its schema did not change.", text)

    def test_genesis_says_whether_its_own_database_needs_sql(self):
        text = self.changes({GENESIS: self.schema(1), "db/sql/upgrade_genesis.sql": "a"})
        self.assertIn("**Apply the Genesis SQL before the new version starts**: the schema goes from no recorded revision to 1.", text)
        self.assertIn("No Permesi SQL is needed", text)
        self.assertNotIn("Other SQL files", text)
        self.first = notes.git(self.app, "rev-parse", "HEAD").strip()
        self.assertIn("No Genesis SQL is needed: the schema stays at revision 1.", self.changes({"a": "a"}))
        self.assertIn("goes from revision 1 to 2", self.changes({GENESIS: self.schema(2)}))
        with self.assertRaises(ValueError):
            self.changes({GENESIS: "-- lost its revision\n"})

    def test_a_changed_schema_without_a_revision_is_never_called_unchanged(self):
        self.assertIn("`01_genesis.sql` changed", self.changes({GENESIS: "-- something else\n"}))
        text = self.changes({PERMESI: self.schema(4) + "CREATE TABLE forgotten ();\n"})
        self.assertIn("`02_permesi.sql` changed without a new schema revision", text)
        self.assertNotIn("No Permesi SQL is needed", text)

    def test_other_sql_and_the_module_are_named(self):
        text = self.changes({"db/sql/cron_jobs.sql": "b", f"{notes.MODULE}/policies/new.hcl": "b"})
        self.assertIn("No Permesi SQL is needed: the schema stays at revision 4.", text)
        self.assertIn("`cron_jobs.sql`", text)
        self.assertIn("The OpenBao module changed", text)

    def test_text_about_the_module_is_not_a_change(self):
        text = self.changes({f"{notes.MODULE}/README.md": "b", f"{notes.MODULE}/tests/a.tftest.hcl": "b"})
        self.assertIn("The OpenBao module did not change", text)

    def test_an_unreadable_or_older_schema_is_an_error(self):
        for schema in (self.schema(3), "-- nothing\n", self.schema(5) + self.schema(6)):
            with self.subTest(schema=schema), self.assertRaises(ValueError):
                self.changes({PERMESI: schema})

    def test_a_missing_commit_is_an_error(self):
        with self.assertRaises(subprocess.CalledProcessError):
            notes.app_changes(self.app, ("0.7.1", self.first), ("0.7.2", "0" * 40))


if __name__ == "__main__":
    unittest.main()
