#!/usr/bin/env python3
"""Validate release qualification pins and expose only their validated SQL revision."""
import argparse
import re
from pathlib import Path
import sys

from release_fixture import ROOT, SHA, validate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--development", action="store_true",
                        help="Select the coordinated development application after checking release pins")
    args = parser.parse_args()
    try:
        lock = validate(args.root)
        revision = lock["appRevision"]
        if args.development:
            revision = (args.root / "scripts/ci/development-app-revision").read_text().strip()
            if not re.fullmatch(SHA, revision):
                raise ValueError("development application pin must be a full commit SHA")
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"release fixture: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.github_output:
        with args.github_output.open("a") as output:
            output.write("app_revision=" + revision + "\n")
    print("Release fixture matches application images and SQL revision " + lock["appRevision"])
    if args.development:
        print("Selected development application source, images and SQL revision " + revision)


if __name__ == "__main__":
    main()
