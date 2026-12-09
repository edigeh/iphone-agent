"""What an agent sees: typed MCP tools, errors that say what to do, screenshots in tap coordinates."""

import asyncio
import base64
import io
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image

from iphone_agent import cli, core
from iphone_agent.core import ConnectionUnavailable, Controller, ControllerHost
from iphone_agent.wda import WDAClient, WDAError


class Recorder:
    def __init__(self):
        self.calls = []

    async def execute(self, action, params=None):
        self.calls.append((action, params))
        return "ok"


async def call(server, name, arguments):
    result = await server.call_tool(name, arguments)
    return result.is_error, result.content[0].text


async def test_tool_list_gives_every_parameter_a_type():
    tools = {tool.name: tool.input_schema for tool in await cli.create_mcp(Recorder()).list_tools()}
    assert set(tools) == {"iphone_capabilities", "iphone_state", "iphone_screenshot", "iphone_tap", "iphone_swipe",
                          "iphone_type", "iphone_press", "iphone_open", "iphone_action", "iphone_disconnect",
                          "iphone_tap_element", "iphone_actions"}
    assert tools["iphone_tap"]["required"] == ["x", "y"]
    assert tools["iphone_swipe"]["required"] == ["x1", "y1", "x2", "y2"]
    assert tools["iphone_press"]["properties"]["button"]["enum"] == [
        "home", "back", "app_switch", "lock", "unlock", "volumeup", "volumedown"]


