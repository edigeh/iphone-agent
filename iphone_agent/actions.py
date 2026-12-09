"""The controller's action contract, declared once.

MCP, HTTP REST, JSON-RPC and WebSocket callers all reach ``Controller.execute``. Each action's
parameters, aliases, types, lane, routes and RPC names live in ``ACTIONS`` below; ``USAGE``,
``RPC_ACTIONS``, ``ROUTES`` and the capability list are derived from it so the surfaces cannot drift.
"""

from __future__ import annotations

import base64
import binascii
import difflib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Callable


class UnknownAction(ValueError):
    """The caller named an action the controller does not have."""


@dataclass(frozen=True)
class Param:
    name: str
    kind: str = "any"  # number, integer, string, boolean, array, object, name (string or integer), any
    required: bool = False
    aliases: tuple[str, ...] = ()
    description: str = ""
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[Any, ...] | None = None
    nullable: bool = False  # None means "not given" instead of a type error.


@dataclass(frozen=True)
class Action:
    name: str
    description: str
    params: tuple[Param, ...] = ()
    one_of: tuple[tuple[str, ...], ...] = ()  # At least one name of each group is required.
    lane: str = "ui"  # ui (WDA input and reads), device (USB services), media, control (no lane lock)
    input: bool = False  # Refused while the phone is locked.
    lock_exempt: frozenset = frozenset()  # Values of ``name`` that are not input (global_action lock/unlock).
    routes: tuple[str, ...] = ()  # HTTP paths besides the canonical name.
    get: bool = False  # Also answers GET with query parameters.
    rpc: tuple[str, ...] = ()
    passthrough: bool = False  # Hands unknown keys to its backend, which checks them.
    internal: bool = False  # Plumbing for other clients; not offered to agents.
    usb: bool = False  # Needs the USB device services.
    requires: str | None = None  # media, messages, erase, proxy, stop, reconnect, never
    usage: str = ""
    normalize: Callable[[dict], dict] | None = field(default=None, compare=False)


def _bundle(required=False):
    return Param("bundleId", "string", required, ("bundle_id", "package", "packageName"), "App bundle identifier")


def _duration(default_ms):
    return Param("durationMs", "integer", False, ("duration_ms",),
                 f"Gesture duration in milliseconds (default {default_ms}); duration is the same in seconds",
                 minimum=1, maximum=60000)


def _seconds_duration(p):
    """``duration`` is seconds, as in the Mobilerun reference API; it becomes durationMs."""
    if "duration" in p:
        seconds = p.pop("duration")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
            raise ValueError("duration must be a finite number of seconds")
        p.setdefault("durationMs", round(seconds * 1000))
    return p


def _swipe(p):
    for reference, canonical in (("startX", "x1"), ("startY", "y1"), ("endX", "x2"), ("endY", "y2")):
        if reference in p:
            p.setdefault(canonical, p.pop(reference))
    return _seconds_duration(p)


def _type_text(p):
    if "base64_text" in p:
        encoded = p.pop("base64_text")
        if "text" not in p:
            if not isinstance(encoded, str):
                raise ValueError("type_text base64_text must be a base64 string")
            try:
                p["text"] = base64.b64decode(encoded, validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError) as exc:
                raise ValueError("type_text base64_text must be base64 of UTF-8 text") from exc
    return p


def _clipboard_set(p):
    if "text_base64" in p:
        encoded = p["text_base64"]
        if not isinstance(encoded, str):
            raise ValueError("clipboard_set text_base64 must be a base64 string")
        try:
            base64.b64decode(encoded, validate=True)
        except binascii.Error as exc:
            raise ValueError("clipboard_set text_base64 must be valid base64") from exc
    return p


def _deep_link(p):
    if "action" in p:
        raise ValueError("deep_link takes url and an optional bundleId; iOS has no Android intent actions")
    return p


_XY = (Param("x", "number", True, (), "Screen points from the left"),
       Param("y", "number", True, (), "Screen points from the top"))
