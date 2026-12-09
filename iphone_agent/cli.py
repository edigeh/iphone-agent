"""Command-line, daemon and MCP entry points."""
import argparse
import asyncio
import contextlib
import json
import logging
import math
import os
import re
import secrets
import sys
import traceback
from pathlib import Path
from aiohttp import ClientConnectionError, ClientSession, web
from .audit import AuditLog, AuditLogBusy
from .core import ConnectionUnavailable, Controller, ControllerHost, PhoneLocked
from .device import DeviceServices
from .transport import USBForward
from .wda import WDAClient

_log = logging.getLogger(__name__)

DEFAULT_HOME = Path.home() / ".iphone-agent"


class SetupError(RuntimeError):
    """The saved runner or the arguments are wrong; no link or unlock can fix it."""


def _idle_seconds(text):
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite number of seconds, 0 or more; 0 never times out")
    return value


def _keep_days(text):
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite number of days, 0 or more; 0 keeps every recording")
    return value


def read_token(home):
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = home / "token"
    if not path.exists():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w") as stream:
                stream.write(secrets.token_urlsafe(32))
    return os.environ.get("IPHONE_AGENT_TOKEN") or path.read_text().strip()


def read_saved_token(home):
    """The token a running ``serve`` wrote, without creating the state directory or a token."""
    token = os.environ.get("IPHONE_AGENT_TOKEN")
    if token:
        return token
    try:
        token = (Path(home) / "token").read_text().strip()
    except FileNotFoundError:
        token = ""
    if not token:
        raise RuntimeError(f"no token in {home}; is serve running with this --home?")
    return token


DOCTOR_NOT_READY = 3  # Distinct from argparse's usage error (2) so scripts can tell them apart.


async def _xcode_path():
    """The active developer directory, or None when Xcode's command-line tools are not usable."""
    try:
        process = await asyncio.create_subprocess_exec(
            "xcode-select", "-p", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return None
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 10.0)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return None
    path = output.decode("utf-8", "replace").strip()
    return path if process.returncode == 0 and path and Path(path).is_dir() else None


async def _phone_locked(udid):
    """True or False when CoreDevice can say whether the phone is locked, else None."""
    from .network import device_passcode_required
    try:
        return await device_passcode_required(udid, 10.0)
    except Exception:
        return None


def _check(status, detail, next_step=None, **extra):
    entry = {"status": status, "detail": detail, **extra}
    if next_step:
        entry["next"] = next_step
    return entry


def load_runner_config(home):
    """``runner.json`` as a dict, {} when setup has not run; a damaged file names itself."""
    path = Path(home) / "runner.json"
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    try:
        config = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SetupError(f"{path} is not valid JSON ({exc}); run iphone-agent setup again to rewrite it") from exc
    if not isinstance(config, dict) or not isinstance(config.get("bundleId"), str):
        raise SetupError(f"{path} has no runner bundleId; run iphone-agent setup again to rewrite it")
    return config


async def doctor(udid=None, home=DEFAULT_HOME):
    """Check each thing a controller needs, in the order a person fixes them."""
    from .setup import resolve_wda_source
    home = Path(home)
    checks = {}
    xcode = await _xcode_path()
    checks["xcode"] = (_check("ok", xcode) if xcode else _check(
        "fail", "xcode-select reports no usable developer directory",
        "Install Xcode from the App Store, open it once, then run: sudo xcode-select -s /Applications/Xcode.app"))
    try:
        devices = await DeviceServices.discover()
    except Exception as exc:
        devices = []
        checks["devices"] = _check("fail", f"usbmuxd could not list devices: {_describe(exc)}",
                                   "Reconnect the USB cable; if it persists restart the Mac's usbmuxd (sudo pkill usbmuxd).")
    else:
        listed = [device["udid"] for device in devices]
        if udid and udid not in listed:
            checks["devices"] = _check("fail", f"{udid} is not connected by USB (found {listed or 'none'})",
                                       "Connect that iPhone by USB, or pass the UDID shown by iphone-agent devices.")
        elif not udid and not devices:
            checks["devices"] = _check("fail", "No iPhone is connected by USB",
                                       "Connect the iPhone by USB, unlock it and tap Trust on the phone.")
        elif not udid and len(devices) > 1:
            checks["devices"] = _check("fail", f"{len(devices)} iPhones are connected: {', '.join(listed)}",
                                       "Select one with doctor --udid UDID.")
        else:
            udid = udid or listed[0]
            checks["devices"] = _check("ok", udid)
    values = None
    if checks["devices"]["status"] == "ok":
        device = DeviceServices(udid)
        try:
            values = await device.info()
        except Exception as exc:
            checks["paired"] = _check("fail", _describe(exc),
                                      "Unlock the iPhone, tap Trust when it asks about this Mac, then run doctor again.")
        else:
            checks["paired"] = _check("ok", "This Mac is trusted by the iPhone")
            if not isinstance(values.get("DeveloperModeStatus"), bool):
                # The default lockdown domain leaves it out; it lives in the AMFI domain.
                with contextlib.suppress(Exception):
                    values = {**values, "DeveloperModeStatus": await device.developer_mode()}
        finally:
            await device.close()
    else:
        checks["paired"] = _check("skipped", "No single USB iPhone to check")
    if values is not None:
        mode = values.get("DeveloperModeStatus")
        if mode is True:
            checks["developerMode"] = _check("ok", "Developer Mode is on")
        elif mode is False:
            checks["developerMode"] = _check(
                "fail", "Developer Mode is off",
                "On the iPhone open Settings > Privacy & Security > Developer Mode, turn it on and restart the phone.")
        else:
            checks["developerMode"] = _check("unknown", "The iPhone did not report Developer Mode")
        locked = await _phone_locked(udid)
        checks["locked"] = (_check("unknown", "CoreDevice could not read the lock state") if locked is None else
                            _check("warn", "The iPhone is locked",
                                   "Unlock it with Face ID or its passcode before setup or serve.") if locked else
                            _check("ok", "The iPhone is unlocked"))
    else:
        checks["developerMode"] = _check("skipped", "Needs a paired USB iPhone")
        checks["locked"] = _check("skipped", "Needs a paired USB iPhone")
    try:
        config = load_runner_config(home)
    except SetupError as exc:
        config = None
        checks["runner"] = _check("fail", str(exc), f"iphone-agent --home {home} setup --team TEAM")
    else:
        if not config:
            checks["runner"] = _check("fail", f"No runner is installed from {home}",
                                      f"iphone-agent --home {home} setup --team TEAM" + (f" --udid {udid}" if udid else ""))
        elif udid and config.get("udid") != udid:
            checks["runner"] = _check(
                "fail", f"{home / 'runner.json'} belongs to iPhone {config.get('udid')}",
                f"Give this iPhone its own state directory: iphone-agent --home <dir> setup --udid {udid} --team TEAM")
        else:
            checks["runner"] = _check("ok", config.get("bundleId"), udid=config.get("udid"))
    try:
        source = resolve_wda_source(None, home)
    except ValueError as exc:
        needed = checks["runner"]["status"] != "ok"
        checks["wdaSource"] = _check("fail" if needed else "warn", "WebDriverAgent source not found",
                                     str(exc).split(": ", 1)[-1])
    else:
        checks["wdaSource"] = _check("ok", str(source))
    blocking = ("xcode", "devices", "paired", "developerMode", "runner", "wdaSource")
    ready = all(checks[name]["status"] not in ("fail", "skipped") for name in blocking)
    result = {"ready": ready, "udid": udid, "checks": checks, "usbDevices": devices, "usbReady": values is not None}
    if values is not None:
        result["device"] = {key: values.get(key) for key in ("DeviceName", "ProductType", "ProductVersion",
                                                             "DeveloperModeStatus")}
    if not ready:
        result["next"] = [f"{name}: {check['next']}" for name, check in checks.items()
                          if check["status"] in ("fail", "warn") and check.get("next")]
    return result


