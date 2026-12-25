#!/usr/bin/env python3
#
# tools/docs_nav_check.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Fail on documentation pages missing from nav and on absolute Markdown links."""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

# Copied into docs/ by the docs workflow just before the build.
GENERATED = {"changelog.md", "license.md"}


def nav_paths(entry: object) -> set[str]:
    if isinstance(entry, str):
        return {entry}
    items = entry.values() if isinstance(entry, dict) else entry
    return set().union(*(nav_paths(item) for item in items))


def main() -> int:
    project = tomllib.loads(Path("zensical.toml").read_text(encoding="utf-8"))["project"]
    docs = Path(project["docs_dir"])
    listed = nav_paths(project["nav"])
    # Only the nav check skips these; exclude_docs entries are matched as literal page paths.
    excluded = set(project.get("exclude_docs", "").split())
    errors = []
    for page in sorted(docs.rglob("*.md")):
        name = page.relative_to(docs).as_posix()
        if page.name == "AGENTS.md" or name in GENERATED:
            continue
        if name not in listed and name not in excluded:
            errors.append(f"{name}: not listed in nav")
        if re.search(r"\]\(/", page.read_text(encoding="utf-8")):
            errors.append(f"{name}: absolute link")
    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