_FILE = (Param("path", "string", True, (), "Path on the phone"), _bundle())
_SECONDS_NOTE = "duration in seconds is also accepted"

ACTIONS: dict[str, Action] = {a.name: a for a in (
    # Input: refused on a locked phone.
    Action("tap", "Tap a screen point.", _XY, input=True, rpc=("portal.Tap",),
           usage="tap takes x and y in screen points"),
    Action("long_press", "Press and hold a screen point.", _XY + (_duration(1000),), input=True,
           routes=("long-press",), rpc=("portal.LongPress",), normalize=_seconds_duration,
           usage=f"long_press takes x and y in screen points and an optional durationMs ({_SECONDS_NOTE})"),
    Action("swipe", "Drag from one screen point to another.",
           (Param("x1", "number", True, ("startX",)), Param("y1", "number", True, ("startY",)),
            Param("x2", "number", True, ("endX",)), Param("y2", "number", True, ("endY",)), _duration(300)),
           input=True, rpc=("portal.Swipe",), normalize=_swipe,
           usage=f"swipe takes x1, y1, x2, y2 in screen points and an optional durationMs ({_SECONDS_NOTE})"),
    Action("touch_actions", "Run a W3C-style pointer sequence.",
           (Param("actions", "array", True, (), "pointerDown, pointerMove, pause and pointerUp items"),),
           input=True, routes=("touch-actions",), rpc=("portal.TouchActions",),
           usage="touch_actions takes actions, a list of pointerDown, pointerMove, pause and pointerUp items"),
    Action("tap_element", "Tap one element found by accessibility identifier, label or compact-state ref.",
           (Param("identifier", "string", False, ("id", "accessibilityId"), "Exact accessibility identifier"),
            Param("label", "string", False, ("text",), "Exact visible label, from state compact"),
            Param("ref", "string", False, (), "Element ref such as e3, from state compact"),
            Param("nth", "integer", False, (), "Which match to use when several share the label", minimum=0),
            Param("expectedValue", "any", False, ("expected_value",)),
            Param("scrollToVisible", "boolean", False, ("scroll_to_visible",))),
           one_of=(("identifier", "label", "ref"),), input=True, routes=("tap-element",), rpc=("portal.TapElement",),
           usage="tap_element takes the accessibility identifier of one element, or its label or ref from state compact"),
    Action("type_text", "Type text into the focused field.",
           (Param("text", "string", False, (), "Text to type; a trailing newline presses return"),
            Param("base64_text", "string", False, ("text_base64",), "UTF-8 text in base64"),
            Param("clear", "boolean", False, (), "Empty the focused field first")),
           one_of=(("text", "base64_text"),), input=True, routes=("keyboard/input", "input"),
           rpc=("portal.KeyboardInput", "keyboard.Input"), normalize=_type_text,
           usage="type_text takes text and an optional clear boolean"),
    Action("clear_text", "Empty the focused or named text field.",
           (Param("elementId", "string", False, ("element_id",)),), input=True,
           routes=("keyboard/clear", "clear"), rpc=("portal.KeyboardClear", "keyboard.Clear"),
           usage="clear_text takes an optional elementId; without one it clears the focused field"),
    Action("key", "Press a button or an Android-style key code.",
           (Param("name", "name", False, ("key",), "home, volumeup or volumedown"),
            Param("key_code", "integer", False, ("keyCode",), "Android KeyEvent code"),
            Param("metaState", "integer", False, ("meta_state",), minimum=0, maximum=0xFFFFFFFF)),
           one_of=(("name", "key_code"),), input=True, routes=("keyboard/key",),
           rpc=("portal.KeyboardKey", "keyboard.Key"),
           usage="key takes name (home, volumeup, volumedown) or an Android-style key_code"),
    Action("global_action", "System gesture: home, back, app_switch, lock or unlock.",
           (Param("name", "name", True, ("action",), choices=("home", "back", "app_switch", "lock", "unlock", 1, 2, 3)),),
           input=True, lock_exempt=frozenset({"lock", "unlock"}), routes=("global",), rpc=("portal.Global",),
           usage="global_action takes name: home, back, app_switch, lock or unlock"),
    Action("launch_app", "Open an app by bundle id.", (_bundle(True),), input=True, routes=("app", "app/launch"),
           rpc=("portal.App", "app.Launch"), usage="launch_app takes bundleId"),
    Action("deep_link", "Open a URL or deep link, optionally in a given app.",
           (Param("url", "string", True, ("deepLink", "deep_link", "uri")), _bundle()), input=True,
           routes=("app/deep-link", "app/deepLink", "deep-link", "deepLink"), rpc=("app.DeepLink", "portal.DeepLink"),
           normalize=_deep_link, usage="deep_link takes url and an optional bundleId"),
    # Reading and other WDA calls; these still work on a locked phone.
    Action("stop_app", "Terminate an app.", (_bundle(True),), routes=("app/stop",), rpc=("app.Stop",),
           usage="stop_app takes bundleId"),
    Action("screenshot", "PNG of the screen, base64.",
           (Param("scale", "number", False, (), "Image pixels per screen point", minimum=0.25, nullable=True),),
           get=True, rpc=("portal.Screenshot",),
           usage="screenshot takes an optional scale, the number of image pixels per screen point"),
    Action("state", "Foreground accessibility tree and phone state.",
           (Param("compact", "boolean", False, (), "Only labelled or actionable elements, with refs and tap points"),),
           routes=("state_full",), get=True, rpc=("portal.State",),
           usage="state takes an optional compact boolean"),
    Action("a11y_tree", "Foreground accessibility tree.", routes=("a11y_tree_full",), get=True),
    Action("phone_state", "Foreground app and keyboard state.", get=True),
    Action("screen_geometry", "Screen width and height in points.", routes=("screen-geometry",), get=True,
           rpc=("portal.ScreenGeometry",)),
    Action("clipboard_get", "Read the pasteboard.", (Param("contentType", "string", False, ("content_type",)),),
           routes=("clipboard/get",), get=True, rpc=("clipboard.Get",)),
    Action("clipboard_set", "Write the pasteboard.",
           (Param("text", "string", False, ("content",)), Param("text_base64", "string"),
            Param("contentType", "string", False, ("content_type",))),
           one_of=(("text", "text_base64"),), routes=("clipboard/set",), rpc=("clipboard.Set",),
           normalize=_clipboard_set, usage="clipboard_set takes text"),
    Action("location_get", "Read the simulated location.", routes=("location/get",), get=True, rpc=("location.Get",)),
    Action("location_set", "Simulate a location.",
           (Param("latitude", "number", True, ("lat",), minimum=-90, maximum=90),
            Param("longitude", "number", True, ("lon", "lng"), minimum=-180, maximum=180)),
           routes=("location/set",), rpc=("location.Set",), usage="location_set takes latitude and longitude"),
    Action("location_reset", "Stop simulating a location.", routes=("location/reset",), rpc=("location.Reset",)),
    Action("proxy_connect", "Start the SOCKS tunnel.",
           (Param("uri", "string", True), Param("timeout", "number")), routes=("sockstun/connect",),
           rpc=("sockstun.Connect",), requires="proxy", usage="proxy_connect takes uri and an optional timeout in seconds"),
    Action("proxy_disconnect", "Stop the SOCKS tunnel.", routes=("sockstun/disconnect",), rpc=("sockstun.Disconnect",),
           requires="proxy"),
    Action("proxy_stats", "SOCKS tunnel counters.", routes=("sockstun/stats",), get=True, rpc=("sockstun.Stats",),
           requires="proxy"),
    # USB device services.
    Action("info", "Device information.", lane="device", routes=("device",), get=True, usb=True),
    Action("packages", "Installed apps.", lane="device", get=True, rpc=("portal.Packages",), usb=True),
    Action("time", "Device clock.", lane="device", get=True, rpc=("portal.Time",), usb=True),
    Action("timezone_get", "Device time zone.", lane="device", routes=("timezone/get",), get=True,
           rpc=("timezone.Get",), usb=True),
    Action("timezone_set", "Set the device time zone.",
           (Param("timeZone", "string", True, ("timezone", "time_zone")),), lane="device", routes=("timezone/set",),
           rpc=("timezone.Set",), usb=True, usage="timezone_set takes timeZone, an IANA name such as Europe/Lisbon"),
    Action("install", "Install an IPA from a local path or up to 10 URLs.",
           (Param("path", "string"), Param("urls", "array")), one_of=(("path", "urls"),), lane="device",
           rpc=("portal.Install",), usb=True, usage="install takes path or urls"),
    Action("uninstall", "Remove an app.", (_bundle(True),), lane="device", routes=("app/uninstall",),
           rpc=("app.Uninstall",), usb=True, usage="uninstall takes bundleId"),
    Action("files_list", "List a directory.", _FILE, lane="device", routes=("files/list",), get=True,
           rpc=("files.List",), usb=True, usage="files_list takes path and an optional bundleId"),
    Action("files_read", "Read a file as base64.", _FILE, lane="device", routes=("files/download",), usb=True,
           usage="files_read takes path and an optional bundleId"),
    Action("files_write", "Write a file from base64.", _FILE + (Param("data", "string", True),), lane="device",
           routes=("files/upload",), usb=True, usage="files_write takes path, data in base64 and an optional bundleId"),
    Action("files_delete", "Delete a file.", _FILE, lane="device", routes=("files/delete",), rpc=("files.Delete",),
           usb=True, usage="files_delete takes path and an optional bundleId"),
    Action("files_fetch", "Download a URL onto the phone.", _FILE + (Param("url", "string", True),), lane="device",
           routes=("files/fetch",), rpc=("files.Fetch",), usb=True, internal=True,
           usage="files_fetch takes path and url"),
    Action("files_push", "Upload a phone file to a URL with PUT.", _FILE + (Param("url", "string", True),),
           lane="device", routes=("files/push",), rpc=("files.Push",), usb=True,
           usage="files_push takes path and url"),
    Action("reset", "Erase the phone; needs --allow-erase.", (Param("confirmEraseUDID", "string"),), lane="device",
           rpc=("portal.Reset",), usb=True, requires="erase"),
    Action("app_reset", "Not available on iOS.", lane="device", routes=("app/reset",), rpc=("app.Reset",),
           passthrough=True, requires="never"),
    # Messages backup.
    Action("sms_refresh", "Reread the Messages backup.", lane="device", routes=("sms/refresh",), passthrough=True,
           usb=True, requires="messages"),
    Action("sms_watch", "Wait for new messages.", lane="control", passthrough=True, usb=True, requires="messages"),
    Action("sms_list", "List messages.", lane="device", routes=("sms/list",), rpc=("sms.List",), passthrough=True,
           requires="messages"),
    Action("sms_get", "Read one message.", lane="device", routes=("sms/get",), rpc=("sms.Get",), passthrough=True,
           requires="messages"),
    Action("sms_subscriptions", "Message accounts.", lane="device", routes=("sms/subscriptions",),
           rpc=("sms.Subscriptions",), passthrough=True, requires="messages"),
    Action("sms_send", "Not available on iOS.", lane="control", rpc=("sms.Send",), passthrough=True, requires="never"),
    Action("sms_sendstatus", "Not available on iOS.", lane="control", rpc=("sms.Sendstatus",), passthrough=True,
           requires="never"),
    # Controller.
    Action("version", "Controller version.", lane="control", get=True, rpc=("portal.Version",)),
    Action("capabilities", "Link, lock state and available actions.", lane="control", get=True,
           rpc=("portal.Capabilities",)),
    Action("reconnect", "Replace the device session.", lane="control", passthrough=True, requires="reconnect"),
    Action("shutdown", "Stop the controller.", lane="control", passthrough=True, requires="stop"),
)}


