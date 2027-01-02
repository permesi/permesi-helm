#!/usr/bin/env python3
"""Write the "Before you upgrade" section of a chart release, or check that it can be written.

Usage: release-notes.py check | write

Both compare the working tree with the latest released charts. Values that worked there must still
work here. If one doesn't, or a value was removed or lost its default, UPGRADING.md needs a section
"## Upgrading from X.Y.Z" that says what to change. `write` also reads the SQL and the OpenBao module
of both Permesi versions and prints the section. It never guesses: what can't be compared is an error.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHARTS = ("permesi", "genesis", "web", "permesi-stack")
# The web chart has no values of its own to try; the umbrella renders it.
RENDERED = ("permesi", "genesis", "permesi-stack")
# The umbrella chart takes the quickstart chart from its place in the repository.
PARTS = ("charts", "docs/examples", "scripts/quickstart/chart")
APP = "https://github.com/permesi/permesi"
# Each service has a database of its own, whose schema records a revision.
SCHEMAS = {"Permesi": "db/sql/02_permesi.sql", "Genesis": "db/sql/01_genesis.sql"}
# What an upgrade of the two schemas already includes.
UPGRADE = {*SCHEMAS.values(), "db/sql/README.md", "db/sql/act_as_owner.sql", "db/sql/upgrade_steps.sql",
           *(f"db/sql/{file}.sql" for name in map(str.lower, SCHEMAS)
             for file in (f"upgrade_{name}", f"upgrade_{name}_body", f"try_upgrade_{name}", f"verify_{name}"))}
MODULE = "openbao/contrib/opentofu"


def git(root, *args):
    return subprocess.run(["git", "-C", root, *args], check=True, capture_output=True, text=True).stdout


def latest_release(root, before_this_commit=False):
    """Return the latest chart release, such as 0.7.17, optionally ignoring a tag on this commit."""
    released = git(root, "tag", "--points-at", "HEAD", "--list", "v[0-9]*").strip()
    start = "HEAD^" if before_this_commit and released else "HEAD"
    return git(root, "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", start).strip().removeprefix("v")


def export(root, revision, target):
    """Copy the charts and their example values from a commit, or from the working tree without one."""
    target.mkdir()
    if revision is None:
        for part in PARTS:
            shutil.copytree(root / part, target / part)
        return
    archive = subprocess.run(["git", "-C", root, "archive", revision, *PARTS], check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", target], input=archive, check=True, capture_output=True)


def render(root, chart, files):
    """Return the error of `helm template`, or None when the values work."""
    command = ["helm", "template", "permesi", root / "charts" / chart, "--namespace", "permesi",
               "--kube-version", "1.32.2"]
    for file in files:
        command += ["-f", file]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode == 0:
        return None
    lines = result.stderr.strip().splitlines()
    return next((line for line in lines if line.startswith("Error:")), "unknown error").rsplit("): ", 1)[-1]


def value_sets(root, chart):
    """List the values files a release was tested with, alone and on top of its basic ones."""
    directory = root / "charts" / chart
    files = [*directory.glob("ci/*.yaml"), *directory.glob("tests/*values*.yaml"), *directory.glob("examples/*.yaml")]
    if chart == "permesi-stack":
        files += (root / "docs/examples").glob("*.yaml")
    base = directory / "ci/ct-values.yaml"
    sets = [[file] for file in files]
    return sets + [[base, file] for file in files if base.exists() and file != base]


def broken_values(old, new):
    """Render what worked with the old charts and return the errors of the new ones."""
    for root in (old, new):
        subprocess.run(["helm", "dependency", "update", "--skip-refresh", root / "charts/permesi-stack"],
                       check=True, capture_output=True)
    cases = [(chart, files) for chart in RENDERED for files in value_sets(old, chart)]
    with ThreadPoolExecutor(8) as pool:
        worked = [case for case, error in zip(cases, pool.map(lambda c: render(old, *c), cases)) if error is None]
        errors = list(pool.map(lambda c: render(new, *c), worked))
    missing = set(RENDERED) - {chart for chart, _ in worked}
    if missing:
        raise ValueError(f"no values of the previous release work for {', '.join(sorted(missing))}")
    return sorted({f"{chart}: {error}" for (chart, _), error in zip(worked, errors) if error})


def defaults(values, prefix=""):
    """Flatten the default values to a path and value each."""
    flat = {}
    for key, value in (values or {}).items():
        path = f"{prefix}{key}"
        flat[path] = value
        if isinstance(value, dict):
            flat |= defaults(value, path + ".")
    return flat


def lost_defaults(old, new):
    """Return values that were removed, or that had a default and are empty now."""
    lost = []
    for chart in CHARTS:
        before, after = (defaults(yaml.safe_load((root / "charts" / chart / "values.yaml").read_text()))
                         for root in (old, new))
        for path, value in before.items():
            if path not in after:
                lost.append(f"{chart}: {path} was removed")
            elif value not in (None, "", [], {}) and after[path] in (None, "", [], {}):
                lost.append(f"{chart}: {path} has no default any more")
    return lost


def section(root, version):
    """Return the text below "## Upgrading from VERSION" in UPGRADING.md, or an empty string."""
    text = (root / "UPGRADING.md").read_text()
    found = re.search(rf"^## Upgrading from {re.escape(version)}[ \t]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return found[1].strip() if found else ""


def required_changes(root, old, new=None):
    """List what the values of one commit need for another, by default for the working tree."""
    with tempfile.TemporaryDirectory() as directory:
        before, after = Path(directory, "old"), Path(directory, "new")
        export(root, old, before)
        export(root, new, after)
        return broken_values(before, after) + lost_defaults(before, after)


def check(root, previous):
    """Return the written section, and refuse a release that needs one and has none."""
    changes = required_changes(root, f"v{previous}")
    text = section(root, previous)
    if changes and not text:
        raise ValueError("\n".join([
            f"Values that work with chart {previous} need a change now:",
            *(f"  {change}" for change in changes),
            f'Say what to do in UPGRADING.md under "## Upgrading from {previous}".']))
    return text


def app_release(lock):
    return lock["images"]["permesi"]["tag"], lock["appRevision"]


def fetch_app(target, revisions):
    """Fetch only the trees of both commits; Git gets single files when they are read."""
    git(target, "init", "-q")
    git(target, "remote", "add", "origin", f"{APP}.git")
    git(target, "fetch", "-q", "--depth=1", "--filter=blob:none", "origin", *revisions)


def schema_revision(app, revision, schema):
    """Read the schema revision a version installs; None for one from before revisions existed."""
    found = re.findall(r"schema_revisions WHERE revision > (\d+)", git(app, "show", f"{revision}:{schema}"))
    if len(set(found)) > 1:
        raise ValueError(f"{schema} at {revision} names several schema revisions")
    return int(found[0]) if found else None


def schema_change(app, service, old, new):
    """Say whether an existing database of one service needs SQL, and what has to stop meanwhile."""
    schema = SCHEMAS[service]
    (_, old_sha), (new_tag, new_sha) = old, new
    before, after = (schema_revision(app, sha, schema) for sha in (old_sha, new_sha))
    guide = f"{APP}/blob/{new_tag}/SETUP.md#upgrading-the-database"
    if before is not None and (after is None or after < before):
        raise ValueError(f"unexpected {service} schema revision {before} -> {after}")
    if before == after and git(app, "diff", "--name-only", old_sha, new_sha, "--", schema):
        # Maybe only a comment, but nobody recorded that.
        return (f"`{Path(schema).name}` changed without a new schema revision. The Permesi release notes say "
                f"whether an existing {service} database needs it.")
    if after is None:
        return f"No {service} SQL is needed: its schema did not change."
    if before != after:
        found = "no recorded revision" if before is None else f"revision {before}"
        return (f"**Apply the {service} SQL before the new version starts**: the schema goes from {found} "
                f"to {after}. {service} must be stopped meanwhile. See [upgrading the database]({guide}).")
    return f"No {service} SQL is needed: the schema stays at revision {after}."


def app_changes(app, old, new):
    """Say in full sentences what the SQL and the OpenBao module of two Permesi versions need."""
    (_, old_sha), (new_tag, new_sha) = old, new
    changed = set(git(app, "diff", "--name-only", "--no-renames", old_sha, new_sha, "--",
                      "db/sql", MODULE).split())
    lines = [f"- {schema_change(app, service, old, new)}" for service in SCHEMAS]
    others = sorted(Path(file).name for file in changed if file.startswith("db/sql/") and file not in UPGRADE)
    if others:
        names = ", ".join(f"`{name}`" for name in others)
        lines.append(f"- Other SQL files changed: {names}. They record no revision; the Permesi release notes "
                     "say whether an existing database needs them.")
    module = [file for file in changed if file.startswith(MODULE + "/") and
              file.removeprefix(MODULE + "/").split("/")[0] not in ("README.md", "tests")]
    lines.append(f"- The OpenBao module changed. Apply [the one of Permesi {new_tag}]({APP}/tree/{new_tag}/{MODULE}) "
                 "before the new version starts." if module else "- The OpenBao module did not change.")
    return lines


def write(root):
    previous = latest_release(root, before_this_commit=True)
    values = check(root, previous)
    old = app_release(json.loads(git(root, "show", f"v{previous}:scripts/quickstart/lock.json")))
    new = app_release(json.loads((root / "scripts/quickstart/lock.json").read_text()))
    lines = [f"## Before you upgrade from {previous}", ""]
    lines += [values, ""] if values else ["- No value has to change."]
    if old == new:
        lines.append(f"- Permesi stays at {new[0]}: no SQL is needed and the OpenBao module did not change.")
    else:
        with tempfile.TemporaryDirectory() as app:
            fetch_app(app, [old[1], new[1]])
            lines += app_changes(app, old, new)
    lines.append(f"- [Release notes of Permesi {new[0]}]({APP}/releases/tag/{new[0]})")
    return "\n".join(lines)


if __name__ == "__main__":
    if sys.argv[1:] not in (["check"], ["write"]):
        sys.exit(__doc__)
    try:
        if sys.argv[1] == "write":
            print(write(ROOT))
        else:
            base = latest_release(ROOT)
            check(ROOT, base)
            print(f"The upgrade notes from chart {base} are complete.")
    except subprocess.CalledProcessError as error:
        output = error.stderr if isinstance(error.stderr, str) else (error.stderr or b"").decode(errors="replace")
        sys.exit(f"{error}\n{output}")
    except ValueError as error:
        sys.exit(str(error))
