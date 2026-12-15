#!/usr/bin/env python3
#
# tests/test_history_sync.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Native history synchronization: logger catalog, discovery and the coverage ledger."""

import asyncio
import re
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from gillbates_rct_history import (
    UNSET_CLOCK_CUTOFF,
    Conflict,
    Interpretation,
    Interval,
    LoggerFamily,
    LoggerRejectedError,
    LoggerSeries,
    LoggerTimeoutError,
    NativeRecord,
    PageInput,
    ValueKind,
    family_of,
    local_state,
    merge,
    normalize_page,
    splice,
    value_kind_of,
)
from gillbates_rct_protocol.catalog import shipped_registry_path
from gillbates_rct_protocol.catalog.registry import RegistryCatalog
from gillbates_rct_protocol.timeseries import TimeSeriesPoint
from gillbates_rct_protocol.types import DataType
from hypothesis import given, settings
from hypothesis import strategies as st

from app.config import Settings
from app.history.auditor import AUDIT_WINDOW, AuditReason, CoverageAuditor
from app.history.catalog import HistoryCatalog
from app.history.consistency import ConsistencyChecker
from app.history.coverage import (
    CoverageState,
    IntervalStore,
    can_transition,
)
from app.history.discovery import (
    BACKOFF_BASE,
    EARLIEST_INTERVAL,
    PAGE_BUDGET,
    SeriesDiscovery,
    SeriesState,
    SeriesStore,
)
from app.history.engine import (
    STATUS_BUSY,
    STATUS_IDENTITY_MISMATCH,
    HistorySyncEngine,
    RunReport,
    read_only,
)
from app.history.fingerprint import Marker, TargetFingerprint, marker_line
from app.history.ledger import LedgerDb
from app.history.normalize import (
    SOURCE,
    ConflictStore,
    Existing,
    WriteDecision,
    decide_write,
)
from app.history.planner import (
    GapPlanner,
    SourceRange,
    missing_ranges,
    writable_records,
)
from app.history.reporting import HistoryReporter
from app.history.retention import (
    BACKEND_INFLUX,
    BACKEND_QUESTDB,
    InfluxRetentionSource,
    PolicyChange,
    PolicyStore,
    QuestDbRetentionSource,
    RawRetention,
    RetentionAdapter,
    compute_horizons,
    evaluate,
    partition_floor,
)
from app.history.scheduler import HistoryScheduler
from app.history.verifier import (
    CoverageVerifier,
    InfluxPresence,
    QuestDbPresence,
    TsdbUnavailable,
)
from app.history.writer import HistoryWriter

CATALOG_PATH = shipped_registry_path()
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
IDENTITY = "serial-1"
SERIES = LoggerSeries("logger_minutes_ea_log_ts", 0x1234, LoggerFamily.MINUTES)
HASH = "h1"
FIRST_VALID = int(UNSET_CLOCK_CUTOFF.timestamp())


def _store(directory: str) -> SeriesStore:
    ledger = LedgerDb(Path(directory) / "rct-history.db")
    ledger.migrate()
    return SeriesStore(ledger)


class FakeLogger:
    """A logger answering "the newest `page` points before T"; counts the queries."""

    def __init__(self, stamps: list[int], page: int = 4) -> None:
        self.stamps = sorted(set(stamps))
        self.page = page
        self.queries: list[int] = []

    async def __call__(self, before: datetime) -> tuple[TimeSeriesPoint, ...]:
        self.queries.append(int(before.timestamp()))
        older = [s for s in self.stamps if s < before.timestamp()][-self.page :]
        return tuple(
            TimeSeriesPoint(datetime.fromtimestamp(s, UTC), 1.0) for s in older
        )


def _discover(store: SeriesStore, fetch, *, budget: int = PAGE_BUDGET, now=NOW):
    discovery = SeriesDiscovery(store, page_budget=budget)
    return asyncio.run(
        discovery.run(IDENTITY, SERIES, fetch, now=now, catalog_hash=HASH)
    )


# --- Property 21: catalog ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def entries():
    return RegistryCatalog.from_file(CATALOG_PATH).entries()


# Feature: inbound-push-gateway, Property 21: Vollständiger Logger-Katalog
@settings(max_examples=100, deadline=None)
@given(data=st.data())
def test_catalog_candidates_are_exactly_the_timeseries_entries(entries, data) -> None:
    subset = data.draw(st.lists(st.sampled_from(entries), unique_by=lambda e: e.name))
    series = HistoryCatalog(subset).series()
    expected = {e.name for e in subset if e.response_type is DataType.TIMESERIES}
    assert {s.name for s in series} == expected
    for item in series:
        assert item.family is family_of(item.name)
        prefix = item.name.split("_")[1]
        known = {family.value for family in LoggerFamily} - {"other"}
        assert item.family.value == (prefix if prefix in known else "other")


def test_shipped_catalog_has_44_series_and_unknown_prefixes_are_other(entries) -> None:
    catalog = HistoryCatalog(entries)
    assert len(catalog.series()) == 44
    assert family_of("logger_weekly_x_log_ts") is LoggerFamily.OTHER
    assert family_of("something_else") is LoggerFamily.OTHER
    assert catalog.catalog_hash() == HistoryCatalog(reversed(entries)).catalog_hash()
    fewer = [e for e in entries if e.name != catalog.series()[0].name]
    assert catalog.catalog_hash() != HistoryCatalog(fewer).catalog_hash()


# --- Property 22: discovery terminates without a fixed bound -----------------------------------

valid_stamps = st.integers(min_value=FIRST_VALID, max_value=int(NOW.timestamp()) - 1)


# Feature: inbound-push-gateway, Property 22: Discovery ohne feste Grenze, terminierend
@settings(max_examples=100, deadline=None)
@given(
    stamps=st.lists(valid_stamps, min_size=0, max_size=60),
    page=st.integers(min_value=1, max_value=8),
    budget=st.integers(min_value=1, max_value=5),
)
def test_discovery_reaches_the_oldest_record_within_the_page_budget(
    stamps, page, budget
) -> None:
    logger = FakeLogger(stamps, page)
    with tempfile.TemporaryDirectory() as directory:
        store = _store(directory)
        state = None
        for _ in range(len(stamps) + 3):
            before = len(logger.queries)
            state = _discover(store, logger, budget=budget)
            assert len(logger.queries) - before <= budget
            if state.exhausted:
                break
        assert state is not None and state.exhausted
        if stamps:
            assert state.status == "available"
            assert state.earliest == datetime.fromtimestamp(min(stamps), UTC)
            assert state.latest == datetime.fromtimestamp(max(stamps), UTC)
        else:
            assert state.status == "empty" and state.earliest is None


class ScriptedLogger:
    """Answers from a fixed script, whatever was asked (repeats, newer, empty pages)."""

    def __init__(self, pages: list[list[int]]) -> None:
        self.pages = pages
        self.calls = 0

    async def __call__(self, before: datetime) -> tuple[TimeSeriesPoint, ...]:
        page = self.pages[self.calls] if self.calls < len(self.pages) else []
        self.calls += 1
        return tuple(TimeSeriesPoint(datetime.fromtimestamp(s, UTC), 1.0) for s in page)


# Feature: inbound-push-gateway, Property 22: Discovery ohne feste Grenze, terminierend
@settings(max_examples=100, deadline=None)
@given(
    pages=st.lists(
        st.lists(
            st.integers(min_value=0, max_value=int(NOW.timestamp()) + 1000), max_size=5
        ),
        max_size=12,
    ),
    budget=st.integers(min_value=1, max_value=4),
)
def test_discovery_terminates_on_arbitrary_paging_answers(pages, budget) -> None:
    logger = ScriptedLogger(pages)
    with tempfile.TemporaryDirectory() as directory:
        store = _store(directory)
        for _ in range(len(pages) + 2):
            before = logger.calls
            state = _discover(store, logger, budget=budget)
            assert logger.calls - before <= budget
            if state.exhausted:
                break
        assert state.exhausted


def test_unset_clock_records_are_counted_not_stored(tmp_path) -> None:
    logger = FakeLogger([0, 86_400, FIRST_VALID - 1, FIRST_VALID + 10], page=10)
    state = _discover(_store(str(tmp_path)), logger)
    assert state.exhausted
    assert state.earliest == datetime.fromtimestamp(FIRST_VALID + 10, UTC)
    assert state.unset_clock_records >= 3  # sightings; overlapping pages repeat them
    only_unset = _discover(
        _store(str(tmp_path / "other")), FakeLogger([0, 1, 2], page=10)
    )
    assert only_unset.status == "empty" and only_unset.earliest is None


def test_resolution_is_the_median_gap_of_the_newest_page(tmp_path) -> None:
    base = FIRST_VALID + 1000
    state = _discover(
        _store(str(tmp_path)), FakeLogger([base + 900 * i for i in range(6)], page=6)
    )
    assert state.resolution_seconds == 900.0
    assert state.resolution_status == "measured"


def test_a_page_without_older_timestamps_exhausts_the_series(tmp_path) -> None:
    async def newer(before: datetime):
        return (TimeSeriesPoint(before + timedelta(days=1), 1.0),)

    state = _discover(_store(str(tmp_path)), newer)
    assert state.exhausted and state.status == "empty"


# --- failures -----------------------------------------------------------------------------------


def test_a_timeout_defers_the_series_with_backoff_and_resumes(tmp_path) -> None:
    store = _store(str(tmp_path))
    calls = 0

    async def flaky(before: datetime):
        nonlocal calls
        calls += 1
        raise LoggerTimeoutError("device_timeout")

    state = _discover(store, flaky)
    assert (state.status, state.failures, calls) == ("unresponsive", 1, 1)
    assert state.retry_at == NOW + BACKOFF_BASE
    # Deferred: no query before retry_at.
    assert _discover(store, flaky, now=NOW + BACKOFF_BASE / 2).failures == 1
    assert calls == 1
    later = _discover(store, FakeLogger([FIRST_VALID + 5]), now=NOW + BACKOFF_BASE)
    assert later.status == "available" and later.failures == 0 and later.retry_at is None


def test_repeated_protocol_errors_mark_the_series_unsupported(tmp_path) -> None:
    store = _store(str(tmp_path))

    async def broken(before: datetime):
        raise LoggerRejectedError("bad_reply")

    now = NOW
    state = None
    for _ in range(3):
        state = _discover(store, broken, now=now)
        now = state.retry_at
    assert state.status == "unsupported" and state.failures == 3