def _media(name, description, routes=(), rpc=(), get=False, internal=False):
    return Action(name, description, lane="media", routes=routes, rpc=rpc, get=get, passthrough=True,
                  internal=internal, requires="media")


for _action in (
    _media("stream_video_start", "Start an H.264 screen stream.", ("stream/start",)),
    _media("stream_video_stop", "Stop a screen stream.", ("stream/stop",)),
    _media("stream_video_list", "List screen streams.", ("stream/list",)),
    _media("stream_video_get", "Read a screen stream."),
    _media("stream_video_keyframe", "Ask a screen stream for a keyframe.", ("stream/keyframe",)),
    _media("stream_audio_start", "Start an audio stream.", ("stream/audio/start",)),
    _media("stream_audio_stop", "Stop an audio stream.", ("stream/audio/stop",)),
    _media("stream_audio_list", "List audio streams.", ("stream/audio/list",)),
    _media("stream_audio_get", "Read an audio stream."),
    _media("stream_broadcast_start", "Start a ReplayKit broadcast.", ("stream/broadcast/start",)),
    _media("stream_broadcast_status", "ReplayKit broadcast status."),
    _media("stream_broadcast_stop", "Stop a ReplayKit broadcast.", ("stream/broadcast/stop",)),
    _media("recording_start", "Record the screen to a file.", ("recording/start",)),
    _media("recording_status", "Recording status.", ("recording/status",)),
    _media("recording_stop", "Stop recording and return its path.", ("recording/stop",)),
    _media("webrtc_offer", "WebRTC offer.", rpc=("webrtc.Offer",), internal=True),
    _media("webrtc_ice", "WebRTC ICE candidate.", rpc=("webrtc.Ice",), internal=True),
    _media("webrtc_keepalive", "WebRTC keepalive.", rpc=("webrtc.Keepalive",), internal=True),
    _media("webrtc_requestframe", "WebRTC frame request.", rpc=("webrtc.Requestframe",), internal=True),
    _media("webrtc_configuration", "WebRTC configuration.", rpc=("webrtc.Rtcconfiguration",), internal=True),
    _media("webrtc_close", "Close a WebRTC peer.", internal=True),
):
    ACTIONS[_action.name] = _action

