"""Unit tests for exact Turnstile checkbox targeting."""

import json
import unittest
from unittest.mock import MagicMock, patch

import flaresolverr_service as service
import turnstile_click as tc


def _challenge_iframe(backend_id: int, frame_id: str = "F1") -> dict:
    return {
        "nodeName": "IFRAME",
        "backendNodeId": backend_id,
        "frameId": frame_id,
        "attributes": [
            "src",
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/g/turnstile/f/abc",
        ],
        "children": [],
    }


def _iframe_node(backend_id: int, src: str) -> dict:
    return {
        "nodeName": "IFRAME",
        "backendNodeId": backend_id,
        "frameId": f"F{backend_id}",
        "attributes": ["src", src],
        "children": [],
    }


def _checkbox_node(backend_id: int) -> dict:
    return {
        "nodeName": "INPUT",
        "nodeId": 90 + backend_id,
        "backendNodeId": backend_id,
        "attributes": ["type", "checkbox"],
        "children": [],
    }


def _frame_dom(children: list) -> dict:
    return {
        "nodeName": "#document",
        "children": [
            {
                "nodeName": "HTML",
                "children": [{"nodeName": "BODY", "children": children}],
            }
        ],
    }


def _probe_driver(page_dom: dict, iframe_border=None):
    driver = MagicMock()
    driver.capabilities = {"goog:chromeOptions": {"debuggerAddress": "127.0.0.1:1234"}}

    def cdp(method, params):
        if method == "DOM.getDocument":
            return {"root": page_dom}
        if method == "DOM.getBoxModel":
            return {"model": {"border": iframe_border}}
        raise AssertionError(f"unexpected page-session CDP call: {method}")

    driver.execute_cdp_cmd.side_effect = cdp
    return driver


class _FakeWS:
    def __init__(self, handlers):
        self._handlers = handlers
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def send(self, payload):
        self.sent.append(json.loads(payload))

    def recv(self, timeout=2):
        message = self.sent[-1]
        result = self._handlers[message["method"]](message.get("params") or {})
        return json.dumps({"id": message["id"], "result": result})


def _response(payload):
    return MagicMock(json=lambda: payload)