# --- Property 23: resuming equals an uninterrupted run -----------------------------------------


# Feature: inbound-push-gateway, Property 23: Fortsetzung ist äquivalent
@settings(max_examples=100, deadline=None)
@given(
    stamps=st.lists(valid_stamps, min_size=1, max_size=50),
    page=st.integers(min_value=1, max_value=6),
)
def test_resumed_discovery_equals_an_uninterrupted_one(stamps, page) -> None:
    with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
        whole = FakeLogger(stamps, page)
        full = _discover(_store(one), whole, budget=10_000)
        pieces = FakeLogger(stamps, page)
        store = _store(two)
        resumed = None
        for _ in range(len(stamps) + 2):
            resumed = _discover(store, pieces, budget=1)
            if resumed.exhausted:
                break
        assert resumed == full
        assert pieces.queries == whole.queries  # no page is requested twice


# --- rediscovery --------------------------------------------------------------------------------


def test_a_changed_catalog_hash_restarts_the_walk_and_keeps_the_old_range(tmp_path) -> None:
    store = _store(str(tmp_path))
    stamps = [FIRST_VALID + i * 100 for i in range(10)]
    first = _discover(store, FakeLogger(stamps))
    assert first.exhausted
    discovery = SeriesDiscovery(store)
    again = asyncio.run(
        discovery.run(IDENTITY, SERIES, FakeLogger(stamps), now=NOW, catalog_hash="h2")
    )
    assert again.catalog_hash == "h2" and again.exhausted and not again.rewalk
    assert again.earliest == first.earliest and again.latest == first.latest


def test_a_later_earliest_after_the_weekly_walk_is_recorded_as_logger_reset(tmp_path) -> None:
    store = _store(str(tmp_path))
    stamps = [FIRST_VALID + i * 100 for i in range(10)]
    _discover(store, FakeLogger(stamps))
    week = NOW + EARLIEST_INTERVAL
    reset = _discover(store, FakeLogger(stamps[5:]), now=week)
    assert reset.exhausted and reset.earliest == datetime.fromtimestamp(stamps[5], UTC)
    with store._ledger.connect() as db:
        kinds = [r["kind"] for r in db.execute("SELECT kind FROM findings")]
    assert kinds == ["logger_reset"]


def test_the_daily_edge_check_updates_latest_and_detects_a_backward_latest(tmp_path) -> None:
    store = _store(str(tmp_path))
    stamps = [FIRST_VALID + i * 100 for i in range(10)]
    _discover(store, FakeLogger(stamps))
    quiet = FakeLogger(stamps)
    same_day = _discover(store, quiet, now=NOW + timedelta(hours=1))
    assert quiet.queries == [] and same_day.exhausted
    grown = stamps + [FIRST_VALID + 5000]
    edge = _discover(store, FakeLogger(grown), now=NOW + timedelta(days=1, hours=1))
    assert edge.latest == datetime.fromtimestamp(FIRST_VALID + 5000, UTC)
    assert edge.exhausted and not edge.rewalk
    shrunk = _discover(
        store, FakeLogger(stamps[:3]), now=NOW + timedelta(days=2, hours=2)
    )
    assert shrunk.exhausted and shrunk.latest == datetime.fromtimestamp(stamps[2], UTC)


def test_a_new_identity_is_discovered_on_its_own(tmp_path) -> None:
    store = _store(str(tmp_path))
    stamps = [FIRST_VALID + i * 100 for i in range(5)]
    _discover(store, FakeLogger(stamps))
    store.record_identity(IDENTITY, "main", NOW)
    other = asyncio.run(
        SeriesDiscovery(store).run(
            "serial-2", SERIES, FakeLogger(stamps[2:]), now=NOW, catalog_hash=HASH
        )
    )
    assert other.earliest == datetime.fromtimestamp(stamps[2], UTC)
    assert store.get(IDENTITY, SERIES.object_id).earliest == datetime.fromtimestamp(
        stamps[0], UTC
    )
    assert store.identities("main") == [IDENTITY]


# --- Property 41: ledger round trip -------------------------------------------------------------

moments = st.datetimes(
    min_value=datetime(1971, 1, 1, tzinfo=UTC).replace(tzinfo=None),
    max_value=datetime(2100, 1, 1, tzinfo=UTC).replace(tzinfo=None),
    timezones=st.just(UTC),
)


# Feature: inbound-push-gateway, Property 41: Ledger-Round-Trip
@settings(max_examples=100, deadline=None)
@given(
    state=st.builds(
        SeriesState,
        identity=st.text(min_size=1, max_size=12),
        object_id=st.integers(min_value=0, max_value=2**32 - 1),
        metric=st.text(min_size=1, max_size=20),
        family=st.sampled_from([f.value for f in LoggerFamily]),
        status=st.sampled_from(["available", "empty", "unsupported", "unresponsive"]),
        catalog_hash=st.text(min_size=1, max_size=16),
        discovered_at=moments,
        earliest=st.none() | moments,
        latest=st.none() | moments,
        exhausted=st.booleans(),
        cursor_before=st.none() | moments,
        resolution_seconds=st.none() | st.floats(min_value=0, max_value=1e7),
        rediscover_at=st.none() | moments,
        failures=st.integers(min_value=0, max_value=100),
        retry_at=st.none() | moments,
        unset_clock_records=st.integers(min_value=0, max_value=10**6),
        rewalk=st.booleans(),
        walk_earliest=st.none() | moments,
        walk_latest=st.none() | moments,
    )
)
def test_series_state_round_trips_through_the_ledger(state) -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _store(directory)
        store.save(state)
        assert store.get(state.identity, state.object_id) == state
        assert store.all(state.identity) == [state]


def test_ledger_has_every_history_table_and_no_ttl(tmp_path) -> None:
    ledger = LedgerDb(tmp_path / "rct-history.db")
    ledger.migrate()
    with ledger.connect() as db:
        tables = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "series", "intervals", "records_open", "policy", "identity_map",
        "findings", "conflicts", "target", "target_audit", "gates",
    } <= tables


# --- S10: normalization, collisions, finalization, writer -----------------------------------

BERLIN = ZoneInfo("Europe/Berlin")
FALL_BACK = datetime(2026, 10, 25, 2, 30, tzinfo=UTC)  # UTC-labelled local time, repeated
SPRING_GAP = datetime(2026, 3, 29, 2, 30, tzinfo=UTC)  # UTC-labelled local time, skipped
SUMMER = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
DAY_SERIES = LoggerSeries("logger_day_eload_log_ts", 0xAB, LoggerFamily.DAY)
MONTH_SERIES = LoggerSeries("logger_month_eac_log_ts", 0xCD, LoggerFamily.MONTH)


def _page(series=SERIES, now=NOW, resolution=60.0) -> PageInput:
    return PageInput(
        identity=IDENTITY,
        device_id="wr1",
        series=series,
        zone=BERLIN,
        queried_at=now,
        now=now,
        resolution_seconds=resolution,
    )


def _points(*pairs) -> list[TimeSeriesPoint]:
    return [TimeSeriesPoint(stamp, value) for stamp, value in pairs]


finite = st.floats(min_value=-1e9, max_value=1e9, allow_nan=False)
families = st.sampled_from(list(LoggerFamily))


def test_local_state_tells_repeated_and_skipped_wall_clock_times() -> None:
    naive = lambda stamp: stamp.replace(tzinfo=None)
    assert local_state(naive(SUMMER), BERLIN).value == "ok"
    assert local_state(naive(FALL_BACK), BERLIN).value == "ambiguous"
    assert local_state(naive(SPRING_GAP), BERLIN).value == "missing"


def test_value_kind_comes_from_the_evidence_table_and_defaults_to_unknown() -> None:
    assert value_kind_of("logger_day_eload_log_ts") is ValueKind.ENERGY_PERIOD_TOTAL
    assert value_kind_of("logger_minutes_ea_log_ts") is ValueKind.UNKNOWN


def test_day_points_resolve_to_one_record_with_the_local_period() -> None:
    stamp = datetime(2026, 5, 31, 23, 59, 59, tzinfo=UTC)
    page = _page(DAY_SERIES)
    result = normalize_page(page, _points((stamp, 1000.0), (stamp, 1000.4), (stamp, 999.9)))
    (record,) = result.records
    assert (record.occurrence, record.value) == (0, 1000.4)
    assert record.interpretation is Interpretation.VERIFIED
    assert record.period_start == datetime(2026, 5, 30, 22, 0, tzinfo=UTC)
    assert record.period_end == datetime(2026, 5, 31, 22, 0, tzinfo=UTC)
    assert record.raw_timestamp == stamp and record.value_kind is ValueKind.ENERGY_PERIOD_TOTAL
    assert not result.conflicts


def test_a_day_on_a_repeated_local_time_is_marked_not_dropped() -> None:
    result = normalize_page(_page(DAY_SERIES), _points((FALL_BACK, 5.0)))
    assert [r.interpretation for r in result.records] == [Interpretation.DST_AMBIGUOUS]


def test_unset_clock_and_non_finite_points_are_not_normalized() -> None:
    epoch = datetime.fromtimestamp(0, UTC)
    result = normalize_page(_page(), _points((epoch, 1.0), (SUMMER, float("nan")), (SUMMER, 2.0)))
    assert [r.value for r in result.records] == [2.0]


@pytest.mark.parametrize("confirmed", ["same", "reversed", "none"])
def test_fall_back_pairs_need_a_stable_wire_order(confirmed) -> None:
    first = _points((FALL_BACK, 3.0), (FALL_BACK, 4.0))
    second = {"same": first, "reversed": first[::-1], "none": None}[confirmed]
    result = normalize_page(_page(), first, second)
    if confirmed == "same":
        assert [(r.occurrence, r.value) for r in result.records] == [(0, 3.0), (1, 4.0)]
        assert all(r.interpretation is Interpretation.DST_AMBIGUOUS for r in result.records)
        assert not result.conflicts
    else:
        assert not result.records
        (conflict,) = result.conflicts
        assert conflict.wire_values == (3.0, 4.0) and conflict.raw_timestamp == FALL_BACK