# Accepted by every action and checked by the controller: only the primary display exists.
GLOBAL_PARAMS = frozenset({"displayId"})

RPC_ACTIONS: dict[str, str] = {rpc: a.name for a in ACTIONS.values() for rpc in a.rpc}
ROUTES: dict[str, str] = {}
for _action in ACTIONS.values():
    for _route in (_action.name, *_action.routes):
        ROUTES.setdefault(_route, _action.name)
GET_ROUTES = frozenset(route for route, name in ROUTES.items() if ACTIONS[name].get)
INPUT_ACTIONS = frozenset(a.name for a in ACTIONS.values() if a.input)
USB_ACTIONS = frozenset(a.name for a in ACTIONS.values() if a.usb)
USAGE: dict[str, str] = {}


def usage_text(action: str) -> str:
    spec = ACTIONS.get(action)
    if spec is None:
        return f"{action} is not an action; {_suggestion_text(action)}"
    if spec.usage:
        return spec.usage
    if spec.passthrough:
        return f"{action} passes its parameters to its backend; see the action table in the README"
    if not spec.params:
        return f"{action} takes no parameters"
    names = [p.name + ("" if p.required else " (optional)") for p in spec.params]
    return f"{action} takes " + ", ".join(names)


for _name in ACTIONS:
    USAGE[_name] = usage_text(_name)


