#!/usr/bin/env python3
#
# tests/test_questdb_admin.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""QuestDB provisioning SQL: presets, raw/total retention, administrator TTLs preserved."""

import json
import re
from pathlib import Path

import pytest
from gillbates_questdb_client import exec_target_bytes
from gillbates_rct_protocol.catalog import shipped_registry_path
from gillbates_rct_protocol.catalog.registry import RegistryCatalog

from app.export.questdb_admin import (
    MAX_STATEMENT_BYTES,
    PRESETS,
    STATE_TABLE,
    QuestDbProvisioner,
    effective_raw_days,
    rollup_for,
)
from app.observability.names import prometheus_name

_ROOT = Path(__file__).resolve().parents[1]

COLUMNS = {"timestamp": "TIMESTAMP", "device": "SYMBOL", "rct_grid_power": "DOUBLE", "rct_api_requests_total": "DOUBLE"}
BASE_TXN = 5


@pytest.fixture(autouse=True)
def _no_catch_up_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gillbates_questdb_client.retention.time.sleep", lambda _seconds: None)


def _plan(preset: str, columns: dict[str, str]) -> list[tuple[str, str]]:
    return [(view.name, view.ddl) for view in rollup_for("rct", PRESETS[preset].rollup_interval).plan(columns)]


def _view(preset: str, columns: dict[str, str]) -> str:
    return _plan(preset, columns)[0][0]


_LITERAL = re.compile(r"= '((?:[^']|'')*)'")


class FakeQuestDb:
    """Statement-level fake of the QuestDB metadata the retention engine reads."""

    def __init__(self, ttl=(0, ""), recorded=None, columns=COLUMNS, preexisting=(), lagging=()) -> None:
        self.ttl, self.recorded, self.columns = ttl, recorded, columns
        self.views: dict[str, None] = dict.fromkeys(preexisting)
        self.lagging = set(lagging)
        self.sql: list[str] = []

    def __call__(self, sql: str) -> list:
        self.sql.append(sql)
        if sql.startswith("CREATE MATERIALIZED VIEW"):
            self.views[re.search(r'IF NOT EXISTS "([^"]+)"', sql).group(1)] = None
        elif "table_columns" in sql:
            return [[k, v] for k, v in self.columns.items()]
        elif "sequencerTxn" in sql:
            return [[BASE_TXN]]
        elif "refresh_base_table_txn" in sql:
            return [
                [n, "rct", "valid", BASE_TXN - 1 if n in self.lagging else BASE_TXN, "2026-10-01T00:00:00Z"]
                for n in self.views
            ]
        elif "materialized_views()" in sql:
            return [[n] for n in self.views]
        elif "ttlValue" in sql:
            return [[self.ttl[0], self.ttl[1], 7]] if _LITERAL.search(sql).group(1) == "rct" else [[0, "", 8]]
        elif "LATEST ON" in sql:
            owned = self.recorded is not None and "'rct'" in sql.split("AND object =")[1]
            return [[self.recorded, None, "", ""]] if owned else []
        return []

    def altered(self) -> list[str]:
        return [s for s in self.sql if s.startswith("ALTER")]


def test_presets_and_effective_raw_days() -> None:
    assert PRESETS["low"].raw_retention_days == 30 and PRESETS["medium"].raw_retention_days == 7
    assert (PRESETS["high"].raw_retention_days, PRESETS["high"].rollup_interval) == (1, "5m")
    assert effective_raw_days("off", 5, 100) is None
    assert effective_raw_days("manual", 5, 100) == 5
    with pytest.raises(ValueError, match="requires raw retention days"):
        effective_raw_days("manual", None, 100)
    assert effective_raw_days("medium", None, 100) == 7
    assert effective_raw_days("medium", 20, 100) == 20  # explicit value overrides the preset
    assert effective_raw_days("low", None, 10) == 10  # preset default never exceeds the total
    assert effective_raw_days("low", None, 0) == 30


def test_explicit_raw_above_total_is_clamped_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    """An explicit preset raw value above total is clamped to total, and the clamp is observable."""
    with caplog.at_level("WARNING", logger="app.export.questdb_admin"):
        assert effective_raw_days("medium", 200, 90) == 90  # raw never exceeds total
    assert any(
        record.levelname == "WARNING" and "clamping raw retention" in record.getMessage() for record in caplog.records
    )
    # An explicit value at or below total keeps its value and emits no clamp warning.
    caplog.clear()
    with caplog.at_level("WARNING", logger="app.export.questdb_admin"):
        assert effective_raw_days("medium", 20, 90) == 20
    assert not caplog.records


