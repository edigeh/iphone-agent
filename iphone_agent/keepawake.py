"""Keep the iPhone awake while an agent is using it, without changing any setting.

iOS restarts its Auto-Lock countdown on every input event. A key event that no app
handles (F13) does that with no visible effect, so the phone stays awake while the
events keep arriving and follows its own Auto-Lock setting again once they stop.
Nothing is written to the phone, so a session that ends or dies leaves nothing to restore.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from collections.abc import Callable
from typing import Any

_log = logging.getLogger(__name__)

# USB HID keyboard page, F13. iOS and its apps give this key no function.
NUDGE_PAGE = 0x07
NUDGE_USAGE = 0x68
NUDGE_SECONDS = 0.02
# The shortest Auto-Lock is 30 seconds, so two events can be lost before the phone locks.
DEFAULT_INTERVAL = 10.0
DEFAULT_IDLE_LIMIT = 30 * 60.0
# Two lost nudges in a row leave at most one more before the shortest Auto-Lock runs out.
CONNECTION_LOST_AFTER = 2


def _transport_failure(error: BaseException) -> bool:
    """A nudge that failed because the link to WDA did, not because WDA refused it."""
    from .network import is_recoverable_error
    return isinstance(error, TimeoutError) or is_recoverable_error(error, connection_loss=True)


class ActivityKeepAwake:
    """Send idle-timer nudges until the agent has made no call for ``idle_limit`` seconds.

    ``idle_limit=None`` never stops. ``busy`` reports work that runs without calls, such as a
    recording; nudges continue while it returns true. ``on_connection_lost`` is called once
    ``connection_lost_after`` nudges in a row fail on the link, and again only after a nudge
    succeeds, so the host can reconnect before the phone auto-locks. It may return an awaitable,
    which runs as its own task: the recovery it starts may close this keeper.
    """

    def __init__(self, wda: Any, *, idle_limit: float | None = DEFAULT_IDLE_LIMIT,
                 interval: float = DEFAULT_INTERVAL, busy: Callable[[], bool] | None = None,
                 on_connection_lost: Callable[[BaseException], Any] | None = None,
                 connection_lost_after: int = CONNECTION_LOST_AFTER):
        if isinstance(connection_lost_after, bool) or not isinstance(connection_lost_after, int) or connection_lost_after < 1:
            raise ValueError("connection_lost_after must be a positive whole number of nudges")
        for name, value in (("idle_limit", idle_limit), ("interval", interval)):
            if value is None and name == "idle_limit":
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite positive number of seconds")
        self.wda = wda
        self.idle_limit = None if idle_limit is None else float(idle_limit)
        self.interval = float(interval)
        self._busy = busy
        self._task: asyncio.Task[None] | None = None
        self._last_activity = time.monotonic()
        self._last_nudge: float | None = None
        self._locked: bool | None = None
        self._last_error: str | None = None
        self._on_connection_lost = on_connection_lost
        self._connection_lost_after = connection_lost_after
        self._transport_failures = 0
        self._reported_lost = False
        self._recovery: asyncio.Future[Any] | None = None

    def activity(self) -> None:
        """Record an agent call; the idle limit counts from the latest one."""
        self._last_activity = time.monotonic()

    @property
    def idle_seconds(self) -> float:
        return time.monotonic() - self._last_activity

    @property
    def in_use(self) -> bool:
        """Whether the agent called recently enough, or left something running, to keep the phone awake."""
        return (self.idle_limit is None or self.idle_seconds < self.idle_limit
                or (self._busy is not None and self._busy()))

    @property
    def status(self) -> dict[str, Any]:
        running = self._task is not None and not self._task.done()
        idle = self.idle_seconds
        return {
            "active": running and self.in_use and self._locked is not True,
            "method": "input-nudge",
            "changesSettings": False,
            "intervalSeconds": self.interval,
            "idleLimitSeconds": self.idle_limit,
            "idleSeconds": round(idle, 1),
            "secondsSinceNudge": None if self._last_nudge is None else round(time.monotonic() - self._last_nudge, 1),
            "locked": self._locked,
            "lastError": self._last_error,
            "consecutiveTransportFailures": self._transport_failures,
        }

    async def open(self) -> "ActivityKeepAwake":
        if self._task is None or self._task.done():
            self.activity()
            await self._attempt()  # The first status an agent reads already says whether nudging works.
            self._task = asyncio.create_task(self._run(), name="iphone-agent-keep-awake")
        return self

    async def nudge(self) -> bool:
        """Send one event unless the phone is locked; a locked screen is left dark.

        On a paired-network client both requests share one cached CoreDevice check.
        """
        locked = self._locked = await self.wda.locked()
        if locked:
            return False
        await self.wda.device_event(NUDGE_PAGE, NUDGE_USAGE, NUDGE_SECONDS)
        self._last_nudge = time.monotonic()
        return True

    async def _attempt(self) -> None:
        try:
            async with asyncio.timeout(self.interval):
                await self.nudge()
            self._last_error = None
            self._transport_failures = 0
            self._reported_lost = False
        except Exception as exc:
            # Keep-awake never fails a session. A broken link also fails the agent's next call,
            # which starts the reconnect; a host that listens hears about it before that call.
            self._last_error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            if not _transport_failure(exc):
                self._transport_failures = 0
                return
            self._transport_failures += 1
            if self._transport_failures >= self._connection_lost_after and not self._reported_lost:
                self._reported_lost = True
                self._connection_lost(exc)

    def _connection_lost(self, error: BaseException) -> None:
        callback = self._on_connection_lost
        if callback is None:
            return
        try:
            result = callback(error)
        except Exception:
            _log.exception("Keep-awake connection-lost listener failed")
            return
        if inspect.isawaitable(result):
            recovery = self._recovery = asyncio.ensure_future(result)
            recovery.add_done_callback(self._recovery_done)

    def _recovery_done(self, recovery: asyncio.Future[Any]) -> None:
        if self._recovery is recovery:
            self._recovery = None
        if not recovery.cancelled() and recovery.exception() is not None:
            _log.warning("Recovery after lost keep-awake nudges failed: %s", recovery.exception())

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            if self.in_use:
                await self._attempt()

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