CONNECTION_CLEANUP_TIMEOUT = 30.0
STARTUP_POLL_INTERVAL = 1.0
# How long a connect keeps trying a locked phone before it says so. The owner has to unlock it,
# and a caller that is told at once can ask; one that waits out the startup timeout cannot.
LOCKED_CONNECT_GRACE = 20.0
IDLE_RECHECK_INTERVAL = 5.0  # How soon an overdue idle disconnect that had to wait looks again.
USB_RECHECK_INTERVAL = 2.0
USB_RECHECK_TIMEOUT = 5.0
USB_RECHECK_MISSES = 2  # usbmuxd can list nothing for a moment with the phone attached, or fail once.
USB_PRESENCE_RETRY_INTERVAL = 0.5  # Between the readings that choose the link at a connect.
HANDOFF_CHECK_INTERVAL = 1.0  # How often an idle MCP session looks for another controller asking for the phone.
HANDOFF_MIN_IDLE = 5.0  # A session yields to a handoff request only after this long without a call.


class _OwnedSession:
    def __init__(self):
        self.device = self.forward = self.wda = self.runner = self.controller = self.binding = None

    async def close(self):
        task = asyncio.create_task(self._close(), name="iphone-agent-session-cleanup")
        cancelled = []
        while True:
            try:
                errors = await asyncio.shield(task)
                break
            except asyncio.CancelledError as exc:
                if task.cancelled():
                    raise
                cancelled.append(exc)
        if cancelled:
            if len(cancelled) == 1 and not errors:
                raise cancelled[0]
            raise BaseExceptionGroup("Device session cleanup cancelled", [*cancelled, *errors])
        return errors

    async def _close(self):
        errors = []
        if self.controller is not None:
            try:
                await self.controller.close(close_audit=False, resource_timeout=CONNECTION_CLEANUP_TIMEOUT)
            except BaseException as exc:
                errors.append(exc)
        else:
            for resource in (self.wda, self.device):
                if resource is not None:
                    try:
                        async with asyncio.timeout(CONNECTION_CLEANUP_TIMEOUT):
                            await resource.close()
                    except BaseException as exc:
                        errors.append(exc)
        for resource in (self.forward, self.runner):
            if resource is not None:
                try:
                    async with asyncio.timeout(CONNECTION_CLEANUP_TIMEOUT):
                        await resource.close()
                except BaseException as exc:
                    errors.append(exc)
        return errors


async def _usb_present(udid):
    """Whether the cable is attached. Like _usb_lost, only consecutive misses count as no cable."""
    misses = 0
    while True:
        try:
            async with asyncio.timeout(USB_RECHECK_TIMEOUT):
                if await DeviceServices(udid).usb_present():
                    return True
            _log.warning("The phone is not listed on USB (%d in a row)", misses + 1)
        except Exception as exc:
            # Same rule as capabilities: an unreadable usbmuxd list means no usable cable.
            _log.warning("USB presence check failed (%d in a row): %s", misses + 1, _describe(exc))
        misses += 1
        if misses >= USB_RECHECK_MISSES:
            _log.warning("No USB link to the phone; using the paired network")
            return False
        await asyncio.sleep(USB_PRESENCE_RETRY_INTERVAL)


async def _usb_lost(udid):
    """Return once consecutive checks found no cable. A failed check counts the same as a phone not listed."""
    misses = 0
    while True:
        await asyncio.sleep(USB_RECHECK_INTERVAL)
        try:
            async with asyncio.timeout(USB_RECHECK_TIMEOUT):
                present = await DeviceServices(udid).usb_present()
        except Exception as exc:
            # Same rule as _usb_present: an unreadable usbmuxd list means no usable cable.
            misses += 1
            reason = "USB presence could not be read"
            _log.warning("USB presence check failed (%d in a row): %s", misses, _describe(exc))
        else:
            if present:
                misses = 0
                continue
            misses += 1
            reason = "the USB link disappeared"
            _log.warning("The phone is not listed on USB (%d in a row)", misses)
        if misses >= USB_RECHECK_MISSES:
            return reason


async def _open_while_usb_present(opening, udid):
    """Wait for a USB runner; losing the cable ends the wait, which stops that runner's xcodebuild."""
    from .network import UsbLinkLost
    opener, watcher = asyncio.ensure_future(opening), asyncio.create_task(_usb_lost(udid))
    try:
        await asyncio.wait([opener, watcher], return_when=asyncio.FIRST_COMPLETED)
        if opener.done():
            return opener.result()
        raise UsbLinkLost(f"{watcher.result()} while waiting for WDA; choosing the link again")
    finally:
        watcher.cancel()
        opener.cancel()
        await asyncio.gather(watcher, opener, return_exceptions=True)


def _describe(error):
    """``Type: message``, or only the type of an error that has no message."""
    text = str(error)
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


def _keep_cleanup_failure(failure, cleanup_failure):
    """Leave ``failure`` as the error callers see, carrying the cleanup failure with it."""
    failure.cleanup_failure = cleanup_failure
    failure.add_note("Cleanup after this error also failed:\n" +
                     "".join(traceback.format_exception(cleanup_failure, chain=False)))


def _normalized_runner_bundle(bundle_id):
    """The installed runner's id; ``--runner-bundle-id`` may leave out the ``.xctrunner`` Xcode adds."""
    if bundle_id is None:
        return None
    bundle_id = bundle_id.strip()
    return bundle_id if bundle_id.endswith(".xctrunner") else bundle_id + ".xctrunner"


def _start_recovery(host, controller, reason):
    """Replace a session whose link or runner died, as a failed call would, unless one is already on its way."""
    if host is None or host.controller is not controller or host._closing:
        return
    if host._recovery_task is not None and not host._recovery_task.done():
        return
    stop = getattr(controller, "stop_requested", None)
    if stop is not None and stop.is_set():
        return
    _log.warning("%s; reconnecting", reason)
    if controller.connection_status:
        controller.connection_status = {**controller.connection_status, "status": "recovering"}
    host._recovery_task = asyncio.create_task(host._automatic_reconnect(), name="iphone-agent-reconnect")


