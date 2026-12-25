#!/usr/bin/env python3
#
# tests/test_ci_triggers.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Code CI selection must not rebuild unchanged branches or documentation-only updates."""

import fnmatch
import re
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"


def code_paths() -> list[str]:
    source = WORKFLOW.read_text(encoding="utf-8")
    block = source.split("paths: &code_paths\n", 1)[1].split("  pull_request:", 1)[0]
    return re.findall(r"^      - '([^']+)'$", block, re.MULTILINE)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ([], False),
        (["README.md", "AGENTS.md", "docs/getting-started.md", "zensical.toml"], False),
        (["docs/stylesheets/custom.css", "docs/assets/overview.svg"], False),
        (["app/admin/static/js/app.js", "docs/api.md"], True),
        (["app/admin/prompts/system.md"], True),
        (["tests/fixtures/expected.md"], True),
        (["tools/build.md"], True),
        (["docker/Dockerfile", ".dockerignore"], True),
        (["pyproject.toml", "uv.lock", "package-lock.json"], True),
        ([".github/workflows/docs-build.yml"], True),
        (["CHANGELOG.md", "LICENSE"], True),
    ],
)
def test_ci_keeps_code_and_artifact_inputs_but_ignores_documentation(paths, expected):
    selected = []
    for path in paths:
        included = False
        for pattern in code_paths():
            exclude = pattern.startswith("!")
            glob = pattern.removeprefix("!")
            matches = fnmatch.fnmatchcase(path, glob)
            if glob.startswith("**/"):
                matches |= fnmatch.fnmatchcase(path, glob.removeprefix("**/"))
            if matches:
                included = not exclude
        selected.append(included)
    assert any(selected) is expected


def test_branch_creation_skips_the_gate_while_existing_code_pushes_and_manual_runs_keep_it():
    source = WORKFLOW.read_text(encoding="utf-8")
    assert "    paths: *code_paths\n" in source.split("  pull_request:", 1)[1]
    gate = source.split("  gate:\n", 1)[1].split("  browser:\n", 1)[0]
    assert "    if: github.event_name != 'push' || !github.event.created\n" in gate
    browser = source.split("  browser:\n", 1)[1]
    assert "    needs: gate\n" in browser
    assert "  workflow_dispatch:\n" in source