def suggest_actions(unknown: Any, limit: int = 3) -> list[str]:
    """Action names close to ``unknown``, including through its route and RPC spellings."""
    if not isinstance(unknown, str) or not unknown:
        return []
    text = unknown.strip().lstrip("/")
    resolved = RPC_ACTIONS.get(text) or ROUTES.get(text) or ROUTES.get(text.removeprefix("action/"))
    if resolved:
        return [resolved]
    lowered = text.lower().replace("-", "_").replace("/", "_").replace(".", "_")
    names = [a.name for a in ACTIONS.values() if not a.internal]
    found = difflib.get_close_matches(lowered, names, n=limit, cutoff=0.5)
    for name in names:
        if len(found) >= limit:
            break
        if name not in found and (lowered in name or (len(name) > 3 and name in lowered)):
            found.append(name)
    return found


def _suggestion_text(unknown):
    found = suggest_actions(unknown)
    hint = f"did you mean {', '.join(found)}? " if found else ""
    return f"{hint}capabilities lists every available action"


def unknown_action(action: Any) -> UnknownAction:
    return UnknownAction(f"Unknown action {action!r}: {_suggestion_text(action)}.")


def _kind_ok(kind, value):
    if kind == "any":
        return True
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    if isinstance(value, bool):
        return False
    if kind == "integer":
        return isinstance(value, int)
    if kind == "number":
        return isinstance(value, (int, float)) and math.isfinite(value)
    if kind == "name":
        return isinstance(value, (str, int))
    raise AssertionError(kind)


