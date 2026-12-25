#!/usr/bin/env python3
#
# tests/test_install_trivy.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Checksum gate of tools/install_trivy.py."""

import hashlib
import io
import tarfile

import install_trivy as it


def archive(tmp_path, name="trivy"):
    path = tmp_path / "t.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo(name)
        info.size = 3
        tar.addfile(info, io.BytesIO(b"bin"))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def run(path, digest, tmp_path):
    return it.main(["--version", "0.70.0", "--sha256", digest, "--dest", str(tmp_path / "bin"), "--archive", str(path)])


def test_matching_checksum_installs_the_binary(tmp_path):
    path, digest = archive(tmp_path)
    assert run(path, digest, tmp_path) == 0
    assert (tmp_path / "bin" / "trivy").read_bytes() == b"bin"


def test_checksum_mismatch_installs_nothing(tmp_path):
    path, _ = archive(tmp_path)
    assert run(path, "0" * 64, tmp_path) == 1
    assert not (tmp_path / "bin" / "trivy").exists()


def test_archive_without_the_binary_fails(tmp_path):
    path, digest = archive(tmp_path, name="other")
    assert run(path, digest, tmp_path) == 1
