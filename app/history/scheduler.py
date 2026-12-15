#!/usr/bin/env python3
#
# app/history/scheduler.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Decides when the history sync runs; it never opens a connection itself."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from app.history.engine import (
    STATUS_BUSY,
    STATUS_TSDB_UNAVAILABLE,
    STATUS_UNREACHABLE,
    RunReport,
)

log = logging.getLogger(__name__)

POLL_SECONDS = 30.0
DAILY = timedelta(days=1)
CHANGE_CHECK = timedelta(minutes=15)
RETRY = timedelta(minutes=5)


class HistoryScheduler:
    """Runs the engine after a connect or reconnect, a TSDB recovery, daily and on catalog or policy change."""

    def __init__(
        self,
        run_once: Callable[[str], Awaitable[RunReport]],
        change_token: Callable[[], Awaitable[object]],
        devices: Callable[[], list[str]],
        attached: Callable[[str], int | None],
        now: Callable[[], datetime],
        *,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._run_once = run_once
        self._change_token = change_token
        self._devices = devices
        self._attached = attached
        self._now = now
        self._poll = poll_seconds
        self._wake = asyncio.Event()
        self._forced = False
        self._epochs: dict[str, int] = {}
        self._next: dict[str, datetime] = {}
        self._token: object = None
        self._token_at: datetime | None = None
        self.reasons: list[str] = []

    def trigger(self, reason: str) -> None:
        """Ask every attached device for a run; called from the TSDB recovery hook."""
        self.reasons.append(reason)
        del self.reasons[:-20]
        self._forced = True
        self._wake.set()

    async def run(self) -> None:
        while True:
            await self.tick()
            try:
                await asyncio.wait_for(self._wake.wait(), self._poll)
            except TimeoutError:
                pass
            self._wake.clear()

    async def tick(self) -> list[RunReport]:
        """One pass over the devices; a run starts only for an attached device with a reason."""
        now = self._now()
        if await self._changed(now):
            self._forced = True
        forced, self._forced = self._forced, False
        reports: list[RunReport] = []
        for device_id in self._devices():
            epoch = self._attached(device_id)
            if epoch is None:
                self._epochs.pop(device_id, None)
                continue
            due = self._next.get(device_id)
            if not (forced or self._epochs.get(device_id) != epoch or (due is not None and now >= due)):
                continue
            self._epochs[device_id] = epoch
            report = await self._run_once(device_id)
            reports.append(report)
            self._next[device_id] = now + self._delay(report)
        return reports

    @staticmethod
    def _delay(report: RunReport) -> timedelta:
        retry = (STATUS_BUSY, STATUS_UNREACHABLE, STATUS_TSDB_UNAVAILABLE)
        return RETRY if report.status in retry else DAILY

    async def _changed(self, now: datetime) -> bool:
        if self._token_at is not None and now - self._token_at < CHANGE_CHECK:
            return False
        self._token_at = now
        token = await self._change_token()
        if token is None:
            return False
        changed = self._token is not None and token != self._token
        self._token = token
        if changed:
            self.reasons.append("catalog_or_policy_changed")
        return changed
