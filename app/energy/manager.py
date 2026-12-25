#!/usr/bin/env python3
#
# app/energy/manager.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""The Energy Manager service (design 2.3): one place where a business action becomes a dispatch
command, and one place that decides whether a device accepts such a command at all.

It issues operational dispatch commands to the dispatch layer only through ``BatteryDispatchPort``,
but it also holds a concrete ``DispatchStore`` into which it persists mode state directly
(``put_energy_state``); so the port carries the live commands while the store carries the persisted
mode. It never imports the vendor gateway package: the register names it needs for the write
allowlist are injected as ``required_writes``, so the service stays vendor-neutral and
unit-testable without an RCT adapter.

Both callers of stage 1 — the HTTP routers and, later, the tariff engine — enter here, so every
guarantee below holds for both.
"""

import asyncio
import contextlib
import logging
import math
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from datetime import timedelta

from app.core.clock import Clock
from app.core.config import DeviceEntry
from app.core.errors import UnknownDevice
from app.core.limits import MAX_POWER_W
from app.dispatch.base import BatteryDispatchPort
from app.dispatch.capabilities import CapabilityRegistry, GateDecision, evaluate_gate
from app.dispatch.controller import DispatchRejected
from app.dispatch.models import (
    DeviceLimits,
    DispatchCommand,
    DispatchConfig,
    DispatchMode,
    DispatchState,
    DispatchStatus,
    PowerDirection,
)
from app.dispatch.store import DispatchStore
from app.energy.activity import EnergyActivity
from app.energy.errors import EnergyRejected
from app.energy.models import (
    _ACTION_FOR_MODE,
    _STATE_FOR_DISPATCH_STATE,
    _STOP_REASON_PUBLIC,
    ADMIN_ACTOR,
    CHANGED_BY_MAX_LENGTH,
    COMMAND_TTL_SECONDS,
    TARGET_SOC_MAX_PERCENT,
    TARGET_SOC_MIN_PERCENT,
    ActionAvailability,
    ActionReason,
    EnergyAction,
    EnergyCommand,
    EnergyDeviceStatus,
    EnergyMode,
    EnergyState,
    ModeRecord,
    TargetSocWindow,
)
from app.energy.readings import EnergyReadingsPort, absent_readings
from app.energy.soc_window import effective_target_window

log = logging.getLogger(__name__)

# The action -> dispatch mode translation (design 2.2), performed only here. `auto` has no mode: it
# is a stop, and it goes through the port's cancel() path.
_MODE_FOR_ACTION: dict[EnergyAction, DispatchMode] = {
    EnergyAction.CHARGE: DispatchMode.CHARGE_FROM_GRID,
    EnergyAction.DISCHARGE: DispatchMode.DISCHARGE_TO_LOAD,
    EnergyAction.HOLD: DispatchMode.HOLD,
}


def _actor_name(actor: str | None) -> str | None:
    """A caller-supplied name reduced to what ``ModeRecord`` accepts: printable ASCII, bounded.

    Dropping the unusable characters is deliberate — an odd token name must not turn a mode change
    into a 500 through ``ModeRecord``'s validation.
    """
    if actor is None:
        return None
    printable = "".join(char for char in actor if 32 <= ord(char) <= 126)[
        :CHANGED_BY_MAX_LENGTH
    ]
    return printable or None


class EnergyManager:
    def __init__(
        self,
        *,
        port: BatteryDispatchPort | None,
        store: DispatchStore | None,
        readings: EnergyReadingsPort,
        clock: Clock,
        config: DispatchConfig,
        devices: Mapping[str, DeviceEntry],
        write_support_enabled: bool | Callable[[], bool],
        approve_writes: Callable[[Iterable[str]], Awaitable[Sequence[str]]] | None,
        approved_writes: Callable[[], Awaitable[tuple[str, ...]]] | None,
        allowlist_candidates: Callable[[], frozenset[str]] | None,
        required_writes: tuple[str, ...],
        internal_strategy_write: str,
        revoke_writes: (
            Callable[[Iterable[str]], Awaitable[Sequence[str]]] | None
        ) = None,
        modes: Mapping[str, ModeRecord] | None = None,
    ) -> None:
        self._port = port
        self._store = store
        self._readings = readings
        self._clock = clock
        self._config = config
        self._devices = devices
        # A callable follows the live admin switch; a plain bool is fixed (in-process callers, tests).
        self._write_support_enabled = (
            write_support_enabled
            if callable(write_support_enabled)
            else (lambda: write_support_enabled)
        )
        # Setter, reader and candidate set are deliberately separate and all late-bound: an operator
        # can change the approved register names on the Inverters page at any time, so a snapshot
        # taken at construction time would go stale.
        self._approve_writes = approve_writes
        self._approved_writes = approved_writes
        self._allowlist_candidates = allowlist_candidates
        self._required_writes = required_writes
        self._internal_strategy_write = internal_strategy_write
        # Separate compensation primitive: the add-only ``approve_writes`` cannot remove a name, so
        # a failed commit's rollback must go through a replace/remove path instead (P2). When no
        # revoker is injected, the rollback is skipped rather than silently no-op'd through the
        # add-only path, and the add is logged for manual repair.
        self._revoke_writes = revoke_writes
        self._mode_states: dict[str, ModeRecord] = dict(modes or {})
        # Strictly outside the controller's per-device lock: the manager calls the port, never the
        # other way round, so the one-directional order rules a lock cycle out.
        self._locks: dict[str, asyncio.Lock] = {}
        self._approval_lock = asyncio.Lock()  # approvals are shared by all devices
        # Mode ``off`` (also: no stored mode) is the factory state and means operational rest.
        self.activity = EnergyActivity(self.mode, lambda: tuple(self._devices))

    def attach_dispatch(
        self,
        *,
        port: BatteryDispatchPort,
        store: DispatchStore,
        readings: EnergyReadingsPort,
        modes: Mapping[str, ModeRecord],
    ) -> None:
        """Bind the dispatch objects built after boot, when write access is enabled live."""
        self._port = port
        self._store = store
        self._readings = readings
        self._mode_states = dict(modes)
        self.activity.notify()

    def _lock(self, device_id: str) -> asyncio.Lock:
        return self._locks.setdefault(device_id, asyncio.Lock())

    @contextlib.asynccontextmanager
    async def guard_raw_write(self, device_id: str) -> AsyncIterator[None]:
        """Hold the mode lock across a control-register write and its dispatch guard."""
        async with self._lock(device_id):
            yield

    def _entry(self, device_id: str) -> DeviceEntry:
        entry = self._devices.get(device_id)
        if entry is None:
            raise UnknownDevice(device_id=device_id)
        return entry

    def _record(self, device_id: str) -> ModeRecord:
        return self._mode_states.get(device_id) or ModeRecord(device_id)

    def mode(self, device_id: str) -> EnergyMode:
        return self._record(device_id).mode

    def device_energy_active(self, device_id: str) -> bool:
        """False while the device is ``off`` or has no stored mode."""
        return self.activity.device_energy_active(device_id)

    def any_energy_active(self) -> bool:
        """True while at least one configured inverter is ``manual`` or ``external``."""
        return self.activity.any_energy_active()

    def mode_record(self, device_id: str) -> ModeRecord:
        """The mode row of one device, for the admin surface's display-only fields."""
        return self._record(device_id)

    def mode_recorded(self, device_id: str) -> bool:
        return device_id in self._mode_states

    async def approved_write_names(self) -> tuple[str, ...]:
        """The live write allowlist, state-independent, for the admin Setup checklist.

        This is the same reader ``_missing_write_names`` consults, so it is authoritative in every
        mode — unlike ``ModeRecord.added_write_names``, which only records what a mode switch itself
        contributed. A device in mode ``off`` whose required writes were approved on the
        Inverters page still reports them here.
        """
        return (
            tuple(await self._approved_writes())
            if self._approved_writes is not None
            else ()
        )

    def required_write_names(self) -> tuple[str, ...]:
        """The register names every manual command needs, so the GUI need not repeat the list."""
        return tuple(self._required_writes)

    def gate_decisions(
        self, device_id: str
    ) -> tuple[tuple[EnergyAction, GateDecision], ...]:
        """The raw gate decision per action, for the admin surface only.

        It is computed here rather than in the router so the router carries no business logic.
        ``auto`` has no gate evaluation at all — a handback is never capability-gated — so it reports
        the released decision explicitly instead of borrowing another action's.
        """
        released = GateDecision(allowed=True, engineering_mode=False, unverified=())
        if self._port is None:
            return tuple((action, released) for action in EnergyAction)
        limits = self._port.device_limits(device_id)
        engineering = limits.engineering_mode if limits is not None else False
        registry = CapabilityRegistry(self._port.capabilities(device_id))
        return tuple(
            (
                action,
                (
                    released
                    if action is EnergyAction.AUTO
                    else evaluate_gate(
                        _MODE_FOR_ACTION[action],
                        registry,
                        device_id=device_id,
                        device_engineering_mode=engineering,
                        limit_export=self._config.limit_export_during_discharge,
                    )
                ),
            )
            for action in EnergyAction
        )

    async def _missing_write_names(self) -> list[str]:
        """Required register names that are no longer approved.

        With no reader injected there is no allowlist to consult, and the write layer refuses on its
        own — so the check is skipped rather than guessed at.
        """
        if self._approved_writes is None:
            return []
        try:
            approved = frozenset(
                await self._approved_writes()
            )  # ordered tuple in, membership set out
        except Exception:
            # An already-applied hardware command must not turn into a 500 just because the
            # allowlist read failed; fail closed and treat every required write as missing (H7).
            log.exception(
                "Reading the approved write names failed; treating all required writes as missing"
            )
            return list(self._required_writes)
        return [name for name in self._required_writes if name not in approved]

    async def command(
        self, device_id: str, command: EnergyCommand, *, actor: str | None
    ) -> EnergyDeviceStatus:
        """Translate one business action into a dispatch command (design 2.3.1).

        The order of the checks is part of the contract: every refusal below happens before any
        device access.
        """
        self._entry(device_id)
        async with self._lock(device_id):
            if self._port is None:
                log.warning(
                    "Energy command refused: dispatch is not configured (device=%s)",
                    device_id,
                )
                raise EnergyRejected("dispatch_store_unavailable", device_id=device_id)
            self._authorize(device_id, actor)
            # AUTO only ends our operation and replays the stored snapshot; it never submits a new
            # write command, so this preflight does not apply. The restore itself still passes the
            # gateway write allowlist (system=True skips only the request budget). The admin
            # Parameters endpoint refuses to revoke a required dispatch write name while any device
            # is in a mode other than off or has an unfinished dispatch; if not, the handback fails closed below.
            if (
                command.action is not EnergyAction.AUTO
                and not self._write_support_enabled()
            ):
                log.warning(
                    "Energy command refused: write support is disabled (device=%s)",
                    device_id,
                )
                raise EnergyRejected(
                    "energy_write_support_required", device_id=device_id
                )
            missing = (
                await self._missing_write_names()
                if command.action is not EnergyAction.AUTO
                else []
            )
            if missing:
                log.warning(
                    "Energy command refused: write approval for %s was revoked (device=%s)",
                    ", ".join(missing), device_id,
                )  # fmt: skip
                raise EnergyRejected(
                    "energy_action_unavailable", device_id=device_id, missing=missing
                )
            self._validate(command)
            if command.action is EnergyAction.AUTO:
                status = await self._handback(device_id)
            else:
                status = await self._submit(device_id, command)
            log.info(
                "Energy command accepted: device=%s action=%s target=%s state=%s actor=%s",
                device_id, command.action.value, command.target_soc_percent, status.state.value,
                _actor_name(actor),
            )  # fmt: skip
            return await self._project(device_id, status)

    async def _submit(self, device_id: str, command: EnergyCommand) -> DispatchStatus:
        """Submit a non-AUTO command, normalizing the dispatch capability gate's refusal.

        ``DispatchController.submit()`` raises ``dispatch_unverified`` when the hardware is not yet
        verified. That is the same "expected, non-fatal" case ``action_availability()`` already
        reports as ``HARDWARE_NOT_VERIFIED`` and that ``plan_handoff``'s comment calls a quiet
        refusal, so it is translated here into the business refusal ``energy_action_unavailable``
        rather than surfaced as an unexpected dispatch error with a stacktrace. Doing it centrally
        means the internal dispatch code need not also be known by the handoff. Every other
        ``DispatchRejected`` keeps propagating unchanged.
        """
        assert self._port is not None
        try:
            return await self._port.submit(
                device_id, self._dispatch_command(device_id, command)
            )
        except DispatchRejected as exc:
            if exc.code != "dispatch_unverified":
                raise
            log.info(
                "Energy command refused: hardware for device %s is not verified",
                device_id,
            )
            raise EnergyRejected(
                "energy_action_unavailable", device_id=device_id
            ) from exc

    def _authorize(self, device_id: str, actor: str | None) -> None:
        """The mode decides which surface may command: the admin session in ``manual``, the public
        API in ``external``, nobody in ``off``. ``auto`` is no exception: leaving a mode performs
        the handback itself, so a device in ``off`` has nothing left to hand back.
        """
        mode = self.mode(device_id)
        from_admin = actor == ADMIN_ACTOR
        if mode is EnergyMode.OFF:
            log.info("Energy command refused: device %s is switched off", device_id)
            raise EnergyRejected("energy_manager_off", device_id=device_id)
        if mode is EnergyMode.MANUAL and not from_admin:
            log.info(
                "Energy command refused: device %s is in manual mode (actor=%s)",
                device_id,
                _actor_name(actor),
            )
            raise EnergyRejected("energy_manager_not_external", device_id=device_id)
        if mode is EnergyMode.EXTERNAL and from_admin:
            log.info(
                "Energy command refused: device %s is controlled by an external app",
                device_id,
            )
            raise EnergyRejected("energy_manager_external", device_id=device_id)

    def _validate(self, command: EnergyCommand) -> None:
        """The field rules of design 2.10.1, repeated here so an in-process caller (the future
        tariff engine) gets exactly the guarantees an HTTP caller gets.
        """
        wants_target = command.action in (EnergyAction.CHARGE, EnergyAction.DISCHARGE)
        if wants_target:
            if command.target_soc_percent is None:
                raise EnergyRejected("invalid_request", field="target_soc_percent")
            self._validate_target(command.target_soc_percent)
        elif command.target_soc_percent is not None:
            raise EnergyRejected("invalid_request", field="target_soc_percent")
        if command.max_power_w is None:
            return
        if not wants_target:
            raise EnergyRejected("invalid_request", field="max_power_w")
        if not math.isfinite(command.max_power_w):
            raise EnergyRejected("value_not_finite", field="max_power_w")
        if not 0 < command.max_power_w <= MAX_POWER_W:
            raise EnergyRejected(
                "value_out_of_range", field="max_power_w", maximum=MAX_POWER_W
            )

    def _validate_target(self, target: float) -> None:
        if not math.isfinite(target):
            raise EnergyRejected("value_not_finite", field="target_soc_percent")
        if not TARGET_SOC_MIN_PERCENT <= target <= TARGET_SOC_MAX_PERCENT:
            raise EnergyRejected("value_out_of_range", field="target_soc_percent")
        window = self._window()
        if not window.min <= target <= window.max:
            # The effective window is published on every status, so a caller can see what it must
            # stay inside; a target is never silently clamped, because that would change the goal.
            raise EnergyRejected(
                "value_out_of_range",
                field="target_soc_percent",
                minimum=window.min,
                maximum=window.max,
            )

    def _dispatch_command(
        self, device_id: str, command: EnergyCommand
    ) -> DispatchCommand:
        assert self._port is not None
        mode = _MODE_FOR_ACTION[command.action]
        valid_until = self._clock.now() + timedelta(seconds=COMMAND_TTL_SECONDS)
        if command.action is EnergyAction.HOLD:
            # A hold has no SoC goal and no power budget; the dispatch layer refuses anything else.
            return DispatchCommand(mode, None, 0.0, valid_until)
        limits = self._port.device_limits(device_id)
        if limits is None:
            log.warning(
                "Energy command refused: no power limits configured for device %s",
                device_id,
            )
            raise EnergyRejected("dispatch_limits_missing", device_id=device_id)
        power = command.max_power_w
        if power is None:
            power = (
                limits.max_charge_power_w
                if mode is DispatchMode.CHARGE_FROM_GRID
                else limits.max_discharge_power_w
            )
        return DispatchCommand(mode, command.target_soc_percent, power, valid_until)

    async def _handback(self, device_id: str) -> DispatchStatus:
        """``auto``: stop dispatch and check the outcome before reporting success.

        ``DispatchController.cancel()`` swallows a device error inside ``_restore()``, leaves the
        record in ``FAULT_RESTORE_PENDING`` and returns normally. Projecting that would tell an
        operator who just pressed "return to automatic operation" that the handback succeeded while
        the inverter is still under external control, so it fails closed instead. The record stays
        pending and ``tick()``'s automatic retry keeps running, which is why ``auto`` remains the
        retry.
        """
        assert self._port is not None
        try:
            status = await self._port.cancel(device_id)
        except DispatchRejected as exc:
            if exc.code != "dispatch_not_found":
                raise
            status = await self._port.status(device_id)  # idempotent: already automatic
        if (
            status.state is DispatchState.FAULT_RESTORE_PENDING
            or status.restore_required
        ):
            log.error(
                "Energy handback incomplete: device %s still requires a restore",
                device_id,
            )
            raise EnergyRejected("dispatch_restore_required", device_id=device_id)
        return status

    async def _commit_and_publish(self, device_id: str, record: ModeRecord) -> None:
        """Persist ``record`` and publish it into ``_mode_states`` as one cancellation-safe step.

        ``asyncio.to_thread`` cannot stop the worker it started: cancelling the awaiter leaves the
        ``put_energy_state`` thread running, so the DB commit can still land after the calling task
        was cancelled. Awaiting the write directly would then skip the in-memory publish and leave
        ``_mode_states`` reporting the old mode while the DB holds the new one — a desync that
        matters because the mode drives authorization and ``EnergyActivity``.

        So the write is ``shield``-ed and always awaited to completion even under outer
        cancellation, and the in-memory publish is bound to the commit's outcome: a committed row
        is published before any ``CancelledError`` is re-raised, so persisted state and runtime
        state cannot diverge. A store error is raised to the caller (it owns the write-approval
        compensation) and nothing is published. This is implemented inline here rather than in a
        shared helper on purpose, to avoid colliding with the concurrent dispatch work; a neutral
        cancellation-safe store-thread helper should later be shared across services.
        """
        assert self._store is not None
        commit = asyncio.ensure_future(
            asyncio.to_thread(self._store.put_energy_state, record)
        )
        cancelled: asyncio.CancelledError | None = None
        while True:
            try:
                await asyncio.shield(commit)
                break
            except asyncio.CancelledError as exc:
                if commit.cancelled():
                    # The shielded task itself was not what got cancelled unless the loop is tearing
                    # down; treat it as a genuine commit cancellation and stop waiting.
                    raise
                # Outer cancellation: the worker is still running and cannot be stopped, so keep
                # waiting for the commit to finish before deciding anything. Remember the first
                # cancellation and re-raise it only after the committed state is published.
                cancelled = cancelled or exc
        # ``commit`` completed: a store error propagates (no publish); otherwise publish, then honor
        # a deferred cancellation so the caller still unwinds.
        commit.result()
        self._mode_states[device_id] = record
        if cancelled is not None:
            raise cancelled

    async def set_mode(
        self, device_id: str, mode: EnergyMode, *, actor: str | None
    ) -> EnergyDeviceStatus:
        self._entry(device_id)
        async with self._lock(device_id):
            if mode is EnergyMode.OFF:
                await self._switch_off(device_id, actor)
            else:
                await self._switch_on(device_id, mode, actor)
            # Committed mode first, then the workers; the response follows only after both.
            self.activity.notify()
            status = None if self._port is None else await self._port.status(device_id)
            return await self._project(device_id, status)

    async def _switch_on(
        self, device_id: str, mode: EnergyMode, actor: str | None
    ) -> None:
        """Design 2.6.1: read-only preflight, hand back when the owner changes, then the add-only
        approval and the commit.
        """
        if not self._write_support_enabled():
            # Deliberately not flipped here: it is a global security switch the operator sets in Settings.
            log.warning(
                "Mode %s refused: write support is disabled (device=%s)",
                mode.value,
                device_id,
            )
            raise EnergyRejected("energy_write_support_required", device_id=device_id)
        if (
            self._port is None
            or self._store is None
            or self._approve_writes is None
            or self._approved_writes is None
            or self._allowlist_candidates is None
        ):
            log.error(
                "Mode %s refused: the dispatch store or the write allowlist is unavailable",
                mode.value,
            )
            raise EnergyRejected("dispatch_store_unavailable", device_id=device_id)
        limits: DeviceLimits | None = self._port.device_limits(device_id)
        if limits is None:
            log.warning(
                "Mode %s refused: no power limits configured for device %s",
                mode.value,
                device_id,
            )
            raise EnergyRejected("dispatch_limits_missing", device_id=device_id)
        candidates = self._allowlist_candidates()
        unavailable = [name for name in self._required_writes if name not in candidates]
        if unavailable:
            # The allowlist file is operator-settable, so the shipped default is no guarantee.
            # Refuse before approving anything: without this the allowlist build raises a KeyError
            # and the operator gets a 500 instead of a refusal.
            log.error(
                "Mode %s refused: the configured write allowlist lacks %s (device=%s)",
                mode.value, ", ".join(unavailable), device_id,
            )  # fmt: skip
            raise EnergyRejected(
                "energy_write_support_required",
                device_id=device_id,
                missing=unavailable,
            )
        current = self._record(device_id)
        if current.armed and current.mode is not mode:
            # manual <-> external: an operation started by the previous owner must not outlive its
            # authorization. Fails closed (dispatch_restore_required) and keeps the old mode.
            await self._release(device_id)
        async with self._approval_lock:
            existing = list(await self._approved_writes())  # order as stored
            missing = [name for name in self._required_writes if name not in existing]
            if missing:
                # Add-only and order-preserving: the operator's own selection keeps its order, nothing
                # is removed, nothing is reordered, and duplicates are impossible.
                await self._approve_writes(existing + missing)
            same = current.mode is mode
            record = ModeRecord(
                device_id=device_id,
                mode=mode,
                added_write_names=tuple(
                    dict.fromkeys((*current.added_write_names, *missing))
                ),
                changed_at=current.changed_at if same else self._clock.now(),
                changed_by=current.changed_by if same else _actor_name(actor),
            )
            if record == current:
                return  # selecting the same mode twice is idempotent: no approval, no commit, no new timestamp
            try:
                # Commit and in-memory publish are one cancellation-safe step: an outer cancel
                # cannot leave the DB holding the new mode while _mode_states still reports the old.
                await self._commit_and_publish(device_id, record)
            except Exception:
                if missing:
                    # Remove only what this call added. The revoker runs the removal under the same
                    # shared allowlist lock as the add, reading the live approvals, so another
                    # device's concurrent change is preserved. The add-only approve_writes must not
                    # be used here: passing it a reduced list is a silent no-op that would leave the
                    # four dispatch-control registers permanently approved after a failed commit.
                    if self._revoke_writes is not None:
                        await self._revoke_writes(missing)
                    else:
                        log.error(
                            "Mode commit failed and no write-approval revoker is configured; the "
                            "approvals added for %s (device=%s) remain and need manual review",
                            ",".join(missing), device_id,
                        )  # fmt: skip
                raise
        log.warning(
            "Energy Manager mode set: device=%s mode=%s added_writes=%s actor=%s",
            device_id, mode.value, ",".join(missing) or "-", record.changed_by,
        )  # fmt: skip

    async def _release(self, device_id: str) -> None:
        """Hand the inverter back to automatic operation if our operation still controls it."""
        if self._port is None:
            return
        status = await self._port.status(device_id)
        if status.state is not DispatchState.IDLE or status.restore_required:
            await self._handback(
                device_id
            )  # raises dispatch_restore_required, mode stays as it was

    async def _switch_off(self, device_id: str, actor: str | None) -> None:
        """Confirm the inverter's Internal strategy before recording Off."""
        current = self._record(device_id)
        if not current.armed and not self._write_support_enabled():
            raise EnergyRejected("energy_write_support_required", device_id=device_id)
        if (
            self._port is None
            or self._store is None
            or self._approve_writes is None
            or self._approved_writes is None
            or self._allowlist_candidates is None
        ):
            raise EnergyRejected("dispatch_store_unavailable", device_id=device_id)
        name = self._internal_strategy_write
        if name not in self._allowlist_candidates():
            raise EnergyRejected(
                "energy_write_support_required", device_id=device_id, missing=[name]
            )
        async with self._approval_lock:
            existing = list(await self._approved_writes())
            added = name not in existing
            if added:
                await self._approve_writes(existing + [name])
            try:
                try:
                    await self._port.switch_to_internal(
                        device_id, idle_only=not current.armed
                    )
                except DispatchRejected as exc:
                    if exc.code == "dispatch_restore_required":
                        raise EnergyRejected(exc.code, device_id=device_id) from exc
                    raise
                if not current.armed and self.mode_recorded(device_id):
                    return
                record = ModeRecord(
                    device_id=device_id,
                    mode=EnergyMode.OFF,
                    added_write_names=tuple(
                        dict.fromkeys(
                            (*current.added_write_names, *((name,) if added else ()))
                        )
                    ),
                    changed_at=self._clock.now(),
                    changed_by=_actor_name(actor),
                )
                # Hardware was already handed back to Internal above; commit the OFF state and
                # publish it as one cancellation-safe step so an outer cancel cannot leave the
                # device running its Internal strategy while runtime still reports manual/external.
                await self._commit_and_publish(device_id, record)
            except Exception:
                if added:
                    if self._revoke_writes is not None:
                        await self._revoke_writes([name])
                    else:
                        log.error(
                            "Off failed and write approval for %s remains (device=%s)",
                            name,
                            device_id,
                        )
                raise
        log.info(
            "Energy Manager switched off: device=%s (write approvals left untouched)",
            device_id,
        )

    async def status(self, device_id: str) -> EnergyDeviceStatus:
        self._entry(device_id)
        status = None if self._port is None else await self._port.status(device_id)
        return await self._project(device_id, status)

    def _window(self) -> TargetSocWindow:
        lower, upper = effective_target_window(
            self._config.min_soc, self._config.max_soc
        )
        return TargetSocWindow(min=lower, max=upper)

    def _gate(self, device_id: str, mode: DispatchMode, limits: DeviceLimits):
        """A throwaway read-only capability snapshot per preflight: the controller stays the single
        writer of the registry, so the manager never holds one of its own.
        """
        assert self._port is not None
        registry = CapabilityRegistry(self._port.capabilities(device_id))
        return evaluate_gate(
            mode,
            registry,
            device_id=device_id,
            device_engineering_mode=limits.engineering_mode,
            limit_export=self._config.limit_export_during_discharge,
        )

    async def _project(
        self, device_id: str, status: DispatchStatus | None
    ) -> EnergyDeviceStatus:
        action = (
            _ACTION_FOR_MODE.get(status.mode)
            if status is not None and status.mode
            else None
        )
        state = (
            _STATE_FOR_DISPATCH_STATE[status.state]
            if status is not None
            else EnergyState.AUTOMATIC
        )
        stop_reason = (
            _STOP_REASON_PUBLIC.get(status.stop_reason)
            if status is not None and status.stop_reason is not None
            else None
        )
        try:
            readings = self._readings.readings(device_id)
        except Exception:
            # A status must not be able to fail on an advisory figure: a stale or broken reading
            # cannot be allowed to block the stop command an operator needs.
            log.warning(
                "Energy readings for device %s could not be read",
                device_id,
                exc_info=True,
            )
            readings = absent_readings()
        return EnergyDeviceStatus(
            device_id=device_id,
            mode=self.mode(device_id),
            state=state,
            action=action,
            target_soc_percent=(
                status.target_soc_percent if status is not None else None
            ),
            # No power budget applies while idle or while holding; the commanded pair carries the
            # zero instead.
            power_limit_w=(
                status.max_power_w
                if status is not None
                and action in (EnergyAction.CHARGE, EnergyAction.DISCHARGE)
                else None
            ),
            power_limit_clamped=(
                status is not None and status.max_power_w < status.max_power_w_requested
            ),
            commanded_power_w=status.commanded_power_w if status is not None else 0.0,
            commanded_direction=(
                status.commanded_direction
                if status is not None
                else PowerDirection.NONE
            ),
            until=status.valid_until if status is not None else None,
            stop_reason=stop_reason,
            time_limited=self._time_limited(device_id, status),
            target_soc_window=self._window(),
            readings=readings,
            actions=await self.action_availability(device_id, status),
        )

    def _time_limited(self, device_id: str, status: DispatchStatus | None) -> bool:
        """True when the running command only runs because the per-device engineering switch
        released unverified hardware — it will stop sooner, without naming which capability is in
        doubt (the raw reason stays on the admin surface).
        """
        if self._port is None or status is None or status.mode is None:
            return False
        limits = self._port.device_limits(device_id)
        if limits is None:
            return False
        return self._gate(device_id, status.mode, limits).engineering_mode

    async def action_availability(
        self, device_id: str, status: DispatchStatus | None
    ) -> tuple[ActionAvailability, ...]:
        """One read-only preflight per action, with the five business reasons of design 2.3.3.

        ``auto`` is never blocked by the capability gate — handing control back must not depend on a
        verification — and a pending restore makes it the retry, so it stays available there too.
        Its availability is exactly "mode is not off", which is what keeps a GUI from offering a button that
        answers 409.
        """
        reason = await self._blocking_reason(device_id)
        return tuple(
            (
                ActionAvailability(action, available=False, reason=reason)
                if reason is not None
                and not (
                    action is EnergyAction.AUTO
                    and reason is ActionReason.WRITE_NOT_PERMITTED
                )
                else self._availability(device_id, action, status)
            )
            for action in EnergyAction
        )

    async def _blocking_reason(self, device_id: str) -> ActionReason | None:
        """The global non-AUTO preflight, shared by ``command()`` and ``action_availability()``.

        It names the single rule "may a non-AUTO energy action run now?" once, so the availability a
        status publishes cannot drift from the refusal ``command()`` would raise. ``MODE_OFF`` blocks
        every action including AUTO; ``WRITE_NOT_PERMITTED`` blocks only the non-AUTO actions, which
        ``action_availability()`` enforces by exempting AUTO from that one reason.

        The global write-support switch is part of this preflight: ``command()`` rejects a non-AUTO
        action with ``energy_write_support_required`` when it is off, so an action must not be
        published as available while it is off either.
        """
        if self.mode(device_id) is EnergyMode.OFF or self._port is None:
            return ActionReason.MODE_OFF
        if not self._write_support_enabled():
            return ActionReason.WRITE_NOT_PERMITTED
        if await self._missing_write_names():
            return ActionReason.WRITE_NOT_PERMITTED
        return None

    def _availability(
        self, device_id: str, action: EnergyAction, status: DispatchStatus | None
    ) -> ActionAvailability:
        assert self._port is not None
        if action is EnergyAction.AUTO:
            return ActionAvailability(action, available=True)
        limits = self._port.device_limits(device_id)
        if limits is None:
            return ActionAvailability(
                action, available=False, reason=ActionReason.LIMITS_MISSING
            )
        if status is not None and status.state is DispatchState.FAULT_RESTORE_PENDING:
            return ActionAvailability(
                action, available=False, reason=ActionReason.RESTORE_REQUIRED
            )
        if not self._gate(device_id, _MODE_FOR_ACTION[action], limits).allowed:
            return ActionAvailability(
                action, available=False, reason=ActionReason.HARDWARE_NOT_VERIFIED
            )
        return ActionAvailability(action, available=True)
