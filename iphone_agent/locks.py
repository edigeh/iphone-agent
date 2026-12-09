"""Locks that name their holder: one MCP session per state directory, one controller per phone.

The kernel drops an ``flock`` when its holder dies, however it dies, so a lock left
by a killed process never blocks. The file names the holder so a later controller
can tell a live one from one that is cleaning up, and say who it is.
"""
import asyncio
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shlex
import threading
import time
from urllib.parse import urlsplit

from .core import ConnectionUnavailable

LOCK_POLL_INTERVAL = 0.2
LOCK_DIR_ENV = "IPHONE_AGENT_LOCK_DIR"
_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

_log = logging.getLogger(__name__)


class HolderLock:
    """An exclusive ``flock`` whose file records who holds it and whether it is still in use."""

    def __init__(self, path, **details):
        self.path = Path(path)
        self._details = details
        self._guard = threading.Lock()
        self._fd = None
        self._state = "active"
        # From the latest acquire(): seconds spent waiting for a closing holder, and who it was.
        self.waited_seconds = 0.0
        self.waited_for: dict | None = None

    def _write(self):
        os.ftruncate(self._fd, 0)
        os.pwrite(self._fd, json.dumps({"pid": os.getpid(), "state": self._state, **self._details}).encode(), 0)

    def _try_acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        with self._guard:
            self._fd = fd
            try:
                self._write()
            except BaseException:
                # A holder that cannot name itself would look like one still closing to everyone else.
                self._fd = None
                os.close(fd)
                raise
            self._held()
        return True

    def _held(self):
        pass

    def _holder(self):
        try:
            holder = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}  # The holder is between taking the lock and naming itself.
        return holder if isinstance(holder, dict) else {}

    def _busy(self, holder):
        raise NotImplementedError

    def _still_closing(self, holder, timeout):
        raise NotImplementedError

    def _waiting(self, holder):
        pass

    async def acquire(self, timeout):
        """Wait out a holder that is cleaning up; refuse a live one at once. Return True if there was a wait."""
        loop = asyncio.get_running_loop()
        began = loop.time()
        deadline = began + timeout
        waited = False
        self.waited_seconds, self.waited_for = 0.0, None
        try:
            while not self._try_acquire():
                holder = self._holder()
                if holder.get("state") == "active":
                    raise self._busy(holder)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise self._still_closing(holder, timeout)
                if not waited:
                    self._waiting(holder)
                    self.waited_for = holder
                waited = True
                await asyncio.sleep(min(LOCK_POLL_INTERVAL, remaining))
        finally:
            if waited:
                self.waited_seconds = loop.time() - began
        return waited

    def mark_cleaning(self):
        with self._guard:
            self._state = "cleaning"
            if self._fd is not None:
                self._write()

    def release(self):
        with self._guard:
            if self._fd is not None:
                with contextlib.suppress(OSError):
                    os.ftruncate(self._fd, 0)  # A reader must not take a finished holder for a live one.
                os.close(self._fd)
                self._fd = None
                self._released()

    def _released(self):
        pass


class PhoneBusy(ConnectionUnavailable):
    """``active_holder`` is true when a live controller holds the phone, false when one is closing."""

    def __init__(self, message, *, active_holder=False):
        super().__init__(message)
        self.active_holder = active_holder


def idle_advice(idle_timeout, *, session="that MCP client session"):
    """How to free a phone or state directory held by an MCP session with this ``--idle-timeout``."""
    release = f"Ask its agent to call iphone_disconnect, close {session}"
    if isinstance(idle_timeout, (int, float)) and not isinstance(idle_timeout, bool) and idle_timeout > 0:
        after = f"{idle_timeout / 60:g} minutes" if idle_timeout >= 60 else f"{idle_timeout:g} seconds"
        return (f"{release}, or wait until it has made no call for {after} "
                "(its --idle-timeout) and disconnects, then retry.")
    if idle_timeout is None:
        return (f"{release}, or wait until it has made no call for its "
                "--idle-timeout and disconnects, then retry.")
    return f"{release}, then retry; it never disconnects on its own (--idle-timeout 0)."


def shutdown_command(home, url=None):
    """The command that stops a ``serve`` controller, ready to paste into a shell."""
    command = f"iphone-agent --home {shlex.quote(str(home))} call shutdown"
    if url:
        command += f" --url {shlex.quote(client_url(url))}"
    return command


def client_url(url):
    """The URL a local client reaches a server on: a wildcard bind becomes loopback, IPv6 is bracketed."""
    try:
        parts = urlsplit(url)
        netloc = parts.netloc
        host, _, port = netloc.rpartition(":") if not netloc.endswith("]") else (netloc, "", "")
        if not port.isdigit():
            host, port = netloc, ""
        host = host.removeprefix("[").removesuffix("]")
        address = ipaddress.ip_address(host)
    except ValueError:
        return url
    if address.is_unspecified:
        address = ipaddress.ip_address("::1" if address.version == 6 else "127.0.0.1")
    shown = f"[{address}]" if address.version == 6 else str(address)
    return parts._replace(netloc=f"{shown}:{port}" if port else shown).geturl()


def _pid_alive(pid):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def phone_lock_dir():
    """Shared by every state directory, so controllers started with different ``--home`` still meet."""
    configured = os.environ.get(LOCK_DIR_ENV)
    return Path(configured) if configured else Path.home() / ".iphone-agent" / "phones"


