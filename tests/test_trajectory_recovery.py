from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bridge_trajectory_recovery", ROOT / "scripts/antigravity_bridge.py")
bridge = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bridge
spec.loader.exec_module(bridge)


def session(token="old", port=12345):
    return bridge.AntigravitySession(token, "", 0, port, 0, "", "")


def http_error(status, message=""):
    body = json.dumps({"code": "unknown", "message": message}).encode()
    return urllib.error.HTTPError("http://127.0.0.1/rpc", status, "failure", {}, io.BytesIO(body))


class TrajectoryRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="abc-trajectory-recovery-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.journal_path = str(self.root / "requests.sqlite3")
        self.addCleanup(bridge._GLOBAL_CIRCUIT_BREAKER.reset)

    def rpc_mocks(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(bridge, "get_session_info", return_value=session()))
        policy = bridge.ModelPolicyResult(bridge.DEFAULT_AGY_MODEL, "test", "offline", "MODEL_PLACEHOLDER_M318")
        stack.enter_context(patch.object(bridge, "resolve_model_policy", return_value=policy))
        start = stack.enter_context(patch.object(bridge, "new_cascade", return_value={"cascadeId": "server-id"}))
        send = stack.enter_context(patch.object(bridge, "send_message"))
        wait = stack.enter_context(patch.object(bridge, "wait_trajectory_outcome", return_value={"matched": True, "response": "done"}))
        return start, send, wait

    def prompt(self, **kwargs):
        return bridge.run_visible_rpc_prompt("bounded task", request_id="same-request", workspace_path=str(self.root), journal_path=self.journal_path, **kwargs)

    def test_start_auth_rejection_retries_same_request_without_reading_nonexistent_id(self):
        start, send, wait = self.rpc_mocks()
        start.side_effect = [bridge.RpcError("StartCascade", 401), {"cascadeId": "recovered-id"}]
        first = self.prompt()
        self.assertEqual((first["status"], first["delivery_state"]), ("INPUT_REQUIRED", "NOT_SENT"))
        self.assertFalse(first["safe_to_fallback"])
        send.assert_not_called()
        wait.assert_not_called()
        second = self.prompt()
        self.assertEqual(second["status"], "COMPLETED")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], "recovered-id")
        self.assertEqual(start.call_count, 2)

    def test_server_acknowledged_id_is_persisted_before_send_and_used_for_wait(self):
        start, send, wait = self.rpc_mocks()

        def check_journal(cascade_id, *args, **kwargs):
            journal = bridge.RequestJournal(self.journal_path)
            with closing(journal._connect_db()) as db:
                row = db.execute("SELECT cascade_id,state FROM requests WHERE request_id='same-request'").fetchone()
            self.assertEqual(row, ("server-id", "DELIVERING"))
            self.assertEqual(cascade_id, "server-id")

        send.side_effect = check_journal
        result = self.prompt()
        self.assertNotEqual(start.call_args.kwargs["cascade_id"], "server-id")
        self.assertEqual(wait.call_args.args[0], "server-id")
        self.assertEqual(result["cascade_id"], "server-id")

    def test_post_send_missing_trajectory_is_diagnostic_and_never_resends(self):
        start, send, wait = self.rpc_mocks()
        wait.side_effect = bridge.RpcError("GetCascadeTrajectory", 500, trajectory_missing=True)
        for _ in range(2):
            result = self.prompt()
            self.assertEqual(result["delivery_state"], "DELIVERY_UNKNOWN")
            self.assertEqual(result["error_code"], "trajectory_not_found")
            self.assertEqual(result["http_status"], 500)
            self.assertFalse(result["safe_to_fallback"])
            self.assertEqual(result["cascade_id"], "server-id")
        self.assertEqual(start.call_count, 1)
        self.assertEqual(send.call_count, 1)

    def test_read_auth_failure_after_send_remains_fenced(self):
        start, send, wait = self.rpc_mocks()
        wait.side_effect = bridge.RpcError("GetCascadeTrajectory", 403)
        first = self.prompt()
        second = self.prompt()
        self.assertEqual(first["delivery_state"], "INPUT_REQUIRED")
        self.assertFalse(second["safe_to_fallback"])
        self.assertEqual(start.call_count, 1)
        self.assertEqual(send.call_count, 1)

    def test_legacy_unknown_missing_id_is_not_reset(self):
        start, send, wait = self.rpc_mocks()
        journal = bridge.RequestJournal(self.journal_path)
        fingerprint = bridge.request_fingerprint("bounded task", "", "", str(self.root.resolve()), "", "")
        journal.claim("same-request", fingerprint)
        journal.prepare_delivery("same-request", "legacy-missing", "marker")
        journal.finish("same-request", {"delivery_state": "DELIVERY_UNKNOWN", "cascade_id": "legacy-missing", "marker": "marker"})
        wait.side_effect = bridge.RpcError("GetCascadeTrajectory", 500, trajectory_missing=True)
        result = self.prompt()
        self.assertEqual(result["cascade_id"], "legacy-missing")
        self.assertEqual(result["delivery_state"], "DELIVERY_UNKNOWN")
        start.assert_not_called()
        send.assert_not_called()

    def test_missing_trajectory_error_discards_sensitive_server_payload(self):
        error = http_error(500, "trajectory not found (error ID: x); secret-token")
        with patch.object(bridge.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(bridge.RpcError) as caught:
                bridge.get_trajectory("missing", session=session())
        self.assertEqual(caught.exception.error_code, "trajectory_not_found")
        self.assertIn("trajectory not found", str(caught.exception))
        self.assertNotIn("secret-token", str(caught.exception))

    def test_generic_500_is_not_misclassified(self):
        with patch.object(bridge.urllib.request, "urlopen", side_effect=http_error(500, "unrelated error")):
            with self.assertRaises(bridge.RpcError) as caught:
                bridge.get_trajectory("missing", session=session())
        self.assertEqual(caught.exception.error_code, "rpc_http_error")

    def test_read_only_auth_rediscovery_is_bounded_and_keeps_deadline(self):
        deadline = time.monotonic() + 5
        with patch.object(bridge, "get_session_info", return_value=session("new", 23456)) as discovery, patch.object(
            bridge.urllib.request, "urlopen", side_effect=[http_error(401), http_error(403)]
        ) as urlopen:
            with self.assertRaises(bridge.RpcError):
                bridge.get_trajectory("id", session=session(), deadline=deadline)
        self.assertEqual(discovery.call_count, 1)
        self.assertEqual(urlopen.call_count, 2)
        self.assertIn(":23456/", urlopen.call_args.args[0].full_url)
        self.assertLessEqual(urlopen.call_args.kwargs["timeout"], 5)

    def test_unchanged_auth_session_does_not_retry(self):
        with patch.object(bridge, "get_session_info", return_value=session()), patch.object(
            bridge.urllib.request, "urlopen", side_effect=http_error(401)
        ) as urlopen:
            with self.assertRaises(bridge.RpcError):
                bridge.get_trajectory("id", session=session())
        self.assertEqual(urlopen.call_count, 1)

    def test_mutating_rpc_is_never_automatically_retried(self):
        for method in ("StartCascade", "SendUserCascadeMessage"):
            with self.subTest(method=method), patch.object(bridge, "get_session_info") as discovery, patch.object(
                bridge.urllib.request, "urlopen", side_effect=http_error(401)
            ) as urlopen:
                with self.assertRaises(bridge.RpcError):
                    bridge.invoke_rpc(method, {}, session())
                discovery.assert_not_called()
                self.assertEqual(urlopen.call_count, 1)

    def test_hub_language_server_token_is_accepted_without_accepting_other_apps(self):
        token = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        for ide_name in ("hub", '"hub"', "hub-other", "other"):
            command = f'language_server.exe --standalone --override_ide_name {ide_name} --csrf_token {token}'
            completed = type("Completed", (), {"returncode": 0, "stdout": command})()
            with self.subTest(ide_name=ide_name), patch.object(bridge.subprocess, "run", return_value=completed):
                actual = bridge.live_process_csrf_token(123, "Windows")
                self.assertEqual(actual, token if ide_name in ("hub", '"hub"') else "")


if __name__ == "__main__":
    unittest.main()
