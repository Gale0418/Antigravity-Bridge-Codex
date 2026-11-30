from __future__ import annotations

import importlib.util
import io
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_v2(fake_bridge):
    sys.modules["antigravity_bridge"] = fake_bridge
    spec = importlib.util.spec_from_file_location(
        "antigravity_bridge_v2", REPO_ROOT / "scripts" / "antigravity_bridge_v2.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ProgressWatchdogTests(unittest.TestCase):
    class FakeStdin:
        def write(self, _value):
            return None

        def flush(self):
            return None

        def close(self):
            return None

    class FakeProcess:
        def __init__(self, output, delay=0.0):
            self.stdin = ProgressWatchdogTests.FakeStdin()
            self.stdout = self.SlowStdout(output, delay)
            self.stopped = False

        class SlowStdout(io.StringIO):
            def __init__(self, output, delay):
                super().__init__(output)
                self.delay = delay

            def readline(self, *args, **kwargs):
                if self.delay:
                    time.sleep(self.delay)
                return super().readline(*args, **kwargs)

        def poll(self):
            return 0 if self.stopped else None

        def wait(self, timeout=None):
            self.stopped = True
            return 0

        def kill(self):
            self.stopped = True

    def fake_bridge(self):
        fake = types.SimpleNamespace()
        fake.HealthState = types.SimpleNamespace(INPUT_REQUIRED="INPUT_REQUIRED")
        fake.classify_predispatch_failure = lambda _error: "ERROR"
        fake.latest_planner_response_text = lambda trajectory, turn_marker="": trajectory.get("response", "")
        fake.latest_error_text = lambda trajectory, turn_marker="": trajectory.get("error", "")
        fake.run_prompt = lambda *args, **kwargs: {
            "status": "ACCEPTED_PENDING",
            "delivery_state": "ACCEPTED_PENDING",
            "cascade_id": "c1",
            "safe_to_fallback": False,
        }
        fake.main = lambda argv=None: 0
        return fake

    def test_progress_refreshes_idle_watchdog(self):
        fake = self.fake_bridge()
        trajectories = iter([
            {"steps": [{"type": "SEARCH"}], "response": ""},
            {"steps": [{"type": "SEARCH"}, {"type": "TOOL"}], "response": ""},
            {"steps": [{"type": "SEARCH"}, {"type": "TOOL"}], "response": "DONE"},
        ])
        fake.get_trajectory = lambda *args, **kwargs: next(trajectories)
        module = load_v2(fake)
        clock = iter([0, 0, 0, 80, 80, 80, 160, 160, 160, 160])
        with patch.object(module.time, "monotonic", side_effect=lambda: next(clock)), patch.object(
            module.time, "sleep", return_value=None
        ):
            result = module.wait_trajectory_outcome("c1", "DONE", timeout_seconds=300, poll_interval_seconds=1)
        self.assertTrue(result["matched"])
        self.assertEqual(result["supervisorState"], "DONE")

    def test_continuation_ignores_previous_turn_error(self):
        fake = self.fake_bridge()
        fake.latest_planner_response_text = lambda trajectory, marker="": (
            trajectory.get("response", "") if marker in trajectory.get("turn_markers", []) else ""
        )
        fake.latest_error_text = lambda trajectory, marker="": (
            trajectory.get("error", "") if marker in trajectory.get("turn_markers", []) else ""
        )
        trajectories = iter([
            {"steps": [{"type": "ERROR"}], "error": "Verification Required"},
            {"steps": [{"type": "ERROR"}, {"type": "USER"}, {"type": "PLANNER"}],
             "error": "", "response": "OK MARKER", "turn_markers": ["MARKER"]},
        ])
        fake.get_trajectory = lambda *args, **kwargs: next(trajectories)
        module = load_v2(fake)
        result = module.wait_trajectory_outcome(
            "cascade-continuation", "MARKER", timeout_seconds=1,
            poll_interval_seconds=0.01, turn_marker="MARKER",
        )
        self.assertTrue(result["matched"])
        self.assertEqual(result["supervisorState"], "DONE")

    def test_equal_length_current_turn_text_is_progress(self):
        fake = self.fake_bridge()
        module = load_v2(fake)
        first, first_metrics = module._meaningful_signature({"steps": [], "response": "AAAA"})
        second, second_metrics = module._meaningful_signature({"steps": [], "response": "BBBB"})
        self.assertEqual(first_metrics, second_metrics)
        self.assertNotEqual(first, second)

    def test_continuation_signature_excludes_prior_turn_content(self):
        fake = self.fake_bridge()
        fake.latest_planner_response_text = lambda trajectory, marker="": (
            trajectory.get("response", "") if marker in trajectory.get("turn_markers", []) else ""
        )
        fake.latest_error_text = lambda trajectory, marker="": (
            trajectory.get("error", "") if marker in trajectory.get("turn_markers", []) else ""
        )
        module = load_v2(fake)
        old_error = {"steps": [{"type": "OLD_ERROR"}], "error": "OLD ERROR", "turn_markers": []}
        changed_old_error = {"steps": [{"type": "OLD_ERROR"}], "error": "NEW ERROR", "turn_markers": []}
        first, first_metrics = module._meaningful_signature(old_error, "CURRENT")
        second, second_metrics = module._meaningful_signature(changed_old_error, "CURRENT")
        self.assertEqual(first_metrics, second_metrics)
        self.assertEqual(first, second)

    def test_new_continuation_resets_cached_idle_history(self):
        fake = self.fake_bridge()
        fake.latest_planner_response_text = lambda trajectory, marker="": (
            trajectory.get("response", "") if marker in trajectory.get("turn_markers", []) else ""
        )
        fake.latest_error_text = lambda trajectory, marker="": (
            trajectory.get("error", "") if marker in trajectory.get("turn_markers", []) else ""
        )
        fake.get_trajectory = lambda *args, **kwargs: {
            "steps": [], "response": "DONE", "turn_markers": ["NEW"]
        }
        module = load_v2(fake)
        module._SUPERVISOR_BY_CASCADE["continued"] = {
            "turn_marker": "OLD",
            "signature": "old-turn-signature",
            "last_progress_monotonic": 0.0,
            "ewma_gap_seconds": 500.0,
            "progress_count": 42,
        }
        with patch.object(module, "_RustSupervisor", return_value=types.SimpleNamespace(
            observe=lambda *args, **kwargs: "", close=lambda **kwargs: None
        )), patch.object(module.time, "monotonic", side_effect=[1000.0, 1000.0, 1001.0]):
            result = module.wait_trajectory_outcome(
                "continued", "DONE", timeout_seconds=90, turn_marker="NEW"
            )
        self.assertTrue(result["matched"])
        cached = module._SUPERVISOR_BY_CASCADE["continued"]
        self.assertEqual(cached["turn_marker"], "NEW")
        self.assertEqual(cached["progress_count"], 1)
        self.assertIsNone(cached["ewma_gap_seconds"])

    def test_expired_response_deadline_does_not_dispatch_rpc(self):
        fake = self.fake_bridge()
        fake.get_trajectory = lambda *args, **kwargs: self.fail("RPC must not start after the response deadline")
        module = load_v2(fake)
        rust = types.SimpleNamespace(observe=lambda *args, **kwargs: "", close=lambda **kwargs: None)
        with patch.object(module, "_RustSupervisor", return_value=rust), patch.object(
            module.time, "monotonic", side_effect=[10.0, 11.0]
        ):
            result = module.wait_trajectory_outcome("expired", "DONE", timeout_seconds=1)
        self.assertEqual(result["supervisorState"], "ACTIVE_PENDING")
        self.assertTrue(result["timedOut"])

    def test_already_expired_absolute_deadline_does_not_get_extra_budget(self):
        fake = self.fake_bridge()
        fake.get_trajectory = lambda *args, **kwargs: self.fail("expired caller deadline must not dispatch RPC")
        module = load_v2(fake)
        rust = types.SimpleNamespace(observe=lambda *args, **kwargs: "", close=lambda **kwargs: None)
        rust_factory = Mock(return_value=rust)
        with patch.object(module, "_RustSupervisor", rust_factory), patch.object(
            module.time, "monotonic", side_effect=[10.0, 10.0]
        ):
            result = module.wait_trajectory_outcome("expired-absolute", "DONE", deadline=9.0)
        self.assertEqual(result["supervisorState"], "ACTIVE_PENDING")
        self.assertTrue(result["timedOut"])
        rust_factory.assert_not_called()

    def test_rpc_deadline_is_capped_by_response_deadline(self):
        fake = self.fake_bridge()
        observed_deadlines = []

        def get_trajectory(*args, **kwargs):
            observed_deadlines.append(kwargs["deadline"])
            return {"steps": [], "response": "DONE"}

        fake.get_trajectory = get_trajectory
        module = load_v2(fake)
        rust = types.SimpleNamespace(observe=lambda *args, **kwargs: "", close=lambda **kwargs: None)
        with patch.object(module, "_RustSupervisor", return_value=rust), patch.object(
            module.time, "monotonic", side_effect=[10.0, 99.0, 99.5]
        ):
            result = module.wait_trajectory_outcome("near-deadline", "DONE", timeout_seconds=90)
        self.assertTrue(result["matched"])
        self.assertEqual(observed_deadlines, [100.0])

    def test_short_response_slice_keeps_ninety_second_idle_threshold(self):
        fake = self.fake_bridge()
        fake.get_trajectory = lambda *args, **kwargs: {"steps": [], "response": ""}
        module = load_v2(fake)
        rust = types.SimpleNamespace(observe=lambda *args, **kwargs: "STALLED", close=lambda **kwargs: None)
        clock = iter([0.0, 0.0, 0.0, 0.0, 1.0])
        sleeper = Mock()
        with patch.object(module, "_RustSupervisor", return_value=rust), patch.object(
            module.time, "monotonic", side_effect=lambda: next(clock)
        ), patch.object(module.time, "sleep", sleeper):
            result = module.wait_trajectory_outcome("short-slice", "DONE", timeout_seconds=1)
        self.assertEqual(module._adaptive_idle_seconds(None), 90.0)
        self.assertEqual(result["supervisorState"], "ACTIVE_PENDING")
        sleeper.assert_called_once_with(1.0)

    def test_rust_telemetry_does_not_override_equal_length_python_progress(self):
        fake = self.fake_bridge()
        trajectories = iter([
            {"steps": [], "response": "AAAA"},
            {"steps": [], "response": "BBBB"},
        ])
        fake.get_trajectory = lambda *args, **kwargs: next(trajectories)
        module = load_v2(fake)
        rust = types.SimpleNamespace(observe=lambda *args, **kwargs: "QUIET", close=lambda **kwargs: None)
        clock = iter([0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0])
        with patch.object(module, "_RustSupervisor", return_value=rust), patch.object(
            module.time, "monotonic", side_effect=lambda: next(clock)
        ), patch.object(module.time, "sleep", return_value=None):
            with self.assertRaises(StopIteration):
                module.wait_trajectory_outcome("same-length", "DONE", timeout_seconds=90, poll_interval_seconds=1)
        cached = module._SUPERVISOR_BY_CASCADE["same-length"]
        self.assertEqual(cached["state"], "ACTIVE")
        self.assertEqual(cached["rust_telemetry_state"], "QUIET")

    def test_ambiguous_delivery_never_allows_write_handoff(self):
        fake = self.fake_bridge()
        fake.get_trajectory = lambda *args, **kwargs: {"steps": [], "response": ""}
        module = load_v2(fake)
        for delivery in ("DELIVERY_UNKNOWN", "AGY_FALLBACK_PENDING"):
            module._SUPERVISOR_BY_CASCADE["c1"] = {"state": "STALLED", "remote_may_resume": True}
            facts = module._handoff_facts(
                {
                    "delivery_state": delivery,
                    "cascade_id": "c1",
                    "safe_to_fallback": False,
                }
            )
            self.assertTrue(facts["may_handoff_read"])
            self.assertFalse(facts["may_handoff_write"])
            self.assertTrue(facts["remote_may_resume"])

    def test_not_sent_cannot_handoff_while_prior_remote_work_may_resume(self):
        fake = self.fake_bridge()
        module = load_v2(fake)
        module._SUPERVISOR_BY_CASCADE["c1"] = {"state": "STALLED", "remote_may_resume": True}
        facts = module._handoff_facts(
            {"delivery_state": "NOT_SENT", "cascade_id": "c1", "safe_to_fallback": True}
        )
        self.assertFalse(facts["may_handoff_write"])
        self.assertTrue(facts["remote_may_resume"])

    def test_rust_supervisor_tries_next_candidate_after_bad_handshake(self):
        module = load_v2(self.fake_bridge())
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / "first"
            second = Path(temp) / "second"
            first.touch()
            second.touch()
            bad = self.FakeProcess("NOT_READY\n")
            good = self.FakeProcess("READY\n")
            with patch.object(module, "_rust_supervisor_candidates", return_value=[first, second]), patch.object(
                module.subprocess, "Popen", side_effect=[bad, good]
            ):
                supervisor = module._RustSupervisor(0, {"steps": 0, "response_bytes": 0, "tool_events": 0, "error_bytes": 0})
            self.assertIs(supervisor.process, good)
            supervisor.close()

    def test_rust_supervisor_silent_handshake_is_bounded(self):
        module = load_v2(self.fake_bridge())
        with tempfile.TemporaryDirectory() as temp:
            candidate = Path(temp) / "silent"
            candidate.touch()
            silent = self.FakeProcess("", delay=0.25)
            started = time.monotonic()
            with patch.object(module, "_SUPERVISOR_READ_TIMEOUT_SECONDS", 0.02, create=True), patch.object(
                module, "_rust_supervisor_candidates", return_value=[candidate]
            ), patch.object(module.subprocess, "Popen", return_value=silent):
                supervisor = module._RustSupervisor(0, {"steps": 0, "response_bytes": 0, "tool_events": 0, "error_bytes": 0})
            self.assertLess(time.monotonic() - started, 0.15)
            self.assertFalse(supervisor.available)

    def test_rust_supervisor_rejects_incomplete_state_line(self):
        module = load_v2(self.fake_bridge())
        with tempfile.TemporaryDirectory() as temp:
            candidate = Path(temp) / "state"
            candidate.touch()
            process = self.FakeProcess("READY\nSTATE \n")
            with patch.object(module, "_rust_supervisor_candidates", return_value=[candidate]), patch.object(
                module.subprocess, "Popen", return_value=process
            ):
                supervisor = module._RustSupervisor(0, {"steps": 0, "response_bytes": 0, "tool_events": 0, "error_bytes": 0})
                state = supervisor.observe(1, {"steps": 0, "response_bytes": 0, "tool_events": 0, "error_bytes": 0}, "IN_PROGRESS")
            self.assertEqual(state, "")
            supervisor.close()


if __name__ == "__main__":
    unittest.main()