async def run_controller(args, hold=None, first_connect_timeout=None, on_progress=None):
    """Connect, then hand the host to ``hold`` (MCP mode) or serve HTTP until stopped.

    ``first_connect_timeout`` shortens the first connect only; reconnects get the full startup timeout.
    ``on_progress`` hears each startup phase; without it ``serve`` writes them to stderr as JSON lines,
    so stdout carries only the ready line.
    """
    from .keepawake import DEFAULT_IDLE_LIMIT, ActivityKeepAwake
    from .network import NetworkBinding, BoundWDAClient, DeviceLockedError, is_recoverable_error
    timeout = getattr(args, "startup_timeout", 120.0)
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Startup timeout must be finite and positive")
    idle_timeout = getattr(args, "idle_timeout", DEFAULT_IDLE_LIMIT) or None  # 0 never times out.
    fallback = bool(getattr(args, "network_fallback", False))
    saved_runner_network = bool(args.paired_network or fallback)
    network_mode = bool(args.wda_url or saved_runner_network)
    udid = args.udid
    if network_mode and not udid:
        raise ValueError("An explicit hardware UDID is required for network mode")
    if not udid:
        devices = await DeviceServices.discover()
        if len(devices) != 1:
            raise RuntimeError("Connect exactly one USB iPhone or pass --udid; run iphone-agent doctor")
        udid = devices[0]["udid"]
    bundle_id = _normalized_runner_bundle(args.runner_bundle_id)
    config_path = args.home / "runner.json"
    config = load_runner_config(args.home)
    if config:
        uses_saved_product = bool(config.get("appPath")) and not args.wda_url
        if config.get("udid") != udid and (bundle_id is None or saved_runner_network or uses_saved_product):
            separate = (f"Give each iPhone its own state directory: iphone-agent --home <dir> setup --udid {udid} "
                        f"--team TEAM, then start it with that --home")
            if saved_runner_network or uses_saved_product:
                raise SetupError(f"The runner saved in {config_path} belongs to a different iPhone "
                                 f"({config.get('udid')}), not {udid}. {separate}.")
            raise SetupError(f"The runner saved in {config_path} belongs to a different iPhone ({config.get('udid')}). "
                             f"Pass --runner-bundle-id of the runner installed on {udid}, or: {separate}.")
        if bundle_id is None:
            bundle_id = config["bundleId"]
        elif (saved_runner_network or uses_saved_product) and config.get("bundleId") != bundle_id:
            raise SetupError("Saved appPath belongs to a different runner bundle")
    if network_mode and not bundle_id:
        raise ValueError("Network mode needs --runner-bundle-id or an installed runner.json to verify the WDA identity")
    if saved_runner_network and not config.get("appPath"):
        raise SetupError("Paired-network startup needs the signed appPath saved by setup")
    from . import housekeeping
    DEFAULT_KEEP_RECORDINGS_DAYS = housekeeping.DEFAULT_KEEP_RECORDINGS_DAYS
    from .locks import PhoneLock
    keep_recordings_days = getattr(args, "keep_recordings_days", DEFAULT_KEEP_RECORDINGS_DAYS)
    audit = None
    current = None
    pending = []
    host = None
    failure = None
    last_phase = None

    def report(phase):
        nonlocal last_phase
        if phase == last_phase:
            return
        last_phase = phase
        if on_progress is not None:
            try:
                on_progress(phase)
            except Exception:  # A listener must not end the startup it reports on.
                _log.exception("Startup progress listener failed on %r", phase)
        elif args.command == "serve":
            with contextlib.suppress(OSError, ValueError):
                print(json.dumps({"status": "starting", "phase": phase, "udid": udid}), file=sys.stderr, flush=True)

    def summary(errors):
        return [{"type": type(error).__name__, "outcome": "unknown"} for error in errors]

    async def close_session(session):
        try:
            errors = await session.close()
        except BaseException as exc:
            if session not in pending:
                pending.append(session)
            if audit is not None:
                audit.append("connection_cleanup", device=udid, outcome="unknown", errors=summary([exc]))
            raise
        if errors and session not in pending:
            pending.append(session)
        elif not errors and session in pending:
            pending.remove(session)
        if audit is not None:
            audit.append("connection_cleanup", device=udid,
                         outcome="unknown" if errors else "attempts_completed", errors=summary(errors))
        return errors

    async def configure(session, deadline, fresh):
        nonlocal audit
        binding = None
        # Fallback picks the cable whenever it is attached, so each reconnect follows the current link.
        paired = args.paired_network or (fallback and not await _usb_present(udid))
        if paired:
            binding = await NetworkBinding.for_device(udid, args.wda_port)
        elif args.wda_url:
            binding = NetworkBinding(udid, args.wda_url)
            if fresh:
                resolved = await NetworkBinding.for_device(udid, binding.port)
                scheme = args.wda_url.split(":", 1)[0]
                address = f"[{resolved.host}]" if ":" in resolved.host else resolved.host
                binding = NetworkBinding(udid, f"{scheme}://{address}:{binding.port}")
            await binding.validate()
        session.binding = binding
        session.device = DeviceServices(udid)
        session.forward = binding.connection_factory(udid, binding.port) if binding else USBForward(udid, args.wda_port)
        if not binding:
            await session.device.info()
            if bundle_id and not config.get("appPath"):
                from .runner import WDARunner
                session.runner = WDARunner(udid, bundle_id, args.wda_port)
                report("launching runner")
                await session.runner.open(timeout=max(0.001, deadline - asyncio.get_running_loop().time()))
        await session.forward.open()
        session.wda = BoundWDAClient(binding) if binding else WDAClient(f"http://127.0.0.1:{session.forward.port}")
        await session.wda.open()
        if (binding and paired) or (not binding and bundle_id and config.get("appPath")):
            from .apple_runner import AppleWDARunner
            session.runner = AppleWDARunner(udid, bundle_id, config["appPath"], session.wda,
                                           home=args.home, bind_host=binding.host if binding else "127.0.0.1",
                                           port=binding.port if binding else args.wda_port)
            opening = session.runner.open(timeout=max(0.001, deadline - asyncio.get_running_loop().time()),
                                          on_progress=report)
            await (_open_while_usb_present(opening, udid) if fallback and not binding else opening)
            session.runner.on_exit = lambda code: _start_recovery(
                host, session.controller, f"The WDA runner on the phone exited ({code})")
        status = await session.wda.call("GET", "/status")
        if binding and (not isinstance(status, dict) or status.get("ready") is not True
                        or status.get("build", {}).get("productBundleIdentifier") != bundle_id.removesuffix(".xctrunner")):
            raise RuntimeError("Network WDA identity/readiness does not match the selected runner")
        if audit is None:
            audit = AuditLog(args.home / "audit.jsonl")
            if audit.set_aside is not None:
                _log.warning("The audit journal was full or unreadable; kept as %s and a new one started", audit.set_aside)
        session.wda.on_session_replaced = lambda ended: audit.append("wda_session_replaced", device=udid, session=ended)
        controller = session.controller = Controller(session.device, session.wda, audit)
        controller.transport = "paired-network" if binding else "USB"
        if not args.no_keep_awake:
            # No setting on the phone changes, so there is nothing to wait for and nothing to undo.
            controller.keep_awake = await ActivityKeepAwake(
                session.wda, idle_limit=idle_timeout,
                busy=lambda: controller.media is not None and controller.media.busy,
                on_connection_lost=lambda error: _start_recovery(
                    host, controller, f"Keep-awake lost the link to WDA ({_describe(error)})")).open()
            audit.append("keep_awake", device=udid, operation="start", status=controller.keep_awake.status)
        controller.allow_erase = args.allow_erase
        if args.native_rsd_host:
            from .native import NativeClient
            # Screen size comes from the phone; no flag can drift from it.
            controller.native = NativeClient.from_endpoint(args.native_rsd_host, args.native_rsd_port, udid=udid)
            await controller.native.open()
        if args.sms_backup_dir:
            from .sms import MessageStore
            controller.messages = MessageStore(udid, args.sms_backup_dir)
        from .media import MediaManager
        controller.media = MediaManager(session.wda, udid, args.home / "recordings",
                                        connection_factory=binding.connection_factory if binding else None)

    lock_wait = {"seconds": 0.0, "holder": None}

    def startup_expired(budget):
        text = f"Startup did not reach a ready connection within {budget:g}s"
        if lock_wait["seconds"] >= 0.1:
            holder = lock_wait["holder"] or {}
            text += (f"; {lock_wait['seconds']:.1f}s of it went to waiting for pid {holder.get('pid', 'unknown')} "
                     f"to release the phone")
        if budget != timeout:
            text += f" (--startup-timeout {timeout:g}s)"
        return TimeoutError(text)

    async def connect(deadline, fresh=False, budget=None):
        budget = timeout if budget is None else budget
        cleanup_errors = []
        last_recoverable = None  # Names the wait reason when the deadline cuts an attempt.
        locked_since = None
        while True:
            session = _OwnedSession()
            startup = asyncio.timeout_at(deadline)
            try:
                async with startup:
                    await configure(session, deadline, fresh)
                return session, cleanup_errors
            except BaseException as original:
                try:
                    errors = await close_session(session)
                except BaseException as cleanup_error:
                    raise BaseExceptionGroup("Connection startup and cleanup interrupted", [original, cleanup_error]) from original
                cleanup_errors.extend(errors)
                failed = BaseExceptionGroup("Connection startup and cleanup failed", [original, *errors]) if errors else original
                now = asyncio.get_running_loop().time()
                if any(isinstance(leaf, DeviceLockedError) for leaf in _leaves(original)):
                    if locked_since is None:
                        locked_since = now
                        report("phone locked")  # At once: only the owner can fix it, and the caller can ask.
                    if now - locked_since >= LOCKED_CONNECT_GRACE:
                        raise PhoneLocked("The iPhone is locked, so the controller cannot start on it. Unlock it "
                                          "with Face ID or its passcode, then retry the call.") from original
                if is_recoverable_error(failed) and asyncio.get_running_loop().time() < deadline:
                    last_recoverable = original
                    # The audit journal opens only after a verified start, so retries are reported here.
                    _log.warning("iPhone startup attempt failed, retrying: %s", _describe(original))
                    await asyncio.sleep(min(STARTUP_POLL_INTERVAL, deadline - asyncio.get_running_loop().time()))
                    fresh = True
                    continue
                if is_recoverable_error(failed):
                    expired = startup_expired(budget)
                    if errors:
                        raise BaseExceptionGroup("Connection deadline and cleanup failed", [expired, original, *errors]) from original
                    raise expired from original
                if errors:
                    raise BaseExceptionGroup("Connection startup and cleanup failed", [original, *errors]) from original
                if isinstance(original, TimeoutError) and startup.expired():
                    raise startup_expired(budget) from (last_recoverable or original)
                raise

    def attach_channels(session):
        from .control import ChannelController
        session.controller.channels = ChannelController(host)
        session.controller.media.datachannel_handler = session.controller.channels.attach

    async def reconnect():
        nonlocal current
        deadline = asyncio.get_running_loop().time() + timeout
        errors = await close_session(current)
        current.controller.connection_status = {"status": "disconnected"}
        lock_wait["seconds"] = 0.0  # The phone stays held through reconnects.
        session, startup_errors = await connect(deadline, fresh=True)
        current = session
        attach_channels(session)
        return session.controller, summary([*errors, *startup_errors])

    async def close_sessions():
        errors = []
        sessions = ([current] if current is not None else []) + [session for session in pending if session is not current]
        for session in sessions:
            try:
                errors.extend(await close_session(session))
            except BaseException as exc:
                errors.append(exc)
        if errors:
            raise BaseExceptionGroup("Device session cleanup failed", errors)

    first_budget = first_connect_timeout or timeout
    wait_for_phone = getattr(args, "wait_for_phone", 0.0) or 0.0
    # Held until every connection is closed, so reconnects stay inside it. A second controller of this
    # phone, from any state directory, is refused instead of silently taking over its WDA session,
    # unless --wait-for-phone asks an idle holder to hand it over.
    serving_url = f"http://{args.host}:{args.port}" if args.command == "serve" else None
    phone_lock = PhoneLock(udid, mode=args.command, home=args.home, url=serving_url,
                           idle_timeout=getattr(args, "idle_timeout", None) if args.command == "mcp" else None)
    loop = asyncio.get_running_loop()
    lock_started = loop.time()
    await phone_lock.wait_for_phone(first_budget, wait_for_phone)
    waited = loop.time() - lock_started
    lock_wait.update(seconds=waited, holder=phone_lock.waited_for)
    # A handoff wait is its own allowance; waiting for a closing holder counts against the connect.
    first_deadline = lock_started + first_budget + min(waited, wait_for_phone)
    try:
        current, initial_cleanup = await connect(first_deadline, budget=first_budget)
        # The open journal is exclusive to this controller, so no other one is using this state directory.
        # This runs after the connect so a large removal cannot use up its deadline.
        await housekeeping.tidy_state_directory_async(args.home, keep_recordings_days, audit)
        current.controller.stop_requested = asyncio.Event() if args.command != "mcp" else None

        def recoverable(error):
            # A dropped USB forward or paired-network link recovers like any other lost link; in
            # fallback mode reconnecting chooses the link again, so an unplugged cable moves to the network.
            return is_recoverable_error(error, connection_loss=True)

        host = ControllerHost(current.controller, reconnect, close_sessions, recoverable)
        host.phone_lock = phone_lock  # An idle MCP session reads handoff requests through it.
        current.controller.connection_status["previousCleanupErrors"] = summary(initial_cleanup)
        attach_channels(current)
        if args.command == "mcp":
            await (hold or run_mcp)(host)
        else:
            from .server import create_app
            runner = web.AppRunner(create_app(host, read_token(args.home)))
            await runner.setup()
            try:
                await web.TCPSite(runner, args.host, args.port).start()
                print(json.dumps({"status": "ready", "url": f"http://{args.host}:{args.port}",
                                  "tokenFile": str(args.home / "token"), "udid": udid, "transport": host.transport}), flush=True)
                await host.stop_requested.wait()
            finally:
                await runner.cleanup()
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            phone_lock.mark_cleaning()
        except OSError as exc:
            _log.warning("Could not mark the phone lock as closing: %s", exc)
        try:
            if host is not None:
                await host.close()
            else:
                try:
                    await close_sessions()
                finally:
                    if audit is not None:
                        audit.close()
        except BaseException as cleanup_failure:
            if failure is None:
                raise
            _keep_cleanup_failure(failure, cleanup_failure)
        finally:
            phone_lock.release()


