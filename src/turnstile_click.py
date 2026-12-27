"""Cloudflare Turnstile targeting through trusted CDP mouse events.

The widget iframe can live inside a closed shadow root and its DOM belongs to
an out-of-process frame. The page's pierced DOM is used to find the iframe,
then the frame target is inspected over its own DevTools websocket session.
When that exact probe isn't available, a geometry-based iframe click remains
as a fallback.
"""

import json
import logging
import random
import time
from urllib.parse import urlparse

import requests
from selenium.webdriver.chrome.webdriver import WebDriver
from websockets.sync.client import connect

logger = logging.getLogger(__name__)

TURNSTILE_IFRAME_SRC = "challenges.cloudflare.com"
TURNSTILE_FRAME_PATH = "/cdn-cgi/challenge-platform/"

_rng = random.SystemRandom()


def _node_attrs(node: dict) -> dict:
    attrs = node.get("attributes") or []
    return dict(zip(attrs[::2], attrs[1::2]))


def _iter_dom_nodes(node: dict):
    yield node
    for key in ("children", "shadowRoots"):
        for child in node.get(key) or ():
            yield from _iter_dom_nodes(child)
    content_doc = node.get("contentDocument")
    if content_doc:
        yield from _iter_dom_nodes(content_doc)


def _find_turnstile_iframes(node: dict, found: list) -> None:
    # pierce=True includes closed shadow roots, where Turnstile can hide its iframe
    for child in _iter_dom_nodes(node):
        if child.get("nodeName") == "IFRAME" and TURNSTILE_IFRAME_SRC in _node_attrs(child).get("src", ""):
            found.append(child["backendNodeId"])


def _document_root(driver: WebDriver) -> dict:
    return (driver.execute_cdp_cmd("DOM.getDocument", {"depth": -1, "pierce": True}) or {}).get("root") or {}


def _turnstile_iframes(driver: WebDriver, root: dict | None = None) -> list:
    if root is None:
        root = _document_root(driver)
    iframes = []
    _find_turnstile_iframes(root, iframes)
    return iframes


def _iframe_rect(driver: WebDriver, backend_node_id: int) -> tuple | None:
    """Returns (x0, y0, x1, y1) in viewport CSS pixels when visible."""
    try:
        quads = driver.execute_cdp_cmd("DOM.getContentQuads", {"backendNodeId": backend_node_id})["quads"]
    except Exception:
        return None
    if not quads:
        return None
    xs, ys = quads[0][0::2], quads[0][1::2]
    rect = (min(xs), min(ys), max(xs), max(ys))
    if rect[2] - rect[0] < 100 or rect[3] - rect[1] < 40:
        return None
    return rect


def _visible_turnstile_rect(driver: WebDriver, root: dict | None = None) -> tuple:
    for backend_node_id in _turnstile_iframes(driver, root):
        try:
            driver.execute_cdp_cmd("DOM.scrollIntoViewIfNeeded", {"backendNodeId": backend_node_id})
        except Exception as e:
            logger.debug("scrollIntoViewIfNeeded failed: %s", e)
        rect = _iframe_rect(driver, backend_node_id)
        if rect:
            return backend_node_id, rect
    return None, None


def _checkbox_position(rect: tuple) -> tuple:
    x0, y0, x1, y1 = rect
    if x1 - x0 < 200:
        x, y = x0 + 30, y0 + 35
    else:
        x, y = x0 + 30, (y0 + y1) / 2
    return x + _rng.uniform(-3, 3), y + _rng.uniform(-3, 3)


def _mouse_event(driver: WebDriver, event_type: str, x: float, y: float) -> None:
    driver.execute_cdp_cmd(
        "Input.dispatchMouseEvent",
        {"type": event_type, "x": x, "y": y, "button": "left", "clickCount": 1},
    )


def _human_click(driver: WebDriver, x: float, y: float) -> None:
    start_x, start_y = x - _rng.uniform(60, 120), y + _rng.uniform(-30, 30)
    steps = _rng.randint(6, 10)
    for i in range(1, steps + 1):
        progress = i / steps
        _mouse_event(
            driver,
            "mouseMoved",
            start_x + (x - start_x) * progress + _rng.uniform(-1.5, 1.5),
            start_y + (y - start_y) * progress + _rng.uniform(-1.5, 1.5),
        )
        time.sleep(_rng.uniform(0.01, 0.04))
    time.sleep(_rng.uniform(0.08, 0.2))
    _mouse_event(driver, "mousePressed", x, y)
    time.sleep(_rng.uniform(0.05, 0.12))
    _mouse_event(driver, "mouseReleased", x, y)


def _debugger_address(driver: WebDriver) -> str | None:
    try:
        caps = driver.capabilities or {}
    except Exception:
        return None
    return (caps.get("goog:chromeOptions") or {}).get("debuggerAddress")


def _frame_cdp(ws, call_id: int, method: str, params: dict | None = None) -> dict:
    ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
    while True:
        reply = json.loads(ws.recv(timeout=2))
        if reply.get("id") == call_id:
            if "error" in reply:
                raise RuntimeError(f"{method}: {reply['error']}")
            return reply.get("result") or {}


def _is_challenge_iframe(node: dict) -> bool:
    if node.get("nodeName") != "IFRAME":
        return False
    parsed = urlparse(_node_attrs(node).get("src", ""))
    return parsed.hostname == TURNSTILE_IFRAME_SRC and TURNSTILE_FRAME_PATH in parsed.path