@settings(max_examples=100, deadline=None)
@given(
    groups=st.lists(
        st.lists(finite, min_size=1, max_size=4),
        min_size=1,
        max_size=6,
    ),
    family=st.sampled_from([LoggerFamily.MINUTES, LoggerFamily.MONTH, LoggerFamily.YEAR, LoggerFamily.OTHER]),
)
def test_collisions_are_never_merged_or_lost(groups, family) -> None:
    # Feature: inbound-push-gateway, Property 36: collisions are not lost
    page = _page(LoggerSeries("logger_x_y", 0x11, family))
    stamps = [SUMMER + timedelta(minutes=index) for index in range(len(groups))]
    points = [(stamp, value) for stamp, values in zip(stamps, groups, strict=True) for value in values]
    result = normalize_page(page, _points(*points))
    keys = [record.key for record in result.records]
    assert len(set(keys)) == len(keys)
    for stamp, values in zip(stamps, groups, strict=True):
        written = [r for r in result.records if r.raw_timestamp == stamp]
        held = [c for c in result.conflicts if c.raw_timestamp == stamp]
        if len(set(values)) == 1:
            assert [(r.occurrence, r.value) for r in written] == [(0, values[0])] and not held
        else:
            assert not written
            assert [c.wire_values for c in held] == [tuple(values)]


@settings(max_examples=100, deadline=None)
@given(values=st.lists(finite, min_size=1, max_size=5))
def test_repeated_day_points_give_one_record_with_the_largest_value(values) -> None:
    # Feature: inbound-push-gateway, Property 36: day groups resolve with the refinement rule
    stamp = datetime(2026, 5, 31, 23, 59, 59, tzinfo=UTC)
    result = normalize_page(_page(DAY_SERIES), _points(*[(stamp, v) for v in values]))
    assert [(r.occurrence, r.value) for r in result.records] == [(0, max(values))]


@settings(max_examples=100, deadline=None)
@given(
    stamps=st.lists(
        st.integers(min_value=FIRST_VALID, max_value=2_000_000_000), min_size=0, max_size=10
    ),
    values=st.lists(finite, min_size=10, max_size=10),
    family=families,
)
def test_written_values_are_source_values_and_never_more_than_the_source(stamps, values, family) -> None:
    # Feature: inbound-push-gateway, Property 35: data fidelity
    page = _page(LoggerSeries("logger_x_y", 0x22, family))
    source = [(datetime.fromtimestamp(s, UTC), v) for s, v in zip(stamps, values, strict=False)]
    result = normalize_page(page, _points(*source))
    assert len(result.records) <= len(source)
    for record in result.records:
        assert any(s == record.raw_timestamp and v == record.value for s, v in source)


def test_finalization_needs_a_settled_period_and_two_equal_queries() -> None:
    old = datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    recent = NOW - timedelta(minutes=5)
    page = _page(now=NOW)
    pair = _points((old, 2.0), (recent, 3.0))
    both = {r.raw_timestamp: r.final for r in normalize_page(page, pair, pair).records}
    assert both == {old: True, recent: False}
    single = normalize_page(page, pair)
    assert not any(r.final for r in single.records)
    changed = normalize_page(page, pair, _points((old, 2.5), (recent, 3.0)))
    assert not any(r.final for r in changed.records)
    unknown_raster = normalize_page(_page(now=NOW, resolution=None), pair, pair)
    assert not any(r.final for r in unknown_raster.records)


def test_a_day_is_final_one_margin_after_it_ended() -> None:
    today = datetime(2026, 6, 1, 23, 59, 59, tzinfo=UTC)
    done = datetime(2026, 5, 30, 23, 59, 59, tzinfo=UTC)
    pts = _points((done, 7.0), (today, 8.0))
    result = normalize_page(_page(DAY_SERIES), pts, pts)
    assert {r.raw_timestamp: r.final for r in result.records} == {done: True, today: False}


def test_conflicts_are_stored_losslessly_and_only_once(tmp_path) -> None:
    ledger = LedgerDb(tmp_path / "rct-history.db")
    ledger.migrate()
    store = ConflictStore(ledger)
    conflict = Conflict(IDENTITY, 0x1234, SUMMER, (3.0, 1.0, 3.0), NOW)
    assert store.record(conflict) and not store.record(conflict)
    assert store.open_conflicts() == [conflict]
    assert store.open_conflicts("other") == []


def _record(**changes) -> NativeRecord:
    base = {
        "identity": IDENTITY,
        "device_id": "wr1",
        "metric": SERIES.name,
        "object_id": SERIES.object_id,
        "family": SERIES.family,
        "raw_timestamp": SUMMER,
        "occurrence": 0,
        "value": 1.5,
        "unit": "Wh",
        "value_kind": ValueKind.UNKNOWN,
        "interpretation": Interpretation.UNVERIFIED,
        "final": False,
    }
    return NativeRecord(**{**base, **changes})


@settings(max_examples=100, deadline=None)
@given(
    observations=st.lists(
        st.tuples(st.floats(min_value=0, max_value=1e6, allow_nan=False), st.booleans()),
        min_size=1,
        max_size=12,
    )
)
def test_correction_rules_over_observation_sequences(observations) -> None:
    # Feature: inbound-push-gateway, Property 37: correction rules
    existing: Existing | None = None
    first_final: float | None = None
    for value, final in observations:
        record = _record(value=value, final=final)
        decision, written = decide_write(existing, record)
        if existing is None:
            assert decision is WriteDecision.WRITE
        elif not existing.final:
            assert (decision is WriteDecision.WRITE) == (value != existing.value or final)
        elif value == existing.value:
            assert decision is WriteDecision.SKIP
        elif value > existing.value and value - existing.value <= max(5.0, 0.005 * value):
            assert decision is WriteDecision.WRITE
        else:
            assert decision is WriteDecision.CONFLICT
        if decision is WriteDecision.WRITE:
            existing = Existing(written.value, written.final)
        if existing is not None and existing.final and first_final is None:
            first_final = existing.value
        if first_final is not None:
            assert existing is not None and existing.final and existing.value >= first_final


# --- fake history TSDB (QuestDB DEDUP and InfluxDB point semantics) --------------------------


def _split(text: str, sep: str, maxsplit: int = -1) -> list[str]:
    parts, current, escaped, quoted = [], [], False, False
    for char in text:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            current.append(char)
            escaped = True
        else:
            if char == '"':
                quoted = not quoted
            if char == sep and not quoted and (maxsplit < 0 or len(parts) < maxsplit):
                parts.append("".join(current))
                current = []
            else:
                current.append(char)
    parts.append("".join(current))
    return parts


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


def _value(raw: str):
    if raw in ("t", "f", "true", "false"):
        return raw in ("t", "true")
    if raw.startswith('"'):
        return _unescape(raw[1:-1])
    if raw.endswith(("i", "t")):
        return int(raw[:-1])
    return float(raw)


def parse_line(line: str):
    head, fields, stamp = _split(line, " ", 2)
    parts = _split(head, ",")
    tags = {}
    for item in parts[1:]:
        key, value = _split(item, "=", 1)
        tags[_unescape(key)] = _unescape(value)
    values = {}
    for item in _split(fields, ","):
        key, value = _split(item, "=", 1)
        values[_unescape(key)] = _value(value)
    return _unescape(parts[0]), tags, values, int(stamp)


class FakeHistoryTsdb:
    """Rows keyed like the real stores: QuestDB DEDUP keys, InfluxDB measurement+tags+time."""

    def __init__(self, backend: str) -> None:
        self.backend, self.rows, self.bodies, self.markers = backend, {}, [], {}

    def send(self, target, body: str) -> None:
        self.bodies.append(body)
        for line in body.splitlines():
            measurement, tags, fields, stamp = parse_line(line)
            if measurement.endswith("_marker"):
                self.markers[tags["ledger_id"]] = (fields["fingerprint"], stamp)
                continue
            if self.backend == "questdb":
                key = (stamp, tags["identity"], tags["object_id"], fields["occurrence"])
                self.rows[key] = {**tags, **fields}
            else:
                key = (measurement, tuple(sorted(tags.items())), stamp)
                self.rows.setdefault(key, {}).update(fields)


QUESTDB_ENV = {"db_type": "questdb", "questdb_hostname": "http://127.0.0.1:9000"}
INFLUX_ENV = {
    "db_type": "influxdb_v2",
    "influxdb_hostname": "http://127.0.0.1:8086",
    "influxdb_token": "tok",
    "influxdb_organization": "org",
    "influxdb_bucket": "live",
    "influxdb_history_bucket": "hist",
}


def _writer(backend: str, tsdb: FakeHistoryTsdb | None = None, execute=None, **extra):
    env = QUESTDB_ENV if backend == "questdb" else INFLUX_ENV
    config = Settings(_env_file=None, devices="wr1=10.0.0.5:8899", **{**env, **extra})
    tsdb = tsdb or FakeHistoryTsdb(backend)
    return HistoryWriter(config, sender=tsdb.send, execute=execute), tsdb


record_values = st.builds(
    _record,
    identity=st.sampled_from([IDENTITY, "S 2,x=y"]),
    object_id=st.integers(min_value=0, max_value=0xFFFFFFFF),
    family=families,
    raw_timestamp=st.integers(min_value=FIRST_VALID, max_value=2_000_000_000).map(
        lambda s: datetime.fromtimestamp(s, UTC)
    ),
    occurrence=st.integers(min_value=0, max_value=1),
    value=st.floats(min_value=-1e12, max_value=1e12, allow_nan=False),
    unit=st.sampled_from(["", "Wh", "k W"]),
    final=st.booleans(),
)


@pytest.mark.parametrize("backend", ["questdb", "influxdb"])
@settings(max_examples=100, deadline=None)
@given(records=st.lists(record_values, max_size=8, unique_by=lambda r: r.key))
def test_writing_twice_equals_writing_once(backend, records) -> None:
    # Feature: inbound-push-gateway, Property 33: write idempotence
    once, twice = FakeHistoryTsdb(backend), FakeHistoryTsdb(backend)
    _writer(backend, once)[0].write(records, NOW)
    writer = _writer(backend, twice)[0]
    writer.write(records, NOW)
    writer.write(records, NOW)
    assert twice.rows == once.rows and len(once.rows) == len(records)