MCP_INSTRUCTIONS = (
    "Controls a real iPhone. The first tool call connects, which keeps the phone awake and reserves it "
    "for this session. When the task that needed the phone is done, call iphone_disconnect once, after "
    "the last phone action, so the automation on the phone stops and the phone is free again."
)


# What an agent can do about each error, by type. ``retryable`` means the same call may succeed later.
_ERROR_GUIDE = {
    "PhoneLocked": (True, "Ask the phone's owner to unlock it with Face ID or the passcode, then retry."),
    "PhoneBusy": (True, "Another controller holds this iPhone. Wait for it to finish or disconnect, then retry."),
    "SessionBusy": (True, "Another session uses this state directory. Wait for it to finish, then retry."),
    "ConnectionUnavailable": (True, "Follow the advice in the message, then retry the call."),
    "TimeoutError": (True, "Retry the call; if it keeps timing out, check the phone is unlocked and connected."),
    "WDATransportError": (True, "The link to the phone dropped and is being restored; check the screen, then retry."),
    "SetupError": (False, "Run iphone-agent doctor, then iphone-agent setup for this iPhone."),
    "Unsupported": (False, "This action is not available on the current link or setup; the message says what it needs."),
    "ValueError": (False, "Fix the parameters as the message says; iphone_actions lists every action and its parameters."),
    "KeyError": (False, "Fix the parameters as the message says; iphone_actions lists every action and its parameters."),
    "TypeError": (False, "Fix the parameters as the message says; iphone_actions lists every action and its parameters."),
    "WDAError": (False, "The phone refused the command. Read iphone_state to see the screen before trying something else."),
}
_SESSION_PATH = re.compile(r"/session/[0-9A-Za-z-]+")


