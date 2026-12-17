#!/usr/bin/env python3
#
# app/utilities/banner.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Startup banner and version resolution.

A centred wordmark, the version and the copyright line below it, cyan on a
terminal and plain everywhere else. It is written straight to stdout rather than
through the logger, so the art carries no timestamp and no level prefix.
"""

import functools
import os
import platform

from gillbates_logging import print_banner as _print_banner
from gillbates_logging import render_banner

from app import __build__, __version__

_WORDMARK = r"""
          _                                                     
 _ __ ___| |_       _ __ ___   __ _ _ __   __ _  __ _  ___ _ __ 
| '__/ __| __|     | '_ ` _ \ / _` | '_ \ / _` |/ _` |/ _ \ '__|
| | | (__| |_   _  | | | | | | (_| | | | | (_| | (_| |  __/ |   
|_|  \___|\__| (_) |_| |_| |_|\__,_|_| |_|\__,_|\__, |\___|_|   
                                                |___/
""".strip("\n")


@functools.cache
def resolve_version() -> str:
    """Version from pyproject.toml via app.__version__ — the single source the app runs from.

    The app runs from source (only dependencies are pip-installed, see app/__init__.py), so
    installed distribution metadata can be a stale frozen value from an earlier editable install.
    Reading __version__ keeps the banner and the startup log in step with the application footer.
    """
    return __version__


@functools.cache
def build_info() -> str:
    """Short commit of the image build, or 'dev' outside one."""
    return __build__


@functools.cache
def build_date() -> str:
    """Day part of the image build timestamp, or '' outside an image."""
    return os.environ.get("BUILD_DATE", "").strip().split("T", 1)[0].replace("unknown", "")


def _banner_parts() -> tuple[str, list[str]]:
    built = build_date()
    title = f"RCT Power REST gateway v{resolve_version()} ({build_info()})"
    return title + (f"  -  built {built}" if built else ""), [
        "(C) 2026 by Gill-Bates (https://github.com/Gill-Bates/docker-repo)"
    ]


def banner() -> str:
    """The banner as one block: wordmark plus centred text lines."""
    title, details = _banner_parts()
    return "\n" + render_banner(_WORDMARK, title, details)


def environment() -> str:
    """Runtime line kept as a log record: it is data, not decoration."""
    return f"Python {platform.python_version()} on {platform.system()} {platform.machine()}"


def print_banner() -> None:
    """Write the banner to stdout, coloured only on a compatible terminal.

    Never raises: a cosmetic banner must not be able to take the gateway down.
    """
    try:
        title, details = _banner_parts()
        _print_banner(_WORDMARK, title, details)
    except Exception:  # noqa: BLE001, S110  # closed stdout or encoding glitches must not break startup
        pass


__all__ = ["banner", "build_date", "build_info", "environment", "print_banner", "resolve_version"]