def test_rollup_ddl() -> None:
    (view, ddl), = _plan("medium", COLUMNS)
    assert re.fullmatch(r"rct_rollup_1m_v[0-9a-f]{10}", view)
    assert f'CREATE MATERIALIZED VIEW IF NOT EXISTS "{view}" WITH BASE "rct" REFRESH IMMEDIATE' in ddl
    assert 'avg("rct_grid_power") AS "rct_grid_power_avg"' in ddl
    assert 'last("rct_api_requests_total") AS "rct_api_requests_total_last"' in ddl
    assert '"rct_api_requests_total_avg"' not in ddl
    assert "SAMPLE BY 1m ALIGN TO CALENDAR" in ddl and '"device"' in ddl
    assert _view("high", COLUMNS).startswith("rct_rollup_5m_v")
    with pytest.raises(ValueError):
        _plan("low", {"timestamp": "TIMESTAMP"})


def test_view_name_changes_with_the_column_set() -> None:
    other = {**COLUMNS, "rct_grid_frequency": "DOUBLE"}
    assert _view("medium", COLUMNS) != _view("medium", other)
    assert _view("medium", COLUMNS) == _view("medium", dict(COLUMNS))  # stable for the same columns


def test_the_ledger_is_a_new_table_not_the_former_state_table() -> None:
    db = FakeQuestDb()
    assert QuestDbProvisioner(db, "rct", "off", None, 90).run()
    assert STATE_TABLE != "_rct_export_state"
    assert any(s.startswith(f'CREATE TABLE IF NOT EXISTS "{STATE_TABLE}"') for s in db.sql)
    assert not any("_rct_export_state" in s for s in db.sql)


def test_off_applies_total_retention_to_the_table() -> None:
    db = FakeQuestDb()
    assert QuestDbProvisioner(db, "rct", "off", None, 90).run()
    assert db.altered() == ['ALTER TABLE "rct" SET TTL 90 DAYS']


def test_manual_applies_only_explicit_raw_retention_without_a_rollup() -> None:
    db = FakeQuestDb()
    assert QuestDbProvisioner(db, "rct", "manual", 5, 90).run()
    assert db.altered() == ['ALTER TABLE "rct" SET TTL 5 DAYS']
    assert not any(sql.startswith("CREATE MATERIALIZED VIEW") for sql in db.sql)


def test_existing_administrator_ttl_is_kept() -> None:
    db = FakeQuestDb(ttl=(14, "DAY"))
    assert QuestDbProvisioner(db, "rct", "off", None, 90).run()
    assert db.altered() == []


def test_own_ttl_is_updated() -> None:
    db = FakeQuestDb(ttl=(14, "DAY"), recorded=14)
    QuestDbProvisioner(db, "rct", "off", None, 90).run()
    assert db.altered() == ['ALTER TABLE "rct" SET TTL 90 DAYS']


def test_a_ttl_without_a_ledger_record_is_kept_as_foreign_even_when_it_matches() -> None:
    """Fail-closed ownership: a TTL this service did not record belongs to the administrator and
    is never adopted, not even when its length equals the desired one.
    """
    db = FakeQuestDb(ttl=(90, "DAY"), recorded=None)
    assert QuestDbProvisioner(db, "rct", "off", None, 90).run()
    assert db.altered() == []
    assert not any(s.startswith("INSERT INTO") and "90" in s.split("VALUES")[1].split(",")[4] for s in db.sql)


def test_an_unreadable_ttl_unit_without_a_record_is_kept_not_overwritten() -> None:
    db = FakeQuestDb(ttl=(3, "FORTNIGHT"), recorded=None)
    assert QuestDbProvisioner(db, "rct", "off", None, 90).run()
    assert db.altered() == []


def test_an_own_recorded_ttl_that_already_matches_needs_no_reconcile() -> None:
    db = FakeQuestDb(ttl=(90, "DAY"), recorded=90)
    assert QuestDbProvisioner(db, "rct", "off", None, 90).run()
    assert db.altered() == []


def test_downsampling_sets_view_and_raw_ttl() -> None:
    db = FakeQuestDb()
    assert QuestDbProvisioner(db, "rct", "medium", 3, 90).run()
    view = _view("medium", COLUMNS)
    assert any(s.startswith("CREATE MATERIALIZED VIEW") for s in db.sql)
    assert db.altered() == [f'ALTER MATERIALIZED VIEW "{view}" SET TTL 90 DAYS', 'ALTER TABLE "rct" SET TTL 3 DAYS']