@pytest.mark.parametrize("backend", ["questdb", "influxdb"])
@settings(max_examples=100, deadline=None)
@given(
    record=record_values,
    device=st.sampled_from(["wr1", "wr2"]),
    kind=st.sampled_from(list(ValueKind)),
    interpretation=st.sampled_from(list(Interpretation)),
    final=st.booleans(),
)
def test_metadata_changes_update_the_point_and_never_add_one(
    backend, record, device, kind, interpretation, final
) -> None:
    # Feature: inbound-push-gateway, Property 34: stable point identity
    changed = replace(
        record,
        device_id=device,
        value_kind=kind,
        interpretation=interpretation,
        final=final,
        unit="kWh",
        period_start=SUMMER,
        period_end=SUMMER + timedelta(days=1),
    )
    writer, tsdb = _writer(backend)
    writer.write([record], NOW)
    writer.write([changed], NOW + timedelta(hours=1))
    assert len(tsdb.rows) == 1
    (row,) = tsdb.rows.values()
    assert row["final"] is final
    measurement, tags, _, _ = parse_line(writer.lines([changed], NOW)[0])
    assert measurement == "rct_history"
    if backend == "influxdb":
        assert set(tags) == {"identity", "object_id", "occurrence"}


def test_questdb_line_carries_the_documented_columns() -> None:
    writer, _ = _writer("questdb")
    record = _record(
        object_id=0xAB,
        interpretation=Interpretation.VERIFIED,
        value_kind=ValueKind.ENERGY_PERIOD_TOTAL,
        period_start=SUMMER,
        period_end=SUMMER + timedelta(days=1),
    )
    _, tags, fields, stamp = parse_line(writer.lines([record], NOW)[0])
    assert tags == {
        "identity": IDENTITY,
        "object_id": "000000ab",
        "device": "wr1",
        "metric": SERIES.name,
        "family": "minutes",
        "unit": "Wh",
        "value_kind": "energy_period_total",
        "interpretation": "verified",
        "source": SOURCE,
    }
    assert set(fields) == {"occurrence", "value", "final", "ingested_at", "period_start", "period_end"}
    assert stamp == int(SUMMER.timestamp()) * 10**9 and fields["value"] == 1.5


def test_influx_fields_hold_all_metadata_and_the_history_bucket_is_used() -> None:
    writer, _ = _writer("influxdb")
    record = _record(period_start=SUMMER, period_end=SUMMER)
    _, tags, fields, _ = parse_line(writer.lines([record], NOW)[0])
    assert tags == {"identity": IDENTITY, "object_id": "00001234", "occurrence": "0"}
    assert set(fields) == {
        "value", "device", "metric", "family", "unit", "value_kind", "interpretation",
        "final", "source", "ingested_at_unix", "period_start_unix", "period_end_unix",
    }
    assert "bucket=hist" in writer._target.write_path
    shared, _ = _writer("influxdb", influxdb_history_bucket=None, influxdb_history_shared_bucket=True)
    assert "bucket=live" in shared._target.write_path


def test_two_records_with_one_key_are_refused() -> None:
    writer, tsdb = _writer("questdb")
    with pytest.raises(ValueError, match="record key"):
        writer.write([_record(value=1.0), _record(value=2.0)], NOW)
    assert not tsdb.rows


def test_questdb_schema_touches_only_history_tables_and_creates_no_view() -> None:
    sql: list[str] = []

    def execute(statement: str) -> dict:
        sql.append(statement)
        return {"dataset": [[0, ""]]} if "ttlValue" in statement else {}

    writer, _ = _writer("questdb", execute=execute, history_retention_days=30)
    writer.ensure_schema()
    assert any("DEDUP UPSERT KEYS(timestamp, identity, object_id, occurrence)" in s for s in sql)
    assert 'ALTER TABLE "rct_history" SET TTL 30 DAYS;' in sql
    for statement in sql:
        assert "VIEW" not in statement and '"rct"' not in statement.replace('"rct_', "")
        assert not statement.startswith("ALTER") or '"rct_history"' in statement


# --- S11: coverage model, retention, planner, verifier --------------------------------------

S = CoverageState
DAY = timedelta(days=1)
HISTORY_TABLE = "rct_history"


def _day_start(moment: datetime) -> datetime:
    return datetime(moment.year, moment.month, moment.day, tzinfo=UTC)


def _policy(ttl_days=None, *, unit="DAY", latest=None, now=NOW, backend=BACKEND_QUESTDB, readable=True):
    ttl = None if ttl_days is None else timedelta(days=ttl_days)
    return evaluate(RawRetention(backend, ttl, unit, readable, latest), HISTORY_TABLE, now)


class FakePresence:
    """The history dataset as a dict; ``fail`` simulates an unreadable TSDB."""

    def __init__(self, rows: dict | None = None, fail: bool = False) -> None:
        self.rows, self.fail, self.reads = dict(rows or {}), fail, 0

    def read(self, identity, object_id, start, end):
        self.reads += 1
        if self.fail:
            raise OSError("unreachable")
        return {key: value for key, value in self.rows.items() if start <= key[0] < end}


@st.composite
def scenarios(draw):
    """A source range on a daily grid, a TSDB content, a retention and a span around the range."""
    earliest = _day_start(NOW - timedelta(days=draw(st.integers(5, 60))))
    last_day = draw(st.integers(0, (NOW - earliest).days))
    latest = _day_start(NOW - timedelta(days=last_day))
    before = draw(st.integers(0, 3))
    start = earliest - before * DAY
    cells = (latest - start) // DAY + 1
    present = [start + i * DAY for i in range(cells) if draw(st.booleans())]
    ttl = draw(st.one_of(st.none(), st.integers(1, 90)))
    newest = draw(st.one_of(st.none(), st.just(latest + DAY), st.just(latest)))
    policy = _policy(ttl, unit=draw(st.sampled_from(["DAY", "MONTH", "WEEK"])), latest=newest)
    return SourceRange(earliest, latest, DAY), start, latest + DAY, present, policy


def _reference(cell_start, source, present, policy):
    """Independent restatement of the design table for one daily cell."""
    if cell_start in present:
        return S.PRESENT_NATIVE
    if cell_start + DAY > NOW:
        return S.PENDING
    horizons = policy.horizons
    if horizons is not None and cell_start < horizons.early:
        return S.EXPIRED
    if horizons is not None and cell_start < horizons.late:
        return S.UNKNOWN
    if cell_start < source.earliest:
        return S.UNRECOVERABLE
    return S.MISSING


def _state_at(intervals, moment):
    hits = [item for item in intervals if item.start <= moment < item.end]
    assert len(hits) == 1
    return hits[0].state


@settings(max_examples=100, deadline=None)
@given(scenario=scenarios())
def test_every_cell_gets_exactly_the_state_of_the_reference_model(scenario) -> None:
    # Feature: inbound-push-gateway, Property 24: Coverage-Klassifikation gegen Referenzmodell
    source, start, end, present, policy = scenario
    plan = GapPlanner().plan(source, start, end, present, policy, NOW)
    assert plan[0].start == start and plan[-1].end == end
    assert all(a.end == b.start for a, b in pairwise(plan))
    present_set = set(present)
    cell = start
    while cell < end:
        assert _state_at(plan, cell) is _reference(cell, source, present_set, policy)
        cell += DAY


@settings(max_examples=100, deadline=None)
@given(scenario=scenarios())
def test_only_missing_intervals_lead_to_queries_and_writes(scenario) -> None:
    # Feature: inbound-push-gateway, Property 25: only MISSING acts
    source, start, end, present, policy = scenario
    plan = GapPlanner().plan(source, start, end, present, policy, NOW)
    for range_start, range_end in missing_ranges(plan):
        assert _state_at(plan, range_start) is S.MISSING
        assert _state_at(plan, range_end - timedelta(seconds=1)) is S.MISSING
    acting = sum((e - s for s, e in missing_ranges(plan)), timedelta())
    missing = sum((i.end - i.start for i in plan if i.state is S.MISSING), timedelta())
    assert acting == missing
    rolled = GapPlanner().plan(source, start, end, present, policy, NOW, rollup=[start])
    assert all(item.state is not S.MISSING or item.start != start for item in rolled)


@settings(max_examples=100, deadline=None)
@given(scenario=scenarios(), data=st.data())
def test_only_absent_or_changed_non_final_keys_are_written(scenario, data) -> None:
    # Feature: inbound-push-gateway, Property 26: Vorhandenes wird nicht erneut geschrieben
    _, _, _, _, _ = scenario
    stamps = data.draw(st.lists(st.integers(0, 40), unique=True, min_size=1, max_size=12))
    records = [_record(raw_timestamp=ANCHOR_DAY + i * DAY, value=float(i)) for i in stamps]
    held = {}
    for record in records:
        if data.draw(st.booleans()):
            held[(record.raw_timestamp, 0)] = Existing(
                data.draw(st.sampled_from([0.0, record.value, record.value + 1.0])),
                data.draw(st.booleans()),
            )
    verifier = CoverageVerifier(FakePresence(held))
    plan = verifier.select_writes(records, ANCHOR_DAY - DAY, ANCHOR_DAY + 50 * DAY)
    written = {r.raw_timestamp for r in plan.write}
    for record in records:
        existing = held.get((record.raw_timestamp, 0))
        stamp = record.raw_timestamp
        if existing is None:
            assert stamp in written
        elif not existing.final:
            assert (stamp in written) == (record.value != existing.value)
        elif record.value == existing.value:
            assert stamp not in written
        else:
            assert stamp in written or record.raw_timestamp in {c.raw_timestamp for c in plan.conflicts}
    assert len(plan.write) + len(plan.conflicts) + plan.skipped == len(records)


ANCHOR_DAY = datetime(2026, 4, 1, tzinfo=UTC)


class RecordingExecute:
    """QuestDB /exec stand-in; the live table and its views are never expected in a statement."""

    def __init__(self, history: dict | None = None, ttl=(30, "DAY", "MONTH")) -> None:
        self.statements: list[str] = []
        self.history = history or {}
        self.ttl = ttl

    def __call__(self, sql: str) -> dict:
        self.statements.append(sql)
        if "FROM tables()" in sql:
            return {"dataset": [list(self.ttl)]} if self.ttl else {"dataset": []}
        if "table_partitions" in sql:
            return {"dataset": [["2026-05-01T00:00:00.000000Z", "2026-05-31T12:00:00.000000Z"]]}
        return {
            "dataset": [
                [key[0].strftime("%Y-%m-%dT%H:%M:%S.000000Z"), key[1], value.value, value.final]
                for key, value in self.history.items()
            ]
        }