_KIND_TEXT = {"number": "a finite number", "integer": "an integer", "string": "a string", "boolean": "a boolean",
              "array": "a list", "object": "an object", "name": "a string or an integer", "any": "a value"}


def _check(action, param, value):
    kind_text = _KIND_TEXT[param.kind]
    bounds = ""
    if param.minimum is not None and param.maximum is not None:
        bounds = f" from {param.minimum:g} to {param.maximum:g}"
    elif param.minimum is not None:
        bounds = f" of at least {param.minimum:g}"
    elif param.maximum is not None:
        bounds = f" of at most {param.maximum:g}"
    message = f"{action} {param.name} must be {kind_text}{bounds}"
    if not _kind_ok(param.kind, value):
        raise ValueError(message + f", not {type(value).__name__ if value is not None else 'null'}")
    if param.minimum is not None and value < param.minimum or param.maximum is not None and value > param.maximum:
        raise ValueError(message)
    if param.choices is not None and value not in param.choices:
        raise ValueError(f"{action} {param.name} must be one of " + ", ".join(map(str, param.choices)))
    return value


def validate_params(action: str, params: Any) -> dict:
    """Check ``params`` against the action's declaration and return them under canonical names.

    Required parameters must be present and not null; declared ones must have their type;
    unknown keys are refused unless the action hands them to a backend that checks them.
    The result has no defaults filled in, and validating it again returns it unchanged.
    """
    spec = ACTIONS.get(action)
    if spec is None:
        raise unknown_action(action)
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    p = dict(params)
    if spec.passthrough:
        return p
    if spec.normalize is not None:
        p = spec.normalize(p)
    out = {key: p.pop(key) for key in GLOBAL_PARAMS if key in p}
    by_name = {param.name: param for param in spec.params}
    for param in spec.params:
        for spelling in (param.name, *param.aliases):
            if spelling not in p:
                continue
            value = p.pop(spelling)
            if param.name in out:
                if out[param.name] != value:
                    raise ValueError(f"{action} got {param.name} twice with different values; pass it once")
                continue
            out[param.name] = value
    if p:
        unknown = sorted(p)
        accepted = ", ".join(by_name) or "no parameters"
        raise ValueError(f"{action} does not take {', '.join(map(repr, unknown))}; it accepts {accepted}. "
                         f"Usage: {usage_text(action)}.")
    for name in list(out):
        param = by_name.get(name)
        if param is None:
            continue
        if out[name] is None and param.nullable:
            del out[name]
            continue
        if out[name] is None and not param.required:
            raise ValueError(f"{action} {name} must be {_KIND_TEXT[param.kind]}, not null; leave it out instead")
        out[name] = _check(action, param, out[name]) if out[name] is not None else None
    for param in spec.params:
        if param.required and out.get(param.name) is None:
            raise missing_parameter(action, param.name)
    for group in spec.one_of:
        if not any(out.get(name) is not None for name in group):
            raise missing_parameter(action, group[0])
    return out


