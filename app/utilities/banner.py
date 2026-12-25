#!/usr/bin/env python3
#
# app/utilities/banner.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Startup banner, rendered by the shared logging package."""

import os
import platform
import sys
from threading import Thread

import gillbates_github_release_checker
import gillbates_logging

from app import __build__, __version__

_WORDMARK = r"""
          _                                                     
 _ __ ___| |_       _ __ ___   __ _ _ __   __ _  __ _  ___ _ __ 
| '__/ __| __|     | '_ ` _ \ / _` | '_ \ / _` |/ _` |/ _ \ '__|
| | | (__| |_   _  | | | | | | (_| | | | | (_| | (_| |  __/ |   
|_|  \___|\__| (_) |_| |_| |_|\__,_|_| |_|\__,_|\__, |\___|_|   
                                                |___/
""".strip("\n")


_TAGLINE = "Powerful Management tool for your RCT Inverter"
_REPOSITORY = "Gill-Bates/rct-manager"
_RELEASE_DEADLINE = 5.0


def _build_date() -> str:
    """Day part of the image build timestamp, or '' outside an image."""
    return os.environ.get("BUILD_DATE", "").strip().split("T", 1)[0].replace("unknown", "")


def environment() -> str:
    """Runtime line kept as a log record: it is data, not decoration."""
    return f"Python {platform.python_version()} on {platform.system()} {platform.machine()}"


def print_banner() -> None:
    """Print the startup banner and an available release-check result to stdout.

    An unwritable stdout is ignored: a cosmetic banner must not take the gateway down.
    """
    built = _build_date()
    notes = [f"built {built}"] if built else []
    notes.append("(C) 2026 by Gill-Bates (https://github.com/Gill-Bates/docker-repo)")
    try:
        gillbates_logging.print_app_banner(
            _WORDMARK, _TAGLINE, version=__version__, git_sha=__build__, notes=notes, release_check=False
        )
        notices: list[str] = []
        use_color = gillbates_logging.supports_color(sys.stdout)

        def lookup() -> None:
            status = gillbates_github_release_checker.release_status(__version__, _REPOSITORY)
            if notice := status.notice(use_color=use_color):
                notices.append(notice)

        # A daemon and deadline also bound DNS resolution, which can outlast the HTTP timeout.
        worker = Thread(target=lookup, daemon=True)
        worker.start()
        worker.join(_RELEASE_DEADLINE)
        if not worker.is_alive() and notices:
            sys.stdout.write(notices[0] + "\n\n")
            sys.stdout.flush()
    except OSError, ValueError:
        pass


__all__ = ["environment", "print_banner"]
