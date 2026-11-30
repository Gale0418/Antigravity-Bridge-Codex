from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("mcp_safety_server", ROOT / "mcp" / "antigravity_bridge_server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class McpSafetyTests(unittest.TestCase):
    def request(self, name, arguments):
        return server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})

    def test_prompt_defaults_to_agy_but_allows_explicit_rpc(self):
        with patch.object(server.bridge, "run_prompt", return_value={"status": "SUCCESS"}) as prompt:
            self.request("antigravity_prompt", {"prompt": "x"})
            self.request("antigravity_prompt", {"prompt": "x", "transport": "rpc"})
        self.assertEqual([call.kwargs["transport"] for call in prompt.call_args_list], ["agy", "rpc"])

    def test_invalid_types_and_patterns_fail_before_remote_side_effects(self):
        cases = [
            ("antigravity_discover", {"show_secret": "false"}),
            ("antigravity_prompt", {"prompt": "x", "no_transcript": "false"}),
            ("antigravity_prompt", {"prompt": "x", "timeout_seconds": True}),
            ("antigravity_prompt", {"prompt": "x", "timeout_seconds": 0}),
            ("antigravity_prompt", {"prompt": "x", "auto_launch_timeout_seconds": float("nan")}),
            ("antigravity_prompt", {"prompt": "x", "transport": "other"}),
            ("antigravity_send", {"cascade_id": "c", "text": "x", "omit_requested_model": "false"}),
            ("antigravity_send", {"cascade_id": "c", "text": "x", "wait_pattern": "["}),
        ]
        for name, arguments in cases:
            with self.subTest(name=name, keys=list(arguments)), patch.object(server.bridge, "get_session_info") as discover, patch.object(
                server.bridge, "run_prompt"
            ) as prompt, patch.object(server.bridge, "send_message") as send:
                result = self.request(name, arguments)
                self.assertTrue(result["result"]["isError"])
                discover.assert_not_called()
                prompt.assert_not_called()
                send.assert_not_called()

    def test_discover_false_preserves_redaction(self):
        session = MagicMock()
        session.public_dict.return_value = {"csrf_token": "<redacted>"}
        with patch.object(server.bridge, "get_session_info", return_value=session):
            result = self.request("antigravity_discover", {"show_secret": False})
        session.public_dict.assert_called_once_with(False)
        self.assertEqual(json.loads(result["result"]["content"][0]["text"])["csrf_token"], "<redacted>")

    def test_send_scopes_response_to_new_turn(self):
        captured = {}

        def send(cascade, text, *args, **kwargs):
            captured["text"] = text

        def wait(cascade, pattern, *args, **kwargs):
            marker = kwargs["turn_marker"]
            self.assertIn(marker, captured["text"])
            trajectory = {"steps": [
                {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "plannerResponse": {"response": "OLD_MATCH"}},
                {"type": "CORTEX_STEP_TYPE_USER_INPUT", "userInput": {"text": captured["text"]}},
            ]}
            self.assertEqual(server.bridge.latest_planner_response_text(trajectory, marker), "")
            trajectory["steps"].append({"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "plannerResponse": {"response": "NEW_MATCH"}})
            response = server.bridge.latest_planner_response_text(trajectory, marker)
            return {"matched": True, "timedOut": False, "response": response}

        with patch.object(server.bridge, "get_session_info", return_value=object()), patch.object(
            server.bridge, "send_message", side_effect=send
        ), patch.object(server.bridge, "wait_trajectory_outcome", side_effect=wait):
            result = self.request("antigravity_send", {"cascade_id": "c", "text": "new question", "wait_pattern": "MATCH"})
        self.assertEqual(json.loads(result["result"]["content"][0]["text"])["response"], "NEW_MATCH")

    def test_remote_failure_is_reported_as_tool_error(self):
        with patch.object(server.bridge, "get_session_info", return_value=object()), patch.object(
            server.bridge, "send_message"
        ), patch.object(server.bridge, "wait_trajectory_outcome", return_value={"matched": False, "timedOut": False, "failure": "runtime rejected request"}):
            result = self.request("antigravity_send", {"cascade_id": "c", "text": "x"})
        self.assertTrue(result["result"]["isError"])

    def test_fallback_pending_remains_nonterminal(self):
        receipt = {"status": "ERROR", "delivery_state": "AGY_FALLBACK_PENDING", "usable": False}
        with patch.object(server.bridge, "run_prompt", return_value=receipt):
            result = self.request("antigravity_prompt", {"prompt": "x"})
        self.assertFalse(result["result"]["isError"])
