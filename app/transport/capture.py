#!/usr/bin/env python3
#
# app/transport/capture.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Bounded diagnostic capture of inbound sessions (handshake bytes, frames, non-frame runs)."""
import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from gillbates_rct_protocol.frames import Frame

from app.transport.inbound import shorten_peer

log = logging.getLogger(__name__)

SESSION_RAW_LIMIT = 4096  # received bytes kept per session
SESSION_FRAME_LIMIT = 64  # decoded received frames and sent frames, each, per session
RUN_BYTE_LIMIT = 256  # bytes kept of one non-frame run
SESSION_RUN_LIMIT = 64  # non-frame runs kept per session
FRAME_EXCERPT_LIMIT = 256  # payload bytes kept of one frame
TOTAL_LIMIT = 256 * 1024
_ENTRY_OVERHEAD = 16  # accounted per frame entry on top of its payload excerpt
_SESSION_OVERHEAD = 128


@dataclass(slots=True)
class _Session:
    endpoint_id: str
    peer: str
    epoch: int
    started_at: datetime
    raw: bytearray = field(default_factory=bytearray)
    raw_total: int = 0
    frames: list[dict[str, object]] = field(default_factory=list)
    sent: list[dict[str, object]] = field(default_factory=list)
    runs: list[dict[str, object]] = field(default_factory=list)
    size: int = 0
    rx_frames: int = 0
    tx_frames: int = 0
    run_bytes: int = 0
    run_open: bool = False  # the next discarded bytes continue the last run
    ended: bool = False
    end_reason: str | None = None

    def export(self) -> dict[str, object]:
        return {
            "endpoint": self.endpoint_id,
            "peer": self.peer,
            "epoch": self.epoch,
            "started_at": self.started_at.isoformat(),
            "ended": self.ended,
            "end_reason": self.end_reason,
            "raw_hex": self.raw.hex(),
            "raw_bytes_seen": self.raw_total,
            "frames": list(self.frames),
            "sent": list(self.sent),
            "non_frame_runs": list(self.runs),
            "counts": {
                "rx_frames": self.rx_frames,
                "tx_frames": self.tx_frames,
                "non_frame_bytes": self.run_bytes,
            },
        }


class SessionCapture:
    """Write handle of one session; every call is a no-op once the session was evicted."""

    def __init__(self, recorder: CaptureRecorder, session: _Session, key: tuple[str, int]) -> None:
        self._recorder = recorder
        self._session = session
        self._key = key

    def rx(self, data: bytes) -> None:
        self._recorder._add_raw(self._key, self._session, data)

    def run(self, data: bytes) -> None:
        self._recorder._add_run(self._key, self._session, data)

    def frame(self, frame: Frame, *, sent: bool) -> None:
        self._recorder._add_frame(self._key, self._session, frame, sent)

    def end(self, reason: str) -> None:
        self._recorder._end(self._session, reason)


class CaptureRecorder:
    """Keeps the start of every session within fixed per-session and global limits."""

    def __init__(
        self,
        monotonic: Callable[[], float],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        total_limit: int = TOTAL_LIMIT,
    ) -> None:
        self._monotonic = monotonic
        self._now = now
        self._total_limit = total_limit
        self._sessions: OrderedDict[tuple[str, int], _Session] = OrderedDict()
        self._size = 0

    @property
    def size(self) -> int:
        return self._size

    def session_started(self, endpoint_id: str, host: str, epoch: int) -> SessionCapture:
        session = _Session(endpoint_id, shorten_peer(host), epoch, self._now())
        key = (endpoint_id, epoch)
        self._sessions[key] = session
        self._account(key, session, _SESSION_OVERHEAD)  # bounds the number of empty sessions too
        return SessionCapture(self, session, key)

    def export(self, endpoint_id: str | None = None, epoch: int | None = None) -> dict[str, object]:
        sessions = [
            s.export()
            for (eid, ep), s in self._sessions.items()
            if (endpoint_id is None or eid == endpoint_id) and (epoch is None or ep == epoch)
        ]
        return {"limits": self.limits(), "size_bytes": self._size, "sessions": sessions}

    @staticmethod
    def limits() -> dict[str, int]:
        return {
            "session_raw_bytes": SESSION_RAW_LIMIT,
            "session_frames": SESSION_FRAME_LIMIT,
            "non_frame_run_bytes": RUN_BYTE_LIMIT,
            "total_bytes": TOTAL_LIMIT,
        }

    def _live(self, key: tuple[str, int], session: _Session) -> bool:
        return self._sessions.get(key) is session

    def _account(self, key: tuple[str, int], session: _Session, size: int) -> None:
        session.size += size
        self._size += size
        while self._size > self._total_limit and len(self._sessions) > 1:
            oldest_key = next(iter(self._sessions))
            if oldest_key == key:
                self._sessions.move_to_end(key)
                continue
            evicted = self._sessions.pop(oldest_key)
            self._size -= evicted.size

    def _add_raw(self, key: tuple[str, int], session: _Session, data: bytes) -> None:
        if not data or not self._live(key, session):
            return
        session.raw_total += len(data)
        session.run_open = False
        take = data[: SESSION_RAW_LIMIT - len(session.raw)]
        if take:
            session.raw += take
            self._account(key, session, len(take))

    def _add_run(self, key: tuple[str, int], session: _Session, data: bytes) -> None:
        if not data or not self._live(key, session):
            return
        session.run_bytes += len(data)
        if session.run_open and session.runs:
            last = session.runs[-1]
            kept = bytes.fromhex(str(last["hex"]))
            merged = (kept + data)[:RUN_BYTE_LIMIT]
            last["hex"] = merged.hex()
            last["length"] = int(str(last["length"])) + len(data)
            self._account(key, session, len(merged) - len(kept))
            return
        if len(session.runs) >= SESSION_RUN_LIMIT:
            return
        session.run_open = True
        excerpt = data[:RUN_BYTE_LIMIT]
        session.runs.append({"hex": excerpt.hex(), "length": len(data), "at": self._monotonic()})
        self._account(key, session, len(excerpt) + _ENTRY_OVERHEAD)

    def _add_frame(self, key: tuple[str, int], session: _Session, frame: Frame, sent: bool) -> None:
        if not self._live(key, session):
            return
        session.run_open = False
        if sent:
            session.tx_frames += 1
            target = session.sent
        else:
            session.rx_frames += 1
            target = session.frames
        if len(target) >= SESSION_FRAME_LIMIT:
            return
        excerpt = frame.payload[:FRAME_EXCERPT_LIMIT]
        target.append(
            {
                "direction": "tx" if sent else "rx",
                "epoch": session.epoch,
                "at": self._monotonic(),
                "command": int(frame.command),
                "object_id": f"0x{frame.object_id:08X}",
                "plant_address": frame.plant_address,
                "payload_hex": excerpt.hex(),
                "payload_length": len(frame.payload),
            }
        )
        self._account(key, session, len(excerpt) + _ENTRY_OVERHEAD)

    def _end(self, session: _Session, reason: str) -> None:
        if session.ended:
            return
        session.ended = True
        session.end_reason = reason
        log.info(
            "Capture of %s epoch %d (%s): %d bytes, %d frames received, %d sent, %d non-frame bytes, ended: %s",
            session.endpoint_id,
            session.epoch,
            session.peer,
            session.raw_total,
            session.rx_frames,
            session.tx_frames,
            session.run_bytes,
            reason,
        )