class TestTurnstileLocator(unittest.TestCase):
    def test_none_without_debugger_address(self):
        driver = MagicMock()
        driver.capabilities = {}
        driver.execute_cdp_cmd.return_value = {
            "root": {"nodeName": "#document", "children": [_challenge_iframe(5)]}
        }

        self.assertIsNone(tc.locate_turnstile(driver))

    def test_none_without_frame_target(self):
        driver = _probe_driver({"nodeName": "#document", "children": [_challenge_iframe(5)]})

        with patch.object(tc.requests, "get", return_value=_response([{"id": "OTHER"}])):
            self.assertIsNone(tc.locate_turnstile(driver))

    def test_none_on_listing_failure(self):
        driver = _probe_driver({"nodeName": "#document", "children": [_challenge_iframe(5)]})

        with patch.object(tc.requests, "get", side_effect=OSError("connection refused")):
            self.assertIsNone(tc.locate_turnstile(driver))

    def test_returns_checkbox_viewport_coordinates(self):
        page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5)]}
        driver = _probe_driver(page_dom, [100, 50, 400, 50, 400, 115, 100, 115])
        ws = _FakeWS(
            {
                "DOM.getDocument": lambda params: {"root": _frame_dom([_checkbox_node(60)])},
                "DOM.resolveNode": lambda params: {"object": {"objectId": "obj1"}},
                "Runtime.callFunctionOn": lambda params: {
                    "result": {"value": {"checked": False, "disabled": False}}
                },
                "DOM.getBoxModel": lambda params: {
                    "model": {"content": [9, 20, 182, 20, 182, 44, 9, 44]}
                },
            }
        )

        with (
            patch.object(tc.requests, "get", return_value=_response([{"id": "F1", "webSocketDebuggerUrl": "ws://x"}])),
            patch.object(tc, "connect", return_value=ws),
        ):
            self.assertEqual((195.5, 82.0), tc.locate_turnstile(driver))

    def test_false_when_checkbox_is_checked_or_disabled(self):
        for state in (
            {"checked": True, "disabled": False},
            {"checked": False, "disabled": True},
        ):
            with self.subTest(state=state):
                page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5)]}
                driver = _probe_driver(page_dom)
                ws = _FakeWS(
                    {
                        "DOM.getDocument": lambda params: {"root": _frame_dom([_checkbox_node(60)])},
                        "DOM.resolveNode": lambda params: {"object": {"objectId": "obj1"}},
                        "Runtime.callFunctionOn": lambda params, value=state: {"result": {"value": value}},
                    }
                )
                with (
                    patch.object(tc.requests, "get", return_value=_response([{"id": "F1", "webSocketDebuggerUrl": "ws://x"}])),
                    patch.object(tc, "connect", return_value=ws),
                ):
                    self.assertIs(tc.locate_turnstile(driver), False)

    def test_false_when_frame_has_no_checkbox(self):
        page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5)]}
        driver = _probe_driver(page_dom)
        ws = _FakeWS(
            {"DOM.getDocument": lambda params: {"root": _frame_dom([{"nodeName": "DIV", "children": []}])}}
        )

        with (
            patch.object(tc.requests, "get", return_value=_response([{"id": "F1", "webSocketDebuggerUrl": "ws://x"}])),
            patch.object(tc, "connect", return_value=ws),
        ):
            self.assertIs(tc.locate_turnstile(driver), False)

    def test_none_when_websocket_fails(self):
        page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5)]}
        driver = _probe_driver(page_dom)

        with (
            patch.object(tc.requests, "get", return_value=_response([{"id": "F1", "webSocketDebuggerUrl": "ws://x"}])),
            patch.object(tc, "connect", side_effect=OSError("ws refused")),
        ):
            self.assertIsNone(tc.locate_turnstile(driver))

    def test_ignores_non_challenge_iframes(self):
        page_dom = {
            "nodeName": "#document",
            "children": [_iframe_node(10, "https://challenges.cloudflare.com/report/feedback")],
        }
        driver = _probe_driver(page_dom)

        with (
            patch.object(tc.requests, "get", return_value=_response([{"id": "F10", "webSocketDebuggerUrl": "ws://x"}])),
            patch.object(tc, "connect") as connect_mock,
        ):
            self.assertIsNone(tc.locate_turnstile(driver))
            connect_mock.assert_not_called()

    def test_continues_after_broken_checkbox(self):
        page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5)]}
        driver = _probe_driver(page_dom, [100, 50, 400, 50, 400, 115, 100, 115])

        def resolve(params):
            if params.get("backendNodeId") == 60:
                raise RuntimeError("detached input")
            return {"object": {"objectId": "obj61"}}

        ws = _FakeWS(
            {
                "DOM.getDocument": lambda params: {
                    "root": _frame_dom([_checkbox_node(60), _checkbox_node(61)])
                },
                "DOM.resolveNode": resolve,
                "Runtime.callFunctionOn": lambda params: {
                    "result": {"value": {"checked": False, "disabled": False}}
                },
                "DOM.getBoxModel": lambda params: {
                    "model": {"content": [9, 20, 182, 20, 182, 44, 9, 44]}
                },
            }
        )

        with (
            patch.object(tc.requests, "get", return_value=_response([{"id": "F1", "webSocketDebuggerUrl": "ws://x"}])),
            patch.object(tc, "connect", return_value=ws),
        ):
            self.assertEqual((195.5, 82.0), tc.locate_turnstile(driver))


