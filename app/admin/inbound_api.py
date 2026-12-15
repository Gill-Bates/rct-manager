#!/usr/bin/env python3
#
# app/admin/inbound_api.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Admin API of the inbound gateway: status, hardware gates, diagnostic probe and capture download.

Not part of the public REST contract. Reads accept the admin session or a read PAT; the gate
findings, the probe and the capture download are session-only, so a leaked automation token cannot
record evidence or trigger a frame to the inverter.
"""
import asyncio
import json
from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.admin.api import require_admin
from app.errors import InboundSendRefused, UnknownDevice
from app.gateway.inbound_probe import ProbeKind
from app.history.gates import GateId, GateState, GateStore, ProbeRecord
from app.observability.inbound_status import InboundStatus

router = APIRouter(prefix="/admin/api/inbound", include_in_schema=False)
history_router = APIRouter(prefix="/admin/api/history", include_in_schema=False)

_OPERATOR = "admin"  # the instance has exactly one admin account


class GateFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: GateState
    capture_ref: str | None = Field(None, max_length=500)
    firmware: str | None = Field(None, max_length=100)


class ProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["serial", "logger"]
    device_id: str | None = Field(None, max_length=100)
    confirm: bool = False


def _status(request: Request) -> InboundStatus:
    status = getattr(request.app.state, "inbound_status", None)
    if status is None:
        raise HTTPException(404, "Inbound status unavailable")
    return status


def _gate_store(request: Request) -> GateStore:
    store = getattr(request.app.state, "gate_store", None)
    if store is None:
        raise HTTPException(409, "The gates exist only while the transport mode is inbound")
    return store


def _probe_view(record: ProbeRecord) -> dict[str, Any]:
    view = asdict(record)
    view["gate"] = record.gate.value
    view["outcome"] = record.outcome.value
    view["requested_at"] = record.requested_at.isoformat()
    return view


@router.get("")
async def get_inbound(request: Request) -> dict:
    require_admin(request)
    status = _status(request)
    store = getattr(request.app.state, "gate_store", None)
    reports = await asyncio.to_thread(store.report) if store is not None else None
    return await asyncio.to_thread(status.report, reports)


@router.get("/gates")
async def get_gates(request: Request) -> dict:
    require_admin(request)
    store = _gate_store(request)
    status = _status(request)
    reports = await asyncio.to_thread(store.report)
    probes = await asyncio.to_thread(store.probes)
    return {**status.gates(reports), "probes": [_probe_view(p) for p in probes]}


@router.put("/gates/{gate}")
async def put_gate(gate: str, body: GateFinding, request: Request) -> dict:
    require_admin(request, mutation=True, session_only=True)
    store = _gate_store(request)
    try:
        gate_id = GateId(gate.upper())
    except ValueError as exc:
        raise HTTPException(404, "Unknown gate") from exc
    try:
        await asyncio.to_thread(
            store.set, gate_id, body.state, _OPERATOR, body.capture_ref, body.firmware
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    reports = await asyncio.to_thread(store.report)
    return _status(request).gates(reports)


@router.post("/probe")
async def post_probe(body: ProbeRequest, request: Request) -> dict:
    require_admin(request, mutation=True, session_only=True)
    probe = getattr(request.app.state, "diagnostic_probe", None)
    if probe is None:
        raise HTTPException(409, "The diagnostic probe needs inbound mode with capture enabled on the TSDB page")
    device_id = body.device_id
    if device_id is None:
        ids = [row["device_id"] for row in _status(request).devices()]
        if len(ids) != 1:
            raise HTTPException(400, "device_id is required when several devices are configured")
        device_id = ids[0]
    try:
        result = await probe.run(
            device_id, ProbeKind(body.kind), confirmed=body.confirm, operator=_OPERATOR
        )
    except InboundSendRefused as exc:
        status_code = 400 if exc.context.get("reason") == "probe_not_confirmed" else 409
        raise HTTPException(status_code, str(exc.context.get("reason") or exc.code)) from exc
    except UnknownDevice as exc:
        raise HTTPException(404, "Unknown device") from exc
    return {
        "probe_id": result.probe_id,
        "kind": result.kind.value,
        "device_id": result.device_id,
        "outcome": result.outcome.value,
        "request_hex": result.request_hex,
        "response_hex": result.response_hex,
        "object_matches": result.object_matches,
        "echo_matches": result.echo_matches,
        "error_code": result.error_code,
    }


@router.get("/capture")
def get_capture(request: Request) -> Response:
    require_admin(request, sensitive=True, session_only=True)
    recorder = getattr(request.app.state, "capture_recorder", None)
    if recorder is None:
        raise HTTPException(404, "Capture is disabled (enable it on the TSDB page)")
    return Response(
        json.dumps(recorder.export(), indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="inbound-capture.json"'},
    )


@history_router.post("/approve-extension")
async def approve_extension(request: Request) -> dict:
    """Release a retention extension for planning; the answer lists what becomes eligible."""
    require_admin(request, mutation=True, session_only=True)
    reporter = getattr(request.app.state, "history_reporter", None)
    if reporter is None:
        raise HTTPException(409, "History sync is not enabled")
    outcome = await asyncio.to_thread(reporter.approve_extension)
    if not outcome["approved"]:
        raise HTTPException(409, "No retention extension waits for approval")
    scheduler = getattr(request.app.state, "history_scheduler", None)
    if scheduler is not None:
        scheduler.trigger("extension_approved")
    return outcome