def test_rollup_view_follows_a_changed_column_set_and_keeps_the_old_view() -> None:
    """A metric added after a restart gets a new view name; the old view is never dropped."""
    first = FakeQuestDb()
    assert QuestDbProvisioner(first, "rct", "medium", 3, 90).run()
    extended = {**COLUMNS, "rct_new_metric": "DOUBLE"}
    old_view = _view("medium", COLUMNS)
    db = FakeQuestDb(columns=extended, preexisting=[old_view])
    assert QuestDbProvisioner(db, "rct", "medium", 3, 90).run()
    new_view = _view("medium", extended)
    assert new_view != old_view
    created = [s for s in db.sql if s.startswith("CREATE MATERIALIZED VIEW")]
    assert len(created) == 1 and f'"{new_view}"' in created[0] and '"rct_new_metric_avg"' in created[0]
    assert not any(s.startswith("DROP") for s in db.sql)


def test_raw_ttl_waits_for_a_current_view_and_for_data() -> None:
    view = _view("medium", COLUMNS)
    db = FakeQuestDb(lagging=[view])
    assert not QuestDbProvisioner(db, "rct", "medium", None, 90).run()
    assert 'ALTER TABLE "rct" SET TTL 7 DAYS' not in db.altered()
    empty = FakeQuestDb(columns={"timestamp": "TIMESTAMP", "device": "SYMBOL"})
    assert not QuestDbProvisioner(empty, "rct", "medium", None, 90).run()
    assert not any(s.startswith("CREATE MATERIALIZED") for s in empty.sql)


_CATALOG_VALUES = sorted(
    {prometheus_name(e) for e in RegistryCatalog.from_file(shipped_registry_path()).entries()}
)
CATALOG_COLUMNS = {
    "timestamp": "TIMESTAMP",
    **dict.fromkeys(("device", "endpoint", "state", "metric"), "SYMBOL"),
    **dict.fromkeys(_CATALOG_VALUES, "DOUBLE"),
}


def test_every_exec_request_for_the_whole_catalog_stays_under_the_budget() -> None:
    assert len(_CATALOG_VALUES) == 894
    assert MAX_STATEMENT_BYTES <= 32 * 1024 < 64 * 1024
    for preset in PRESETS:
        views = _plan(preset, CATALOG_COLUMNS)
        assert len(views) > 1
        assert all(exec_target_bytes(ddl) <= MAX_STATEMENT_BYTES for _, ddl in views)
    db = FakeQuestDb(columns=CATALOG_COLUMNS)
    assert QuestDbProvisioner(db, "rct", "medium", 3, 90).run()
    assert max(exec_target_bytes(sql) for sql in db.sql) <= MAX_STATEMENT_BYTES
    assert len(db.views) > 1


def test_raw_ttl_waits_until_every_shard_is_current() -> None:
    shards = [view for view, _ in _plan("medium", CATALOG_COLUMNS)]
    db = FakeQuestDb(columns=CATALOG_COLUMNS, lagging=[shards[-1]])
    provisioner = QuestDbProvisioner(db, "rct", "medium", 3, 90)
    assert not provisioner.run()
    assert 'ALTER TABLE "rct" SET TTL 3 DAYS' not in db.altered()
    db.lagging.clear()
    assert provisioner.run()
    assert db.altered()[-1] == 'ALTER TABLE "rct" SET TTL 3 DAYS'


def test_dashboard_discovers_the_view_holding_its_rollup_column() -> None:
    dashboard = json.loads((_ROOT / "grafana" / "dashboard_questdb.json").read_text(encoding="utf-8"))
    variable = next(v for v in dashboard["templating"]["list"] if v["name"] == "rollup_view")
    for sql in (variable["definition"], variable["query"]["rawSql"]):
        assert "view_sql LIKE '%rct_grid_power_watts_avg%'" in sql and "view_status = 'valid'" in sql
    panel = next(p for p in dashboard["panels"] if p["id"] == 7)
    raw_sql = panel["targets"][0]["rawSql"]
    assert '"rct_grid_power_watts_avg"' in raw_sql and 'FROM "${rollup_view}"' in raw_sql
    ddls = [ddl for _, ddl in _plan("medium", CATALOG_COLUMNS)]
    assert sum('AS "rct_grid_power_watts_avg"' in ddl for ddl in ddls) == 1
