#!/usr/bin/env python3
#
# app/api/body_limit.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Request body size limit, enforced before FastAPI parses the body (Requirement 25.26)."""

from starlette.requests import ClientDisconnect, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.problems import ErrorCode, FieldError, build_problem

# The largest legal write is 65527 payload bytes; as a JSON string with \uXXXX escapes that is
# about 400 KB, so 512 KiB passes every legal value.
MAX_BODY_BYTES = 512 * 1024


def _limit_detail(max_bytes: int) -> str:
    """Error text naming the limit actually enforced, so a configured limit is reported truthfully."""
    if max_bytes % 1024 == 0:
        size = f"{max_bytes // 1024} KiB"
    else:
        size = f"{max_bytes} bytes"
    return f"The request body exceeds the maximum size of {size}."


class BodyLimitMiddleware:
    """Sits inside RequestContextMiddleware, so the rejection keeps correlation id and headers."""

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self._max = max_bytes
        self._detail = _limit_detail(max_bytes)

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = build_problem(
            Request(scope),
            ErrorCode.INVALID_REQUEST,
            status=413,  # Content Too Large; still a problem document with the invalid_request code
            detail=self._detail,
            errors=[
                FieldError(
                    parameter="body",
                    code=ErrorCode.INVALID_REQUEST.value,
                    detail=self._detail,
                )
            ],
            headers={
                "Connection": "close"
            },  # the unread body must not be parsed as the next request
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = next(
            (v for k, v in scope["headers"] if k == b"content-length"), None
        )
        if (
            declared is not None
            and declared.strip().isdigit()
            and int(declared) > self._max
        ):
            await self._reject(
                scope, receive, send
            )  # rejected without reading a single body byte
            return

        received = 0
        rejected = False
        rejection_completed = False
        response_started = False

        async def counting_receive() -> Message:
            nonlocal received, rejected, rejection_completed
            if rejected:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max:
                    if response_started:
                        raise ClientDisconnect  # The sent response must abort, not receive a second status line.
                    # FastAPI maps a failing receive to 400, so the 413 is sent here and the app sees a disconnect.
                    rejected = True
                    await self._reject(scope, receive, send)
                    rejection_completed = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if not rejected:
                if message["type"] == "http.response.start":
                    response_started = True
                await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except ClientDisconnect:
            if not rejection_completed:
                raise