def mcp_error(exc, code=None):
    """A ToolError whose text is JSON an agent can act on: code, retryable, hint and message."""
    from mcp.server.mcpserver.exceptions import ToolError
    code = code or type(exc).__name__
    retryable, hint = next((_ERROR_GUIDE[kind.__name__] for kind in type(exc).__mro__ if kind.__name__ in _ERROR_GUIDE),
                           (False, None))
    message = _SESSION_PATH.sub("/session/…", _describe(exc) if code == type(exc).__name__ else str(exc))
    payload = {"code": code, "retryable": retryable, "message": message}
    if hint:
        payload["hint"] = hint
    return ToolError(json.dumps(payload, ensure_ascii=False))


def create_mcp(controller):
    from typing import Annotated, Literal
    from mcp.server.mcpserver import Context, MCPServer
    from pydantic import Field
    from mcp.types import ImageContent
    from . import actions
    server = MCPServer("iphone-agent", instructions=MCP_INSTRUCTIONS)
    accepts_progress = bool(getattr(controller, "accepts_progress", False))
    Points = Annotated[float, Field(description="Screen points from the top-left corner, as in iphone_state bounds")]
    Observe = Annotated[Literal["none", "summary", "state"], Field(
        description="What to read back after the action: none; summary (foreground app and keyboard); "
                    "or state (the compact element list)")]
    notifications = set()

    def listener(ctx):
        """Turn startup phases into MCP progress and log notifications for this call's client."""
        if ctx is None:
            return None
        count = 0

        async def notify(step, phase):
            with contextlib.suppress(Exception):  # No request (a direct call) or a client that left.
                await ctx.report_progress(step, None, f"iPhone: {phase}")
            locked = phase == "phone locked"
            text = ("The iPhone is locked; its owner must unlock it with Face ID or the passcode before it can "
                    "connect." if locked else f"iPhone connection: {phase}")
            with contextlib.suppress(Exception):
                await ctx.log("warning" if locked else "info", text, logger_name="iphone-agent")

        def heard(phase):
            nonlocal count
            count += 1
            task = asyncio.get_running_loop().create_task(notify(count, phase))
            notifications.add(task)
            task.add_done_callback(notifications.discard)

        return heard

    async def execute(action, params=None, ctx=None):
        # The SDK hides the text of other exceptions; report it as the HTTP endpoint does, as JSON.
        try:
            if accepts_progress:
                return await controller.execute(action, params, progress=listener(ctx))
            return await controller.execute(action, params)
        except Exception as exc:
            raise mcp_error(exc) from exc

    async def acted(action, params, observe, ctx):
        result = {"result": await execute(action, params, ctx)}
        if observe in ("summary", "state"):
            try:
                if observe == "summary":
                    result["observed"] = await execute("phone_state", None, ctx)
                else:
                    result["observed"] = await execute("state", {"compact": True}, ctx)
            except Exception as exc:
                result["observeError"] = str(exc)
        return result

    @server.tool()
    async def iphone_capabilities(ctx: Context) -> dict:
        """Connect to the iPhone if this session has not yet, and report the link (USB or paired
        network), whether the phone is locked, keep-awake status and every action name that
        iphone_action accepts. The first call of a session connects, which takes 10 to 60 seconds
        and sends progress notifications. A locked phone must be unlocked by its owner; this server
        cannot enter Face ID or a passcode.
        """
        return await execute("capabilities", None, ctx)

    @server.tool()
    async def iphone_actions() -> dict:
        """List every controller action with its parameters, without connecting to the phone. Use it
        to find the name and params for iphone_action.
        """
        return {"actions": actions.action_catalog()}

    @server.tool()
    async def iphone_state(ctx: Context, compact: Annotated[bool, Field(
            description="Only labelled or actionable elements, each with a ref (e1, e2…) and a tap point")] = True,
            full: Annotated[bool, Field(description="The raw accessibility tree instead; large")] = False) -> dict:
        """Read the foreground app's screen. By default a compact list: each element's ref, role,
        label, value and tap point in screen points; tap one with iphone_tap_element ref, or
        iphone_tap at its point. full=true returns the raw tree with boundsInScreen for every node.
        """
        if full or not compact:
            return await execute("state", None, ctx)
        return await execute("state", {"compact": True}, ctx)

    @server.tool()
    async def iphone_screenshot(ctx: Context, scale: Annotated[float, Field(
            gt=0, description="Image pixels per screen point; 1 keeps image and tap coordinates equal")] = 1.0
            ) -> list[ImageContent]:
        """See the iPhone screen as a PNG. At the default scale 1, a pixel position in the image is
        the screen-point position that iphone_tap and iphone_swipe take. For more detail pass scale
        2, then divide image coordinates by 2 before tapping. A scale at or above the screen's own
        pixel ratio returns its native pixels.
        """
        return [ImageContent(type="image", data=await execute("screenshot", {"scale": scale}, ctx),
                             mimeType="image/png")]

    @server.tool()
    async def iphone_tap(ctx: Context, x: Points, y: Points, hold_ms: Annotated[int, Field(
            ge=0, description="Hold for this many milliseconds for a long press; 0 taps")] = 0,
            observe: Observe = "none") -> dict:
        """Tap the screen at x, y in screen points (origin top left). Set hold_ms for a long press."""
        if hold_ms > 0:
            return await acted("long_press", {"x": x, "y": y, "durationMs": hold_ms}, observe, ctx)
        return await acted("tap", {"x": x, "y": y}, observe, ctx)

    @server.tool()
    async def iphone_tap_element(ctx: Context,
                                 ref: Annotated[str | None, Field(description="Ref such as e3, from iphone_state")] = None,
                                 label: Annotated[str | None, Field(description="Exact visible label")] = None,
                                 identifier: Annotated[str | None, Field(
                                     description="Exact accessibility identifier")] = None,
                                 nth: Annotated[int | None, Field(ge=0, description="Which match when several share the "
                                                                              "label, from 0")] = None,
                                 observe: Observe = "none") -> dict:
        """Tap one element found by ref, label or accessibility identifier (give exactly one). Refs
        come from iphone_state and stay valid until the screen changes.
        """
        params = {key: value for key, value in (("ref", ref), ("label", label), ("identifier", identifier))
                  if value is not None}
        if nth is not None:
            params["nth"] = nth
        return await acted("tap_element", params, observe, ctx)

    @server.tool()
    async def iphone_swipe(ctx: Context, x1: Points, y1: Points, x2: Points, y2: Points,
                           duration_ms: Annotated[int, Field(ge=1, description="Milliseconds")] = 300,
                           observe: Observe = "none") -> dict:
        """Drag from x1, y1 to x2, y2 in screen points. To scroll a list down, swipe from a lower
        point to a higher one.
        """
        return await acted("swipe", {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "durationMs": duration_ms}, observe, ctx)

    @server.tool()
    async def iphone_type(ctx: Context, text: str, clear: Annotated[bool, Field(
            description="Empty the focused field before typing")] = False, observe: Observe = "none") -> dict:
        """Type text into the focused field; tap the field first so the keyboard is up. clear empties
        the field before typing. A trailing newline presses return.
        """
        return await acted("type_text", {"text": text, "clear": clear}, observe, ctx)

    @server.tool()
    async def iphone_press(ctx: Context,
                           button: Literal["home", "back", "app_switch", "lock", "unlock", "volumeup", "volumedown"],
                           observe: Observe = "none") -> dict:
        """Press a system button. home returns to the Home screen, back swipes back in the current
        app, app_switch opens the app switcher. unlock only wakes the screen: a passcode or Face ID
        still needs the owner.
        """
        if button in ("volumeup", "volumedown"):
            return await acted("key", {"name": button}, observe, ctx)
        return await acted("global_action", {"name": button}, observe, ctx)

    @server.tool()
    async def iphone_open(ctx: Context, bundle_id: Annotated[str | None, Field(
            description="App bundle id, for example com.apple.Preferences")] = None,
            url: Annotated[str | None, Field(description="URL or deep link")] = None,
            observe: Observe = "none") -> dict:
        """Open an app by bundle id (for example com.apple.Preferences), or open a URL or deep link.
        With both, the URL opens in that app. To find bundle ids, iphone_action packages lists the
        installed apps; that lookup needs the USB cable.
        """
        if url is not None:
            return await acted("deep_link", {"url": url, **({"bundleId": bundle_id} if bundle_id else {})}, observe, ctx)
        if bundle_id is None:
            raise mcp_error(ValueError("iphone_open needs bundle_id, url or both"), code="InvalidArguments")
        return await acted("launch_app", {"bundleId": bundle_id}, observe, ctx)

    @server.tool()
    async def iphone_action(ctx: Context, action: Annotated[str, Field(
            description="Action name from iphone_actions or iphone_capabilities")],
            params: dict | None = None) -> dict:
        """Run any other controller action by name with a params object. iphone_actions lists every
        action and its parameters without a phone. Common ones: stop_app {bundleId},
        clipboard_get {}, clipboard_set {text}, location_set {latitude, longitude}, location_reset {},
        packages {} (USB only), files_list/files_read/files_write/files_delete {path, bundleId},
        recording_start/recording_stop {}, reconnect {}. A missing parameter returns an error that
        names it.
        """
        return {"result": await execute(action, params, ctx)}

    @server.tool()
    async def iphone_disconnect() -> dict:
        """Close the connection to the iPhone when your task is done: call it once, after your last
        phone action. It stops the automation running on the phone, lets the screen sleep and frees
        the phone for other sessions; it also stops a connection that is still starting. A later
        tool call connects again. A running recording or stream must be stopped first
        (iphone_action recording_stop).
        """
        disconnect = getattr(controller, "disconnect", None)
        if disconnect is None:
            raise mcp_error(RuntimeError("This server keeps its connection for its whole life; stop the server "
                                         "to close it."), code="Unsupported")
        try:
            return await disconnect()
        except Exception as exc:
            raise mcp_error(exc) from exc

    return server


