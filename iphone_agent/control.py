"""Audited JSON-RPC and scrcpy input over WebRTC data channels."""
import asyncio
import collections
import json
import math
import struct
import time

SCROLL_POINTS_PER_UNIT = 30
SCROLL_MAX_POINTS = 300
QUEUE_CAPACITY = 256
# Coalesce only when the consumer is behind; an idle queue keeps every packet.
COALESCE_DEPTH = 32
# Past this depth, queued intermediate touch moves are dropped oldest-first.
DROP_DEPTH = 192
# Screen geometry is reused for this long; orientation changes and errors clear it sooner.
GEOMETRY_TTL = 2.0


def _move_pointer(data):
    """Pointer id of a scrcpy touch-move packet, else None."""
    if isinstance(data, bytes) and len(data) in (32, 36) and data[0] == 2 and data[1] == 2:
        return data[2:10]
    return None


def _scroll_key(data):
    """Position fields of a scrcpy scroll packet, else None."""
    if isinstance(data, bytes) and len(data) in (21, 25) and data[0] == 3:
        return data[1:13] + data[17:21]
    return None


class PacketQueue:
    """Bounded FIFO that merges superseded moves and scrolls when the consumer falls behind."""

    def __init__(self, capacity=QUEUE_CAPACITY):
        self.capacity = capacity
        self.items = collections.deque()
        self.ready = asyncio.Event()

    def __len__(self):
        return len(self.items)

    def put(self, data, arrived):
        """Queue a packet; False when it cannot be queued without losing a non-move packet."""
        if len(self.items) >= COALESCE_DEPTH and self._coalesce(data, arrived):
            return True
        if len(self.items) >= DROP_DEPTH:
            self._drop_moves()
        if len(self.items) >= self.capacity:
            return False
        self.items.append((data, arrived))
        self.ready.set()
        return True

    def _coalesce(self, data, arrived):
        pointer = _move_pointer(data)
        if pointer is not None:
            # Moves of other pointers may interleave; each pointer keeps its own timeline.
            for index in range(len(self.items) - 1, -1, -1):
                queued = _move_pointer(self.items[index][0])
                if queued is None:
                    return False
                if queued == pointer:
                    del self.items[index]
                    self.items.append((data, arrived))
                    return True
            return False
        key = _scroll_key(data)
        if key is not None and self.items:
            previous, _ = self.items[-1]
            if _scroll_key(previous) == key:
                horizontal, vertical = struct.unpack("<hh", previous[13:17])
                more_h, more_v = struct.unpack("<hh", data[13:17])
                merged = struct.pack("<hh", max(-32768, min(32767, horizontal + more_h)),
                                     max(-32768, min(32767, vertical + more_v)))
                self.items[-1] = (data[:13] + merged + data[17:], arrived)
                return True
        return False

    def _drop_moves(self):
        target = DROP_DEPTH // 2
        last_move = {}
        for index, (data, _) in enumerate(self.items):
            pointer = _move_pointer(data)
            if pointer is not None:
                last_move[pointer] = index
        keep = set(last_move.values())
        kept = collections.deque()
        excess = len(self.items) - target
        for index, item in enumerate(self.items):
            if excess > 0 and index not in keep and _move_pointer(item[0]) is not None:
                excess -= 1
                continue
            kept.append(item)
        self.items = kept

    async def get(self):
        while not self.items:
            self.ready.clear()
            await self.ready.wait()
        return self.items.popleft()