@settings(max_examples=100, deadline=None)
@given(live=st.sets(st.integers(0, 40), max_size=20))
def test_coverage_is_independent_of_the_live_table(live) -> None:
    # Feature: inbound-push-gateway, Property 27: Unabhängigkeit von der Live-Tabelle
    held = {(ANCHOR_DAY + i * DAY, 0): Existing(0.0, True) for i in (2, 3)}
    source = SourceRange(ANCHOR_DAY, ANCHOR_DAY + 9 * DAY, DAY)

    def planned(extra):
        execute = RecordingExecute(held)
        verifier = CoverageVerifier(QuestDbPresence(execute, HISTORY_TABLE))
        found = verifier.present(IDENTITY, SERIES.object_id, ANCHOR_DAY, ANCHOR_DAY + 10 * DAY)
        plan = GapPlanner().plan(source, ANCHOR_DAY, ANCHOR_DAY + 10 * DAY, [k[0] for k in found], _policy(), NOW)
        assert extra is None or all(
            "rct_history" in s or "tables()" in s for s in execute.statements
        )
        return plan

    assert planned(live) == planned(None)
    assert {i.state for i in planned(None)} == {S.MISSING, S.PRESENT_NATIVE}


@settings(max_examples=100, deadline=None)
@given(
    ttl_days=st.integers(1, 400),
    unit=st.sampled_from(["HOUR", "DAY", "WEEK", "MONTH", "YEAR"]),
    now=st.datetimes(
        min_value=datetime(2024, 1, 1, tzinfo=UTC).replace(tzinfo=None),
        max_value=datetime(2027, 1, 1, tzinfo=UTC).replace(tzinfo=None),
    ),
    shift_days=st.integers(-100, 100),
    shard=st.sampled_from([3600, 86_400, 604_800]),
)
def test_horizons_lie_on_partition_boundaries_with_a_bounded_uncertainty(
    ttl_days, unit, now, shift_days, shard
) -> None:
    # Feature: inbound-push-gateway, Property 28: Horizontberechnung
    now = now.replace(tzinfo=UTC)
    ttl = timedelta(days=ttl_days)
    latest = now + timedelta(days=shift_days)
    quest = compute_horizons(BACKEND_QUESTDB, ttl, unit, now, latest)
    assert quest.early <= quest.late
    assert partition_floor(quest.early, unit) == quest.early
    assert partition_floor(quest.late, unit) == quest.late
    wall = compute_horizons(BACKEND_QUESTDB, ttl, unit, now, now + timedelta(days=500))
    assert quest.early >= partition_floor(min(now, latest) - ttl, unit)
    assert wall.early == partition_floor(now - ttl, unit)
    if latest <= now:
        assert quest.early == quest.late
    influx = compute_horizons(BACKEND_INFLUX, ttl, str(shard), now, None)
    assert influx.late - influx.early == timedelta(seconds=shard)
    assert partition_floor(influx.late, str(shard)) == influx.late


@settings(max_examples=100, deadline=None)
@given(scenario=scenarios(), offsets=st.lists(st.integers(-70, 5), max_size=15))
def test_no_record_is_written_before_the_later_horizon(scenario, offsets) -> None:
    # Feature: inbound-push-gateway, Property 29: Kein Write in sofort gelöschte Partitionen
    policy = scenario[4]
    records = [_record(raw_timestamp=NOW + timedelta(days=d), occurrence=n) for n, d in enumerate(offsets)]
    kept = writable_records(records, policy)
    if policy.horizons is not None:
        assert all(r.raw_timestamp >= policy.horizons.late for r in kept)
    assert not writable_records(records, _policy(5, readable=False))


@settings(max_examples=100, deadline=None)
@given(scenario=scenarios(), shorter=st.integers(1, 30), longer=st.integers(31, 120))
def test_shortening_retention_never_adds_missing_and_keeps_the_history(scenario, shorter, longer) -> None:
    # Feature: inbound-push-gateway, Property 30: Verkürzung der Retention
    source, start, end, present, _ = scenario
    old = GapPlanner().plan(source, start, end, present, _policy(longer), NOW)
    new_policy = _policy(shorter)
    new = GapPlanner().plan(source, start, end, present, new_policy, NOW)
    old_missing = {c for s, e in missing_ranges(old) for c in _cells(s, e)}
    new_missing = {c for s, e in missing_ranges(new) for c in _cells(s, e)}
    assert new_missing <= old_missing
    assert all(c >= new_policy.horizons.late for c in new_missing)
    with tempfile.TemporaryDirectory() as directory:
        ledger = LedgerDb(Path(directory) / "rct-history.db")
        ledger.migrate()
        store = IntervalStore(ledger)
        store.replace_span(IDENTITY, 1, start, end, old, NOW)
        stored = store.replace_span(IDENTITY, 1, start, end, new, NOW)
        assert stored == store.load(IDENTITY, 1) == merge(new)


def _cells(start, end):
    cell = start
    while cell < end:
        yield cell
        cell += DAY


@settings(max_examples=100, deadline=None)
@given(old_days=st.integers(5, 30), extra=st.integers(5, 40))
def test_an_extension_is_planned_only_after_the_operator_approved_it(old_days, extra) -> None:
    # Feature: inbound-push-gateway, Property 31: Verlängerung braucht Freigabe
    earliest = _day_start(NOW) - timedelta(days=old_days + extra - 3)
    source = SourceRange(earliest, _day_start(NOW) - DAY, DAY)
    with tempfile.TemporaryDirectory() as directory:
        ledger = LedgerDb(Path(directory) / "rct-history.db")
        ledger.migrate()
        store = PolicyStore(ledger)
        assert store.observe(_policy(old_days), NOW) is PolicyChange.FIRST
        longer = _policy(old_days + extra)
        assert store.observe(longer, NOW) is PolicyChange.EXTENDED
        floor = store.approved_floor(longer, NOW)
        assert floor is not None and floor > longer.horizons.late
        held = GapPlanner().plan(source, earliest, source.latest + DAY, [], longer, NOW, approved_floor=floor)
        assert all(s >= floor for s, _ in missing_ranges(held))
        scope = GapPlanner().plan(
            source, earliest, source.latest + DAY, [], longer, NOW, approved_floor=floor, hold_extension=False
        )
        assert any(i.reason == "policy_extended" for i in scope)
        assert store.approve_extension(NOW)
        assert store.approved_floor(longer, NOW) is None
        assert store.pending_extension() is None
        approved = GapPlanner().plan(source, earliest, source.latest + DAY, [], longer, NOW)
        assert min(s for s, _ in missing_ranges(approved)) < floor
        assert all(s >= max(earliest, longer.horizons.late) for s, _ in missing_ranges(approved))


@settings(max_examples=100, deadline=None)
@given(count=st.integers(1, 10), visible=st.lists(st.booleans(), min_size=10, max_size=10), fail=st.booleans())
def test_present_native_only_after_a_check_finds_every_written_key(count, visible, fail) -> None:
    # Feature: inbound-push-gateway, Property 38: PRESENT_NATIVE nur nach Verifikation
    keys = [(ANCHOR_DAY + i * timedelta(hours=1), 0) for i in range(count)]
    seen = {key: Existing(1.0, True) for key, shown in zip(keys, visible, strict=False) if shown}
    pending = Interval(ANCHOR_DAY, ANCHOR_DAY + DAY, S.PENDING)
    verifier = CoverageVerifier(FakePresence(seen, fail=fail))
    result = verifier.verify_after_write(IDENTITY, 1, pending, keys)
    if fail:
        assert result.state is S.UNKNOWN
    elif all(visible[:count]):
        assert result.state is S.PRESENT_NATIVE
    else:
        assert result.state is S.MISSING


def test_expired_aggregates_are_no_gap_and_a_real_gap_inside_retention_is_missing() -> None:
    source = SourceRange(_day_start(NOW) - 40 * DAY, _day_start(NOW) - DAY, DAY)
    present = [source.earliest + i * DAY for i in range(30, 38)]
    plan = GapPlanner().plan(source, source.earliest, source.latest + DAY, present, _policy(10), NOW)
    states = {i.state for i in plan}
    assert S.EXPIRED in states and S.MISSING in states
    assert all(s >= _policy(10).horizons.late for s, _ in missing_ranges(plan))


def test_a_zero_value_is_present() -> None:
    record = _record(value=0.0, final=True)
    verifier = CoverageVerifier(FakePresence({(record.raw_timestamp, 0): Existing(0.0, True)}))
    plan = verifier.select_writes([record], record.raw_timestamp - DAY, record.raw_timestamp + DAY)
    assert not plan.write and plan.skipped == 1


def test_an_unreadable_tsdb_leaves_everything_unknown_and_unreadable_ttl_blocks_writes() -> None:
    source = SourceRange(ANCHOR_DAY, ANCHOR_DAY + 2 * DAY, DAY)
    plan = GapPlanner().plan(source, ANCHOR_DAY, ANCHOR_DAY + 3 * DAY, None, _policy(), NOW)
    assert {i.state for i in plan} == {S.UNKNOWN} and not missing_ranges(plan)
    blind = GapPlanner().plan(source, ANCHOR_DAY, ANCHOR_DAY + 3 * DAY, [], _policy(readable=False), NOW)
    assert {i.reason for i in blind} == {"ttl_unreadable"} and not missing_ranges(blind)
    with pytest.raises(TsdbUnavailable):
        CoverageVerifier(FakePresence(fail=True)).present(IDENTITY, 1, ANCHOR_DAY, ANCHOR_DAY + DAY)


def test_running_periods_are_pending_and_rollup_cover_is_report_only() -> None:
    source = SourceRange(_day_start(NOW) - 2 * DAY, _day_start(NOW), DAY)
    plan = GapPlanner().plan(
        source, source.earliest, source.latest + DAY, [], _policy(), NOW, rollup=[source.earliest]
    )
    assert [i.state for i in plan] == [S.PRESENT_ROLLUP, S.MISSING, S.PENDING]
    assert missing_ranges(plan) == [(source.earliest + DAY, source.earliest + 2 * DAY)]


def test_transition_guards_follow_the_state_diagram() -> None:
    assert can_transition(S.MISSING, S.PENDING) and can_transition(S.PENDING, S.PRESENT_NATIVE)
    assert not can_transition(S.PRESENT_NATIVE, S.MISSING)
    assert not can_transition(S.EXPIRED, S.MISSING)
    assert can_transition(S.EXPIRED, S.MISSING, extension_approved=True)
    assert not can_transition(S.UNRECOVERABLE, S.MISSING)
    assert can_transition(S.PRESENT_NATIVE, S.UNKNOWN)