async def run_mcp(controller):
    await create_mcp(controller).run_stdio_async()


def _leaves(error):
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            yield from _leaves(child)
    else:
        yield error


class DeferredHost:
    """Answer MCP clients without a phone and connect on the first tool call.

    Clients start this server with every session, so connecting at startup made it
    exit before the handshake while unplugged and let idle sessions take the phone.
    A failed connection is that call's error; the next call starts a fresh one.
    """

    accepts_progress = True  # execute() takes a listener for the startup phases of the connect it waits on.

    def __init__(self, args, start=None, on_close=None):
        self._args = args
        self._listeners = set()
        self._start = start or run_controller
        self._on_close = on_close
        self._lock = asyncio.Lock()
        self._task = None
        self._ready = None
        self._release = None
        self._reported = None
        self._closing = None
        idle = getattr(args, "idle_timeout", None)
        self._idle_timeout = (idle if isinstance(idle, (int, float)) and not isinstance(idle, bool)
                              and math.isfinite(idle) and idle > 0 else None)
        self._idle_task = None
        self._connection_started = asyncio.Event()
        self._calls = 0
        self._last_call = None

    async def execute(self, action, params=None, progress=None):
        self._calls += 1
        try:
            return await (await self._ensure(progress)).execute(action, params)
        finally:
            self._calls -= 1
            self._last_call = asyncio.get_running_loop().time()

    def _progress(self, phase):
        for listener in list(self._listeners):
            try:
                listener(phase)
            except Exception:
                _log.exception("Startup progress listener failed on %r", phase)

    async def _ensure(self, progress=None):
        if progress is None:
            return await self._ensure_locked()
        self._listeners.add(progress)
        try:
            return await self._ensure_locked()
        finally:
            self._listeners.discard(progress)

    async def _ensure_locked(self):
        async with self._lock:
            if self._closing is not None:
                raise ConnectionUnavailable("iPhone controller is shutting down")
            if self._task is not None and not self._task.done() and self._release.is_set():
                # A disconnect left this connection closing (its caller may have given up waiting); never reuse it.
                await asyncio.wait({self._task})
                self._connection_started.clear()
                if not self._task.cancelled() and self._task.exception() is not None:
                    _log.warning("Disconnect cleanup failed: %s", _describe(self._task.exception()))
                if self._closing is not None:  # Shutdown began while this call waited.
                    raise ConnectionUnavailable("iPhone controller is shutting down")
            if self._task is None or self._task.done():
                if self._task is not None and not self._task.cancelled():
                    self._task.exception()  # Retrieved; an abandoned call may never have seen it.
                self._ready = asyncio.get_running_loop().create_future()
                ready = self._ready
                release = self._release = asyncio.Event()

                async def hold(host):
                    ready.set_result(host)
                    await release.wait()

                self._task = asyncio.create_task(self._start(self._args, hold=hold, on_progress=self._progress),
                                                 name="iphone-agent-connect")
                self._connection_started.set()
                if self._idle_task is None:
                    self._idle_task = asyncio.create_task(self._disconnect_when_idle(), name="iphone-agent-idle")
            # Waiting never cancels the startup task; an abandoned call leaves it for the next one.
            await asyncio.wait({self._ready, self._task}, return_when=asyncio.FIRST_COMPLETED)
            if self._ready.done():
                return self._ready.result()
            if self._task.cancelled():
                raise ConnectionUnavailable("iPhone connection startup was cancelled (iphone_disconnect or shutdown); "
                                            "retry the call to connect again")
            failure = self._reported = self._task.exception()
            leaves = list(_leaves(failure))  # A group lists the startup error first, then its cleanup errors.
            for leaf in leaves:
                if isinstance(leaf, (ConnectionUnavailable, PhoneLocked)):
                    raise leaf  # Already says what is wrong and what to do.
                if isinstance(leaf, AuditLogBusy):
                    raise ConnectionUnavailable(str(leaf)) from failure
            cause = leaves[0]
            detail = _describe(cause)
            # asyncio.timeout raises its TimeoutError from the CancelledError it used, which says nothing.
            if isinstance(cause, TimeoutError) and not isinstance(cause.__cause__, (asyncio.CancelledError, type(None))):
                detail += f"; last error {_describe(cause.__cause__)}"
            from .apple_runner import AppleRunnerError
            if isinstance(cause, (SetupError, ValueError, AppleRunnerError)):
                # A setup or runner failure: the link advice below would send the caller the wrong way.
                raise ConnectionUnavailable(f"iPhone controller could not start ({detail}). Retry the call; if it "
                                            f"repeats, see {self._args.home / 'mcp-session.log'}.") from failure
            wireless = getattr(self._args, "paired_network", False) or getattr(self._args, "wda_url", None)
            if getattr(self._args, "network_fallback", False):
                advice = "Connect it by USB or keep it on this Mac's network, unlock it"
            else:
                advice = "Keep it on this Mac's network, unlock it" if wireless else "Connect it by USB, unlock it"
            raise ConnectionUnavailable(f"iPhone is not available ({detail}). {advice}, then retry the call.") from failure

    def _busy(self):
        """A recording or stream is running; it makes no calls, and a disconnect would end it."""
        host = self._ready.result() if self._ready is not None and self._ready.done() and not self._ready.cancelled() else None
        return bool(getattr(getattr(host, "media", None), "busy", False))

    def _handoff_requested(self):
        """The request of another controller waiting for this phone, read through the served host's lock."""
        host = self._ready.result() if self._ready is not None and self._ready.done() and not self._ready.cancelled() else None
        lock = getattr(host, "phone_lock", None)
        if lock is None:
            return None
        try:
            return lock.handoff_requested()
        except Exception as exc:
            _log.warning("Could not read handoff requests: %s", _describe(exc))
            return None

    async def _disconnect_when_idle(self):
        """Close a connection no call has used for the idle timeout, or sooner when another controller
        asks for the phone; the next call opens a new one.

        A connected session keeps the phone awake and keeps other sessions out, and clients
        leave their MCP servers running for days.
        """
        loop = asyncio.get_running_loop()
        while True:
            await self._connection_started.wait()
            last = loop.time() if self._last_call is None else self._last_call
            remaining = (last + self._idle_timeout - loop.time()) if self._idle_timeout is not None else math.inf
            if remaining > 0 and self._handoff_requested() is None:
                await asyncio.sleep(min(remaining, HANDOFF_CHECK_INTERVAL))
                continue
            async with self._lock:
                task = self._task
                if task is None or task.done():
                    self._connection_started.clear()  # Nothing is connected until the next call.
                    continue
                quiet = (self._closing is None and self._ready.done() and not self._calls
                         and self._last_call is not None and not self._busy())
                since = loop.time() - self._last_call if self._last_call is not None else 0.0
                idle = self._idle_timeout is not None and since >= self._idle_timeout
                request = None if idle or not quiet or since < HANDOFF_MIN_IDLE else self._handoff_requested()
                if quiet and (idle or request is not None):
                    if idle:
                        _log.warning("No tool call for %gs; disconnecting. The next call connects again.",
                                     self._idle_timeout)
                    else:
                        _log.warning("Controller pid %s asked for the iPhone and this session is idle; handing it "
                                     "over. The next call connects again.", request.get("pid"))
                    failure = await self._end_connection(task)
                    if failure is not None:
                        _log.warning("Idle disconnect cleanup failed: %s", _describe(failure))
                    continue
            # A call is running, the connection is still starting, or a recording is in progress.
            await asyncio.sleep(IDLE_RECHECK_INTERVAL if idle or request is not None or not quiet
                                else HANDOFF_CHECK_INTERVAL)

    async def _end_connection(self, task):
        """Release a served connection and wait for its cleanup; the lock is held. Returns a cleanup failure."""
        self._release.set()
        # Not gather: cancelling the caller must not cancel the session's cleanup.
        await asyncio.wait({task})
        self._connection_started.clear()  # Nothing is connected until the next call.
        return None if task.cancelled() else task.exception()

    async def disconnect(self):
        """Close the connection now, as the idle timeout would; the next call connects again.

        A connection still starting is cancelled at once: the call waiting on it holds the lock
        until startup ends, which can take minutes.
        """
        if self._closing is not None:
            raise ConnectionUnavailable("iPhone controller is shutting down")
        starting = self._task
        stopped_startup = False
        if starting is not None and not starting.done() and self._ready is not None and not self._ready.done():
            starting.cancel()
            await asyncio.wait({starting})  # Not gather: cancelling this call must not cancel the cleanup.
            stopped_startup = True
        async with self._lock:
            if self._closing is not None:
                raise ConnectionUnavailable("iPhone controller is shutting down")
            task = self._task
            if task is None or task.done():
                if stopped_startup and task is starting:
                    self._connection_started.clear()
                    _log.warning("Stopped a connection that was still starting, on request.")
                    return {"disconnected": True, "detail": "The connection that was still starting is stopped; "
                                                            "the next tool call connects again."}
                return {"disconnected": False, "detail": "No iPhone connection was open."}
            if self._calls:
                raise ConnectionUnavailable("Another iPhone tool call is still running. Wait for it to finish, "
                                            "then call iphone_disconnect again.")
            if self._busy():
                raise ConnectionUnavailable("A recording or stream is running. Stop it first "
                                            "(iphone_action recording_stop), then call iphone_disconnect again.")
            if not self._ready.done():
                task.cancel()  # Still connecting: nothing was served, so stop the startup.
            failure = await self._end_connection(task)
            self._task = None  # Its outcome is reported here; close() must not raise it again.
        if failure is not None:
            raise ConnectionUnavailable(f"The connection closed, but its cleanup failed: {_describe(failure)}")
        _log.warning("Disconnected on request. The next call connects again.")
        return {"disconnected": True, "detail": "The iPhone connection is closed; the next tool call connects again."}

    def close(self):
        """Release the session so run_controller closes the connection; callers share one cleanup."""
        if self._closing is None:
            if self._on_close is not None:
                self._on_close()
            self._closing = asyncio.ensure_future(self._close())
        return asyncio.shield(self._closing)

    async def _close(self):
        if self._idle_task is not None:
            self._idle_task.cancel()
            await asyncio.gather(self._idle_task, return_exceptions=True)
        task = self._task
        if task is None:
            return
        self._release.set()
        served = self._ready.done()
        if not served:
            task.cancel()
        result, = await asyncio.gather(task, return_exceptions=True)
        failures = self._unreported(result)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("iPhone session cleanup failed", failures)

    def _unreported(self, result):
        """What no caller was told about in how the startup task ended."""
        cleanup_failure = getattr(result, "cleanup_failure", None)
        if isinstance(result, BaseExceptionGroup):
            # Keep the cleanup errors of a cancelled startup. A call's error names only the first error of a group.
            result = result.split(asyncio.CancelledError)[1]
        elif result is self._reported or isinstance(result, asyncio.CancelledError):
            result = None
        return [failure for failure in (result, cleanup_failure) if failure is not None]