def _file_name(udid):
    if _PLAIN_NAME.fullmatch(udid) and udid not in {".", ".."}:
        return f"{udid}.lock"
    return f"udid-{hashlib.sha256(udid.encode()).hexdigest()[:32]}.lock"


class PhoneLock(HolderLock):
    """One controller per phone: WebDriverAgent keeps one session, and a second controller's ends the first's."""

    _holding = set()
    _holding_guard = threading.Lock()

    def __init__(self, udid, *, mode, home, url=None, idle_timeout=None):
        details = {"udid": udid, "mode": mode, "home": str(home), "since": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        if url is not None:
            details["url"] = url
        if idle_timeout is not None:
            details["idleTimeout"] = idle_timeout
        super().__init__(phone_lock_dir() / _file_name(udid), **details)
        self.udid = udid
        self._mode, self._home = mode, str(home)
        self.handoff_path = self.path.with_name(self.path.name.removesuffix(".lock") + ".handoff")

    # Cooperative handoff: a controller that wants a busy phone leaves a request beside its lock.
    # The holder reads it in its idle watch and lets go early when nothing is running.

    def request_handoff(self):
        """Ask the current holder to release the phone as soon as it is idle."""
        request = {"pid": os.getpid(), "mode": self._mode, "home": self._home,
                   "since": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        self.handoff_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.handoff_path.with_name(f".{self.handoff_path.name}.{os.getpid()}")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(json.dumps(request))
            os.replace(temporary, self.handoff_path)  # Replaces a link without following it.
        except BaseException:
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise

    def _handoff_request(self):
        try:
            if self.handoff_path.is_symlink():
                return None
            request = json.loads(self.handoff_path.read_text())
        except (OSError, ValueError):
            return None
        return request if isinstance(request, dict) else None

    def withdraw_handoff(self):
        """Remove this process's own handoff request, if it is still the one on file."""
        request = self._handoff_request()
        if request is not None and request.get("pid") == os.getpid():
            with contextlib.suppress(OSError):
                self.handoff_path.unlink()

    def handoff_requested(self):
        """The request of another live controller waiting for this phone, or None.

        A request left by a process that has since died is removed.
        """
        request = self._handoff_request()
        if request is None or request.get("pid") == os.getpid():
            return None
        if not _pid_alive(request.get("pid")):
            if self._handoff_request() == request:
                with contextlib.suppress(OSError):
                    self.handoff_path.unlink()
            return None
        return request

    async def wait_for_phone(self, timeout, wait_seconds=0.0):
        """Acquire like ``acquire``; if a live controller holds the phone, ask it to hand over
        and keep trying for up to ``wait_seconds``. Return True if there was a wait."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, wait_seconds)
        requested = False
        try:
            while True:
                try:
                    return await self.acquire(timeout) or requested
                except PhoneBusy as busy:
                    remaining = deadline - loop.time()
                    if not busy.active_holder or remaining <= 0:
                        if requested and busy.active_holder:
                            raise PhoneBusy(f"{busy} It was asked to hand the phone over and did not within "
                                            f"{wait_seconds:g}s.", active_holder=True) from busy
                        raise
                    if not requested:
                        self.request_handoff()
                        requested = True
                        _log.warning("Asked the controller of iPhone %s to hand it over; waiting up to %gs",
                                     self.udid, wait_seconds)
                    await asyncio.sleep(min(LOCK_POLL_INTERVAL, remaining))
        finally:
            if requested:
                self.withdraw_handoff()

    def _held(self):
        with PhoneLock._holding_guard:
            PhoneLock._holding.add(self)

    def _released(self):
        with PhoneLock._holding_guard:
            PhoneLock._holding.discard(self)

    @classmethod
    def mark_held_cleaning(cls):
        """Called from any thread when this process starts to close, so others wait instead of being refused."""
        with cls._holding_guard:
            held = list(cls._holding)
        for lock in held:
            try:
                lock.mark_cleaning()
            except OSError as exc:
                _log.warning("Could not mark the lock of iPhone %s as closing: %s", lock.udid, exc)

    def _who(self, holder):
        return (f"{holder.get('mode', 'unknown mode')}, pid {holder.get('pid')}, "
                f"state directory {holder.get('home', 'unknown')}")

    def _busy(self, holder):
        if holder.get("mode") == "serve":
            command = shutdown_command(holder.get("home", Path.home() / ".iphone-agent"), holder.get("url"))
            advice = f"Stop it with Ctrl-C in its terminal or `{command}`, then retry."
        else:
            advice = idle_advice(holder.get("idleTimeout"))
        return PhoneBusy(f"iPhone {self.udid} is in use by another iphone-agent controller ({self._who(holder)}). "
                         f"Two controllers on one phone end each other's WebDriverAgent session. {advice}",
                         active_holder=True)

    def _still_closing(self, holder, timeout):
        return PhoneBusy(f"The previous controller of iPhone {self.udid} ({self._who(holder)}) is still closing its "
                         f"connection after {timeout:g}s. Retry in a minute.")

    def _waiting(self, holder):
        _log.warning("Waiting for the previous controller of iPhone %s (%s) to finish its cleanup",
                     self.udid, self._who(holder))
