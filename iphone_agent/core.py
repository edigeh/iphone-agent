import asyncio
import base64
import uuid
from contextlib import asynccontextmanager, nullcontext
from . import __version__, actions
from .audit import digest, json_safe
from .axtree import compact_state, resolve_element
from .wda import WDAError


# Derived from the action table so MCP, HTTP and JSON-RPC accept the same names.
RPC_ACTIONS = actions.RPC_ACTIONS
USB_ACTIONS = actions.USB_ACTIONS


class Unsupported(RuntimeError):
    pass


class ConnectionUnavailable(RuntimeError):
    pass


class PhoneLocked(RuntimeError):
    pass


class SessionStale(ConnectionUnavailable):
    """The session failed while this call waited for its lane; the call never reached the phone."""


# Input on a locked phone lands on the lock screen, so these are refused with the reason instead.
INPUT_ACTIONS = actions.INPUT_ACTIONS

# What a caller that left a parameter out is told.
USAGE = actions.USAGE
SCREENSHOT_SCALE_MIN = 0.25
# Input reuses an unlocked reading this fresh instead of asking again; keep-awake, when on, takes one
# every 10 seconds. Input sent in that window after a lock lands on the lock screen.
LOCK_READING_MAX_AGE = 12.0
ACTION_TIMEOUT = 120.0  # Seconds one action may take; reconnect has its own startup deadline.


def scale_screenshot(encoded, pixels_per_point, scale):
    """Resize a base64 PNG so one screen point covers ``scale`` pixels."""
    import io
    from PIL import Image
    with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as image:
        width = max(1, round(image.width / pixels_per_point * scale))
        height = max(1, round(image.height / pixels_per_point * scale))
        output = io.BytesIO()
        image.convert("RGB").resize((width, height), Image.Resampling.LANCZOS).save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("ascii")