async def run_mcp_deferred(args, serve=run_mcp, exit=os._exit, host=None):
    import signal
    host = host or DeferredHost(args)
    loop = asyncio.get_running_loop()
    terminating = []

    async def clean_up_and_exit():
        code = 0
        try:
            await host.close()
        except BaseException as exc:
            code = 1
            with contextlib.suppress(OSError, ValueError):
                traceback.print_exception(exc, file=sys.stderr)
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.flush()
        exit(code)

    def terminate():
        # Clients stop stdio servers with SIGTERM and may SIGKILL soon after. The SDK
        # reads stdin in a thread that cancellation cannot interrupt, so close the
        # connection now and exit instead of waiting for stdin EOF.
        loop.add_signal_handler(signal.SIGTERM, lambda: None)
        terminating.append(asyncio.ensure_future(clean_up_and_exit()))

    loop.add_signal_handler(signal.SIGTERM, terminate)
    try:
        await serve(host)
    finally:
        try:
            await host.close()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)


async def call_controller(args):
    """POST one action to a running ``serve``; ``--list`` prints the catalog without one."""
    if args.list:
        from .actions import action_catalog
        print(json.dumps(action_catalog(), indent=2))
        return 0
    if not args.action:
        raise ValueError("call needs an action name; iphone-agent call --list shows them")
    try:
        params = json.loads(args.params)
    except json.JSONDecodeError as exc:
        raise ValueError(f"params must be a JSON object, for example '{{\"x\": 100, \"y\": 200}}' ({exc})") from exc
    token = read_saved_token(args.home)
    url = args.url.rstrip("/")
    try:
        async with ClientSession() as client:
            async with client.post(url + "/execute", headers={"Authorization": "Bearer " + token},
                                   json={"action": args.action, "params": params}) as response:
                print(await response.text())
                return 0 if response.status == 200 else 1
    except ClientConnectionError as exc:
        raise ConnectionError(f"no controller at {url}; start 'iphone-agent serve' (default port 8742) "
                              f"or pass --url") from exc


