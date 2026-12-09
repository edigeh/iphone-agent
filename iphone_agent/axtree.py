"""Read the accessibility tree returned by WDA's ``/mobilerun/state`` route."""

from __future__ import annotations

import math
from typing import Any, Iterator


class TreeError(RuntimeError):
    pass


def walk(node: dict[str, Any], ancestors: tuple[dict[str, Any], ...] = ()) -> Iterator[tuple[dict, tuple]]:
    """Yield every node with its ancestors, root first."""
    yield node, ancestors
    for child in node.get("children", []):
        if isinstance(child, dict):
            yield from walk(child, ancestors + (node,))


def center(node: dict[str, Any]) -> tuple[float, float]:
    bounds = node.get("boundsInScreen")
    if not isinstance(bounds, dict):
        raise TreeError("Element has no screen bounds")
    try:
        left, right, top, bottom = (float(bounds[key]) for key in ("left", "right", "top", "bottom"))
    except (ValueError, TypeError, KeyError) as exc:
        raise TreeError("Element has invalid screen bounds") from exc
    if right <= left or bottom <= top:
        raise TreeError("Element has empty screen bounds")
    return (left + right) / 2, (top + bottom) / 2


def visible(node: dict[str, Any], root: dict[str, Any]) -> bool:
    """Whether the node has a nonempty frame that lies entirely inside the root's frame."""
    try:
        center(node)
        bounds = node["boundsInScreen"]
        viewport = root["boundsInScreen"]
        return (float(viewport["left"]) <= float(bounds["left"]) and
                float(bounds["right"]) <= float(viewport["right"]) and
                float(viewport["top"]) <= float(bounds["top"]) and
                float(bounds["bottom"]) <= float(viewport["bottom"]))
    except (TreeError, KeyError, TypeError, ValueError):
        return False


def home_icons(state: Any) -> frozenset[str] | None:
    """The app icons of a complete, settled Home screen snapshot, or None for anything else."""
    if not isinstance(state, dict) or state.get("truncated") is not False:
        return None
    root, phone = state.get("a11y_tree"), state.get("phone_state")
    package = "com.apple.springboard"
    if (not isinstance(root, dict) or not isinstance(phone, dict)
            or phone.get("packageName") != package or root.get("packageName") != package
            or root.get("className") != "XCUIElementTypeApplication"):
        return None

    def finite_bounds(node):
        try:
            return all(math.isfinite(float(node["boundsInScreen"][key]))
                       for key in ("left", "right", "top", "bottom"))
        except (KeyError, TypeError, ValueError):
            return False

    if not finite_bounds(root) or not visible(root, root):
        return None
    identifiers = set()
    for node, _ in walk(root):
        identifier = node.get("resourceId")
        if (node.get("className") == "XCUIElementTypeIcon" and node.get("packageName") == package
                and node.get("isEnabled") is True and isinstance(identifier, str) and identifier
                and finite_bounds(node) and visible(node, root)):
            identifiers.add(identifier)
    return frozenset(identifiers) if len(identifiers) >= 2 else None


SECURE_CLASSES = frozenset({"XCUIElementTypeSecureTextField"})
_ACTIONABLE_CLASSES = frozenset({
    "XCUIElementTypeButton", "XCUIElementTypeLink", "XCUIElementTypeTextField", "XCUIElementTypeSecureTextField",
    "XCUIElementTypeTextView", "XCUIElementTypeSearchField", "XCUIElementTypeSwitch", "XCUIElementTypeToggle",
    "XCUIElementTypeSlider", "XCUIElementTypePickerWheel", "XCUIElementTypeCell", "XCUIElementTypeIcon",
    "XCUIElementTypeTab", "XCUIElementTypeSegmentedControl", "XCUIElementTypeMenuItem", "XCUIElementTypeKey",
    "XCUIElementTypeStepper", "XCUIElementTypeCheckBox", "XCUIElementTypeRadioButton",
})
_MASK = "••••"


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _rectangle(node: dict[str, Any]) -> tuple[float, float, float, float] | None:
    bounds = node.get("boundsInScreen")
    if not isinstance(bounds, dict):
        return None
    try:
        values = [bounds[key] for key in ("left", "top", "right", "bottom")]
        if any(isinstance(value, bool) for value in values):
            return None
        left, top, right, bottom = (float(value) for value in values)
    except (KeyError, TypeError, ValueError):
        return None
    if not all(map(math.isfinite, (left, top, right, bottom))) or right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _number(value: float) -> float | int:
    return int(value) if float(value).is_integer() else round(value, 1)