class Controller:
    def __init__(self, device, wda, audit):
        self.device, self.wda, self.audit = device, wda, audit
        # WDA input and reads share one session and compound gestures poll it, so they run one at a
        # time; USB device services and media each have their own lane and do not wait behind them.
        self.lanes = {"ui": asyncio.Lock(), "device": asyncio.Lock(), "media": asyncio.Lock()}
        self.lock = self.lanes["ui"]
        self.media = None
        self.native = None
        self.messages = None
        self.allow_erase = False
        self.channels = None
        self.transport = "USB"
        self.keep_awake = None
        self.stop_requested = None
        self.reconnect_handler = None
        self.connection_status = None
        self._pixels_per_point = None

    async def execute(self, action, params=None):
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        if isinstance(action, str):
            action = RPC_ACTIONS.get(action, action)
        if self.keep_awake is not None:
            self.keep_awake.activity()
        request_id = uuid.uuid4().hex
        self.audit.append("request", request_id=request_id, action=action,
                          device=self.device.udid, params_sha256=digest(params))
        try:
            # Checked before waiting for a lane, so a malformed call fails at once and never reaches the phone.
            if str(params.get("displayId", 0)) != "0":
                raise Unsupported("Only the primary iPhone display is supported")
            p = actions.validate_params(action, params)
            p.pop("displayId", None)
            async with self._lane(action):
                operation_timeout = None if action == "reconnect" else ACTION_TIMEOUT
                if action == "proxy_connect":
                    from .wda import proxy_connect_request_timeout
                    # Fresh network identity validation can use two 15s queries
                    # before the separately bounded HTTP request begins.
                    operation_timeout = proxy_connect_request_timeout(p.get("timeout", 30.0)) + 30.0
                limit = asyncio.timeout(operation_timeout)
                try:
                    async with limit:
                        result = json_safe(await self._dispatch(action, p))
                except TimeoutError as exc:
                    if not limit.expired():
                        raise
                    raise TimeoutError(f"{action} did not finish within {operation_timeout:g} s; the phone or its "
                                       "runner may be hung. Retry the call, or call reconnect.") from exc
                except KeyError as exc:
                    key = exc.args[0] if exc.args else None
                    if action == "reconnect" or not isinstance(key, str) or key in params:
                        raise  # Not a parameter the caller left out.
                    raise actions.missing_parameter(action, key) from exc
        except BaseException as exc:
            self.audit.append("result", request_id=request_id, status="error",
                              error_type=type(exc).__name__, error_sha256=digest(str(exc)))
            raise
        self.audit.append("result", request_id=request_id, status="ok", result_sha256=digest(result))
        return result

    def _lane(self, action):
        lane = self.lanes.get(actions.lane_of(action))
        return nullcontext() if lane is None else lane

    def _native_input(self):
        """Whether native input can run; without an owned media lease tap and swipe go through WDA."""
        native_input = getattr(self.native, "input", None)
        return native_input is None or bool(getattr(native_input, "available", False))

    def _native_routed(self, action):
        if not self.native or action not in {"tap", "swipe", "screenshot"}:
            return False
        return action == "screenshot" or self._native_input()

    async def _dispatch(self, action, p):
        if action == "version":
            return __version__
        if action == "shutdown":
            if p:
                raise ValueError("Shutdown takes no parameters")
            if self.stop_requested is None:
                raise Unsupported("Close the MCP client to stop its controller")
            self.stop_requested.set()
            return {"status": "stopping"}
        if action == "reconnect":
            if self.reconnect_handler is None:
                raise Unsupported("This controller has no managed reconnection lifecycle")
            if set(p) - {"reason"} or ("reason" in p and not isinstance(p["reason"], str)):
                raise ValueError("Reconnect accepts only an optional reason string")
            return await self.reconnect_handler()
        status = (self.connection_status or {}).get("status", "ready")
        if status != "ready" and action not in {"version", "capabilities"}:
            if status == "recovering":
                raise SessionStale("The device session failed while this call waited; it was not sent")
            raise ConnectionUnavailable("Device connection is unavailable; call reconnect")
        # global_action lock and unlock are not input; home, back and the app switcher are.
        if actions.is_input(action, p) and await self.wda.locked(max_age=LOCK_READING_MAX_AGE):
            raise PhoneLocked("The iPhone is locked, so input would land on the lock screen. Unlock it with Face ID "
                              "or its passcode, then retry. screenshot and state still work while it is locked.")
        if action == "screen_geometry":
            width, height = await self.wda._screen_size()
            return {"width": width, "height": height}
        if action == "tap_element":
            return await self._tap_element(p)
        if action == "state" and p.pop("compact", False):
            return compact_state(await self.wda.dispatch("state", p))
        if action in {"a11y_tree", "phone_state"}:
            state = await self.wda.state()
            if action not in state:
                raise RuntimeError(f"WDA state did not include {action}")
            return state[action]
        if action == "touch_actions":
            if not p["actions"] or len(p["actions"]) > 4096:
                raise ValueError("Provide 1–4096 touch actions")
            return await self.wda.call("POST", "/mobilerun/actions?scale=1", p["actions"])
        if action == "capabilities":
            if self.connection_status and self.connection_status.get("status") != "ready":
                return {"device": self.device.udid, "transport": self.transport,
                        "implemented": ["capabilities", "reconnect", "version"] + (["shutdown"] if self.stop_requested else []),
                        "connection": dict(self.connection_status), "wdaStatus": None,
                        "keepAwake": self.keep_awake.status if self.keep_awake else {"active": False}}
            implemented = actions.base_implemented()
            if self.media is not None:
                implemented |= actions.requiring("media")
            unavailable = {"app_reset": "iOS backend has no app-data-reset service", "sms_send": "iOS backend is read-only"}
            if self.messages:
                implemented |= actions.requiring("messages")
            else:
                unavailable["sms"] = "Enable a Messages backup source"
            if self.allow_erase:
                implemented.add("reset")
            else:
                unavailable["reset"] = "Requires separate erase authorization"
            native_report = None
            if self.native:
                native_report = self.native.capability_report()
                for action in {"tap", "swipe", "screenshot"}:
                    # Without native input, tap and swipe go through WDA, which has them.
                    if self._native_routed(action) and action in native_report["unavailable"]:
                        implemented.discard(action)
                        unavailable[action] = native_report["unavailable"][action]
            if self.stop_requested is not None:
                implemented.add("shutdown")
            if self.reconnect_handler is not None:
                implemented.add("reconnect")
            conditional = {action: "Tunnel runner and Network Extension profile"
                           for action in ("proxy_connect", "proxy_disconnect", "proxy_stats")}
            conditional["audio"] = "ReplayKit broadcast consent"
            try:
                usb_present = await self.device.usb_present()
            except Exception:
                usb_present = False
            if not usb_present:
                for name in implemented & USB_ACTIONS:
                    conditional[name] = "Selected iPhone is not currently connected through USB"
                implemented -= USB_ACTIONS
            return {"backend": "hybrid" if self.native else "wda", "device": self.device.udid, "transport": self.transport, "coordinateUnits": "points",
                    "implemented": sorted(implemented),
                    "conditional": conditional, "usbPresent": bool(usb_present),
                    "locked": await self.wda.locked(),
                    "keepAwake": self.keep_awake.status if self.keep_awake else {"active": False},
                    "connection": self.connection_status or {"status": "ready"},
                    "unavailable": unavailable,
                    **({"native": native_report} if native_report is not None else {}),
                    "wdaStatus": await self.wda.call("GET", "/status")}
        if action == "screenshot" and "scale" in p:
            return await self._screenshot(p.pop("scale"), p)
        if self._native_routed(action):
            return await self.native.dispatch(action, p)
        if action in ("info", "packages", "time", "timezone_get"):
            return await getattr(self.device, action)()
        if action == "timezone_set":
            return await self.device.timezone_set(p["timeZone"])
        if action == "install":
            if "path" in p:
                return await self.device.install(p["path"])
            import tempfile
            from pathlib import Path
            urls = p["urls"]
            if not urls or len(urls) > 10 or not all(isinstance(url, str) for url in urls):
                raise ValueError("Provide path or 1–10 IPA urls")
            for url in urls:
                data = await self._download(url, 256 * 1024 * 1024)
                with tempfile.TemporaryDirectory(prefix="iphone-agent-install-") as temp:
                    path = Path(temp) / "app.ipa"
                    path.write_bytes(data)
                    await self.device.install(str(path))
            return {"installed": len(urls)}
        if action == "uninstall":
            return await self.device.uninstall(p["bundleId"])
        if action.startswith("files_"):
            path, bundle = p["path"], p.get("bundleId")
            if action == "files_fetch":
                data = await self._download(p["url"], 24 * 1024 * 1024)
                await self.device.files_write(path, data, bundle)
                return {"size": len(data)}
            if action == "files_push":
                from aiohttp import ClientSession, ClientTimeout
                self._check_url(p["url"])
                data = await self.device.files_read(path, bundle)
                async with ClientSession(timeout=ClientTimeout(total=60), trust_env=False) as client:
                    async with client.put(p["url"], data=data, allow_redirects=False) as response:
                        response.raise_for_status()
                        return {"size": len(data), "status": response.status}
            if action == "files_read":
                data = await self.device.files_read(path, bundle)
                return {"data": base64.b64encode(data).decode(), "encoding": "base64", "size": len(data)}
            if action == "files_write":
                data = base64.b64decode(p["data"], validate=True)
                return await self.device.files_write(path, data, bundle)
            if action in ("files_list", "files_delete"):
                return await getattr(self.device, action)(path, bundle)
        if actions.lane_of(action) == "media":
            if self.media is None:
                raise Unsupported("Screen streaming and recording are not attached to this controller")
            return await self.media.dispatch(action, p)
        if action.startswith("sms_"):
            if self.messages and action in {"sms_get", "sms_list", "sms_subscriptions", "sms_refresh", "sms_watch"}:
                return await self.messages.dispatch(action, p)
            raise Unsupported("Messages backup must be explicitly configured; iOS SMS sending is not provided")
        if action == "reset" and self.allow_erase:
            if p.get("confirmEraseUDID") != self.device.udid:
                raise ValueError("Device erase requires confirmEraseUDID matching the selected phone")
            return await self.device.erase()
        if action in ("reset", "app_reset"):
            raise Unsupported("Data reset requires a separately authorized erase or app reinstall")
        if action == "global_action" and p["name"] == "unlock":
            try:
                return await self.wda.dispatch(action, p)
            except WDAError:
                if await self.wda.locked():
                    raise PhoneLocked("The screen is awake, but the iPhone is still locked: only its owner can unlock it, "
                                      "with Face ID or its passcode.") from None
                return None  # Unlocked, which is what was asked; WDA stopped waiting just before Face ID finished.
        return await self.wda.dispatch(action, p)

    async def _tap_element(self, p):
        if "identifier" in p and "label" not in p and "ref" not in p:
            return await self.wda.click_element(p["identifier"], expected_value=p.get("expectedValue"),
                                                scroll_to_visible=p.get("scrollToVisible", True))
        if "expectedValue" in p or "scrollToVisible" in p:
            raise ValueError("expectedValue and scrollToVisible apply only to tap_element by identifier")
        state = compact_state(await self.wda.state())
        element = resolve_element(state["elements"], ref=p.get("ref"), label=p.get("label"),
                                  identifier=p.get("identifier") if "ref" not in p and "label" not in p else None,
                                  nth=p.get("nth"))
        if element.get("enabled") is False:
            raise ValueError(f"Element {element['ref']} ({element.get('label', element['role'])}) is disabled")
        x, y = element["tap"]
        await self.wda.tap(x, y)
        return {"tapped": element}

    async def _screenshot(self, scale, p):
        if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not scale >= SCREENSHOT_SCALE_MIN:
            raise ValueError(f"screenshot scale must be a number of at least {SCREENSHOT_SCALE_MIN:g}")
        encoded = await (self.native.dispatch("screenshot", p) if self.native else self.wda.dispatch("screenshot", p))
        if self._pixels_per_point is None:
            # The ratio is fixed for a device, unlike the width, which changes with rotation.
            import io
            from PIL import Image
            width, height = await self.wda._screen_size()
            with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as image:
                self._pixels_per_point = max(image.width, image.height) / max(width, height)
        if scale >= self._pixels_per_point:
            return encoded  # The screen has no more detail than its native pixels.
        return await asyncio.to_thread(scale_screenshot, encoded, self._pixels_per_point, scale)

    @staticmethod
    def _check_url(url):
        from urllib.parse import urlsplit
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Transfer URL must be HTTP(S) without embedded credentials")

    @classmethod
    async def _download(cls, url, limit):
        from aiohttp import ClientSession, ClientTimeout
        cls._check_url(url)
        async with ClientSession(timeout=ClientTimeout(total=90), trust_env=False) as client:
            async with client.get(url, allow_redirects=False) as response:
                response.raise_for_status()
                if response.status != 200:
                    raise ValueError("Download must return HTTP 200 without a redirect")
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ValueError("Download exceeds size limit")
                return bytes(data)

    async def close(self, *, close_audit=True, resource_timeout=None):
        errors = []
        cancelled = None
        for resource in (self.channels, self.media, self.keep_awake, self.native, self.messages, self.wda, self.device):
            if resource is None:
                continue
            try:
                async with asyncio.timeout(resource_timeout):
                    await resource.close()
                if resource is self.keep_awake:
                    self.audit.append("keep_awake", device=self.device.udid, operation="stop", status=resource.status)
            except asyncio.CancelledError as exc:
                cancelled = exc
            except BaseException as exc:
                errors.append(exc)
        try:
            if close_audit:
                self.audit.close()
        except Exception as exc:
            errors.append(exc)
        if cancelled:
            if errors:
                raise BaseExceptionGroup("Controller cleanup cancelled with errors", [cancelled, *errors])
            raise cancelled
        if errors:
            raise BaseExceptionGroup("Controller cleanup failed", errors)