class TestClickVerifyIntegration(unittest.TestCase):
    def test_cdp_result_suppresses_keyboard_fallback(self):
        driver = MagicMock()
        driver.find_element.side_effect = RuntimeError("button absent")
        with (
            patch.object(service, "click_turnstile", return_value=True),
            patch.object(service, "ActionChains") as actions_mock,
            patch.object(service.time, "sleep"),
        ):
            service.click_verify(driver)

        actions_mock.assert_not_called()
        driver.switch_to.default_content.assert_called_once_with()

    def test_keyboard_fallback_remains_available(self):
        driver = MagicMock()
        driver.find_element.side_effect = RuntimeError("button absent")
        with (
            patch.object(service, "click_turnstile", return_value=False),
            patch.object(service, "ActionChains") as actions_mock,
            patch.object(service.time, "sleep"),
        ):
            service.click_verify(driver, num_tabs=2)

        actions_mock.assert_called_once_with(driver)
        driver.switch_to.default_content.assert_called_once_with()


class TestTurnstileClick(unittest.TestCase):
    def test_uses_exact_probe_coordinates(self):
        driver = MagicMock()
        clicks = []
        with (
            patch.object(tc, "_document_root", return_value={}),
            patch.object(tc, "locate_turnstile", return_value=(123.0, 45.0)),
            patch.object(tc, "_human_click", side_effect=lambda current, x, y: clicks.append((x, y))),
        ):
            self.assertTrue(tc.click_turnstile(driver, ready_timeout=1))
        self.assertEqual([(123.0, 45.0)], clicks)

    def test_suppresses_blind_click_when_widget_is_not_interactive(self):
        driver = MagicMock()
        ticks = iter([0, 0, 2])
        with (
            patch.object(tc.time, "time", side_effect=lambda: next(ticks)),
            patch.object(tc.time, "sleep"),
            patch.object(tc, "_document_root", return_value={}),
            patch.object(tc, "locate_turnstile", return_value=False),
            patch.object(tc, "_human_click") as click_mock,
        ):
            self.assertTrue(tc.click_turnstile(driver, ready_timeout=1))
            click_mock.assert_not_called()

    def test_uses_geometry_fallback_when_probe_is_unavailable(self):
        driver = MagicMock()
        rect = (10, 20, 310, 85)
        clicks = []
        ticks = iter([0, 0, 1])
        with (
            patch.object(tc.time, "time", side_effect=lambda: next(ticks)),
            patch.object(tc.time, "sleep"),
            patch.object(tc, "_document_root", return_value={}),
            patch.object(tc, "locate_turnstile", return_value=None),
            patch.object(tc, "_visible_turnstile_rect", return_value=(7, rect)),
            patch.object(tc, "_iframe_rect", return_value=rect),
            patch.object(tc, "_human_click", side_effect=lambda current, x, y: clicks.append((x, y))),
        ):
            self.assertTrue(tc.click_turnstile(driver, ready_timeout=10))
        self.assertEqual(1, len(clicks))

    def test_scans_document_once_per_iteration(self):
        shared_root = {"nodeName": "#document", "children": []}
        scans = []
        seen = []
        driver = MagicMock()
        driver.capabilities = {}

        def cdp(method, params):
            if method == "DOM.getDocument":
                scans.append(1)
                return {"root": shared_root}
            raise AssertionError(method)

        driver.execute_cdp_cmd.side_effect = cdp
        ticks = iter([0, 1, 2, 3])
        with (
            patch.object(tc.time, "time", side_effect=lambda: next(ticks)),
            patch.object(tc.time, "sleep"),
            patch.object(tc, "_visible_turnstile_rect", side_effect=lambda current, root=None: seen.append(root) or (None, None)),
        ):
            self.assertFalse(tc.click_turnstile(driver, ready_timeout=3))

        self.assertGreaterEqual(len(scans), 2)
        self.assertEqual(len(scans), len(seen))
        self.assertTrue(all(root is shared_root for root in seen))


if __name__ == "__main__":
    unittest.main()
