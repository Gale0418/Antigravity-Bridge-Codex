from __future__ import annotations

import importlib.util
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "scripts" / "antigravity_bridge.py"
spec = importlib.util.spec_from_file_location("antigravity_bridge_delivery_safety", MODULE_PATH)
bridge = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bridge
spec.loader.exec_module(bridge)


class DeliverySafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="antigravity-delivery-safety-")
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.journal_path = str(self.root / "journal.sqlite3")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_default_agy_respects_existing_rpc_delivery_fence(self) -> None:
        journal = bridge.RequestJournal(self.journal_path)
        journal.claim("rpc-pending", bridge.request_fingerprint("prompt", "", "", str(self.workspace.resolve()), "", ""))
        journal.prepare_delivery("rpc-pending", "existing-cascade", "original-marker", state="DELIVERING")
        journal.finish("rpc-pending", {
            "transport": "rpc", "request_id": "rpc-pending", "cascade_id": "existing-cascade",
            "status": "ACCEPTED_PENDING", "delivery_state": "ACCEPTED_PENDING", "safe_to_fallback": False,
        })
        with patch.object(bridge, "run_agy_prompt") as agy, patch.object(bridge, "run_visible_rpc_prompt") as rpc:
            result = bridge.run_prompt("prompt", request_id="rpc-pending",
                                       workspace_path=str(self.workspace), journal_path=self.journal_path)
        agy.assert_not_called()
        rpc.assert_not_called()
        self.assertEqual(result["cascade_id"], "existing-cascade")
        self.assertEqual(result["delivery_state"], "ACCEPTED_PENDING")
        self.assertFalse(result["safe_to_fallback"])

    def test_agy_timeout_remains_fenced_even_on_explicit_rpc_retry(self) -> None:
        timeout = bridge.agy_receipt(status="TIMEOUT", error_code="deadline_exceeded", timed_out=True)
        options = dict(request_id="agy-timeout", workspace_path=str(self.workspace), journal_path=self.journal_path)
        with patch.object(bridge, "run_agy_prompt", return_value=timeout) as agy, patch.object(
            bridge, "send_message"
        ) as send, patch.object(bridge, "get_session_info") as discover, patch.object(
            bridge, "resolve_model_policy", return_value=bridge.ModelPolicyResult("model", "test", "test")
        ):
            first = bridge.run_prompt("prompt", **options)
            retry = bridge.run_prompt("prompt", transport="rpc", **options)
        agy.assert_called_once()
        send.assert_not_called()
        discover.assert_not_called()
        self.assertEqual(first["delivery_state"], "DELIVERY_UNKNOWN")
        self.assertEqual(retry["delivery_state"], "DELIVERY_UNKNOWN")

    def test_expired_lane_cannot_renew_or_consume_quota(self) -> None:
        journal = bridge.RequestJournal(self.journal_path)
        lease = journal.claim_lane_lease("mission", "lane", "owner", lease_seconds=0.02, initial_quota=2)
        time.sleep(0.04)

        renewed = journal.renew_lane_lease("mission", "lane", "owner", epoch=lease["epoch"])
        consumed = journal.consume_lane_quota("mission", "lane", "owner", epoch=lease["epoch"])

        self.assertEqual(renewed["kind"], "expired")
        self.assertEqual(consumed["kind"], "expired")

    def test_project_id_is_fingerprinted_but_empty_default_stays_compatible(self) -> None:
        old_style = bridge.request_fingerprint("p", "c", "m", "w", "mission", "lane")
        explicit_empty = bridge.request_fingerprint("p", "c", "m", "w", "mission", "lane", "")
        project_a = bridge.request_fingerprint("p", "c", "m", "w", "mission", "lane", "project-a")
        project_b = bridge.request_fingerprint("p", "c", "m", "w", "mission", "lane", "project-b")
        journal = bridge.RequestJournal(self.journal_path)

        self.assertEqual(old_style, explicit_empty)
        self.assertNotEqual(project_a, project_b)
        self.assertEqual(journal.claim("same-key", project_a)["kind"], "new")
        self.assertEqual(journal.claim("same-key", project_b)["kind"], "conflict")
        self.assertEqual(journal.claim("empty-project", explicit_empty)["kind"], "new")
        self.assertEqual(journal.claim("empty-project", project_a)["kind"], "conflict")

    def test_legacy_fingerprint_rows_bind_once_to_first_project(self) -> None:
        legacy_fingerprint = bridge.request_fingerprint("prompt", "", "", "workspace", "mission", "lane")
        project_a = bridge.request_fingerprint("prompt", "", "", "workspace", "mission", "lane", "project-a")
        project_b = bridge.request_fingerprint("prompt", "", "", "workspace", "mission", "lane", "project-b")
        # Model the pre-version schema and its project-agnostic pending rows.
        with closing(sqlite3.connect(self.journal_path)) as db:
            db.execute(
                "CREATE TABLE requests (request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, "
                "state TEXT NOT NULL, cascade_id TEXT NOT NULL DEFAULT '', marker TEXT NOT NULL DEFAULT '', "
                "receipt TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)"
            )
            db.execute(
                "INSERT INTO requests(request_id,fingerprint,state,receipt,updated) VALUES(?,?,?,?,?)",
                ("legacy-claim", legacy_fingerprint, "NOT_SENT", "{}", time.time()),
            )
            db.execute(
                "INSERT INTO requests(request_id,fingerprint,state,receipt,updated) VALUES(?,?,?,?,?)",
                ("legacy-fallback", legacy_fingerprint, "NOT_SENT", "{}", time.time()),
            )
            db.commit()

        journal = bridge.RequestJournal(self.journal_path)
        claimed = journal.claim("legacy-claim", project_a, legacy_fingerprint)
        reserved = journal.reserve_agy_dispatch(
            "legacy-fallback",
            project_a,
            {"status": "AGY_FALLBACK_PENDING", "delivery_state": "AGY_FALLBACK_PENDING"},
            legacy_fingerprint,
        )
        self.assertEqual(claimed["kind"], "retry")
        self.assertEqual(reserved["kind"], "reserved")
        self.assertEqual(journal.claim("legacy-claim", project_b, legacy_fingerprint)["kind"], "conflict")
        self.assertEqual(journal.claim("legacy-fallback", project_b, legacy_fingerprint)["kind"], "conflict")
        with bridge.closing(journal._connect_db()) as db:
            versions = db.execute(
                "SELECT fingerprint,fingerprint_version FROM requests WHERE request_id IN (?,?) ORDER BY request_id",
                ("legacy-claim", "legacy-fallback"),
            ).fetchall()
        self.assertEqual(versions, [(project_a, 1), (project_a, 1)])

    def test_concurrent_open_migrates_legacy_journal_once(self) -> None:
        with closing(sqlite3.connect(self.journal_path)) as db:
            db.execute(
                "CREATE TABLE requests (request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, "
                "state TEXT NOT NULL, cascade_id TEXT NOT NULL DEFAULT '', marker TEXT NOT NULL DEFAULT '', "
                "receipt TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)"
            )
            db.commit()

        start = threading.Barrier(8)
        errors: list[BaseException] = []

        def open_legacy_journal() -> None:
            try:
                start.wait(timeout=5)
                bridge.RequestJournal(self.journal_path)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=open_legacy_journal) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        with closing(sqlite3.connect(self.journal_path)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(requests)")}
        self.assertIn("fingerprint_version", columns)

    def test_expired_lane_authorization_requires_new_claim_epoch(self) -> None:
        journal = bridge.RequestJournal(self.journal_path)
        with patch.object(bridge.time, "time", return_value=100.0):
            lease = journal.claim_lane_lease(
                "mission", "lane", "owner", lease_seconds=5.0, initial_quota=2
            )
        with patch.object(bridge.time, "time", return_value=106.0):
            expired = journal.authorize_lane_prompt(
                "mission", "lane", "owner", epoch=lease["epoch"], quota=2
            )

        self.assertFalse(expired["authorized"])
        self.assertEqual(expired["status"], "LEASE_EXPIRED")
        self.assertEqual(expired["epoch"], lease["epoch"])
        taken_over = journal.claim_lane_lease(
            "mission", "lane", "owner", lease_seconds=30.0, initial_quota=2,
            epoch=lease["epoch"],
        )
        self.assertEqual(taken_over["kind"], "taken_over")
        self.assertGreater(taken_over["epoch"], lease["epoch"])
        authorized = journal.authorize_lane_prompt(
            "mission", "lane", "owner", epoch=taken_over["epoch"], quota=2
        )
        stale = journal.authorize_lane_prompt(
            "mission", "lane", "owner", epoch=lease["epoch"], quota=2
        )
        self.assertTrue(authorized["authorized"])
        self.assertFalse(stale["authorized"])
        self.assertEqual(stale["status"], "LANE_BUSY")

    def test_fallback_reservation_fences_retries_while_agy_is_pending(self) -> None:
        journal = bridge.RequestJournal(self.journal_path)
        fingerprint = bridge.request_fingerprint("prompt", "", "", str(self.workspace.resolve()), "", "")
        self.assertEqual(journal.claim("fallback-key", fingerprint)["kind"], "new")
        journal.finish("fallback-key", {"status": "ERROR", "delivery_state": "NOT_SENT"})

        reserved = journal.reserve_agy_dispatch(
            "fallback-key",
            fingerprint,
            {
                "transport": "agy",
                "status": "AGY_FALLBACK_PENDING",
                "delivery_state": "AGY_FALLBACK_PENDING",
                "usable": False,
                "safe_to_fallback": False,
            },
        )
        retry = journal.claim("fallback-key", fingerprint)

        self.assertEqual(reserved["kind"], "reserved")
        self.assertEqual(retry["kind"], "replay")
        self.assertEqual(retry["state"], "AGY_FALLBACK_PENDING")

    def test_auto_fallback_in_progress_prevents_same_key_rpc_retry(self) -> None:
        entered_agy = threading.Event()
        release_agy = threading.Event()
        result: dict[str, object] = {}
        session = bridge.AntigravitySession("", "http://localhost", 1, 2, 0, "", "")

        def blocked_agy(*_args: object, **_kwargs: object) -> dict[str, object]:
            entered_agy.set()
            if not release_agy.wait(5):
                raise TimeoutError("test barrier timed out")
            return bridge.agy_receipt(
                conversation_id="agy-conversation",
                status="SUCCESS",
                response="finished",
                exit_code=0,
            )

        with patch.object(bridge, "get_session_info", return_value=session), patch.object(
            bridge,
            "resolve_model_policy",
            return_value=bridge.ModelPolicyResult("gemini-test", "test", "test"),
        ), patch.object(
            bridge,
            "prepare_session_for_dispatch",
            return_value=(session, {"status": bridge.HealthState.HEALTHY, "attempted": True}),
        ) as prepare_session, patch.object(
            bridge, "new_cascade", side_effect=RuntimeError("connection refused")
        ) as new_cascade, patch.object(bridge, "run_agy_prompt", side_effect=blocked_agy) as agy:
            bridge._GLOBAL_CIRCUIT_BREAKER.reset()

            def first_call() -> None:
                result["first"] = bridge.run_prompt(
                    "prompt",
                    request_id="one-logical-request",
                    transport="auto",
                    timeout_seconds=5,
                    workspace_path=str(self.workspace),
                    journal_path=self.journal_path,
                    auto_launch=True,
                )

            thread = threading.Thread(target=first_call)
            thread.start()
            self.assertTrue(entered_agy.wait(5))

            second = bridge.run_prompt(
                "prompt",
                request_id="one-logical-request",
                transport="auto",
                timeout_seconds=5,
                workspace_path=str(self.workspace),
                journal_path=self.journal_path,
                auto_launch=True,
            )
            release_agy.set()
            thread.join(5)

        self.assertFalse(thread.is_alive())
        self.assertEqual(agy.call_count, 1)
        self.assertEqual(new_cascade.call_count, 1)
        self.assertEqual(prepare_session.call_count, 1)
        self.assertEqual(second["delivery_state"], "AGY_FALLBACK_PENDING")
        self.assertTrue(result["first"]["usable"])
        self.assertEqual(result["first"]["delivery_state"], "COMPLETED")
        replay = bridge.RequestJournal(self.journal_path).claim(
            "one-logical-request",
            bridge.request_fingerprint("prompt", "", "", str(self.workspace.resolve()), "", ""),
        )
        self.assertEqual(replay["kind"], "replay")
        self.assertEqual(replay["receipt"]["transport"], "agy")
        self.assertTrue(replay["receipt"]["usable"])

    def test_direct_agy_rejects_owner_coordination_before_dispatch(self) -> None:
        with patch.object(bridge, "run_agy_prompt") as agy:
            with self.assertRaisesRegex(ValueError, "unavailable for direct agy"):
                bridge.run_prompt(
                    "prompt",
                    transport="agy",
                    owner_id="owner",
                    mission_id="mission",
                    lane_id="lane",
                    workspace_path=str(self.workspace),
                )
        agy.assert_not_called()

    def test_auto_fallback_revalidates_lane_and_consumes_quota(self) -> None:
        journal = bridge.RequestJournal(self.journal_path)
        lease = journal.claim_lane_lease(
            "mission", "lane", "owner", lease_seconds=30, initial_quota=1
        )

        def not_sent(prompt: str, **kwargs: object) -> dict[str, object]:
            request_id = str(kwargs["request_id"])
            fingerprint = bridge.request_fingerprint(
                prompt,
                str(kwargs.get("conversation_id") or ""),
                str(kwargs.get("model") or ""),
                str(Path(str(kwargs["workspace_path"])).resolve()),
                str(kwargs.get("mission_id") or ""),
                str(kwargs.get("lane_id") or ""),
                str(kwargs.get("project_id") or ""),
            )
            journal.claim(request_id, fingerprint)
            receipt = {
                "transport": "rpc",
                "status": "UNAVAILABLE",
                "delivery_state": "NOT_SENT",
                "usable": False,
                "safe_to_fallback": True,
                "request_id": request_id,
                "request_id_source": "provided",
                "mission_id": kwargs["mission_id"],
                "lane_id": kwargs["lane_id"],
                "owner_id": kwargs["owner_id"],
                "lane_epoch": lease["epoch"],
                "lane_state": "ACTIVE",
                "error": "mock predispatch failure",
            }
            journal.finish(request_id, receipt)
            return receipt

        agy_receipt = bridge.agy_receipt(
            conversation_id="agy-conversation", status="SUCCESS", response="ok", exit_code=0
        )
        with patch.object(bridge, "run_visible_rpc_prompt", side_effect=not_sent), patch.object(
            bridge, "run_agy_prompt", return_value=agy_receipt
        ) as agy:
            result = bridge.run_prompt(
                "prompt",
                request_id="lane-fallback-key",
                transport="auto",
                timeout_seconds=5,
                workspace_path=str(self.workspace),
                journal_path=self.journal_path,
                mission_id="mission",
                lane_id="lane",
                owner_id="owner",
                lane_epoch=lease["epoch"],
                auto_launch=False,
            )

        self.assertTrue(result["usable"])
        self.assertEqual(result["lane_epoch"], lease["epoch"])
        self.assertEqual(agy.call_count, 1)
        with bridge.closing(journal._connect_db()) as db:
            remaining = db.execute(
                "SELECT quota_remaining FROM lane_leases WHERE mission_id='mission' AND lane_id='lane'"
            ).fetchone()[0]
        self.assertEqual(remaining, 0)

    def test_cancelled_lane_blocks_auto_fallback_before_agy(self) -> None:
        journal = bridge.RequestJournal(self.journal_path)
        lease = journal.claim_lane_lease(
            "mission", "lane", "owner", lease_seconds=30, initial_quota=1
        )
        journal.cancel_lane("mission", "lane")

        def not_sent(prompt: str, **kwargs: object) -> dict[str, object]:
            request_id = str(kwargs["request_id"])
            fingerprint = bridge.request_fingerprint(
                prompt,
                str(kwargs.get("conversation_id") or ""),
                str(kwargs.get("model") or ""),
                str(Path(str(kwargs["workspace_path"])).resolve()),
                str(kwargs.get("mission_id") or ""),
                str(kwargs.get("lane_id") or ""),
                str(kwargs.get("project_id") or ""),
            )
            journal.claim(request_id, fingerprint)
            receipt = {
                "transport": "rpc",
                "status": "UNAVAILABLE",
                "delivery_state": "NOT_SENT",
                "usable": False,
                "safe_to_fallback": True,
                "request_id": request_id,
                "request_id_source": "provided",
                "mission_id": kwargs["mission_id"],
                "lane_id": kwargs["lane_id"],
                "owner_id": kwargs["owner_id"],
                "lane_epoch": lease["epoch"],
                "lane_state": "ACTIVE",
                "error": "mock predispatch failure",
            }
            journal.finish(request_id, receipt)
            return receipt

        with patch.object(bridge, "run_visible_rpc_prompt", side_effect=not_sent), patch.object(
            bridge, "run_agy_prompt"
        ) as agy:
            result = bridge.run_prompt(
                "prompt",
                request_id="cancelled-lane-key",
                transport="auto",
                timeout_seconds=5,
                workspace_path=str(self.workspace),
                journal_path=self.journal_path,
                mission_id="mission",
                lane_id="lane",
                owner_id="owner",
                lane_epoch=lease["epoch"],
                auto_launch=False,
            )

        self.assertEqual(result["status"], "CANCELLED")
        self.assertEqual(result["delivery_state"], "NOT_SENT")
        agy.assert_not_called()

    def test_health_pending_query_uses_state_index(self) -> None:
        journal = bridge.RequestJournal(self.journal_path)
        with bridge.closing(journal._connect_db()) as db:
            plan = db.execute(
                "EXPLAIN QUERY PLAN SELECT request_id, state FROM requests "
                "WHERE state IN ('PREPARING', 'IN_PROGRESS', 'DELIVERING', 'DELIVERY_UNKNOWN', 'ACCEPTED_PENDING', 'INPUT_REQUIRED', 'AGY_FALLBACK_PENDING')"
            ).fetchall()
        self.assertTrue(any("idx_requests_state" in str(row) for row in plan), plan)

    def test_legacy_cli_send_uses_unique_turn_marker_with_custom_pattern(self) -> None:
        session = bridge.AntigravitySession("", "http://localhost", 1, 2, 0, "", "")
        seen: dict[str, object] = {}

        def wait(*_args: object, **kwargs: object) -> dict[str, object]:
            seen.update(kwargs)
            return {"matched": True, "timedOut": False, "response": "expected"}

        args = bridge.build_parser().parse_args(
            ["send", "--cascade-id", "existing", "--text", "new prompt", "--wait-pattern", "expected"]
        )
        with patch.object(bridge, "get_session_info", return_value=session), patch.object(
            bridge, "send_message"
        ) as send, patch.object(bridge, "wait_trajectory_outcome", side_effect=wait):
            receipt = bridge.run(args)

        marker = seen.get("turn_marker")
        self.assertTrue(str(marker).startswith("ANTIGRAVITY_BRIDGE_MARKER_"))
        self.assertIn(str(marker), send.call_args.args[1])
        self.assertTrue(receipt["matched"])

    def test_malformed_trajectory_steps_are_ignored(self) -> None:
        trajectory = {
            "steps": [
                None,
                "unexpected",
                {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "plannerResponse": {"response": "ok"}},
            ]
        }
        self.assertEqual(bridge.latest_planner_response_text(trajectory), "ok")
        self.assertEqual(len(bridge.trajectory_steps(trajectory)), 1)


if __name__ == "__main__":
    unittest.main()