class ReconnectGate:
    """Many calls at once, or one session replacement alone; a waiting replacement goes first."""

    def __init__(self):
        self._condition = asyncio.Condition()
        self._calls = 0
        self._replacing = False
        self._waiting = 0

    @asynccontextmanager
    async def call(self):
        async with self._condition:
            await self._condition.wait_for(lambda: not self._replacing and not self._waiting)
            self._calls += 1
        try:
            yield
        finally:
            async with self._condition:
                self._calls -= 1
                self._condition.notify_all()

    @asynccontextmanager
    async def replacement(self):
        async with self._condition:
            self._waiting += 1
            try:
                await self._condition.wait_for(lambda: not self._replacing and not self._calls)
            finally:
                self._waiting -= 1
                self._condition.notify_all()  # A cancelled wait must not hold back the calls behind it.
            self._replacing = True
        try:
            yield
        finally:
            async with self._condition:
                self._replacing = False
                self._condition.notify_all()


class ControllerHost:
    """Keep one audited host endpoint while replacing owned device sessions."""

    def __init__(self, controller, reconnect, close, recoverable):
        self.controller = controller
        self._reconnect_session, self._close_sessions, self._recoverable = reconnect, close, recoverable
        self._gate = ReconnectGate()
        self._recovery_task = None
        self._active_tasks = set()
        self._closing = False
        self._generation = 1
        self._attach(controller, [])

    def __getattr__(self, name):
        return getattr(self.controller, name)

    def _attach(self, controller, cleanup_errors):
        self.controller = controller
        controller.reconnect_handler = self._reconnect
        controller.connection_status = {"status": "ready", "generation": self._generation,
                                        "previousCleanupErrors": cleanup_errors}

    async def _reconnect(self):
        if self._closing or (self.stop_requested is not None and self.stop_requested.is_set()):
            raise ConnectionUnavailable("Controller is stopping")
        task = asyncio.current_task()
        self._recovery_task = task
        previous = self.controller
        try:
            controller, cleanup_errors = await self._reconnect_session()
            controller.stop_requested = previous.stop_requested
            self._generation += 1
            self._attach(controller, cleanup_errors)
            return dict(controller.connection_status)
        except BaseException as exc:
            previous.connection_status = {"status": "disconnected", "generation": self._generation,
                                          "errorType": type(exc).__name__}
            raise
        finally:
            if self._recovery_task is task:
                self._recovery_task = None

    async def _automatic_reconnect(self):
        try:
            await self.execute("reconnect", {"reason": "transport_failure"})
        except asyncio.CancelledError:
            return
        except BaseException as exc:
            status = self.controller.connection_status
            if status and status.get("status") == "recovering":  # Refused before it began.
                self.controller.connection_status = {**status, "status": "disconnected"}
            self.audit.append("connection_recovery", device=self.device.udid, status="error",
                              error_type=type(exc).__name__, error_sha256=digest(str(exc)))

    def _cancel_tasks(self):
        tasks = self._active_tasks | ({self._recovery_task} if self._recovery_task else set())
        for task in tasks:
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        return [task for task in tasks if task is not asyncio.current_task()]

    async def execute(self, action, params=None):
        if isinstance(action, str):
            action = RPC_ACTIONS.get(action, action)
        if action == "shutdown":
            target = self.controller
            result = await target.execute(action, params)
            self._closing = True
            self._cancel_tasks()
            return result
        if action == "sms_watch":
            # A long wait on the local Messages backup: it never holds back a reconnect, and two
            # reconnects at once would leave one new session that nothing closes.
            return await self.controller.execute(action, params)
        task = asyncio.current_task()
        self._active_tasks.add(task)
        try:
            if action == "reconnect":
                async with self._gate.replacement():
                    return await self.controller.execute(action, params)
            for attempt in range(2):
                recovery = self._recovery_task
                if recovery is not None and recovery is not task and not recovery.done():
                    # Calls behind a failed session wait for its replacement instead of timing out against it.
                    await asyncio.wait({recovery})
                status = self.controller.connection_status
                if action != "version" and status and status.get("status") == "disconnected":
                    async with self._gate.replacement():
                        # The last recovery failed; each call tries again instead of asking the caller to.
                        # A failure here is this call's error and starts no second recovery behind it.
                        if self.controller.connection_status.get("status") == "disconnected":
                            await self.controller.execute("reconnect", {"reason": "previous_recovery_failed"})
                async with self._gate.call():
                    controller = self.controller
                    try:
                        return await controller.execute(action, params)
                    except SessionStale:
                        if attempt:
                            raise
                        continue  # Never sent; run it on the replacement session.
                    except Exception as exc:
                        # Controller.execute has already committed the failed action's receipt.
                        # Recovery creates a new session; it never repeats that API action.
                        if (not self._closing and self._recoverable(exc)
                                and (self._recovery_task is None or self._recovery_task.done())):
                            if controller.connection_status:
                                # Calls queued on its lanes see this and wait for the new session.
                                controller.connection_status = {**controller.connection_status, "status": "recovering"}
                            self._recovery_task = asyncio.create_task(self._automatic_reconnect(),
                                                                      name="iphone-agent-reconnect")
                        raise
        finally:
            self._active_tasks.discard(task)

    async def close(self):
        self._closing = True
        tasks = self._cancel_tasks()
        await asyncio.gather(*tasks, return_exceptions=True)
        errors = []
        try:
            await self._close_sessions()
        except BaseException as exc:
            errors.append(exc)
        try:
            self.audit.close()
        except BaseException as exc:
            errors.append(exc)
        if errors:
            raise BaseExceptionGroup("Controller host cleanup failed", errors)