class ChannelController:
    def __init__(self, controller):
        self.controller = controller
        self.tasks = set()
        self._geometry = None
        self._geometry_at = None

    def attach(self, channel, on_activity=None):
        queue = PacketQueue()
        task = asyncio.create_task(self._consume(channel, queue))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

        @channel.on("message")
        def message(data):
            arrived = time.monotonic()
            if on_activity is not None:
                try:
                    on_activity()
                except Exception:
                    pass
            if not isinstance(data, (str, bytes)) or len(data) > 1024 * 1024 or not queue.put(data, arrived):
                channel.close()

        @channel.on("close")
        def close():
            task.cancel()

    async def close(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def invalidate_geometry(self):
        self._geometry = self._geometry_at = None

    async def _screen_geometry(self, minimum):
        now = time.monotonic()
        if self._geometry is not None and 0 <= now - self._geometry_at <= GEOMETRY_TTL:
            return self._geometry
        self.invalidate_geometry()
        geometry = await self.controller.execute("screen_geometry")
        if not isinstance(geometry, dict) or any(
            isinstance(geometry.get(key), bool) or not isinstance(geometry.get(key), (int, float))
            or not math.isfinite(geometry[key]) or geometry[key] <= minimum
            for key in ("width", "height")
        ):
            return geometry
        self._geometry, self._geometry_at = geometry, now
        return geometry

    async def _consume(self, channel, queue):
        pending, fingers, started, offsets, geometry = [], set(), None, {}, None
        while True:
            data, arrived = await queue.get()
            request_id = sequence = None
            try:
                if isinstance(data, str):
                    from .server import rpc
                    message = json.loads(data)
                    if isinstance(message, dict):
                        request_id = message.get("id")
                    # Any RPC (launching an app, rotating, going home) may change the interface orientation.
                    self.invalidate_geometry()
                    result = await rpc(self.controller, message)
                    if result is not None:
                        channel.send(json.dumps(result))
                    continue
                if not data:
                    raise ValueError("Empty control packet")
                kind = data[0]
                if kind == 0:  # Inject keycode: type/action/keycode/repeat/metastate
                    if len(data) != 14:
                        raise ValueError("Invalid keycode packet")
                    action, key, _repeat, meta = struct.unpack("<BIII", data[1:])
                    if action == 0:
                        params = {"key_code": key}
                        if meta:
                            params["metaState"] = meta
                        await self.controller.execute("key", params)
                elif kind == 1:
                    text = self._string(data, 1, byte_order="<")
                    await self.controller.execute("type_text", {"text": text})
                elif kind == 2:
                    if len(data) not in (32, 36):
                        raise ValueError("Invalid touch packet")
                    # DecodeTouch reads LE fields, including the opaque pointer
                    # identity. The optional trailing uint32 is a frame timestamp;
                    # local arrival time remains the gesture clock and age limit.
                    action, pointer, x, y, width, height, pressure, button, buttons = struct.unpack("<BQiiHHHII", data[1:32])
                    if not width or not height or not (0 <= x < width and 0 <= y < height):
                        raise ValueError("Touch coordinates require positive frame dimensions and an in-frame point")
                    if action not in (0, 1, 2):
                        raise ValueError("Unsupported touch event")
                    if action == 0 and not fingers:
                        pending, started, offsets = [], arrived, {}
                        geometry = await self._screen_geometry(0)
                        if not isinstance(geometry, dict) or any(
                            isinstance(geometry.get(key), bool) or not isinstance(geometry.get(key), (int, float))
                            or not math.isfinite(geometry[key]) or geometry[key] <= 0
                            for key in ("width", "height")
                        ):
                            raise ValueError("Touch geometry must have finite positive dimensions")
                    if started is None or not 0 <= arrived - started <= 30 or time.monotonic() - started > 30:
                        raise ValueError("Touch gesture missing down or exceeded budget")
                    point_x = x * geometry["width"] / width
                    point_y = y * geometry["height"] / height
                    if not math.isfinite(point_x) or not math.isfinite(point_y):
                        raise ValueError("Touch point scaling exceeded finite geometry")
                    event = {"type": {0: "pointerDown", 1: "pointerUp", 2: "pointerMove"}[action],
                             "pointerId": pointer, "x": point_x, "y": point_y}
                    if action == 0:
                        if len(fingers) >= 5 or pointer in fingers:
                            raise ValueError("Invalid touch pointer")
                    elif pointer not in fingers:
                        raise ValueError("Touch pointer has no preceding down")
                    # WDA advances each pointer independently. Quantize absolute
                    # arrival offsets once so pauses/moves share one gesture clock.
                    offset = round((arrived - started) * 1000)
                    elapsed = offset - offsets.get(pointer, 0)
                    if elapsed < 0:
                        raise ValueError("Touch pointer arrival time moved backwards")
                    additions = []
                    if action == 2:
                        event["duration"] = elapsed
                    elif elapsed:
                        additions.append({"type": "pause", "duration": elapsed, "pointerId": pointer})
                    additions.append(event)
                    if len(pending) + len(additions) > 4096:
                        raise ValueError("Touch gesture exceeded the 4096 action budget")
                    if action == 0:
                        fingers.add(pointer)
                    elif action == 1:
                        fingers.remove(pointer)
                    pending.extend(additions)
                    offsets[pointer] = offset
                    if not fingers:
                        actions = pending
                        pending, fingers, started, offsets, geometry = [], set(), None, {}, None
                        await self.controller.execute("touch_actions", {"actions": actions})
                elif kind == 3:
                    if fingers:
                        raise ValueError("Scroll cannot interrupt an unfinished touch gesture")
                    await self._scroll(data, arrived)
                elif kind == 4:
                    if len(data) != 2:
                        raise ValueError("Invalid back packet")
                    if data[1] == 0:
                        await self.controller.execute("global_action", {"action": 1})
                elif kind == 8:
                    if len(data) != 2:
                        raise ValueError("Invalid clipboard packet")
                    text = await self.controller.execute("clipboard_get")
                    payload = text.encode("utf-8")
                    channel.send(b"\x00" + struct.pack(">I", len(payload)) + payload)
                elif kind == 9:
                    if len(data) < 10:
                        raise ValueError("Invalid clipboard set packet")
                    sequence, paste = struct.unpack(">QB", data[1:10])
                    if len(data) < 14:
                        raise ValueError("Invalid clipboard set packet")
                    text = self._string(data, 10, byte_order=">")
                    await self.controller.execute("clipboard_set", {"text": text})
                    if paste:
                        await self.controller.execute("type_text", {"text": text})
                    channel.send(b"\x01" + struct.pack(">Q", sequence))
                else:
                    raise ValueError(f"Control packet type {kind} is unavailable; use JSON-RPC actions")
            except Exception as exc:
                pending, fingers, started, offsets, geometry = [], set(), None, {}, None
                self.invalidate_geometry()
                if channel.readyState == "open":
                    response = {"id": request_id, "error": {"message": str(exc)}}
                    if sequence is not None:
                        response["sequence"] = sequence
                    channel.send(json.dumps(response))

    async def _scroll(self, data, arrived):
        # The optional uint32 frame timestamp does not authorize stale input;
        # only our local arrival clock controls the operation's age budget.
        if len(data) not in (21, 25):
            raise ValueError("Invalid scroll packet")
        x, y, width, height, horizontal, vertical, _buttons = struct.unpack("<iiHHhhI", data[1:21])
        if not width or not height or not (0 <= x < width and 0 <= y < height):
            raise ValueError("Scroll coordinates require positive frame dimensions and an in-frame point")
        if not horizontal and not vertical:
            return
        if not 0 <= time.monotonic() - arrived <= 30:
            raise ValueError("Scroll packet expired before dispatch")
        geometry = await self._screen_geometry(1)
        if not isinstance(geometry, dict) or any(
            isinstance(geometry.get(key), bool) or not isinstance(geometry.get(key), (int, float))
            or not math.isfinite(geometry[key]) or geometry[key] <= 1
            for key in ("width", "height")
        ):
            raise ValueError("Scroll geometry must have finite dimensions greater than one point")
        if not 0 <= time.monotonic() - arrived <= 30:
            raise ValueError("Scroll packet expired during geometry lookup")
        point_x = x * geometry["width"] / width
        point_y = y * geometry["height"] / height
        if not math.isfinite(point_x) or not math.isfinite(point_y):
            raise ValueError("Scroll point scaling exceeded finite geometry")
        end_x = min(geometry["width"] - 1, max(0, point_x + max(-SCROLL_MAX_POINTS, min(SCROLL_MAX_POINTS, horizontal * SCROLL_POINTS_PER_UNIT))))
        end_y = min(geometry["height"] - 1, max(0, point_y + max(-SCROLL_MAX_POINTS, min(SCROLL_MAX_POINTS, vertical * SCROLL_POINTS_PER_UNIT))))
        if (end_x, end_y) == (point_x, point_y):
            return
        await self.controller.execute("touch_actions", {"actions": [
            {"type": "pointerMove", "x": point_x, "y": point_y},
            {"type": "pointerDown", "x": point_x, "y": point_y},
            {"type": "pointerMove", "x": end_x, "y": end_y, "duration": 200},
            {"type": "pause", "duration": 120},
            {"type": "pointerUp", "x": end_x, "y": end_y},
        ]})

    @staticmethod
    def _string(data, offset, *, byte_order):
        if len(data) < offset + 4:
            raise ValueError("Truncated control string")
        length = struct.unpack(f"{byte_order}I", data[offset:offset + 4])[0]
        if length > 1024 * 1024 or len(data) != offset + 4 + length:
            raise ValueError("Invalid control string length")
        return data[offset + 4:].decode("utf-8")