async def run(args):
    if args.command == "devices":
        print(json.dumps(await DeviceServices.describe_all(), indent=2))
    elif args.command == "doctor":
        result = await doctor(getattr(args, "udid", None), args.home)
        print(json.dumps(result, indent=2))
        return 0 if result["ready"] else DOCTOR_NOT_READY
    elif args.command == "audit":
        print(json.dumps(AuditLog.summary(args.home / "audit.jsonl")))
    elif args.command == "call":
        return await call_controller(args)
    elif args.command == "setup":
        from .setup import build_runner
        return await build_runner(args)
    else:
        await run_controller(args)
    return 0


def _version():
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("iphone-agent")
    except PackageNotFoundError:
        return "unknown"


class _HelpFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawDescriptionHelpFormatter):
    pass


DESCRIPTION = """\
Audited controller for a real iPhone, for AI agents. It drives the phone through a signed
WebDriverAgent runner, over USB or over the paired network path (CoreDevice) when the phone
is paired with this Mac, and journals every action."""

EPILOG = """\
workflow:
  iphone-agent doctor                     check Xcode, the phone, pairing and Developer Mode
  iphone-agent setup --team TEAM          build and install the signed runner (once per phone)
  iphone-agent serve                      HTTP API on 127.0.0.1:8742, token in <home>/token
  iphone-agent mcp                        MCP server over stdio for agent clients

--home may come before or after the subcommand; use one --home per phone."""


def build_parser():
    parser = argparse.ArgumentParser(prog="iphone-agent", description=DESCRIPTION, epilog=EPILOG,
                                     formatter_class=_HelpFormatter)
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    home_help = "State directory: runner.json, token, audit journal, recordings and builds"
    parser.add_argument("--home", type=Path, default=DEFAULT_HOME, help=home_help)
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, text):
        child = sub.add_parser(name, help=text, description=text, formatter_class=_HelpFormatter)
        # Accepted after the subcommand too; SUPPRESS leaves the top-level value when it is not given.
        child.add_argument("--home", type=Path, default=argparse.SUPPRESS, help=home_help)
        return child

    command("devices", "List iPhones on USB and phones paired over the network, with model, iOS and pairing")
    doctor_command = command("doctor", "Check each thing the controller needs and say how to fix what is missing; "
                                       "exits 3 when not ready")
    doctor_command.add_argument("--udid", help="Check this iPhone; needed when several are connected")
    command("audit", "Verify the audit journal's hash chain and list requests that have no result")
    for name, text in (("serve", "Connect to the iPhone and serve the authenticated HTTP API"),
                       ("mcp", "Run the MCP server over stdio; it connects on the first tool call")):
        child = command(name, text)
        child.add_argument("--udid", help="Hardware UDID of the iPhone; needed with several phones or any network mode")
        child.add_argument("--wda-port", type=int, default=8100, help="WebDriverAgent port on the phone")
        connection = child.add_mutually_exclusive_group()
        connection.add_argument("--wda-url", help="Existing WDA origin at the selected phone's current CoreDevice tunnel IP")
        connection.add_argument("--paired-network", action="store_true",
                                help="Start the saved signed runner through Apple's paired CoreDevice network path")
        connection.add_argument("--network-fallback", action="store_true",
                                help="Use USB while the cable is attached, otherwise --paired-network; chosen again "
                                     "at each connection")
        child.add_argument("--runner-bundle-id",
                           help="Installed runner bundle id, with or without .xctrunner; defaults to runner.json")
        child.add_argument("--startup-timeout", type=float, default=120,
                           help="Seconds to wait for the signed runner to answer")
        child.add_argument("--wait-for-phone", type=_idle_seconds, default=0.0,
                           help="Seconds to wait for another controller holding this iPhone; an idle MCP session "
                                "is asked to hand it over. 0 fails at once")
        child.add_argument("--no-keep-awake", action="store_true",
                           help="Send no keep-awake input; the phone follows its Auto-Lock setting")
        child.add_argument("--idle-timeout", type=_idle_seconds, default=1800.0,
                           help="Seconds after the last agent call until keep-awake stops; an MCP session also "
                                "disconnects. 0 never times out")
        child.add_argument("--keep-recordings-days", type=_keep_days, default=30.0,
                           help="Days to keep finished recordings in the state directory; older ones are removed "
                                "once the controller has connected. 0 keeps every recording")
        if name == "serve":
            child.add_argument("--host", default="127.0.0.1", help="Address the HTTP API listens on")
            child.add_argument("--port", type=int, default=8742, help="Port the HTTP API listens on")
        child.add_argument("--native-rsd-host", help="RemoteServiceDiscovery host for native input (iOS 17+ tunnel)")
        child.add_argument("--native-rsd-port", type=int, default=58783, help="RemoteServiceDiscovery port")
        child.add_argument("--sms-backup-dir", type=Path,
                           help="Local Messages backup to read and watch SMS from")
        child.add_argument("--allow-erase", action="store_true",
                           help="Allow the erase action; without it erase is always refused")
        if name == "mcp":
            child.add_argument("--session-worker", type=int, help=argparse.SUPPRESS)
    call = command("call", "Run one action on a running serve, or list actions with --list")
    call.add_argument("action", nargs="?", help="Action name, for example tap or state")
    call.add_argument("params", nargs="?", default="{}", help="Action parameters as a JSON object")
    call.add_argument("--list", action="store_true", help="Print every action and its parameters; needs no phone")
    call.add_argument("--url", default="http://127.0.0.1:8742", help="Address of the running serve")
    setup = command("setup", "Build, sign, verify and install the WebDriverAgent runner on one iPhone")
    setup.add_argument("--source", type=Path, default=None,
                       help="WebDriverAgent checkout; default <home>/WebDriverAgent, cloned from "
                            "github.com/droidrun/WebDriverAgent at 8ce9d6f")
    setup.add_argument("--team", required=True, help="Apple Developer Team ID that signs the runner")
    setup.add_argument("--bundle-id", default=None,
                       help="Runner bundle identifier; default com.<team>.iphoneagent.WebDriverAgentRunner")
    setup.add_argument("--udid", help="iPhone to install on; needed when several are connected")
    setup.add_argument("--tunnel", action="store_true", help="Build the tunnel-capable runner scheme")
    setup.add_argument("--headless-assets", action="store_true",
                       help="Skip the asset catalog, for Macs without an iOS simulator runtime")
    setup.add_argument("--build-only", action="store_true", help="Build and verify, but do not install")
    setup.add_argument("--paired-network", action="store_true",
                       help="Build and install using the selected paired CoreDevice phone")
    setup.add_argument("--authentication-key-path", type=Path, help="App Store Connect API key (.p8) for signing")
    setup.add_argument("--authentication-key-id", help="App Store Connect API key ID")
    setup.add_argument("--authentication-key-issuer-id", help="App Store Connect API issuer ID")
    return parser


def main():
    args = build_parser().parse_args()
    if args.command == "mcp":
        from .mcp_session import run_front, run_worker
        (run_front if args.session_worker is None else run_worker)(args)
    try:
        code = asyncio.run(run(args))
    except KeyboardInterrupt:
        code = 0
    except Exception as exc:
        print(_describe(exc), file=sys.stderr)
        code = 1
    raise SystemExit(code)
