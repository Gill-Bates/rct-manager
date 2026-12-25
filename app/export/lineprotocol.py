#!/usr/bin/env python3
#
# app/export/lineprotocol.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""InfluxDB line protocol, accepted by InfluxDB 2 (/api/v2/write) and QuestDB (/write)."""

import math
from collections.abc import Iterable, Mapping

from gillbates_influxdb_client import batch_lines, format_line
from gillbates_questdb_client import format_questdb_line

from app.core.config import DbType

MAX_LINES_PER_BATCH = 500


def build_lines(
    samples: Iterable[tuple[str, Mapping[str, str], float]],
    measurement: str,
    timestamp_ns: int,
    *,
    db_type: DbType = DbType.INFLUXDB_V2,
) -> list[str]:
    """One line per distinct tag set; every series becomes a float field of that line."""
    formatter = {DbType.INFLUXDB_V2: format_line, DbType.QUESTDB: format_questdb_line}[db_type]
    grouped: dict[tuple[tuple[str, str], ...], dict[str, float]] = {}
    for series, tags, value in samples:
        if not math.isfinite(value):
            continue
        key = tuple(sorted((k, v) for k, v in tags.items() if v != ""))
        # Every metric is a float column, including integer-valued counters.
        grouped.setdefault(key, {})[series] = float(value)
    return [
        formatter(measurement, dict(tags), dict(sorted(fields.items())), timestamp_ns)
        for tags, fields in sorted(grouped.items())
    ]


def batches(lines: list[str], size: int = MAX_LINES_PER_BATCH) -> list[str]:
    return batch_lines(lines, size=size)