@pytest.mark.parametrize("tool,arguments,expected", [
    ("iphone_tap", {"x": 10, "y": 20}, ("tap", {"x": 10, "y": 20})),
    ("iphone_tap", {"x": 10, "y": 20, "hold_ms": 800}, ("long_press", {"x": 10, "y": 20, "durationMs": 800})),
    ("iphone_swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4},
     ("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "durationMs": 300})),
    ("iphone_type", {"text": "olá", "clear": True}, ("type_text", {"text": "olá", "clear": True})),
    ("iphone_press", {"button": "home"}, ("global_action", {"name": "home"})),
    ("iphone_press", {"button": "volumeup"}, ("key", {"name": "volumeup"})),
    ("iphone_open", {"bundle_id": "com.apple.Preferences"}, ("launch_app", {"bundleId": "com.apple.Preferences"})),
    ("iphone_open", {"url": "https://example.com"}, ("deep_link", {"url": "https://example.com"})),
    ("iphone_open", {"url": "app://x", "bundle_id": "com.example"},
     ("deep_link", {"url": "app://x", "bundleId": "com.example"})),
    ("iphone_action", {"action": "stop_app", "params": {"bundleId": "com.example"}},
     ("stop_app", {"bundleId": "com.example"})),
])
async def test_typed_tool_runs_the_matching_controller_action(tool, arguments, expected):
    recorder = Recorder()
    failed, _ = await call(cli.create_mcp(recorder), tool, arguments)
    assert not failed and recorder.calls == [expected]


async def test_screenshot_tool_asks_for_point_scale_by_default_and_passes_a_requested_scale():
    class Screen(Recorder):
        async def execute(self, action, params=None):
            await super().execute(action, params)
            return base64.b64encode(b"png").decode()

    screen = Screen()
    server = cli.create_mcp(screen)
    await server.call_tool("iphone_screenshot", {})
    await server.call_tool("iphone_screenshot", {"scale": 3})
    assert screen.calls == [("screenshot", {"scale": 1.0}), ("screenshot", {"scale": 3.0})]


async def test_open_without_a_target_and_an_unknown_button_are_refused_before_the_phone_is_touched():
    recorder = Recorder()
    server = cli.create_mcp(recorder)
    with pytest.raises(ToolError, match="bundle_id, url or both"):
        await server.call_tool("iphone_open", {})
    with pytest.raises(ToolError, match="button"):
        await server.call_tool("iphone_press", {"button": "power"})
    assert recorder.calls == []


async def test_controller_error_reaches_the_agent_with_its_type_and_message():
    class Locked:
        async def execute(self, action, params=None):
            raise core.PhoneLocked("The iPhone is locked. Unlock it, then retry.")

    with pytest.raises(ToolError, match="PhoneLocked: The iPhone is locked. Unlock it, then retry."):
        await cli.create_mcp(Locked()).call_tool("iphone_tap", {"x": 1, "y": 2})


class Journal:
    def __init__(self):
        self.records = []

    def append(self, event, **fields):
        self.records.append((event, fields))

    def close(self):
        pass


class Device:
    udid = "PHONE"

    async def usb_present(self):
        return False

    async def close(self):
        pass


class OfflineWDA(WDAClient):
    """The real client's parameter handling, with the phone's answers supplied by the test."""

    def __init__(self, *, locked=False):
        super().__init__("http://127.0.0.1:1")
        self.requests = []
        self.is_locked = locked

    async def call(self, method, path, body=None, *, request_timeout=None):
        self.requests.append((method, path, body))
        if path == "/wda/locked":
            return self.is_locked
        if path == "/session":
            return {"sessionId": "S"}
        return None


def controller(wda=None):
    return Controller(Device(), wda or OfflineWDA(), Journal())


@pytest.mark.parametrize("action,params,missing,usage", [
    ("tap", {}, "'x'", "tap takes x and y in screen points"),
    ("tap", {"x": 1}, "'y'", "tap takes x and y in screen points"),
    ("swipe", {"x1": 1, "y1": 2}, "'x2'", "swipe takes x1, y1, x2, y2"),
    ("tap_element", {}, "'identifier'", "tap_element takes the accessibility identifier"),
    ("location_set", {"latitude": 1}, "'longitude'", "location_set takes latitude and longitude"),
])
async def test_missing_parameter_is_named_with_what_the_action_takes(action, params, missing, usage):
    subject = controller()
    with pytest.raises(ValueError, match=f"Missing parameter {missing}: {usage}"):
        await subject.execute(action, params)
    sent = [request for request in subject.wda.requests if request[1] != "/wda/locked"]
    assert sent == []


async def test_key_error_that_is_not_a_parameter_the_caller_left_out_is_reported_as_it_is():
    class Broken(OfflineWDA):
        async def dispatch(self, action, params):
            raise KeyError("x" if action == "tap" else 7)

    subject = controller(Broken())
    with pytest.raises(KeyError):
        await subject.execute("tap", {"x": 1, "y": 2})  # The caller did pass x.
    with pytest.raises(KeyError):
        await subject.execute("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4})  # Not a parameter name at all.


async def test_missing_parameter_is_journaled_as_a_failed_request():
    subject = controller()
    with pytest.raises(ValueError):
        await subject.execute("tap", {})
    events = [(event, fields.get("status")) for event, fields in subject.audit.records]
    assert events == [("request", None), ("result", "error")]


async def test_action_over_its_time_limit_says_which_action_and_what_to_try(monkeypatch):
    class Hung(OfflineWDA):
        async def call(self, method, path, body=None, *, request_timeout=None):
            if path.startswith("/mobilerun/state"):
                await asyncio.sleep(3600)
            return await super().call(method, path, body)

    monkeypatch.setattr(core, "ACTION_TIMEOUT", 0.05)
    with pytest.raises(TimeoutError, match=r"state did not finish within 0\.05 s.*Retry the call, or call reconnect"):
        await controller(Hung()).execute("state")


async def test_timeout_raised_by_the_phone_keeps_its_own_message():
    class Failing(OfflineWDA):
        async def call(self, method, path, body=None, *, request_timeout=None):
            if path.startswith("/mobilerun/state"):
                raise TimeoutError("link went quiet")
            return await super().call(method, path, body)

    with pytest.raises(TimeoutError, match="^link went quiet$"):
        await controller(Failing()).execute("state")


async def test_session_ended_by_another_wda_client_is_replaced_and_the_request_sent_once_more():
    from iphone_agent.wda import WDAError

    class OneSession(WDAClient):
        def __init__(self):
            super().__init__("http://127.0.0.1:1")
            self.created, self.sent, self.live = 0, [], None

        async def call(self, method, path, body=None, *, request_timeout=None):
            if path == "/session":
                self.created += 1
                self.live = f"S{self.created}"
                return {"sessionId": self.live}
            if not path.startswith(f"/session/{self.live}/"):
                raise WDAError(method, path, 404, "invalid session id", "Session was deleted")
            self.sent.append(path)
            return None

    wda = OneSession()
    await wda.device_event(0x07, 0x68, 0.02)
    wda.live = "taken-by-another-client"
    await wda.device_event(0x07, 0x68, 0.02)
    await wda.type_text("a")
    assert wda.created == 2
    assert wda.sent == ["/session/S1/wda/performIoHidEvent", "/session/S2/wda/performIoHidEvent", "/session/S2/wda/keys"]


async def test_replaced_session_is_logged_and_reported_once_even_when_two_requests_find_it_gone(caplog):
    from iphone_agent.wda import WDAError

    class OneSession(WDAClient):
        def __init__(self):
            super().__init__("http://127.0.0.1:1")
            self.created, self.live = 0, None

        async def call(self, method, path, body=None, *, request_timeout=None):
            if path == "/session":
                self.created += 1
                self.live = f"S{self.created}"
                return {"sessionId": self.live}
            await asyncio.sleep(0)
            if not path.startswith(f"/session/{self.live}/"):
                raise WDAError(method, path, 404, "invalid session id", "Session was deleted")
            return None

    wda = OneSession()
    reports = []
    wda.on_session_replaced = reports.append
    await wda.type_text("a")
    assert reports == [] and not caplog.records
    wda.live = "taken-by-another-client"
    await asyncio.gather(wda.type_text("b"), wda.type_text("c"))
    assert reports == ["S1"] and wda.created == 2
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1 and "S1" in warnings[0] and "another" in warnings[0]


async def test_other_wda_errors_on_a_session_request_are_not_retried():
    from iphone_agent.wda import WDAError

    class Stale(WDAClient):
        def __init__(self):
            super().__init__("http://127.0.0.1:1")
            self.attempts = 0

        async def call(self, method, path, body=None, *, request_timeout=None):
            if path == "/session":
                return {"sessionId": "S"}
            self.attempts += 1
            raise WDAError(method, path, 404, "stale element reference", "gone")

    wda = Stale()
    with pytest.raises(WDAError, match="stale element reference"):
        await wda.type_text("a")
    assert wda.attempts == 1


def png(width, height):
    output = io.BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


def size(encoded):
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
        return image.size, image.format


class Screen(OfflineWDA):
    def __init__(self, pixels, points):
        super().__init__()
        self.pixels, self.points, self.geometry_reads = pixels, points, 0

    async def screenshot(self):
        return png(*self.pixels)

    async def _screen_size(self):
        self.geometry_reads += 1
        return self.points


async def test_scaled_screenshot_has_one_pixel_per_point_so_image_positions_are_tap_positions():
    subject = controller(Screen((1179, 2556), (393.0, 852.0)))
    assert size(await subject.execute("screenshot", {"scale": 1})) == ((393, 852), "PNG")
    assert size(await subject.execute("screenshot", {"scale": 2})) == ((786, 1704), "PNG")


async def test_scale_at_or_above_the_screen_ratio_returns_the_native_image_untouched():
    subject = controller(Screen((1179, 2556), (393.0, 852.0)))
    assert await subject.execute("screenshot", {"scale": 3}) == png(1179, 2556)
    assert await subject.execute("screenshot", {"scale": 5}) == png(1179, 2556)
    # A screen whose ratio is not a whole number (1080 / 375 = 2.88) still accepts 3.
    mini = controller(Screen((1080, 2340), (375.0, 812.0)))
    assert await mini.execute("screenshot", {"scale": 3}) == png(1080, 2340)
    assert size(await mini.execute("screenshot", {"scale": 1})) == ((375, 812), "PNG")


async def test_screenshot_without_scale_is_returned_exactly_as_the_phone_sent_it():
    wda = Screen((1179, 2556), (393.0, 852.0))
    assert await controller(wda).execute("screenshot") == png(1179, 2556)
    assert wda.geometry_reads == 0


async def test_rotated_screen_scales_with_the_same_ratio_without_reading_geometry_again():
    wda = Screen((1179, 2556), (393.0, 852.0))
    subject = controller(wda)
    await subject.execute("screenshot", {"scale": 1})
    wda.pixels = (2556, 1179)
    assert size(await subject.execute("screenshot", {"scale": 1})) == ((852, 393), "PNG")
    assert wda.geometry_reads == 1


@pytest.mark.parametrize("scale", [0.1, 0, -1, True, "2"])
async def test_screenshot_scale_that_is_not_a_usable_number_is_refused(scale):
    with pytest.raises(ValueError, match="at least 0.25"):
        await controller(Screen((1179, 2556), (393.0, 852.0))).execute("screenshot", {"scale": scale})


async def test_call_after_a_failed_recovery_reconnects_first_instead_of_asking_the_caller_to():
    first, second = controller(), controller()
    reconnects = []

    async def reconnect():
        reconnects.append("reconnect")
        return second, []

    async def close():
        pass

    host = ControllerHost(first, reconnect, close, lambda error: False)
    first.connection_status = {"status": "disconnected", "generation": 1, "errorType": "WDATransportError"}
    await host.execute("tap", {"x": 5, "y": 6})
    assert reconnects == ["reconnect"] and host.controller is second
    assert [request[1] for request in second.wda.requests] == ["/wda/locked", "/mobilerun/actions?scale=1"]
    assert [request for request in first.wda.requests if request[1] != "/wda/locked"] == []


async def test_reconnect_that_fails_again_is_that_call_s_error_and_the_action_does_not_run():
    first = controller()

    async def reconnect():
        raise ConnectionUnavailable("still away")

    async def close():
        pass

    host = ControllerHost(first, reconnect, close, lambda error: False)
    first.connection_status = {"status": "disconnected", "generation": 1}
    with pytest.raises(ConnectionUnavailable, match="still away"):
        await host.execute("tap", {"x": 5, "y": 6})
    assert first.wda.requests == []


async def test_failed_reconnect_before_an_action_starts_no_second_recovery_behind_it():
    first = controller()
    attempts = []

    async def reconnect():
        attempts.append("reconnect")
        raise ConnectionError("link still down")

    async def close():
        pass

    host = ControllerHost(first, reconnect, close, lambda error: True)  # Everything counts as recoverable.
    first.connection_status = {"status": "disconnected", "generation": 1}
    with pytest.raises(ConnectionError, match="link still down"):
        await host.execute("tap", {"x": 5, "y": 6})
    await asyncio.sleep(0.05)
    assert attempts == ["reconnect"] and host._recovery_task is None


async def test_sms_watch_never_reconnects_by_itself_because_it_runs_outside_the_host_lock():
    first = controller()
    attempts = []

    async def reconnect():
        attempts.append("reconnect")
        return controller(), []

    async def close():
        pass

    host = ControllerHost(first, reconnect, close, lambda error: False)
    first.connection_status = {"status": "disconnected", "generation": 1}
    with pytest.raises(ConnectionUnavailable, match="call reconnect"):
        await host.execute("sms_watch", {})
    assert attempts == [] and host.controller is first


async def test_input_reuses_a_fresh_unlocked_reading_and_always_asks_again_after_a_locked_one():
    wda = OfflineWDA()
    subject = controller(wda)

    def lock_reads():
        return sum(1 for request in wda.requests if request[1] == "/wda/locked")

    await subject.execute("tap", {"x": 1, "y": 2})
    await subject.execute("tap", {"x": 1, "y": 2})
    assert lock_reads() == 1  # The second tap trusted the reading taken for the first.

    wda._unlocked_at -= core.LOCK_READING_MAX_AGE + 1  # The reading is now too old.
    await subject.execute("tap", {"x": 1, "y": 2})
    assert lock_reads() == 2

    wda.is_locked = True
    wda._unlocked_at = None
    for _ in range(2):
        with pytest.raises(core.PhoneLocked, match="Unlock it"):
            await subject.execute("tap", {"x": 1, "y": 2})
    assert lock_reads() == 4  # A locked reading is never reused, so an unlock is seen on the next call.
    wda.is_locked = False
    await subject.execute("tap", {"x": 1, "y": 2})
    taps = [request for request in wda.requests if request[1].startswith("/mobilerun/actions")]
    assert len(taps) == 4


@pytest.mark.parametrize("text,value", [("0", 0.0), ("90", 90.0), ("1800.5", 1800.5)])
def test_idle_timeout_argument_accepts_zero_and_positive_seconds(text, value):
    assert cli._idle_seconds(text) == value


@pytest.mark.parametrize("text", ["-1", "inf", "nan", "soon", ""])
def test_idle_timeout_argument_refuses_values_that_would_break_every_connect(text):
    with pytest.raises(cli.argparse.ArgumentTypeError, match="0 or more"):
        cli._idle_seconds(text)


def test_usage_text_exists_for_every_input_action():
    assert core.INPUT_ACTIONS - {"clear_text"} <= set(core.USAGE)
    json.dumps(core.USAGE)


class LockablePhone(OfflineWDA):
    """A phone whose side-button press locks it after ``reads_until_locked`` further lock readings."""

    def __init__(self, *, locked=False, reads_until_locked=1, unlock_works=False):
        super().__init__(locked=locked)
        self.reads_until_locked, self.unlock_works, self._pending = reads_until_locked, unlock_works, None

    async def call(self, method, path, body=None, *, request_timeout=None):
        if path == "/wda/locked" and self._pending is not None:
            self._pending -= 1
            if self._pending <= 0:
                self.is_locked, self._pending = True, None
        if path.endswith("/wda/performIoHidEvent") and self.reads_until_locked is not None:
            self._pending = self.reads_until_locked
        if path == "/wda/unlock":
            self.requests.append((method, path, body))
            if not self.unlock_works:
                raise WDAError(method, path, 500, "unknown error", "Timed out while waiting until the screen gets unlocked")
            self.is_locked = False
            return None
        return await super().call(method, path, body, request_timeout=request_timeout)

    def events(self):
        return [request[2] for request in self.requests if request[1].endswith("/wda/performIoHidEvent")]


async def test_lock_presses_the_side_button_briefly_and_returns_once_the_phone_is_locked(monkeypatch):
    import iphone_agent.wda as wda_module
    monkeypatch.setattr(wda_module, "LOCK_POLL_INTERVAL", 0.01)
    wda = LockablePhone(reads_until_locked=3)
    subject = controller(wda)
    await subject.execute("tap", {"x": 1, "y": 2})  # Leaves a fresh unlocked reading behind.
    await subject.execute("global_action", {"name": "lock"})
    # iOS 27 ignores the half-second press of WDA's own lock route; a short press locks.
    assert wda.events() == [{"page": 0x0C, "usage": 0x30, "duration": 0.05}]
    assert not any(request[1] == "/wda/lock" for request in wda.requests)
    assert wda.is_locked
    with pytest.raises(core.PhoneLocked):  # The reading taken before the lock is not trusted after it.
        await subject.execute("tap", {"x": 1, "y": 2})


async def test_lock_on_a_locked_phone_presses_nothing_because_the_press_would_wake_it():
    wda = LockablePhone(locked=True)
    await controller(wda).execute("global_action", {"name": "lock"})
    assert wda.events() == []


async def test_lock_that_does_not_take_effect_is_an_error_and_input_reads_the_lock_again(monkeypatch):
    import iphone_agent.wda as wda_module
    monkeypatch.setattr(wda_module, "LOCK_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(wda_module, "LOCK_WAIT", 0.2)
    wda = LockablePhone(reads_until_locked=None)
    subject = controller(wda)
    with pytest.raises(WDAError, match="did not lock within 0.2 s"):
        await subject.execute("global_action", {"name": "lock"})
    assert wda._unlocked_at is None


async def test_unlock_that_leaves_the_phone_locked_says_only_the_owner_can_unlock_it():
    wda = LockablePhone(locked=True)
    with pytest.raises(core.PhoneLocked, match="screen is awake.*only its owner can unlock it"):
        await controller(wda).execute("global_action", {"name": "unlock"})


async def test_unlock_that_works_returns_normally():
    wda = LockablePhone(locked=True, unlock_works=True)
    await controller(wda).execute("global_action", {"name": "unlock"})
    assert not wda.is_locked


async def test_unlock_whose_route_times_out_just_before_face_id_succeeds_is_not_an_error():
    """Seen on iOS 27.2: WDA gave up waiting, and the phone read unlocked a second later."""
    class FaceIdArrivesLate(LockablePhone):
        async def call(self, method, path, body=None, *, request_timeout=None):
            if path == "/wda/unlock":
                try:
                    return await super().call(method, path, body, request_timeout=request_timeout)
                finally:
                    self.is_locked = False
            return await super().call(method, path, body, request_timeout=request_timeout)

    wda = FaceIdArrivesLate(locked=True)
    assert await controller(wda).execute("global_action", {"name": "unlock"}) is None



async def test_lock_reading_answered_after_a_lock_request_does_not_bring_back_the_unlocked_reading():
    """Keep-awake reads the lock every 10 seconds; one of its reads can be in flight during a lock."""
    wda = LockablePhone(reads_until_locked=1)
    release, asked = asyncio.Event(), asyncio.Event()
    real_call = wda.call

    async def slow_first_read(method, path, body=None, *, request_timeout=None):
        if path == "/wda/locked" and not asked.is_set():
            asked.set()
            await release.wait()
            return False  # The phone's answer from before the lock.
        return await real_call(method, path, body, request_timeout=request_timeout)

    wda.call = slow_first_read
    in_flight = asyncio.create_task(wda.locked())
    await asked.wait()
    await wda.lock()
    release.set()
    assert await in_flight is False
    assert wda._unlocked_at is None
    with pytest.raises(core.PhoneLocked):
        await controller(wda).execute("tap", {"x": 1, "y": 2})


@pytest.mark.parametrize("params", [{"name": "home"}, {"name": "back"}, {"name": "app_switch"},
                                    {"action": 1}, {"action": 2}, {"action": 3}])
async def test_system_gestures_are_refused_on_a_locked_phone_like_other_input(params):
    wda = LockablePhone(locked=True)
    with pytest.raises(core.PhoneLocked, match="Unlock it"):
        await controller(wda).execute("global_action", params)
    assert [request[1] for request in wda.requests] == ["/wda/locked"]


async def test_lock_and_unlock_are_not_refused_on_a_locked_phone():
    wda = LockablePhone(locked=True, unlock_works=True)
    subject = controller(wda)
    await subject.execute("global_action", {"name": "lock"})
    await subject.execute("global_action", {"name": "unlock"})
    assert not wda.is_locked


# One validated action contract.

from types import SimpleNamespace

from iphone_agent import actions, axtree


@pytest.mark.parametrize("action,params,message", [
    ("launch_app", {}, "Missing parameter 'bundleId': launch_app takes bundleId"),
    ("stop_app", {}, "Missing parameter 'bundleId': stop_app takes bundleId"),
    ("deep_link", {}, "Missing parameter 'url': deep_link takes url"),
    ("key", {}, "Missing parameter 'name': key takes name"),
    ("clipboard_set", {}, "Missing parameter 'text': clipboard_set takes text"),
    ("timezone_set", {}, "Missing parameter 'timeZone': timezone_set takes timeZone"),
    ("type_text", {}, "Missing parameter 'text': type_text takes text"),
    ("launch_app", {"bundleId": None}, "Missing parameter 'bundleId'"),
    ("tap", {"x": "abc", "y": 1}, "tap x must be a finite number, not str"),
    ("tap", {"x": float("nan"), "y": 1}, "tap x must be a finite number"),
    ("screenshot", {"scale": "big"}, "screenshot scale must be a finite number of at least 0.25"),
    ("tap", {"x": 1, "y": 2, "z": 3}, "tap does not take 'z'; it accepts x, y"),
    ("global_action", {"name": "power"}, "global_action name must be one of home, back"),
    ("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "durationMs": 0}, "durationMs must be an integer from 1 to 60000"),
])
async def test_malformed_calls_fail_before_the_phone_with_an_actionable_message(action, params, message):
    subject = controller()
    with pytest.raises(ValueError, match=message) as caught:
        await subject.execute(action, params)
    assert "base64_text" not in str(caught.value)
    assert subject.wda.requests == []  # Not even the lock was read.
    assert [event for event, _ in subject.audit.records] == ["request", "result"]


async def test_unknown_action_names_the_closest_actions():
    subject = controller()
    with pytest.raises(actions.UnknownAction, match=r"Unknown action 'tap_elemnt'.*did you mean tap_element"):
        await subject.execute("tap_elemnt", {})
    assert subject.wda.requests == []


@pytest.mark.parametrize("params,sent", [
    ({"bundle_id": "com.example"}, {"bundleId": "com.example"}),
    ({"package": "com.example"}, {"bundleId": "com.example"}),
])
async def test_aliases_reach_the_backend_under_their_canonical_name(params, sent):
    class Recording(OfflineWDA):
        async def dispatch(self, action, p):
            self.dispatched = (action, p)

    wda = Recording()
    await controller(wda).execute("launch_app", params)
    assert wda.dispatched == ("launch_app", sent)


def test_validation_normalizes_reference_spellings_and_is_idempotent():
    cases = [
        ("swipe", {"startX": 1, "startY": 2, "endX": 3, "endY": 4, "duration": 0.4},
         {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "durationMs": 400}),
        ("long_press", {"x": 1, "y": 2, "duration_ms": 900}, {"x": 1, "y": 2, "durationMs": 900}),
        ("deep_link", {"deepLink": "a://b", "package": "com.x"}, {"url": "a://b", "bundleId": "com.x"}),
        ("timezone_set", {"timezone": "Europe/Lisbon"}, {"timeZone": "Europe/Lisbon"}),
        ("global_action", {"action": "unlock"}, {"name": "unlock"}),
        ("key", {"key": "volumeup"}, {"name": "volumeup"}),
        ("type_text", {"base64_text": base64.b64encode("olá".encode()).decode()}, {"text": "olá"}),
    ]
    for action, given, expected in cases:
        normalized = actions.validate_params(action, given)
        assert normalized == expected, action
        assert actions.validate_params(action, normalized) == expected, action


def test_every_surface_is_generated_from_the_one_table():
    from iphone_agent import server
    for route in ("long_press", "tap_element", "touch_actions", "screen_geometry", "app/deep-link", "app/deepLink"):
        assert route in server.ROUTES
    assert server.ROUTES["app/deepLink"] == server.ROUTES["app/deep-link"] == "deep_link"
    assert core.RPC_ACTIONS is actions.RPC_ACTIONS and core.USAGE is actions.USAGE
    assert set(actions.RPC_ACTIONS.values()) <= set(actions.ACTIONS)
    assert set(server.ROUTES.values()) <= set(actions.ACTIONS)
    assert "native_geometry" not in actions.ACTIONS


def test_catalog_describes_actions_without_a_phone_and_hides_plumbing():
    catalog = {entry["name"]: entry for entry in actions.action_catalog()}
    json.dumps(catalog)
    assert {"tap", "tap_element", "long_press", "touch_actions", "screen_geometry", "deep_link"} <= set(catalog)
    assert not any(name.startswith("webrtc_") for name in catalog)
    assert "files_fetch" not in catalog and "native_geometry" not in catalog
    assert catalog["tap"]["required"] == ["x", "y"] and catalog["tap"]["refusedWhileLocked"]
    assert catalog["launch_app"]["params"]["bundleId"]["aliases"] == ["bundle_id", "package", "packageName"]
    assert catalog["global_action"]["allowedWhileLocked"] == ["lock", "unlock"]


def test_suggestions_follow_routes_rpc_names_and_typos():
    assert actions.suggest_actions("portal.Tap") == ["tap"]
    assert actions.suggest_actions("app/deep-link") == ["deep_link"]
    assert "launch_app" in actions.suggest_actions("lauch_app")
    assert actions.suggest_actions("") == []


@pytest.mark.parametrize("params", [{"action": "unlock"}, {"name": "unlock"}])
async def test_unlock_is_never_refused_as_input_whichever_key_names_it(params):
    wda = LockablePhone(locked=True, unlock_works=True)
    await controller(wda).execute("global_action", params)
    assert not wda.is_locked and ("POST", "/wda/unlock", {}) in [(m, p, b or {}) for m, p, b in wda.requests]


def native_backend(input_available):
    calls = []

    async def dispatch(action, params):
        calls.append(action)
        return "native"

    return SimpleNamespace(input=SimpleNamespace(available=input_available), dispatch=dispatch, calls=calls,
                           capability_report=lambda: {"unavailable": {} if input_available else {
                               "tap": "Requires an owned media lease", "swipe": "Requires an owned media lease"}},
                           close=lambda: None)


async def test_tap_and_swipe_go_through_wda_when_native_input_has_no_media_lease():
    wda = OfflineWDA()
    subject = controller(wda)
    subject.native = native_backend(False)
    await subject.execute("tap", {"x": 1, "y": 2})
    await subject.execute("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4})
    assert subject.native.calls == []
    assert sum(path == "/mobilerun/actions?scale=1" for _, path, _ in wda.requests) == 2
    capabilities = await subject.execute("capabilities")
    assert {"tap", "swipe"} <= set(capabilities["implemented"])
    assert "tap" not in capabilities["unavailable"]


async def test_tap_uses_native_input_when_its_lease_is_available():
    subject = controller()
    subject.native = native_backend(True)
    assert await subject.execute("tap", {"x": 1, "y": 2}) == "native"
    assert subject.native.calls == ["tap"]


async def test_device_services_do_not_wait_behind_a_slow_gesture():
    class SlowWDA(OfflineWDA):
        def __init__(self):
            super().__init__()
            self.release = asyncio.Event()

        async def dispatch(self, action, params):
            await self.release.wait()

    class Services(Device):
        async def packages(self):
            return ["com.example"]

    wda = SlowWDA()
    subject = Controller(Services(), wda, Journal())
    gesture = asyncio.create_task(subject.execute("tap", {"x": 1, "y": 2}))
    await asyncio.sleep(0.01)
    assert await asyncio.wait_for(subject.execute("packages"), 1) == ["com.example"]
    second = asyncio.create_task(subject.execute("tap", {"x": 3, "y": 4}))
    await asyncio.sleep(0.01)
    assert not second.done()  # Gestures still run one at a time.
    wda.release.set()
    await gesture
    await second


async def test_calls_queued_behind_a_failed_session_run_on_the_replacement_instead():
    class Dying(OfflineWDA):
        def __init__(self):
            super().__init__()
            self.entered, self.fail = asyncio.Event(), asyncio.Event()

        async def dispatch(self, action, params):
            self.requests.append(("DISPATCH", action, params))
            self.entered.set()
            await self.fail.wait()
            raise ConnectionError("link lost")

    first_wda = Dying()
    first, second = controller(first_wda), controller()

    async def reconnect():
        return second, []

    async def close():
        pass

    host = ControllerHost(first, reconnect, close, lambda error: isinstance(error, ConnectionError))
    failing = asyncio.create_task(host.execute("tap", {"x": 1, "y": 2}))
    await first_wda.entered.wait()
    queued = asyncio.create_task(host.execute("tap", {"x": 3, "y": 4}))
    await asyncio.sleep(0.01)
    first_wda.fail.set()
    with pytest.raises(ConnectionError):
        await failing
    await asyncio.wait_for(queued, 2)
    assert host.controller is second
    assert [r for r in first_wda.requests if r[0] == "DISPATCH"] == [("DISPATCH", "tap", {"x": 1, "y": 2})]
    assert any(path == "/mobilerun/actions?scale=1" for _, path, _ in second.wda.requests)


def compact_fixture():
    def node(kind, bounds, **fields):
        left, top, right, bottom = bounds
        return {"className": kind, "boundsInScreen": {"left": left, "top": top, "right": right, "bottom": bottom},
                "children": fields.pop("children", []), **fields}

    return {"truncated": False, "phone_state": {"packageName": "com.example", "keyboardVisible": False},
            "a11y_tree": node("XCUIElementTypeApplication", (0, 0, 393, 852), packageName="com.example", children=[
                node("XCUIElementTypeOther", (0, 0, 393, 852), children=[  # An empty container.
                    node("XCUIElementTypeButton", (10, 100, 110, 140), contentDescription="Continue", resourceId="next"),
                    node("XCUIElementTypeStaticText", (10, 200, 300, 220), text="Welcome"),
                    node("XCUIElementTypeSecureTextField", (10, 300, 300, 340), contentDescription="Password",
                         value="hunter2", text="hunter2"),
                    node("XCUIElementTypeButton", (10, 400, 110, 440), contentDescription="Continue"),
                    node("XCUIElementTypeButton", (10, 900, 110, 940), contentDescription="Offscreen"),
                ])])}


def test_compact_state_keeps_labelled_or_actionable_nodes_with_refs_and_tap_points():
    compact = axtree.compact_state(compact_fixture())
    assert compact["app"] == "com.example" and compact["truncated"] is False
    assert compact["screen"] == {"width": 393, "height": 852}
    elements = compact["elements"]
    assert [element["ref"] for element in elements] == ["e1", "e2", "e3", "e4"]
    assert elements[0] == {"ref": "e1", "role": "Button", "label": "Continue", "identifier": "next",
                           "bounds": [10, 100, 110, 140], "tap": [60, 120]}
    assert elements[1]["label"] == "Welcome"
    assert elements[2]["label"] == "Password" and elements[2]["value"] == "••••"
    assert "hunter2" not in json.dumps(compact)


def test_resolve_element_finds_one_match_or_lists_the_candidates():
    elements = axtree.compact_state(compact_fixture())["elements"]
    assert axtree.resolve_element(elements, ref="e2")["label"] == "Welcome"
    assert axtree.resolve_element(elements, identifier="next")["tap"] == [60, 120]
    assert axtree.resolve_element(elements, label="continue", nth=1)["ref"] == "e4"
    with pytest.raises(ValueError, match=r"2 elements have label 'Continue': \[0\] e1 .*\[1\] e4"):
        axtree.resolve_element(elements, label="Continue")
    with pytest.raises(ValueError, match="No element on screen has label 'Cont'. Similar: e1"):
        axtree.resolve_element(elements, label="Cont")


async def test_tap_element_by_label_taps_the_centre_of_the_resolved_element():
    class Screen(OfflineWDA):
        async def state(self):
            return compact_fixture()

    wda = Screen()
    result = await controller(wda).execute("tap_element", {"label": "Welcome"})
    assert result["tapped"]["ref"] == "e2"
    taps = [body for _, path, body in wda.requests if path == "/mobilerun/actions?scale=1"]
    assert taps[0][0] == {"type": "pointerDown", "x": 155, "y": 210}


async def test_state_compact_returns_the_short_view():
    class Screen(OfflineWDA):
        async def state(self):
            return compact_fixture()

    compact = await controller(Screen()).execute("state", {"compact": True})
    assert compact["elements"][0]["ref"] == "e1"


async def test_mcp_tap_element_forwards_explicit_nth_zero():
    class DuplicateScreen(OfflineWDA):
        async def state(self):
            return compact_fixture()

    mcp = cli.create_mcp(controller(DuplicateScreen()))
    is_error, text = await call(mcp, "iphone_tap_element", {"label": "Continue", "nth": 0})
    assert not is_error
    assert json.loads(text)["result"]["tapped"]["ref"] == "e1"


async def test_mcp_observe_error_does_not_mask_successful_action():
    class FailObserve:
        async def execute(self, action, params=None):
            if action == "tap":
                return None
            raise RuntimeError("screen read timed out")

    mcp = cli.create_mcp(FailObserve())
    is_error, text = await call(mcp, "iphone_tap", {"x": 10, "y": 20, "observe": "summary"})
    assert not is_error
    payload = json.loads(text)
    assert payload["result"] is None
    assert "screen read timed out" in payload["observeError"]


async def test_network_binding_validate_requeries_after_concurrent_invalidate(monkeypatch):
    from iphone_agent.network import NetworkBinding

    binding = NetworkBinding("00008140-TEST", "http://[fd00::1]:8100")
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fake_fresh():
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        binding._validated_at = asyncio.get_running_loop().time()
        return {}

    monkeypatch.setattr(binding, "_fresh_details", fake_fresh)
    task = asyncio.create_task(binding.validate(max_age=5.0))
    await started.wait()
    binding.invalidate()
    release.set()
    await task
    assert calls == 2