def test_splice_replaces_only_the_given_span() -> None:
    whole = [Interval(ANCHOR_DAY, ANCHOR_DAY + 10 * DAY, S.UNKNOWN, "x", "v")]
    new = [Interval(ANCHOR_DAY + 2 * DAY, ANCHOR_DAY + 4 * DAY, S.MISSING, None, "v")]
    result = splice(whole, ANCHOR_DAY + 2 * DAY, ANCHOR_DAY + 4 * DAY, new)
    assert [(i.state, (i.end - i.start).days) for i in result] == [
        (S.UNKNOWN, 2), (S.MISSING, 2), (S.UNKNOWN, 6),
    ]


def test_questdb_retention_comes_from_the_database_and_reads_only() -> None:
    execute = RecordingExecute(ttl=(30, "DAY", "MONTH"))
    policy = RetentionAdapter(QuestDbRetentionSource(execute, HISTORY_TABLE)).current(NOW)
    assert policy.readable and policy.ttl == timedelta(days=30) and policy.unit == "MONTH"
    assert policy.latest == datetime(2026, 5, 31, 12, tzinfo=UTC)
    assert policy.partition_starts == (datetime(2026, 5, 1, tzinfo=UTC),)
    assert policy.horizons.early == policy.horizons.late == datetime(2026, 5, 1, tzinfo=UTC)
    assert all(s.startswith("SELECT") and "materialized_views" not in s for s in execute.statements)
    foreign = RetentionAdapter(QuestDbRetentionSource(RecordingExecute(ttl=(5, "FORTNIGHT", "MONTH")), HISTORY_TABLE))
    assert not foreign.current(NOW).readable
    assert not RetentionAdapter(QuestDbRetentionSource(RecordingExecute(ttl=None), HISTORY_TABLE)).current(NOW).readable
    unlimited = RetentionAdapter(QuestDbRetentionSource(RecordingExecute(ttl=(0, "", "MONTH")), HISTORY_TABLE))
    assert unlimited.current(NOW).unlimited and unlimited.current(NOW).horizons is None


def test_influx_retention_uses_the_bucket_rule_and_the_shard_group() -> None:
    def bucket(rule):
        return lambda path: {"buckets": [{"retentionRules": [rule]}]}

    policy = RetentionAdapter(
        InfluxRetentionSource(bucket({"everySeconds": 30 * 86_400, "shardGroupDurationSeconds": 604_800}), "hist", "org")
    ).current(NOW)
    assert policy.ttl == timedelta(days=30) and policy.unit == "604800"
    assert policy.horizons.late - policy.horizons.early == timedelta(days=7)
    forever = InfluxRetentionSource(bucket({"everySeconds": 0, "shardGroupDurationSeconds": 604_800}), "hist", "org")
    assert RetentionAdapter(forever).current(NOW).unlimited
    broken = InfluxRetentionSource(bucket({"everySeconds": 86_400}), "hist", "org")
    assert not RetentionAdapter(broken).current(NOW).readable
    assert not RetentionAdapter(InfluxRetentionSource(lambda _: {}, "hist", "org")).current(NOW).readable


def test_policy_version_changes_with_retention_not_with_the_clock() -> None:
    assert _policy(30).version == _policy(30, now=NOW + DAY).version
    assert _policy(30).version != _policy(31).version


def test_policy_store_applies_a_shortening_at_once_and_ignores_an_unreadable_retention(tmp_path) -> None:
    ledger = LedgerDb(tmp_path / "rct-history.db")
    ledger.migrate()
    store = PolicyStore(ledger)
    assert store.observe(_policy(60), NOW) is PolicyChange.FIRST
    assert store.observe(_policy(60), NOW) is PolicyChange.NONE
    assert store.observe(_policy(readable=False), NOW) is PolicyChange.NONE
    assert store.observe(_policy(10), NOW) is PolicyChange.SHORTENED
    assert store.pending_extension() is None
    assert not store.approve_extension(NOW)


def test_influx_presence_reads_keys_value_and_final_flag() -> None:
    queries: list[str] = []

    def query(flux: str):
        queries.append(flux)
        return [
            {"_time": "2026-04-01T00:00:00Z", "occurrence": "0", "_field": "value", "_value": "0"},
            {"_time": "2026-04-01T00:00:00Z", "occurrence": "0", "_field": "final", "_value": "true"},
            {"_time": "2026-04-02T00:00:00Z", "occurrence": "1", "_field": "value", "_value": "2.5"},
        ]

    found = InfluxPresence(query, 'hi"st${x}', "rct_history").read(IDENTITY, 0xAB, ANCHOR_DAY, ANCHOR_DAY + 5 * DAY)
    assert found == {
        (ANCHOR_DAY, 0): Existing(0.0, True),
        (ANCHOR_DAY + DAY, 1): Existing(2.5, False),
    }
    assert "000000ab" in queries[0] and "\\${x}" in queries[0] and "range(start: 2026-04-01" in queries[0]


def test_questdb_presence_filters_one_series_and_range() -> None:
    execute = RecordingExecute({(ANCHOR_DAY, 0): Existing(0.0, False)})
    found = QuestDbPresence(execute, HISTORY_TABLE).read(IDENTITY, 0xAB, ANCHOR_DAY, ANCHOR_DAY + DAY)
    sql = execute.statements[0]
    assert found == {(ANCHOR_DAY, 0): Existing(0.0, False)}
    assert "'000000ab'" in sql and f"'{IDENTITY}'" in sql and '"rct_history"' in sql


# --- S12: sync engine, scheduler, crash recovery, convergence ----------------------------------
HOUR = 3600


class OneSeries:
    def series(self):
        return [SERIES]

    def catalog_hash(self):
        return HASH


class FakeSource:
    """The inverter side: a logger, a serial number and a device queue."""

    def __init__(self, stamps, identity=IDENTITY, page=6) -> None:
        self.logger = FakeLogger(stamps, page)
        self.identity = identity
        self.idle = True

    async def history_identity(self, device_id):
        return self.identity

    def logger_transport(self, device_id):
        return self

    async def query_logger(self, series, before):
        return await self.logger(before)

    def history_idle(self, device_id):
        return self.idle


class TsdbPresence:
    """Reads the keys the fake TSDB holds, as the real presence sources do."""

    def read(self, identity, object_id, start, end):
        found = {}
        for (stamp, ident, oid, occurrence), row in self.tsdb.rows.items():
            moment = datetime.fromtimestamp(stamp / 1e9, UTC)
            if ident == identity and oid == f"{object_id:08x}" and start <= moment < end:
                found[(moment, occurrence)] = Existing(row["value"], row["final"])
        return found

    def __init__(self, tsdb) -> None:
        self.tsdb = tsdb


class StubRetention:
    backend = BACKEND_QUESTDB
    target = HISTORY_TABLE

    def __init__(self, ttl=None) -> None:
        self.raw = RawRetention(BACKEND_QUESTDB, ttl, "DAY", True, None)

    def load(self):
        return self.raw


class Crash(BaseException):
    pass


def _crashing(at):
    count = [0]

    async def run(function, *args):
        count[0] += 1
        if count[0] == at:
            raise Crash
        return function(*args)

    return run


async def _no_sleep(seconds):
    return None


def _engine(directory, source, tsdb, *, execute=None, blocking=None, ttl=None, target=None):
    ledger = LedgerDb(Path(directory) / "rct-history.db")
    ledger.migrate()
    config = Settings(_env_file=None, devices="wr1=10.0.0.5:8899", **QUESTDB_ENV)
    writer = HistoryWriter(config, sender=tsdb.send, execute=execute or RecordingExecute(ttl=None))
    extra = {} if blocking is None else {"blocking": blocking}
    verifier = CoverageVerifier(TsdbPresence(tsdb))
    if target is not None:
        extra["auditor"] = CoverageAuditor(ledger, target, verifier)
    return HistorySyncEngine(
        source=source,
        ledger=ledger,
        catalog=OneSeries(),
        retention=RetentionAdapter(StubRetention(ttl)),
        verifier=verifier,
        writer=writer,
        timezone=lambda: "UTC",
        now=lambda: NOW,
        sleep=_no_sleep,
        **extra,
    )


def _stamps(hours):
    return [int((NOW - timedelta(hours=h)).timestamp()) for h in hours]