def compact_state(raw_state: Any) -> dict[str, Any]:
    """A short view of a ``/mobilerun/state`` snapshot for agents.

    Keeps only on-screen nodes that are labelled or actionable, each with a ref (``e1``, ``e2``, ...),
    its role, label, value, bounds and the point to tap. Secure text fields have their value masked.
    Refs follow tree order, so the same screen gives the same refs.
    """
    if not isinstance(raw_state, dict):
        raise TreeError("State snapshot must be an object")
    root = raw_state.get("a11y_tree")
    phone = raw_state.get("phone_state") if isinstance(raw_state.get("phone_state"), dict) else {}
    result: dict[str, Any] = {"truncated": bool(raw_state.get("truncated", False))}
    package = phone.get("packageName") or (root.get("packageName") if isinstance(root, dict) else None)
    if package:
        result["app"] = package
    for key in ("activityName", "keyboardVisible", "focusedElement"):
        if key in phone:
            result[key] = phone[key]
    elements: list[dict[str, Any]] = []
    if not isinstance(root, dict):
        result["elements"] = elements
        return result
    viewport = _rectangle(root)
    if viewport is not None:
        result["screen"] = {"width": _number(viewport[2] - viewport[0]), "height": _number(viewport[3] - viewport[1])}
    for node, ancestors in walk(root):
        if node is root:
            continue
        rect = _rectangle(node)
        if rect is None or (viewport is not None and (rect[2] <= viewport[0] or rect[0] >= viewport[2]
                                                       or rect[3] <= viewport[1] or rect[1] >= viewport[3])):
            continue  # Empty, malformed or entirely off screen.
        role = node.get("className") if isinstance(node.get("className"), str) else ""
        secure = role in SECURE_CLASSES or node.get("password") is True or any(
            ancestor.get("className") in SECURE_CLASSES for ancestor in ancestors)
        label = _text(node.get("contentDescription")) or _text(node.get("label"))
        text = _text(node.get("text"))
        raw_value = node.get("value")
        value = _text(raw_value) if isinstance(raw_value, str) else (
            raw_value if isinstance(raw_value, (bool, int, float)) else "")
        identifier = _text(node.get("resourceId")) or _text(node.get("identifier"))
        actionable = (role in _ACTIONABLE_CLASSES or node.get("isClickable") is True or node.get("clickable") is True
                      or node.get("isFocusable") is True)
        if not (label or text or actionable or (value not in ("", None))):
            continue  # An empty container.
        if secure:
            # A secure field's text and value are what was typed; its description is only a prompt.
            text, value = (_MASK if text else ""), (_MASK if value not in ("", None) else "")
        if not label and not secure:
            label, text = text, ""
        element: dict[str, Any] = {"ref": f"e{len(elements) + 1}", "role": role.removeprefix("XCUIElementType") or "Other"}
        if label:
            element["label"] = label
        if text and text != label:
            element["text"] = text
        if value not in ("", None) and value != label:
            element["value"] = value
        if identifier and not secure:
            element["identifier"] = identifier
        if node.get("isEnabled") is False or node.get("enabled") is False:
            element["enabled"] = False
        if viewport is not None and not visible(node, root):
            element["partial"] = True
        left, top, right, bottom = rect
        element["bounds"] = [_number(left), _number(top), _number(right), _number(bottom)]
        # The centre of the on-screen part, so a clipped element is still tapped where it shows.
        if viewport is not None:
            left, top = max(left, viewport[0]), max(top, viewport[1])
            right, bottom = min(right, viewport[2]), min(bottom, viewport[3])
        element["tap"] = [_number((left + right) / 2), _number((top + bottom) / 2)]
        elements.append(element)
    result["elements"] = elements
    return result


def _describe(element: dict[str, Any]) -> str:
    parts = [element.get("ref", "?"), element.get("role", "")]
    for key in ("label", "identifier"):
        if element.get(key):
            parts.append(f"{key}={element[key]!r}")
    return " ".join(part for part in parts if part)


def resolve_element(elements: list[dict[str, Any]], *, ref: str | None = None, label: str | None = None,
                    identifier: str | None = None, nth: int | None = None) -> dict[str, Any]:
    """Find one element of ``compact_state(...)["elements"]`` by ref, identifier or exact label.

    Several matches are an error unless ``nth`` (counting from 0) picks one; the error lists the candidates.
    """
    if sum(value is not None for value in (ref, label, identifier)) != 1:
        raise ValueError("Give exactly one of ref, label or identifier")
    if nth is not None and (isinstance(nth, bool) or not isinstance(nth, int) or nth < 0):
        raise ValueError("nth must be a non-negative integer")
    if ref is not None:
        matches = [element for element in elements if element.get("ref") == ref]
        wanted = f"ref {ref!r}"
    elif identifier is not None:
        matches = [element for element in elements if element.get("identifier") == identifier]
        wanted = f"identifier {identifier!r}"
    else:
        matches = [element for element in elements if element.get("label") == label]
        if not matches:
            folded = label.casefold().strip()
            matches = [element for element in elements
                       if folded and folded == str(element.get("label", "")).casefold().strip()]
        wanted = f"label {label!r}"
    if not matches:
        hint = ""
        if label is not None:
            folded = label.casefold()
            near = [element for element in elements if folded and folded in str(element.get("label", "")).casefold()]
            if near:
                hint = " Similar: " + "; ".join(_describe(element) for element in near[:8]) + "."
        raise ValueError(f"No element on screen has {wanted}.{hint} Read state compact again; the screen may have changed.")
    if len(matches) > 1 and nth is None:
        listed = "; ".join(f"[{index}] {_describe(element)}" for index, element in enumerate(matches[:10]))
        raise ValueError(f"{len(matches)} elements have {wanted}: {listed}. Pass nth or a ref to pick one.")
    if nth is not None and nth >= len(matches):
        raise ValueError(f"nth {nth} is out of range: {len(matches)} elements have {wanted}")
    return matches[nth or 0]
