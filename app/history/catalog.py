#!/usr/bin/env python3
#
# app/history/catalog.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#
"""Logger series of the object catalog: every ``t_timeseries`` entry, grouped by family."""

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from gillbates_rct_protocol.catalog.registry import RegistryEntry
from gillbates_rct_protocol.types import DataType


class LoggerFamily(StrEnum):
    MINUTES = "minutes"
    DAY = "day"
    MONTH = "month"
    YEAR = "year"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class LoggerSeries:
    name: str
    object_id: int
    family: LoggerFamily


def family_of(name: str) -> LoggerFamily:
    """Family from the name prefix ``logger_<family>_``; unknown prefixes are ``other``."""
    parts = name.split("_", 2)
    if len(parts) == 3 and parts[0] == "logger":
        try:
            return LoggerFamily(parts[1])
        except ValueError:
            pass
    return LoggerFamily.OTHER


class HistoryCatalog:
    """All logger series of an object catalog, without a fixed limit on their number."""

    def __init__(self, entries: Iterable[RegistryEntry]) -> None:
        self._series = tuple(
            sorted(
                (
                    LoggerSeries(entry.name, entry.object_id, family_of(entry.name))
                    for entry in entries
                    if entry.response_type is DataType.TIMESERIES
                ),
                key=lambda series: series.object_id,
            )
        )

    def series(self) -> list[LoggerSeries]:
        return list(self._series)

    def catalog_hash(self) -> str:
        """Hash of the sorted object id list; a change starts rediscovery."""
        ids = ",".join(f"{series.object_id:08x}" for series in self._series)
        return hashlib.sha256(ids.encode("ascii")).hexdigest()