def _stored(tsdb):
    return sorted(key[0] // 10**9 for key in tsdb.rows)


def _run(engine, times=1):
    return [asyncio.run(engine.run_once("wr1")) for _ in range(times)]


@st.composite
def hour_sets(draw):
    """An hourly logger history; gaps lie four slots apart so the measured grid stays one hour."""
    count = draw(st.integers(min_value=4, max_value=24))
    drops = draw(st.sets(st.integers(min_value=0, max_value=max(0, (count - 4) // 4))))
    return {3 + i for i in range(count) if not (i % 4 == 2 and i // 4 in drops and i < count - 1)}


@settings(max_examples=100, deadline=None)
@given(hours=hour_sets())
def test_repeated_sync_reaches_a_fixpoint_without_queries_or_writes(hours) -> None:
    # Feature: inbound-push-gateway, Property 43: convergence
    stamps = _stamps(hours)
    source, tsdb = FakeSource(stamps), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb)
        _run(engine, 4)
        queries, bodies = len(source.logger.queries), len(tsdb.bodies)
        report = _run(engine)[0]
    assert _stored(tsdb) == sorted(stamps)
    assert (len(source.logger.queries), len(tsdb.bodies)) == (queries, bodies)
    assert report.written == 0


def test_removed_live_data_and_expired_history_cause_no_write() -> None:
    # Feature: inbound-push-gateway, Property 43: retention-removed history is not imported again
    source, tsdb = FakeSource(_stamps(range(3, 40))), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb, ttl=timedelta(days=1))
        _run(engine, 4)
        kept = _stored(tsdb)
        for key in [k for k in tsdb.rows if k[0] // 10**9 < kept[len(kept) // 2]]:
            del tsdb.rows[key]  # retention removes the oldest partitions
        bodies = len(tsdb.bodies)
        _run(engine, 2)
    assert len(tsdb.bodies) == bodies
    assert min(kept) >= int((NOW - timedelta(days=2)).timestamp())


@settings(max_examples=100, deadline=None)
@given(hours=hour_sets(), crash_at=st.integers(min_value=1, max_value=40))
def test_a_crash_at_any_point_is_verified_and_never_rewrites_a_present_key(hours, crash_at) -> None:
    # Feature: inbound-push-gateway, Property 42: crash between write and ledger
    stamps = _stamps(hours)
    source, tsdb = FakeSource(stamps), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        first = _engine(directory, source, tsdb, blocking=_crashing(crash_at))
        try:
            _run(first)
        except Crash:
            pass
        before, sent = set(tsdb.rows), len(tsdb.bodies)
        _run(_engine(directory, source, tsdb), 4)
        resent = {
            key
            for body in tsdb.bodies[sent:]
            for line in body.splitlines()
            for key in [(parse_line(line)[3], parse_line(line)[1]["identity"], parse_line(line)[1]["object_id"], parse_line(line)[2]["occurrence"])]
        }
    assert not resent & before
    assert _stored(tsdb) == sorted(stamps)


def test_sync_sends_nothing_while_the_device_queue_is_busy() -> None:
    source, tsdb = FakeSource(_stamps(range(3, 10))), FakeHistoryTsdb("questdb")
    source.idle = False
    with tempfile.TemporaryDirectory() as directory:
        report = _run(_engine(directory, source, tsdb))[0]
    assert report.status == STATUS_BUSY
    assert source.logger.queries == [] and tsdb.bodies == []


def test_a_different_serial_number_stops_the_sync_until_it_is_accepted() -> None:
    source, tsdb = FakeSource(_stamps(range(3, 10))), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb)
        _run(engine)
        queries = len(source.logger.queries)
        source.identity = "serial-2"
        report = _run(engine)[0]
        assert report.status == STATUS_IDENTITY_MISMATCH
        assert engine.status("wr1") == STATUS_IDENTITY_MISMATCH
        assert len(source.logger.queries) == queries
        engine.accept_identity("wr1", "serial-2")
        assert _run(engine)[0].status == "ok"


def test_sync_sql_is_read_only_and_never_touches_views_or_the_live_table() -> None:
    # Feature: inbound-push-gateway, Property 32: only the history dataset is touched
    recording = RecordingExecute(ttl=(30, "DAY", "MONTH"))
    source, tsdb = FakeSource(_stamps(range(3, 10))), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb, execute=recording)
        _run(engine, 2)
    assert recording.statements
    for statement in recording.statements:
        assert statement.startswith("CREATE TABLE IF NOT EXISTS")
        assert not re.search(r"materialized|view|refresh|drop|insert|update|delete", statement, re.IGNORECASE)
    guarded = read_only(recording)
    with pytest.raises(ValueError):
        guarded("DROP TABLE rct_history;")
    with pytest.raises(ValueError):
        guarded("SELECT 1; REFRESH MATERIALIZED VIEW x")


def test_the_scheduler_runs_on_connect_reconnect_trigger_and_daily_only_while_attached() -> None:
    clock = [NOW]
    epochs: dict[str, int | None] = {"wr1": None}
    runs: list[str] = []

    async def run_once(device_id):
        runs.append(device_id)
        return RunReport(device_id, "ok")

    async def token():
        return ("h", "p")

    scheduler = HistoryScheduler(run_once, token, lambda: ["wr1"], lambda d: epochs[d], lambda: clock[0])

    def tick():
        asyncio.run(scheduler.tick())

    tick()
    assert runs == []  # no attached session: nothing is sent, nothing is dialled
    epochs["wr1"] = 1
    tick()
    tick()
    assert runs == ["wr1"]
    epochs["wr1"] = 2  # reconnect
    tick()
    assert len(runs) == 2
    scheduler.trigger("tsdb_recovered")
    tick()
    assert len(runs) == 3
    clock[0] += timedelta(days=1, minutes=1)
    tick()
    assert len(runs) == 4


# --- S13: target fingerprint, coverage audit, consistency checks ----------------------------------


class FakeTarget:
    """A QuestDB-like target on top of the fake TSDB: server id, marker rows, no gateway."""

    renews_marker = False

    def __init__(self, tsdb: FakeHistoryTsdb) -> None:
        self.tsdb, self.server_id = tsdb, "1"

    def identify(self) -> TargetFingerprint:
        return TargetFingerprint("questdb", "http://127.0.0.1:9000", HISTORY_TABLE, self.server_id)

    def marker(self, ledger_id):
        row = self.tsdb.markers.get(ledger_id)
        return None if row is None else Marker(row[0], datetime.fromtimestamp(row[1] / 1e9, UTC))

    def write_marker(self, ledger_id, fingerprint, now) -> None:
        self.tsdb.send(None, marker_line(f"{HISTORY_TABLE}_marker", ledger_id, fingerprint, now))


def _written_keys(tsdb: FakeHistoryTsdb, since: int) -> set[int]:
    stamps = set()
    for body in tsdb.bodies[since:]:
        for line in body.splitlines():
            measurement, _, _, stamp = parse_line(line)
            if not measurement.endswith("_marker"):
                stamps.add(stamp // 10**9)
    return stamps


def _present_native(directory, stamp: int) -> bool:
    intervals = IntervalStore(LedgerDb(Path(directory) / "rct-history.db"))
    moment = datetime.fromtimestamp(stamp, UTC)
    return any(
        item.state is CoverageState.PRESENT_NATIVE and item.start <= moment < item.end
        for item in intervals.load(IDENTITY, SERIES.object_id)
    )


@settings(max_examples=100, deadline=None)
@given(
    hours=hour_sets(),
    loss=st.sampled_from(["delete", "wipe", "restore", "switch"]),
    drop=st.sets(st.integers(min_value=0, max_value=23)),
)
def test_every_tsdb_loss_is_audited_and_only_lost_ranges_are_requested(hours, loss, drop) -> None:
    # Feature: inbound-push-gateway, Property 39: recovery after TSDB loss
    stamps = _stamps(hours)
    source, tsdb = FakeSource(stamps), FakeHistoryTsdb("questdb")
    target = FakeTarget(tsdb)
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb, target=target)
        _run(engine, 4)
        assert _stored(tsdb) == sorted(stamps)
        keys = sorted(tsdb.rows)
        if loss == "delete":
            lost_keys = {key for i, key in enumerate(keys) if i in drop}
        else:
            lost_keys = set(keys) if loss != "restore" else set(keys[len(keys) // 2 :])
        for key in lost_keys:
            del tsdb.rows[key]
        if loss in ("wipe", "switch"):
            target.server_id = "2"
        if loss in ("restore", "switch"):
            tsdb.markers.clear()
        lost = {key[0] // 10**9 for key in lost_keys}
        queries, sent = len(source.logger.queries), len(tsdb.bodies)
        policy = engine._retention.current(NOW)
        engine._auditor.run("wr1", IDENTITY, policy, NOW)
        engine._auditor.ensure_marker(NOW)
        # Audit step alone: nothing the TSDB lost may stay PRESENT_NATIVE, and no frame was sent.
        assert not any(_present_native(directory, stamp) for stamp in lost)
        assert len(source.logger.queries) == queries
        _run(engine, 4)
        recovered_queries = len(source.logger.queries) - queries
        counters = engine.audit_counters.items()
    assert _stored(tsdb) == sorted(stamps)
    assert _written_keys(tsdb, sent) == lost
    assert (recovered_queries > 0) == bool(lost)
    reasons = {reason for (_, reason) in counters}
    expected = {
        "delete": {AuditReason.RECORDS_LOST.value} if lost else set(),
        "wipe": {AuditReason.TARGET_CHANGED.value},
        "switch": {AuditReason.TARGET_CHANGED.value},
        "restore": {AuditReason.RESTORE_SUSPECTED.value},
    }[loss]
    assert reasons == expected


def test_a_healthy_target_is_audited_without_findings_queries_or_writes() -> None:
    source, tsdb = FakeSource(_stamps(range(3, 20))), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb, target=FakeTarget(tsdb))
        _run(engine, 3)
        queries, bodies = len(source.logger.queries), len(tsdb.bodies)
        _run(engine, 2)
    assert (len(source.logger.queries), len(tsdb.bodies)) == (queries, bodies)
    assert engine.audit_counters.items() == {}
    assert len(tsdb.markers) == 1


class RecordingPresence:
    def __init__(self) -> None:
        self.reads: list[tuple[datetime, datetime]] = []

    def read(self, identity, object_id, start, end):
        self.reads.append((start, end))
        return {}


@settings(max_examples=100, deadline=None)
@given(days=st.integers(min_value=1, max_value=400), window=st.integers(min_value=1, max_value=60))
def test_the_audit_visits_every_range_of_a_series_within_ceil_length_over_window_runs(days, window) -> None:
    # Feature: inbound-push-gateway, Property 40: audit pass is complete
    earliest = datetime(2026, 1, 1, tzinfo=UTC)
    latest = earliest + timedelta(days=days)
    state = SeriesState(
        IDENTITY, SERIES.object_id, SERIES.name, "minutes", "available", HASH, NOW,
        earliest=earliest, latest=latest, exhausted=True, resolution_seconds=86400.0,
    )
    series_end = latest + timedelta(days=1)
    presence = RecordingPresence()
    with tempfile.TemporaryDirectory() as directory:
        ledger = LedgerDb(Path(directory) / "rct-history.db")
        ledger.migrate()
        SeriesStore(ledger).save(state)
        auditor = CoverageAuditor(
            ledger, FakeTarget(FakeHistoryTsdb("questdb")), CoverageVerifier(presence),
            window=timedelta(days=window),
        )
        policy = RetentionAdapter(StubRetention(None)).current(NOW)
        runs = -(-(days + 1) // window)
        for _ in range(runs):
            auditor.run("wr1", IDENTITY, policy, NOW)
    covered = earliest
    for start, end in sorted(presence.reads):
        if start <= covered:
            covered = max(covered, end)
    assert covered >= series_end
    assert len(presence.reads) <= runs
    assert AUDIT_WINDOW == timedelta(days=31)


def test_the_auditor_and_the_fingerprint_import_nothing_that_reaches_the_inverter() -> None:
    # Feature: inbound-push-gateway, 19.9: no gateway, serializer, endpoint or transport reference
    import ast

    for name in ("auditor", "fingerprint"):
        tree = ast.parse((Path(__file__).resolve().parent.parent / "app" / "history" / f"{name}.py").read_text())
        modules = {
            node.module if isinstance(node, ast.ImportFrom) else alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import | ast.ImportFrom)
            for alias in (node.names if isinstance(node, ast.Import) else [None])
            if (node.module if isinstance(node, ast.ImportFrom) else alias.name)
        }
        assert not [m for m in modules if m.startswith(("app.gateway", "app.transport", "app.serializer"))]


def test_a_marker_is_written_once_for_a_new_target_and_a_changed_server_id_is_detected() -> None:
    source, tsdb = FakeSource(_stamps(range(3, 8))), FakeHistoryTsdb("questdb")
    target = FakeTarget(tsdb)
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb, target=target)
        _run(engine, 2)
        assert len(tsdb.markers) == 1
        marker = next(iter(tsdb.markers.values()))
        assert marker[0] == target.identify().text()
        target.server_id = "7"
        _run(engine, 1)
        assert next(iter(tsdb.markers.values()))[0] == target.identify().text()
    assert engine.audit_counters.items() == {("wr1", "target_changed"): 1}


# --- consistency checker -------------------------------------------------------------------------


class MapPresence:
    def __init__(self) -> None:
        self.data: dict[int, dict[tuple[datetime, int], Existing]] = {}
        self.reads = 0

    def read(self, identity, object_id, start, end):
        self.reads += 1
        return {k: v for k, v in self.data.get(object_id, {}).items() if start <= k[0] < end}


CONS_DAY = ("logger_day_eload_log_ts", 0x10)
CONS_MONTH = ("logger_month_eload_log_ts", 0x20)
CONSISTENCY_NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
APRIL = datetime(2026, 4, 1, tzinfo=UTC)


def _consistency(directory, presence, *, covered=True):
    ledger = LedgerDb(Path(directory) / "rct-history.db")
    ledger.migrate()
    store, intervals = SeriesStore(ledger), IntervalStore(ledger)
    for (name, object_id), family, step in ((CONS_DAY, "day", 86400.0), (CONS_MONTH, "month", 2592000.0)):
        store.save(
            SeriesState(
                IDENTITY, object_id, name, family, "available", HASH, NOW,
                earliest=datetime(2026, 1, 1, tzinfo=UTC), latest=datetime(2026, 6, 1, tzinfo=UTC),
                exhausted=True, resolution_seconds=step,
            )
        )
        if covered:
            intervals.replace_span(
                IDENTITY, object_id, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC),
                [Interval(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC), CoverageState.PRESENT_NATIVE)],
                NOW,
            )
    return ConsistencyChecker(ledger, CoverageVerifier(presence)), ledger


def _fill(presence, *, day_value=10.0, month_value=300.0, final=True, skip_day=None, month_final=True):
    presence.data[CONS_DAY[1]] = {
        (APRIL + timedelta(days=d), 0): Existing(day_value, final) for d in range(30) if d != skip_day
    }
    presence.data[CONS_MONTH[1]] = {(APRIL, 0): Existing(month_value, month_final)}


@pytest.fixture
def energy_totals(monkeypatch):
    from gillbates_rct_history import normalize

    monkeypatch.setitem(normalize._VALUE_KINDS, CONS_DAY[0], ValueKind.ENERGY_PERIOD_TOTAL)
    monkeypatch.setitem(normalize._VALUE_KINDS, CONS_MONTH[0], ValueKind.ENERGY_PERIOD_TOTAL)


def _findings(ledger):
    with ledger.connect() as db:
        return db.execute("SELECT kind, detail FROM findings WHERE kind = 'consistency'").fetchall()


def test_a_deviation_beyond_the_tolerance_is_a_finding_and_nothing_is_written(energy_totals) -> None:
    presence = MapPresence()
    _fill(presence, month_value=450.0)
    before = {k: dict(v) for k, v in presence.data.items()}
    with tempfile.TemporaryDirectory() as directory:
        checker, ledger = _consistency(directory, presence)
        first = checker.run(IDENTITY, CONSISTENCY_NOW)
        second = checker.run(IDENTITY, CONSISTENCY_NOW)
        stored = _findings(ledger)
        count = checker.open_count()
    assert [f.check for f in first] == ["day_month"] and second == []
    assert len(stored) == 1 and count == 1
    assert presence.data == before


@pytest.mark.parametrize("case", ["within_tolerance", "not_final", "month_not_final", "day_missing", "uncovered"])
def test_only_final_fully_covered_periods_with_a_real_difference_are_reported(energy_totals, case) -> None:
    presence = MapPresence()
    _fill(
        presence,
        month_value=300.0 if case == "within_tolerance" else 450.0,
        final=case != "not_final",
        month_final=case != "month_not_final",
        skip_day=3 if case == "day_missing" else None,
    )
    with tempfile.TemporaryDirectory() as directory:
        checker, ledger = _consistency(directory, presence, covered=case != "uncovered")
        assert checker.run(IDENTITY, CONSISTENCY_NOW) == []
        assert _findings(ledger) == []


def test_without_energy_period_total_evidence_nothing_is_read_or_checked() -> None:
    presence = MapPresence()
    _fill(presence, month_value=450.0)
    with tempfile.TemporaryDirectory() as directory:
        checker, _ = _consistency(directory, presence)
        assert checker.run(IDENTITY, CONSISTENCY_NOW) == []
    assert presence.reads == 0


@settings(max_examples=100, deadline=None)
@given(
    days=st.lists(st.floats(min_value=0, max_value=1e5, allow_nan=False), min_size=30, max_size=30),
    month=st.floats(min_value=0, max_value=3e6, allow_nan=False),
    final=st.booleans(),
)
def test_the_consistency_check_never_changes_a_record(days, month, final) -> None:
    # Feature: inbound-push-gateway, Property 44: the consistency check is read-only
    presence = MapPresence()
    presence.data[CONS_DAY[1]] = {
        (APRIL + timedelta(days=d), 0): Existing(value, final) for d, value in enumerate(days)
    }
    presence.data[CONS_MONTH[1]] = {(APRIL, 0): Existing(month, True)}
    before = {k: dict(v) for k, v in presence.data.items()}
    from gillbates_rct_history import normalize

    kinds = {CONS_DAY[0]: ValueKind.ENERGY_PERIOD_TOTAL, CONS_MONTH[0]: ValueKind.ENERGY_PERIOD_TOTAL}
    with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patch:
        for name, kind in kinds.items():
            patch.setitem(normalize._VALUE_KINDS, name, kind)
        checker, _ = _consistency(directory, presence)
        checker.run(IDENTITY, CONSISTENCY_NOW)
    assert presence.data == before


# --- S14: reporting, extension approval, history metrics ---------------------------------------
def _reporter(directory, engine, gates=lambda: None):
    ledger = LedgerDb(Path(directory) / "rct-history.db")
    return HistoryReporter(ledger, engine, lambda: ["wr1"], gates, monotonic=lambda: 0.0), ledger


def test_the_report_lists_coverage_per_series_and_counts_written_records() -> None:
    stamps = _stamps(range(3, 12))
    source, tsdb = FakeSource(stamps), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb)
        _run(engine, 3)
        reporter, ledger = _reporter(directory, engine)
        view = reporter.history_summary()[0]
        row = view["series"][0]
        assert view["sync_status"] == "ok" and view["identity"] == IDENTITY
        assert view["channel_unverified"] is False and view["identity_mismatch"] is False
        assert row["status"] == "available" and row["missing_records"] == 0
        assert row["earliest"] and row["latest"] and row["missing"]["ranges"] == []
        assert row["coverage_seconds"].get(CoverageState.PRESENT_NATIVE.value, 0) > 0
        # an open MISSING range is reported with its size
        series = SeriesStore(ledger).all(IDENTITY)[0]
        start = datetime.fromisoformat(row["earliest"])
        IntervalStore(ledger).replace_span(
            IDENTITY, series.object_id, start, start + timedelta(hours=2),
            [Interval(start, start + timedelta(hours=2), CoverageState.MISSING)], NOW,
        )
        again = reporter.history_summary()[0]["series"][0]
        assert again["missing_records"] == 2 and len(again["missing"]["ranges"]) == 1
        metrics = reporter.history_metrics()[0]
    assert metrics.writes["ok"] == len(stamps) and metrics.writes["error"] == 0


def test_history_status_carries_channel_unverified_until_gate_g3_is_go() -> None:
    from app.history.gates import GateId, GateState, GateStore

    source, tsdb = FakeSource(_stamps(range(3, 6))), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb)
        _run(engine)
        store = GateStore(LedgerDb(Path(directory) / "rct-history.db"))
        reporter, _ = _reporter(directory, engine, lambda: store)
        assert reporter.history_summary()[0]["channel_unverified"] is True
        store.set(GateId.G3, GateState.GO, "admin", "capture-1")
        assert reporter.history_summary()[0]["channel_unverified"] is False


def test_audit_and_identity_findings_are_reported_with_their_device() -> None:
    source, tsdb = FakeSource(_stamps(range(3, 6))), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb)
        _run(engine)
        source.identity = "serial-2"
        _run(engine)
        reporter, ledger = _reporter(directory, engine)
        SeriesStore(ledger).add_finding("records_lost", IDENTITY, 0, {"cells": 3}, NOW)
        found = {item["kind"]: item for item in reporter.audit_findings()}
        assert reporter.history_summary()[0]["identity_mismatch"] is True
    assert found["identity_mismatch"]["device_id"] == "wr1"
    assert found["records_lost"]["device_id"] == "wr1"


