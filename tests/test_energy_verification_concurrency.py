#!/usr/bin/env python3
#
# tests/test_energy_verification_concurrency.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""F1: the per-device verification session's busy lock is the operation mutex.

A control test holds ``session.busy`` for the whole 0 W hardware hold. ``commit`` and ``start`` must
treat that lock as a mutex, not a point-in-time flag, so overlapping admin requests cannot orphan a
running verification, replace an in-flight session, or store capability-lifting evidence while a
hardware test is active. These tests exercise the refusal paths directly with light fakes; they do
not drive a real inverter, which the module's higher-level flow would require.
"""

import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.admin import energy_api as api
from app.admin import energy_verification as ev
from app.dispatch.capabilities import CapabilityRecord, CapabilityStatus
from app.dispatch.controller import CapabilityConflict
from app.dispatch.models import DispatchMode

DEVICE = "main"


class _Clock:
    def now(self) -> datetime:
        return datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return 1000.0


async def _fail_if_called(*args, **kwargs):  # pragma: no cover - asserted never reached
    raise AssertionError(
        "set_capabilities must not run while the control test holds the mutex"
    )


def _request(sessions: dict[str, ev._Session]):
    """A minimal Request-like object: just the app.state the refusal paths read before any I/O."""
    dispatch = SimpleNamespace(set_capabilities=_fail_if_called)
    runtime = SimpleNamespace(
        devices={DEVICE: object()}, clock=_Clock(), dispatch=dispatch
    )
    state = SimpleNamespace(runtime=runtime, energy_verification_sessions=sessions)
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _ready_session() -> ev._Session:
    clock = _Clock()
    session = ev._Session(
        clock.now(),
        clock.monotonic() + ev.SESSION_TTL.total_seconds(),
        "MODEL",
        "FW",
        "percent",
    )
    # A completed-looking session so can_commit would otherwise pass; the point under test is the lock.
    session.battery_discharge_positive = True
    session.grid_import_positive = True
    session.code = 2
    session.enum_byte_width = 1
    session.bool_byte_width = 1
    return session


def test_commit_refuses_while_a_control_test_holds_the_lock() -> None:
    session = _ready_session()
    sessions = {DEVICE: session}
    request = _request(sessions)

    async def scenario() -> None:
        async with session.busy:  # stand in for an in-flight control test
            with pytest.raises(HTTPException) as caught:
                await ev.commit(
                    request, DEVICE, ev.ConfirmBody(confirm=True), admin=None
                )
            assert caught.value.status_code == 409
            assert caught.value.detail == "The control test is running."
        # The session was neither stored nor removed: the in-flight operation keeps its session.
        assert sessions[DEVICE] is session

    asyncio.run(scenario())


def test_revoke_conflict_does_not_pause_automatic_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request({})
    request.app.state.energy_verification_status = {}
    records = [CapabilityRecord(DEVICE, name) for name in api._VERIFIED_CAPABILITIES]
    request.app.state.runtime.dispatch.capabilities = lambda _d: records
    writes = []
    request.app.state.admin_store = SimpleNamespace(put=lambda *args: writes.append(args))

    async def conflict(_device, _records):
        raise CapabilityConflict(DEVICE, "active", DispatchMode.HOLD)

    request.app.state.runtime.dispatch.set_capabilities = conflict

    async def scenario():
        with pytest.raises(HTTPException) as caught:
            await api.delete_hardware_verification(request, DEVICE, None)
        assert caught.value.status_code == 409
        assert writes == []
        assert request.app.state.energy_verification_status == {}
        assert not api.verification_write_lock(request, DEVICE).locked()

    asyncio.run(scenario())


def test_revoke_reads_latest_evidence_after_waiting_for_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request({})
    records = [CapabilityRecord(DEVICE, name, note="old") for name in api._VERIFIED_CAPABILITIES]
    reads = []
    saved = []

    def capabilities(_d):
        reads.append(True)
        return records

    async def persist(_d, replacement):
        saved.extend(replacement)

    async def status(*args):
        return "status"

    request.app.state.runtime.dispatch.capabilities = capabilities
    request.app.state.runtime.dispatch.set_capabilities = persist
    monkeypatch.setattr(api, "_admin_status", status)

    async def scenario():
        lock = api.verification_write_lock(request, DEVICE)
        await lock.acquire()
        task = asyncio.create_task(api.delete_hardware_verification(request, DEVICE, None))
        try:
            await asyncio.sleep(0)  # Give the request one turn to reach the held writer mutex.
            assert reads == []
            records[:] = [replace(record, note="new") for record in records]
            lock.release()
            assert await asyncio.wait_for(task, 1) == "status"
            assert {record.note for record in saved} == {"new"}
            assert {record.status for record in saved} == {CapabilityStatus.UNVERIFIED}
        finally:
            if lock.locked():
                lock.release()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_automatic_attempt_serializes_start_control_commit_and_revoke(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request({})
    entered = asyncio.Event()
    release = asyncio.Event()
    request.app.state.runtime.ensure_accepting = lambda: None
    saved = []
    records = [CapabilityRecord(DEVICE, name) for name in api._VERIFIED_CAPABILITIES]
    request.app.state.runtime.dispatch.capabilities = lambda _d: records

    async def persist(_d, replacement):
        saved.extend(replacement)

    async def attempt(*args):
        entered.set()
        await release.wait()
        return ev.AutomaticVerificationStatus("retrying")

    async def status(*args):
        return "status"

    request.app.state.runtime.dispatch.set_capabilities = persist
    monkeypatch.setattr(ev, "_automatic_attempt_locked", attempt)
    monkeypatch.setattr(api, "_admin_status", status)

    async def scenario():
        task = asyncio.create_task(ev._automatic_attempt(request, DEVICE))
        revoke = None
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with pytest.raises(HTTPException) as caught:
                await ev.start(request, DEVICE, None)
            assert caught.value.status_code == 409
            request.app.state.energy_verification_sessions[DEVICE] = _ready_session()
            for call in (ev.control_test, ev.commit):
                with pytest.raises(HTTPException) as caught:
                    await call(request, DEVICE, ev.ConfirmBody(confirm=True), None)
                assert caught.value.status_code == 409
            assert (await ev._automatic_attempt(request, DEVICE)).state == "retrying"
            revoke = asyncio.create_task(api.delete_hardware_verification(request, DEVICE, None))
            await asyncio.sleep(0)  # A held mutex, not elapsed time, prevents the write.
            assert saved == []
            release.set()
            await asyncio.wait_for(task, 1)
            assert await asyncio.wait_for(revoke, 1) == "status"
            assert len(saved) == 3
        finally:
            release.set()
            for pending in (task, revoke):
                if pending is not None and not pending.done():
                    pending.cancel()
            await asyncio.gather(*[item for item in (task, revoke) if item is not None], return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", [False, True])
def test_commit_clears_pause_only_after_persist_under_shared_mutex(
    monkeypatch: pytest.MonkeyPatch, conflict: bool
) -> None:
    session = _ready_session()
    request = _request({DEVICE: session})
    events = []

    async def state(*args, **kwargs):
        return SimpleNamespace(can_commit=True)

    async def text(_request, _device, name, _limit):
        return "MODEL" if name == "android_description" else "FW"

    async def persist(*args):
        assert api.verification_write_lock(request, DEVICE).locked()
        assert session.busy.locked()
        events.append("persist")
        if conflict:
            raise CapabilityConflict(DEVICE, "active", DispatchMode.HOLD)

    async def status(*args):
        return "status"

    request.app.state.runtime.dispatch.set_capabilities = persist
    request.app.state.runtime.dispatch.capabilities = lambda _d: []
    request.app.state.admin_store = SimpleNamespace(delete=lambda _key: events.append("clear"))
    monkeypatch.setattr(ev, "_state", state)
    monkeypatch.setattr(ev, "_text", text)
    monkeypatch.setattr(ev, "_admin_status", status)

    async def scenario():
        if conflict:
            with pytest.raises(HTTPException) as caught:
                await ev.commit(request, DEVICE, ev.ConfirmBody(confirm=True), None)
            assert caught.value.status_code == 409
            assert events == ["persist"]
            assert request.app.state.energy_verification_sessions[DEVICE] is session
        else:
            assert await ev.commit(request, DEVICE, ev.ConfirmBody(confirm=True), None) == "status"
            assert events == ["persist", "clear"]
            assert DEVICE not in request.app.state.energy_verification_sessions
        assert not api.verification_write_lock(request, DEVICE).locked()

    asyncio.run(scenario())


def test_control_test_loads_validated_catalog_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ready_session()
    request = _request({DEVICE: session})
    request.app.state.runtime.ensure_accepting = lambda: None
    request.app.state.runtime.settings = SimpleNamespace(object_registry_path="registry")
    loaded_threads = []

    def load(path):
        assert path == "registry"
        loaded_threads.append(threading.get_ident())
        return SimpleNamespace(object_entry=lambda _name: SimpleNamespace(byte_width=1))

    async def preflight(*args):
        return []

    async def hold(*args, **kwargs):
        return 2, "restored", None

    async def state(*args):
        return "status"

    monkeypatch.setattr(ev.RegistryCatalog, "from_file", load)
    monkeypatch.setattr(ev, "_preflight", preflight)
    monkeypatch.setattr(ev, "_run_hold_test", hold)
    monkeypatch.setattr(ev, "_state", state)

    async def scenario():
        loop_thread = threading.get_ident()
        assert await ev.control_test(request, DEVICE, ev.ConfirmBody(confirm=True), None) == "status"
        assert len(loaded_threads) == 1 and loaded_threads[0] != loop_thread
        assert session.code == 2 and session.enum_byte_width == session.bool_byte_width == 1

    asyncio.run(scenario())


def test_start_refuses_to_replace_a_busy_session() -> None:
    session = _ready_session()
    sessions = {DEVICE: session}
    request = _request(sessions)

    async def scenario() -> None:
        async with session.busy:
            with pytest.raises(HTTPException) as caught:
                await ev.start(request, DEVICE, admin=None)
            assert caught.value.status_code == 409
            assert caught.value.detail == "The control test is running."
        # start() neither dropped nor replaced the busy session.
        assert sessions[DEVICE] is session

    asyncio.run(scenario())


def test_commit_runs_its_whole_body_under_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With no control test active, commit must still hold the mutex across its awaited reads and the
    # store, so a control test that starts mid-commit blocks instead of racing in. _state() is the
    # first awaited call inside the critical section; observing the lock held there proves the body
    # runs under it rather than past a one-shot check.
    session = _ready_session()
    request = _request({DEVICE: session})
    observed: dict[str, bool] = {}

    async def fake_state(req, device_id, sess, *, readings=True):
        observed["locked_during_body"] = sess.busy.locked()
        raise HTTPException(
            409, "stop after observing the lock"
        )  # short-circuit the rest of commit

    monkeypatch.setattr(ev, "_state", fake_state)

    async def scenario() -> None:
        with pytest.raises(HTTPException):
            await ev.commit(request, DEVICE, ev.ConfirmBody(confirm=True), admin=None)
        assert observed["locked_during_body"] is True
        assert session.busy.locked() is False  # released on exit

    asyncio.run(scenario())