def _checkbox_state(ws, node_ref: int, key: str, call_id: int) -> tuple:
    resolved = _frame_cdp(ws, call_id, "DOM.resolveNode", {key: node_ref})
    object_id = (resolved.get("object") or {}).get("objectId")
    if not object_id:
        raise RuntimeError("DOM.resolveNode returned no object")
    state = _frame_cdp(
        ws,
        call_id + 1,
        "Runtime.callFunctionOn",
        {
            "objectId": object_id,
            "functionDeclaration": "function(){return {checked:!!this.checked,disabled:!!this.disabled}}",
            "returnByValue": True,
        },
    )
    value = (state.get("result") or {}).get("value") or {}
    return bool(value.get("checked")), bool(value.get("disabled")), call_id + 2


def _frame_checkbox_position(driver: WebDriver, ws, frame_node: dict) -> tuple | bool:
    """Returns exact viewport coordinates, or False if no checkbox is clickable."""
    frame_doc = _frame_cdp(ws, 1, "DOM.getDocument", {"depth": -1, "pierce": True}).get("root") or {}
    call_id = 2
    for node in _iter_dom_nodes(frame_doc):
        if node.get("nodeName", "").upper() != "INPUT" or _node_attrs(node).get("type", "").lower() != "checkbox":
            continue
        key = "backendNodeId" if node.get("backendNodeId") else "nodeId"
        try:
            checked, disabled, call_id = _checkbox_state(ws, node[key], key, call_id)
            if checked or disabled:
                continue
            box = _frame_cdp(ws, call_id, "DOM.getBoxModel", {key: node[key]})
            call_id += 1
        except Exception as e:
            # A detached or display:none input must not hide later checkboxes.
            logger.debug("Turnstile checkbox inspection failed: %s", e)
            continue
        content = (box.get("model") or {}).get("content")
        if not content:
            continue
        iframe_box = driver.execute_cdp_cmd("DOM.getBoxModel", {"backendNodeId": frame_node["backendNodeId"]})
        border = (iframe_box.get("model") or {}).get("border")
        if not border:
            continue
        xs, ys = content[0::2], content[1::2]
        x = min(border[0::2]) + (min(xs) + max(xs)) / 2.0
        y = min(border[1::2]) + (min(ys) + max(ys)) / 2.0
        return x, y
    return False


def locate_turnstile(driver: WebDriver, root: dict | None = None) -> tuple | bool | None:
    """Finds the real checkbox through its frame target.

    Returns exact ``(x, y)`` coordinates, ``False`` when a scanned widget is
    authoritatively non-interactive, or ``None`` when the probe is unavailable
    and the geometry fallback should be used.
    """
    if root is None:
        root = _document_root(driver)
    debugger_address = _debugger_address(driver)
    if not debugger_address:
        return None
    try:
        targets = requests.get(f"http://{debugger_address}/json/list", timeout=2).json()
    except Exception as e:
        logger.debug("Turnstile frame-target listing failed: %s", e)
        return None
    if not isinstance(targets, list):
        return None
    targets_by_id = {target.get("id"): target for target in targets if isinstance(target, dict)}
    saw_widget = False
    scanned = False
    for node in _iter_dom_nodes(root):
        if not _is_challenge_iframe(node):
            continue
        saw_widget = True
        frame_id = node.get("frameId") or (node.get("contentDocument") or {}).get("frameId")
        target = targets_by_id.get(frame_id) if frame_id else None
        ws_url = (target or {}).get("webSocketDebuggerUrl")
        if not ws_url:
            continue
        try:
            with connect(ws_url, open_timeout=1, close_timeout=1) as ws:
                result = _frame_checkbox_position(driver, ws, node)
        except Exception as e:
            logger.debug("Turnstile frame probe failed: %s", e)
            continue
        scanned = True
        if result is not False:
            return result
    return False if saw_widget and scanned else None


def click_turnstile(driver: WebDriver, ready_timeout: float = 10) -> bool:
    """Clicks Turnstile with CDP, preferring exact checkbox coordinates.

    True also means a widget was authoritatively observed in a non-interactive
    state, so callers must suppress blind keyboard fallback in that case.
    """
    deadline = time.time() + ready_timeout
    previous_rect = None
    widget_seen = False
    try:
        while time.time() < deadline:
            # Share one expensive pierced DOM scan between both targeting paths.
            root = _document_root(driver)
            location = locate_turnstile(driver, root)
            if isinstance(location, tuple):
                x, y = location
                _human_click(driver, x, y)
                logger.debug("Turnstile checkbox clicked (exact) at (%.0f, %.0f)", x, y)
                return True
            if location is False:
                widget_seen = True
            else:
                backend_node_id, rect = _visible_turnstile_rect(driver, root)
                if rect and previous_rect and max(abs(a - b) for a, b in zip(rect, previous_rect)) < 1:
                    time.sleep(_rng.uniform(1.0, 2.0))
                    rect = _iframe_rect(driver, backend_node_id) or rect
                    x, y = _checkbox_position(rect)
                    _human_click(driver, x, y)
                    logger.debug("Turnstile checkbox clicked at (%.0f, %.0f)", x, y)
                    return True
                previous_rect = rect
            time.sleep(0.4)
        if widget_seen:
            logger.debug("Turnstile widget observed without a clickable checkbox")
            return True
        logger.debug("Turnstile widget not visible or not stable")
    except Exception as e:
        logger.debug("Turnstile click failed: %s", e)
    return False
