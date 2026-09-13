from __future__ import annotations

import importlib.util
import io
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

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
        fake.latest_planner_response_text = lambda trajectory: trajectory.get("response", "")
        fake.latest_error_text = lambda trajectory: trajectory.get("error", "")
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
            result = module.wait_trajectory_outcome("c1", "DONE", timeout_seconds=90, poll_interval_seconds=1)
        self.assertTrue(result["matched"])
        self.assertEqual(result["supervisorState"], "DONE")

    def test_ambiguous_delivery_never_allows_write_handoff(self):
        fake = self.fake_bridge()
        fake.get_trajectory = lambda *args, **kwargs: {"steps": [], "response": ""}
        module = load_v2(fake)
        module._SUPERVISOR_BY_CASCADE["c1"] = {"state": "STALLED", "remote_may_resume": True}
        facts = module._handoff_facts(
            {
                "delivery_state": "DELIVERY_UNKNOWN",
                "cascade_id": "c1",
                "safe_to_fallback": False,
            }
        )
        self.assertTrue(facts["may_handoff_read"])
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
