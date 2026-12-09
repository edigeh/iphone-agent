"""Authenticated local HTTP, WebSocket and JSON-RPC entry points.

Routes and RPC method names come from the action table in ``actions``; every entry point ends
in ``Controller.execute`` and reports errors as ``{"error": {"type", "message"}}``.
"""
import hmac
import json
import re
from aiohttp import web
from . import actions
from .actions import ROUTES, UnknownAction, coerce_query_params
from .core import RPC_ACTIONS, Unsupported

GET_PATHS = actions.GET_ROUTES
WS_PROTOCOL_PREFIX = "bearer."


def _camel(word):
    """deep-link, deep_link and deepLink all become DeepLink."""
    parts = [part for part in re.split(r"[-_]", word) if part]
    return "".join(part[:1].upper() + part[1:] for part in parts)


def normalize_method(method):
    """The method name ``Controller.execute`` takes for ``portal.Tap``, ``portal/tap``, ``app/deep-link`` or ``tap``.

    RPC spellings become their reference name (``portal.Tap``); action names and routes their action.
    """
    if not isinstance(method, str) or not method:
        raise TypeError("method must be a nonempty string")
    if method in RPC_ACTIONS or method in actions.ACTIONS:
        return method
    if "." not in method:
        service, _, name = method.rpartition("/")
        candidate = f"{service or 'portal'}.{_camel(name)}"
        if candidate in RPC_ACTIONS:
            return candidate
        if method in ROUTES:
            return ROUTES[method]
    raise actions.unknown_action(method)


def _rpc_error(request_id, code, message, error_type=None):
    error = {"code": code, "message": message}
    if error_type:
        error["data"] = {"type": error_type}
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


async def rpc(controller, message):
    if not isinstance(message, dict):
        return _rpc_error(None, -32600, "Request must be an object")
    request_id = message.get("id")
    method = message.get("method")
    if not isinstance(method, str) or not method:
        response = _rpc_error(request_id, -32600, "Request needs a method string")
        return response if "id" in message else None
    try:
        action = normalize_method(method)
        params = message.get("params", {})
        result = await controller.execute(action, params)
        response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    except Exception as exc:
        if isinstance(exc, (Unsupported, UnknownAction)):
            code = -32601
        elif isinstance(exc, (ValueError, KeyError, TypeError)):
            code = -32602
        else:
            code = -32000
        response = _rpc_error(request_id, code, str(exc), type(exc).__name__)
    return response if "id" in message else None


def _json_error(status, error_type, message):
    return web.json_response({"error": {"type": error_type, "message": message}}, status=status)


def _status(exc):
    if isinstance(exc, UnknownAction):
        return 404
    if isinstance(exc, Unsupported):
        return 501
    if isinstance(exc, TimeoutError):
        return 504
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return 400
    return 502


def _presented_token(request):
    """The bearer token from the Authorization header, or for WebSockets from its subprotocol or query."""
    authorization = request.headers.get("Authorization", "")
    if authorization:
        return authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else None
    if request.path == "/ws":
        # Browsers cannot set headers on a WebSocket; they offer the token as a subprotocol.
        for protocol in request.headers.get("Sec-WebSocket-Protocol", "").split(","):
            protocol = protocol.strip()
            if protocol.startswith(WS_PROTOCOL_PREFIX):
                return protocol.removeprefix(WS_PROTOCOL_PREFIX)
        return request.query.get("token")
    return None


async def _body(request):
    """The JSON body of a POST, where an empty body means no parameters."""
    text = await request.text()
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"Request body is not valid JSON: {exc}") from None


def create_app(controller, token):
    if not isinstance(token, str) or len(token) < 24:
        raise ValueError("Use a bearer token of at least 24 characters")
    expected = token.encode()

    @web.middleware
    async def access(request, handler):
        if request.path == "/ping":
            return await handler(request)
        presented = _presented_token(request)
        if presented is None or not hmac.compare_digest(presented.encode(), expected):
            response = _json_error(401, "Unauthorized", "Bearer token required: send Authorization: Bearer <token>")
            response.headers["WWW-Authenticate"] = "Bearer"
            return response
        # Browser-origin requests use the same bearer contract; cookies never authorize actions.
        # An empty POST means no parameters, whatever its content type.
        if request.method == "POST" and request.body_exists and request.content_type != "application/json":
            return _json_error(415, "UnsupportedMediaType", "Send the body as application/json")
        return await handler(request)

    @web.middleware
    async def errors(request, handler):
        try:
            return await handler(request)
        except web.HTTPException as exc:
            if exc.status < 400:
                raise
            return _json_error(exc.status, type(exc).__name__.removeprefix("HTTP"), exc.reason)
        except Exception as exc:
            return _json_error(_status(exc), type(exc).__name__, str(exc))

    app = web.Application(middlewares=[errors, access], client_max_size=32 * 1024 * 1024)

    async def ping(request):
        return web.json_response({"status": "ok"})
    app.router.add_get("/ping", ping)

    async def action_handler(request):
        name = request.path.removeprefix("/action/").lstrip("/")
        action = ROUTES[name]
        if request.method == "GET":
            params = coerce_query_params(action, dict(request.query))
        else:
            params = await _body(request)
        result = await controller.execute(action, params)
        return web.json_response({"result": result})

    async def rpc_handler(request):
        text = await request.text()
        if not text.strip():
            return web.json_response(_rpc_error(None, -32600, "Request body is empty"))
        try:
            message = json.loads(text)
        except ValueError as exc:
            return web.json_response(_rpc_error(None, -32700, f"Parse error: {exc}"))
        result = await rpc(controller, message)
        return web.Response(status=204) if result is None else web.json_response(result)

    async def execute_handler(request):
        message = await _body(request)
        if not isinstance(message, dict) or not isinstance(message.get("action"), str):
            raise ValueError("An action string is required")
        return web.json_response({"result": await controller.execute(message["action"], message.get("params", {}))})

    async def actions_handler(request):
        return web.json_response({"result": actions.action_catalog()})

    async def ws_handler(request):
        offered = [protocol.strip() for protocol in request.headers.get("Sec-WebSocket-Protocol", "").split(",")]
        # Echo the bearer subprotocol the browser offered, or it closes the socket.
        protocols = [protocol for protocol in offered if protocol.startswith(WS_PROTOCOL_PREFIX)][:1]
        ws = web.WebSocketResponse(max_msg_size=32 * 1024 * 1024, heartbeat=30, protocols=protocols)
        await ws.prepare(request)
        async for message in ws:
            if message.type == web.WSMsgType.TEXT:
                try:
                    decoded = json.loads(message.data)
                except ValueError:
                    result = _rpc_error(None, -32700, "Invalid JSON")
                else:
                    result = await rpc(controller, decoded)
                if result is not None:
                    await ws.send_json(result)
        return ws

    for name in ROUTES:
        app.router.add_post("/" + name, action_handler)
        app.router.add_post("/action/" + name, action_handler)
        if name in GET_PATHS:
            app.router.add_get("/" + name, action_handler)
            app.router.add_get("/action/" + name, action_handler)
    app.router.add_get("/actions", actions_handler)
    app.router.add_post("/rpc", rpc_handler)
    app.router.add_post("/execute", execute_handler)
    app.router.add_get("/ws", ws_handler)
    return app