def missing_parameter(action: str, key: str) -> ValueError:
    return ValueError(f"Missing parameter {key!r}: {usage_text(action)}.")


_TRUE, _FALSE = {"1", "true", "yes", "on"}, {"0", "false", "no", "off"}


def coerce_query_params(action: str, query: dict[str, str]) -> dict[str, Any]:
    """Turn GET query strings into the types the action declares; ``scale=0.5`` becomes 0.5."""
    spec = ACTIONS.get(action)
    kinds = {"displayId": "integer"}
    if spec is not None:
        for param in spec.params:
            for spelling in (param.name, *param.aliases):
                kinds[spelling] = param.kind
    out: dict[str, Any] = {}
    for key, text in query.items():
        kind = kinds.get(key)
        try:
            if kind == "boolean":
                lowered = text.strip().lower()
                if lowered not in _TRUE | _FALSE:
                    raise ValueError
                out[key] = lowered in _TRUE
            elif kind in {"number", "integer"}:
                number = float(text)
                out[key] = int(number) if kind == "integer" and number.is_integer() else number
            elif kind == "name":
                out[key] = int(text) if text.lstrip("-").isdigit() else text
            elif kind in {"array", "object"}:
                out[key] = json.loads(text)
            else:
                out[key] = text
        except ValueError:
            raise ValueError(f"{action} query parameter {key} must be {_KIND_TEXT[kind]}, not {text!r}") from None
    return out


def _schema(param: Param) -> dict:
    types = {"number": "number", "integer": "integer", "string": "string", "boolean": "boolean",
             "array": "array", "object": "object"}
    entry: dict[str, Any] = {}
    if param.kind == "name":
        entry["type"] = ["string", "integer"]
    elif param.kind in types:
        entry["type"] = types[param.kind]
    if param.description:
        entry["description"] = param.description
    if param.aliases:
        entry["aliases"] = list(param.aliases)
    if param.minimum is not None:
        entry["minimum"] = param.minimum
    if param.maximum is not None:
        entry["maximum"] = param.maximum
    if param.choices is not None:
        entry["enum"] = list(param.choices)
    return entry


def action_catalog() -> list[dict]:
    """Every action an agent can call, with its parameters, without touching a phone."""
    catalog = []
    for spec in ACTIONS.values():
        if spec.internal or spec.requires == "never":
            continue
        entry = {"name": spec.name, "description": spec.description, "usage": usage_text(spec.name),
                 "lane": spec.lane, "refusedWhileLocked": spec.input,
                 "params": {param.name: _schema(param) for param in spec.params},
                 "required": [param.name for param in spec.params if param.required],
                 "http": [{"path": "/" + route, "methods": ["GET", "POST"] if spec.get else ["POST"]}
                          for route in (spec.name, *spec.routes)],
                 "rpc": [spec.name, *spec.rpc]}
        if spec.one_of:
            entry["oneOf"] = [list(group) for group in spec.one_of]
        if spec.lock_exempt:
            entry["allowedWhileLocked"] = sorted(spec.lock_exempt)
        if spec.passthrough:
            entry["passthrough"] = True
        if spec.requires:
            entry["requires"] = spec.requires
        if spec.usb:
            entry["usb"] = True
        catalog.append(entry)
    return catalog


def base_implemented() -> set[str]:
    """Actions any connected controller can run; the controller adds the conditional ones."""
    return {a.name for a in ACTIONS.values() if a.requires is None}


def requiring(requirement: str) -> set[str]:
    return {a.name for a in ACTIONS.values() if a.requires == requirement}


def is_input(action: str, params: dict) -> bool:
    """Whether the call would land on the lock screen of a locked phone."""
    spec = ACTIONS.get(action)
    if spec is None or not spec.input:
        return False
    return not (spec.lock_exempt and params.get("name") in spec.lock_exempt)


def lane_of(action: str) -> str:
    spec = ACTIONS.get(action)
    return spec.lane if spec is not None else "ui"