def test_an_extension_waits_for_approval_and_reports_what_becomes_eligible() -> None:
    from app.history.planner import REASON_EXTENSION_PENDING

    source, tsdb = FakeSource(_stamps(range(3, 12))), FakeHistoryTsdb("questdb")
    with tempfile.TemporaryDirectory() as directory:
        engine = _engine(directory, source, tsdb)
        _run(engine, 3)
        reporter, ledger = _reporter(directory, engine)
        assert reporter.retention_extension() is None
        assert reporter.approve_extension()["approved"] is False
        series = SeriesStore(ledger).all(IDENTITY)[0]
        start = series.earliest - timedelta(hours=1)
        held = [
            Interval(start, start + timedelta(hours=3), CoverageState.EXPIRED, REASON_EXTENSION_PENDING)
        ]
        IntervalStore(ledger).replace_span(IDENTITY, series.object_id, start, start + timedelta(hours=3), held, NOW)
        with ledger.connect() as db:
            db.execute(
                "INSERT INTO policy (version, retention, created_at, status) "
                "VALUES ('v-new', '{}', ?, 'pending_approval')",
                (NOW.isoformat(),),
            )
        scope = reporter.retention_extension()
        assert scope["version"] == "v-new" and scope["recoverable_records"] == 2
        assert scope["series"][0]["unrecoverable_records"] == 1
        outcome = reporter.approve_extension()
        assert outcome["approved"] is True and outcome["scope"]["recoverable_records"] == 2
        assert reporter.retention_extension() is None
        assert reporter.approve_extension()["approved"] is False
