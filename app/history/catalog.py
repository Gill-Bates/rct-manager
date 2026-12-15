#!/usr/bin/env python3
#
# app/history/catalog.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Logger series of the object catalog: every ``t_timeseries`` entry, grouped by family."""

import hashlib
from collections.abc import Iterable

from gillbates_rct_history import LoggerSeries, family_of
from gillbates_rct_protocol.catalog.registry import RegistryEntry
from gillbates_rct_protocol.types import DataType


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
