#!/usr/bin/env python3
"""Cross-platform Antigravity bridge CLI.

This mirrors the PowerShell bridge with standard-library Python so Codex can
recover when a thread has shell access but no loaded Antigravity skill/tool.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Callable


SERVICE_PREFIX = "http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/{method}"
DEFAULT_WAIT_PATTERN = r"(?s).+"
DEFAULT_PROMPT_TRANSPORT = "agy"
DEFAULT_AGY_MODEL = "gemini-3.8-flash-high"
KNOWN_MODEL_ENUMS = {
    "gemini-3.6-flash-high": "MODEL_PLACEHOLDER_M71",
    "gemini-3.7-flash-high": "MODEL_PLACEHOLDER_M298",
    "gemini-3.8-flash-high": "MODEL_PLACEHOLDER_M318",
}

DELIVERY_PENDING = {"PREPARING", "IN_PROGRESS", "DELIVERING", "DELIVERY_UNKNOWN", "ACCEPTED_PENDING", "INPUT_REQUIRED", "AGY_FALLBACK_PENDING"}


class HealthState:
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"
    INPUT_REQUIRED = "INPUT_REQUIRED"
    DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"


class CircuitState:
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass
class ProcessOwnershipRecord:
    executable: str
    process_id: int
    start_token: str
    launched_at: float = 0.0


_GLOBAL_PROCESS_OWNERSHIP: dict[int, ProcessOwnershipRecord] = {}


def record_process_ownership(executable: str, process_id: int, start_token: str = "") -> ProcessOwnershipRecord:
    token = start_token or uuid.uuid4().hex
    rec = ProcessOwnershipRecord(
        executable=str(Path(executable).resolve()) if executable else "",
        process_id=process_id,
        start_token=token,
        launched_at=time.monotonic(),
    )
    if process_id:
        _GLOBAL_PROCESS_OWNERSHIP[process_id] = rec
    return rec


def get_process_ownership(process_id: int) -> ProcessOwnershipRecord | None:
    return _GLOBAL_PROCESS_OWNERSHIP.get(process_id)


def clear_process_ownership() -> None:
    _GLOBAL_PROCESS_OWNERSHIP.clear()


class CircuitBreaker:
    def __init__(self, failure_threshold: int = 3, cooldown_seconds: float = 30.0) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.last_failure_time = 0.0
        self.last_success_time = 0.0

    def current_state(self, now: float | None = None) -> str:
        current_now = now if now is not None else time.monotonic()
        if self.state == CircuitState.OPEN:
            if current_now - self.last_failure_time >= self.cooldown_seconds:
                return CircuitState.HALF_OPEN
        return self.state

    def allow_request(self, now: float | None = None) -> bool:
        st = self.current_state(now)
        return st in (CircuitState.CLOSED, CircuitState.HALF_OPEN)

    def record_success(self, now: float | None = None) -> None:
        current_now = now if now is not None else time.monotonic()
        self.failure_count = 0
        self.state = CircuitState.CLOSED
        self.last_success_time = current_now

    def record_failure(self, health_status_or_error: str, now: float | None = None) -> None:
        if health_status_or_error in (HealthState.INPUT_REQUIRED, HealthState.DELIVERY_UNKNOWN, "INPUT_REQUIRED", "DELIVERY_UNKNOWN"):
            return
        current_now = now if now is not None else time.monotonic()
        self.failure_count += 1
        self.last_failure_time = current_now
        if self.failure_count >= self.failure_threshold:
            self.state = CircuitState.OPEN

    def reset(self) -> None:
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.last_failure_time = 0.0
        self.last_success_time = 0.0


_GLOBAL_CIRCUIT_BREAKER = CircuitBreaker()


def classify_predispatch_failure(error: BaseException | str) -> str:
    """Classify failures that occurred before Send; ambiguous classes never trip recovery."""
    message = str(error).lower()
    if any(token in message for token in ("http 401", "http 403", "not authorized", "permission", "authentication", "login required")):
        return HealthState.INPUT_REQUIRED
    if any(token in message for token in ("connection refused", "unavailable", "no log", "not found", "deadline exceeded", "timed out", "timeout")):
        return HealthState.UNAVAILABLE
    return HealthState.DEGRADED


def validate_workspace_boundary(workspace_path: str) -> str:
    """Resolve one caller-selected workspace and enforce optional configured roots."""
    resolved = Path(workspace_path or os.getcwd()).expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"workspace_path must be an existing directory: {resolved}")
    configured = os.environ.get("ANTIGRAVITY_ALLOWED_WORKSPACES", "").strip()
    if not configured:
        return str(resolved)
    roots = [Path(value).expanduser().resolve() for value in configured.split(os.pathsep) if value.strip()]
    if not any(resolved == root or root in resolved.parents for root in roots):
        raise PermissionError(
            f"workspace_path is outside ANTIGRAVITY_ALLOWED_WORKSPACES: {resolved}"
        )
    return str(resolved)


def is_process_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return False
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def resolve_gui_launch_command(
    platform_name: str = "",
    gui_path: str = "",
) -> list[str]:
    """Resolve a non-shell command that opens the Antigravity desktop app.

    The command is deliberately limited to launching the GUI.  It never
    targets an existing PID and it never asks the OS to terminate anything.
    ``gui_path`` (or ``ANTIGRAVITY_GUI_PATH``) is preferred for installations
    that are not on PATH.
    """
    resolved_platform = get_platform(platform_name).strip().lower()
    explicit_path = (gui_path or os.environ.get("ANTIGRAVITY_GUI_PATH", "")).strip()

    if resolved_platform == "windows":
        if explicit_path:
            if not Path(explicit_path).is_file():
                raise RuntimeError(f"Antigravity GUI path not found: {explicit_path}")
            return [explicit_path]
        # Use the registered AppsFolder identity by default. Directly spawning
        # Antigravity.exe can exit immediately instead of activating the
        # existing Electron app registration, while the AppsFolder activation
        # works for both per-user and registered package installations.
        # explorer.exe accepts this AUMID without shell=True or command parsing.
        return ["explorer.exe", r"shell:AppsFolder\Google.Antigravity"]

    if resolved_platform == "macos":
        if explicit_path and not Path(explicit_path).exists():
            raise RuntimeError(f"Antigravity GUI path not found: {explicit_path}")
        return ["open", "-a", explicit_path or "Antigravity"]

    if resolved_platform == "linux":
        if not explicit_path:
            raise RuntimeError("Linux GUI auto-launch requires an explicit gui_path")
        if not Path(explicit_path).is_file():
            raise RuntimeError(f"Antigravity GUI path not found: {explicit_path}")
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise RuntimeError("Linux GUI auto-launch requires DISPLAY or WAYLAND_DISPLAY")
        return [explicit_path]

    raise RuntimeError(f"Unsupported platform for Antigravity GUI launch: {platform_name or get_platform()}")


def launch_antigravity_gui(
    *,
    platform_name: str = "",
    gui_path: str = "",
    launcher: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """Launch Antigravity without shell expansion or process ownership changes.

    ``launcher`` is injectable for tests and may return a ``Popen``-like
    object.  The default launcher starts the app detached enough that the
    bridge does not inherit its stdio handles.
    """
    resolved_platform = get_platform(platform_name)
    try:
        command = resolve_gui_launch_command(platform_name, gui_path)
        if launcher is not None:
            process = launcher(command)
        else:
            options: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if resolved_platform.strip().lower() == "windows":
                options["creationflags"] = (
                    getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                )
            else:
                options["start_new_session"] = True
            process = subprocess.Popen(command, **options)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return {
            "status": "FAILED",
            "platform": resolved_platform,
            "command": locals().get("command", []),
            "error": str(exc),
        }

    return {
        "status": "LAUNCHED",
        "platform": resolved_platform,
        "command": command,
        "process_id": getattr(process, "pid", None),
    }


def is_session_transport_unavailable(error: BaseException | str) -> bool:
    """Return whether an RPC failure means the loopback server is not ready."""
    message = str(error).lower()
    return any(
        token in message
        for token in (
            "connection refused",
            "connection reset",
            "local session is unavailable",
            "session is unavailable",
            "no log",
            "not found",
            "deadline exceeded",
            "timed out",
            "timeout",
        )
    )


def wait_for_session_ready(
    timeout_seconds: float,
    *,
    poll_interval_seconds: float = 0.5,
    discover: Callable[[], AntigravitySession] | None = None,
    alive: Callable[[int], bool] | None = None,
    probe: Callable[[AntigravitySession, float], Any] | None = None,
) -> tuple[AntigravitySession | None, dict[str, Any]]:
    """Rediscover and probe a session until ready, bounded by one deadline."""
    if timeout_seconds <= 0:
        return None, {"status": HealthState.UNAVAILABLE, "reason": "auto-launch wait deadline expired"}

    discover_fn = discover or get_session_info
    alive_fn = alive or is_process_alive
    probe_fn = probe or (
        lambda session, deadline: invoke_rpc("GetUserStatus", {}, session=session, deadline=deadline)
    )
    deadline = time.monotonic() + timeout_seconds
    interval = max(0.05, min(float(poll_interval_seconds), 2.0))
    last_error = ""
    session: AntigravitySession | None = None

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            session = discover_fn()
            process_id = int(getattr(session, "process_id", 0) or 0)
            if process_id and not alive_fn(process_id):
                last_error = f"Antigravity process {process_id} is not alive"
            else:
                probe_fn(session, time.monotonic() + remaining)
                return session, {"status": HealthState.HEALTHY, "probe": True}
        except Exception as exc:
            last_error = str(exc)
            if classify_predispatch_failure(exc) == HealthState.INPUT_REQUIRED:
                return None, {"status": HealthState.INPUT_REQUIRED, "reason": last_error}
            # During GUI startup Antigravity can answer GetUserStatus with
            # HTTP 400 before StartCascade is actually ready. Keep polling
            # within the same deadline; only authorization errors stop early.
            if not is_session_transport_unavailable(exc):
                session = None

        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))

    return None, {
        "status": HealthState.UNAVAILABLE,
        "reason": last_error or "Antigravity session did not become ready before the bounded deadline",
    }


def acquire_gui_launch_lock(lock_path: str = "", stale_seconds: float = 120.0) -> tuple[Path | None, dict[str, Any]]:
    """Acquire a cross-process single-flight lock for GUI launch."""
    configured = lock_path or os.environ.get("ANTIGRAVITY_GUI_LAUNCH_LOCK", "")
    path = Path(configured).expanduser() if configured else Path(tempfile.gettempdir()) / "AntigravityBridge" / "gui-launch.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "created": time.time()}, separators=(",", ":"))

    for _ in range(2):
        try:
            descriptor = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(descriptor, payload.encode("utf-8"))
            finally:
                os.close(descriptor)
            return path, {"status": "ACQUIRED", "path": str(path)}
        except FileExistsError:
            try:
                lock_age = max(0.0, time.time() - path.stat().st_mtime)
            except FileNotFoundError:
                continue
            try:
                lock_pid = 0
                lock_data = json.loads(path.read_text(encoding="utf-8"))
                lock_pid = int(lock_data.get("pid", 0) or 0)
            except Exception:
                # A blank/partially written lock may belong to a process that
                # has not finished writing its owner record.  Keep it BUSY
                # until the bounded stale window expires.
                lock_pid = 0
            if lock_pid and is_process_alive(lock_pid):
                return None, {"status": "BUSY", "path": str(path), "owner_pid": lock_pid}
            if lock_pid and not is_process_alive(lock_pid):
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                except OSError:
                    return None, {"status": "BUSY", "path": str(path), "owner_pid": lock_pid}
                continue
            if lock_age <= stale_seconds:
                return None, {"status": "BUSY", "path": str(path), "owner_pid": lock_pid or None}
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                return None, {"status": "BUSY", "path": str(path), "owner_pid": lock_pid or None}
    return None, {"status": "BUSY", "path": str(path)}


def release_gui_launch_lock(lock: Path | None) -> None:
    if lock is None:
        return
    try:
        lock.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def scan_antigravity_process(
    platform_name: str = "",
    scanner: Callable[[], bool | None] | None = None,
) -> bool | None:
    """Confirm whether a GUI process exists; ``None`` means unknown."""
    if scanner is not None:
        try:
            result = scanner()
            return None if result is None else bool(result)
        except Exception:
            return None
    if get_platform(platform_name).strip().lower() != "windows":
        return None
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Antigravity.exe", "/FO", "CSV", "/NH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return "antigravity.exe" in (result.stdout or "").lower()


def prepare_session_for_dispatch(
    *,
    auto_launch: bool,
    auto_launch_timeout_seconds: float,
    auto_launch_poll_interval_seconds: float,
    gui_path: str,
    platform_name: str,
    gui_launcher: Callable[[list[str]], Any] | None = None,
    process_scanner: Callable[[], bool | None] | None = None,
) -> tuple[AntigravitySession | None, dict[str, Any]]:
    """Ensure an RPC session before dispatch, launching only when safe.

    A live process is never launched a second time, even if its RPC port is
    still warming up.  Authorization failures are returned as INPUT_REQUIRED;
    no launcher is called for those or for any delivery state.
    """
    info: dict[str, Any] = {"enabled": bool(auto_launch), "attempted": False, "status": "SKIPPED"}
    if not auto_launch:
        return None, info

    try:
        session = get_session_info()
    except Exception as exc:
        session = None
        initial_status = classify_predispatch_failure(exc)
        info.update({"status": initial_status, "reason": str(exc), "discovery": False})
        if initial_status == HealthState.INPUT_REQUIRED:
            return None, info
        if initial_status != HealthState.UNAVAILABLE:
            # A malformed/unknown discovery error is not proof that the app is
            # absent; do not open another GUI instance for it.
            return None, info
        process_present = scan_antigravity_process(platform_name, process_scanner)
        info["process_scan"] = process_present
        if get_platform(platform_name).strip().lower() == "windows" and process_present is not False:
            # Missing logs plus an existing/unknown Windows process is not
            # proof that a second GUI instance is safe to open.
            ready, wait_info = wait_for_session_ready(
                auto_launch_timeout_seconds,
                poll_interval_seconds=auto_launch_poll_interval_seconds,
            )
            info["wait"] = wait_info
            info["status"] = wait_info.get("status", HealthState.UNAVAILABLE)
            return ready, info
    else:
        info["discovery"] = True
        process_id = int(getattr(session, "process_id", 0) or 0)
        if not process_id:
            info.update({"status": HealthState.HEALTHY, "probe": False, "reason": "session discovered without a process id"})
            return session, info
        if is_process_alive(process_id):
            # A live app must not be duplicated.  If the port is still warming,
            # wait for it within the same bounded deadline instead.
            try:
                invoke_rpc("GetUserStatus", {}, session=session, deadline=time.monotonic() + max(0.1, auto_launch_timeout_seconds))
                info.update({"status": HealthState.HEALTHY, "process_alive": True, "probe": True})
                return session, info
            except Exception as exc:
                failure_class = classify_predispatch_failure(exc)
                info.update({"status": failure_class, "process_alive": True, "probe_error": str(exc)})
                if failure_class == HealthState.INPUT_REQUIRED:
                    return None, info
                if not is_session_transport_unavailable(exc):
                    info["status"] = HealthState.DEGRADED
                    info["probe"] = False
                    return session, info
                ready, wait_info = wait_for_session_ready(
                    auto_launch_timeout_seconds,
                    poll_interval_seconds=auto_launch_poll_interval_seconds,
                )
                info.update({"wait": wait_info, "status": wait_info.get("status", HealthState.UNAVAILABLE)})
                return ready, info if ready else info

    # No discoverable/live process exists.  This is the sole branch that may
    # invoke the GUI launcher, and it is still rechecked immediately before it.
    try:
        recheck = get_session_info()
        recheck_pid = int(getattr(recheck, "process_id", 0) or 0)
        if recheck_pid and is_process_alive(recheck_pid):
            ready, wait_info = wait_for_session_ready(
                auto_launch_timeout_seconds,
                poll_interval_seconds=auto_launch_poll_interval_seconds,
            )
            info.update({"status": wait_info.get("status", HealthState.UNAVAILABLE), "process_alive": True, "wait": wait_info})
            return ready, info
    except Exception:
        pass

    lock, lock_info = acquire_gui_launch_lock()
    info["launch_lock"] = lock_info
    if lock is None:
        # Another bridge process is already opening the app.  Wait for its
        # discovery result; never launch a second GUI instance ourselves.
        ready, wait_info = wait_for_session_ready(
            auto_launch_timeout_seconds,
            poll_interval_seconds=auto_launch_poll_interval_seconds,
        )
        info["wait"] = wait_info
        info["status"] = wait_info.get("status", HealthState.UNAVAILABLE)
        info["coalesced"] = True
        return ready, info

    try:
        # A competing process may have started the app between our first
        # recheck and lock acquisition.  Re-discover while holding the lock;
        # if anything is now visible, wait for it and never launch again.
        try:
            locked_recheck = get_session_info()
            locked_pid = int(getattr(locked_recheck, "process_id", 0) or 0)
            if not locked_pid or is_process_alive(locked_pid):
                ready, wait_info = wait_for_session_ready(
                    auto_launch_timeout_seconds,
                    poll_interval_seconds=auto_launch_poll_interval_seconds,
                )
                info.update({"status": wait_info.get("status", HealthState.UNAVAILABLE), "process_alive": bool(locked_pid), "wait": wait_info, "coalesced": True})
                return ready, info
        except Exception:
            pass

        # Discovery may still be reading a stale log entry whose PID is dead.
        # While holding the single-flight lock, independently confirm that no
        # Windows GUI process appeared before activating AppsFolder.
        locked_process_present = scan_antigravity_process(platform_name, process_scanner)
        info["locked_process_scan"] = locked_process_present
        if get_platform(platform_name).strip().lower() == "windows" and locked_process_present is not False:
            ready, wait_info = wait_for_session_ready(
                auto_launch_timeout_seconds,
                poll_interval_seconds=auto_launch_poll_interval_seconds,
            )
            info.update({"status": wait_info.get("status", HealthState.UNAVAILABLE), "wait": wait_info, "coalesced": True})
            return ready, info

        info["attempted"] = True
        launch_result = launch_antigravity_gui(
            platform_name=platform_name,
            gui_path=gui_path,
            launcher=gui_launcher,
        )
        info["launch"] = launch_result
        if launch_result.get("status") != "LAUNCHED":
            info["status"] = HealthState.UNAVAILABLE
            return None, info

        ready, wait_info = wait_for_session_ready(
            auto_launch_timeout_seconds,
            poll_interval_seconds=auto_launch_poll_interval_seconds,
        )
        info["wait"] = wait_info
        info["status"] = wait_info.get("status", HealthState.UNAVAILABLE)
        return ready, info
    finally:
        release_gui_launch_lock(lock)


def assess_health(
    journal_path: str = "",
    probe: bool = True,
    session: AntigravitySession | None = None,
    timeout_seconds: float = 3.0,
    main_log_path: str = "",
    language_server_log_path: str = "",
    platform_name: str = "",
    home_directory: str | Path | None = None,
    appdata_directory: str | Path | None = None,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "discovery": False,
        "probe": False,
        "has_pending_delivery": False,
    }

    try:
        j_path = request_journal_path(journal_path)
        if j_path.exists():
            with closing(sqlite3.connect(j_path, timeout=2.0)) as db:
                rows = db.execute(
                    "SELECT request_id, state FROM requests WHERE state IN ('PREPARING', 'IN_PROGRESS', 'DELIVERING', 'DELIVERY_UNKNOWN', 'ACCEPTED_PENDING', 'INPUT_REQUIRED', 'AGY_FALLBACK_PENDING')"
                ).fetchall()
                if rows:
                    details["has_pending_delivery"] = True
                    details["pending_requests"] = [r[0] for r in rows]
                    details["input_required"] = any(r[1] == "INPUT_REQUIRED" for r in rows)
    except Exception as exc:
        details["journal_error"] = str(exc)

    discovered_session = session
    if not discovered_session:
        try:
            discovered_session = get_session_info(
                main_log_path=main_log_path,
                language_server_log_path=language_server_log_path,
                platform_name=platform_name,
                home_directory=home_directory,
                appdata_directory=appdata_directory,
            )
            details["discovery"] = True
            details["process_id"] = discovered_session.process_id
        except Exception as exc:
            details["discovery_error"] = str(exc)
            status = (
                HealthState.INPUT_REQUIRED
                if details.get("input_required")
                else HealthState.DELIVERY_UNKNOWN
                if details["has_pending_delivery"]
                else HealthState.UNAVAILABLE
            )
            return {"status": status, "details": details}

    if discovered_session and discovered_session.process_id:
        details["process_id"] = discovered_session.process_id
        if not is_process_alive(discovered_session.process_id):
            details["process_alive"] = False
            status = (
                HealthState.INPUT_REQUIRED
                if details.get("input_required")
                else HealthState.DELIVERY_UNKNOWN
                if details["has_pending_delivery"]
                else HealthState.UNAVAILABLE
            )
            return {"status": status, "details": details}
        details["process_alive"] = True

    if probe and discovered_session:
        try:
            probe_deadline = time.monotonic() + timeout_seconds
            invoke_rpc("GetUserStatus", {}, session=discovered_session, deadline=probe_deadline)
            details["probe"] = True
        except Exception as exc:
            err_str = str(exc)
            details["probe_error"] = err_str
            if "expired or is not authorized" in err_str or "HTTP 401" in err_str or "HTTP 403" in err_str:
                status = HealthState.INPUT_REQUIRED
                return {"status": status, "details": details}
            if "unavailable" in err_str or "refused" in err_str or "not found" in err_str:
                status = (
                    HealthState.INPUT_REQUIRED
                    if details.get("input_required")
                    else HealthState.DELIVERY_UNKNOWN
                    if details["has_pending_delivery"]
                    else HealthState.UNAVAILABLE
                )
                return {"status": status, "details": details}
            details["probe_degraded"] = True

    if details.get("input_required"):
        status = HealthState.INPUT_REQUIRED
    elif details["has_pending_delivery"]:
        status = HealthState.DELIVERY_UNKNOWN
    elif details.get("probe_degraded"):
        status = HealthState.DEGRADED
    elif details.get("discovery") or discovered_session:
        status = HealthState.HEALTHY
    else:
        status = HealthState.UNAVAILABLE

    return {"status": status, "details": details}


@dataclass
class RecoveryDecision:
    action: str
    reason: str
    allowed: bool


def assess_recovery_decision(
    health_status: str,
    has_pending_delivery: bool,
    process_record: ProcessOwnershipRecord | None = None,
    current_process_info: dict[str, Any] | None = None,
) -> RecoveryDecision:
    if has_pending_delivery or health_status == HealthState.DELIVERY_UNKNOWN:
        return RecoveryDecision(
            action="NONE",
            reason="pending or ambiguous delivery in journal; restart prohibited to preserve delivery guarantees",
            allowed=False,
        )

    if health_status == HealthState.INPUT_REQUIRED:
        return RecoveryDecision(
            action="REQUIRE_USER",
            reason="user authorization or permission required",
            allowed=False,
        )

    if health_status in (HealthState.HEALTHY, HealthState.DEGRADED):
        return RecoveryDecision(
            action="NONE",
            reason=f"system state is {health_status}; restart not needed",
            allowed=False,
        )

    if health_status != HealthState.UNAVAILABLE:
        return RecoveryDecision(
            action="NONE",
            reason=f"system state is {health_status}; restart not allowed",
            allowed=False,
        )

    if not process_record:
        return RecoveryDecision(
            action="REQUIRE_USER",
            reason="unowned process; bridge did not launch process",
            allowed=False,
        )

    if current_process_info is None:
        return RecoveryDecision(
            action="REQUIRE_USER",
            reason="live process identity was not supplied; ownership cannot be revalidated",
            allowed=False,
        )

    rec_exe = str(Path(process_record.executable).resolve()) if process_record.executable else ""
    cur_exe = str(Path(current_process_info.get("executable", "")).resolve()) if current_process_info.get("executable") else ""

    if (
        rec_exe != cur_exe
        or process_record.process_id != current_process_info.get("process_id")
        or process_record.start_token != current_process_info.get("start_token")
    ):
        return RecoveryDecision(
            action="REQUIRE_USER",
            reason="process ownership verification failed (PID, executable, or start token mismatch)",
            allowed=False,
        )

    return RecoveryDecision(
        action="RESTART",
        reason="bridge-owned process is confirmed unavailable with no pending delivery",
        allowed=True,
    )


def execute_recovery_restart(
    decision: RecoveryDecision,
    process_record: ProcessOwnershipRecord | None = None,
    dry_run: bool = True,
    current_process_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not decision.allowed or decision.action != "RESTART":
        return {
            "executed": False,
            "dry_run": dry_run,
            "action": decision.action,
            "allowed": False,
            "reason": f"restart blocked: {decision.reason}",
        }

    if not process_record:
        return {
            "executed": False,
            "dry_run": dry_run,
            "action": "REQUIRE_USER",
            "allowed": False,
            "reason": "revalidation failed: process ownership record missing",
        }

    if current_process_info is None:
        return {
            "executed": False,
            "dry_run": dry_run,
            "action": "REQUIRE_USER",
            "allowed": False,
            "reason": "revalidation failed: live process identity missing immediately prior to action",
        }

    rec_exe = str(Path(process_record.executable).resolve()) if process_record.executable else ""
    cur_exe = str(Path(current_process_info.get("executable", "")).resolve()) if current_process_info.get("executable") else ""

    if (
        rec_exe != cur_exe
        or process_record.process_id != current_process_info.get("process_id")
        or process_record.start_token != current_process_info.get("start_token")
    ):
        return {
            "executed": False,
            "dry_run": dry_run,
            "action": "REQUIRE_USER",
            "allowed": False,
            "reason": "revalidation failed: PID, executable, or start token mismatch immediately prior to action",
        }

    if dry_run:
        return {
            "executed": False,
            "dry_run": True,
            "action": "RESTART",
            "allowed": True,
            "target_pid": process_record.process_id,
            "target_executable": process_record.executable,
            "start_token": process_record.start_token,
            "reason": decision.reason,
        }

    # Real restart execution is intentionally unavailable until a platform-specific,
    # process-owned launcher can revalidate identity and restart the exact executable.
    return {
        "executed": False,
        "dry_run": False,
        "action": "REQUIRE_USER",
        "allowed": False,
        "target_pid": process_record.process_id,
        "target_executable": process_record.executable,
        "start_token": process_record.start_token,
        "reason": "real restart execution is not implemented; no process was changed",
    }



def request_journal_path(path: str = "") -> Path:
    if path:
        return Path(path).expanduser()
    explicit = os.environ.get("ANTIGRAVITY_BRIDGE_JOURNAL_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) if os.name == "nt" else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "AntigravityBridge" / "requests.sqlite3"


def request_fingerprint(
    prompt: str,
    conversation_id: str,
    model: str,
    workspace_path: str,
    mission_id: str,
    lane_id: str,
    project_id: str = "",
) -> str:
    # Never persist prompt text or session credentials.
    fields = {
        "prompt": prompt,
        "conversation_id": conversation_id,
        "model": model,
        "workspace_path": workspace_path,
        "mission_id": mission_id,
        "lane_id": lane_id,
    }
    if project_id:
        fields["project_id"] = project_id
    payload = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _protect_sensitive_text(value: Any) -> str:
    safe = str(value or "")
    safe = re.sub(
        r"(?im)\b(csrf(?:[_-]?token)?|api[_-]?key|access[_-]?token|authorization)\b\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+",
        r"\1: <redacted>",
        safe,
    )
    return re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer <redacted>", safe)


def _sanitize_journal_value(value: Any, redact_all_text: bool = False) -> Any:
    if isinstance(value, dict):
        return {
            key: _sanitize_journal_value(
                nested,
                redact_all_text or key.lower() in {"response", "error"},
            )
            for key, nested in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_journal_value(item, redact_all_text) for item in value]
    return _protect_sensitive_text(value) if redact_all_text else value


def sanitize_journal_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """Redact response/error text while retaining replay and delivery metadata."""
    return _sanitize_journal_value(receipt)


class RequestJournal:
    def __init__(self, path: str = "") -> None:
        self.path = request_journal_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect_db()) as db:
            # Serialize schema inspection and migration across concurrent
            # bridge processes opening an older journal for the first time.
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS requests (request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, state TEXT NOT NULL, cascade_id TEXT NOT NULL DEFAULT '', marker TEXT NOT NULL DEFAULT '', receipt TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)")
            request_columns = {
                str(row[1]) for row in db.execute("PRAGMA table_info(requests)").fetchall()
            }
            if "fingerprint_version" not in request_columns:
                # Existing rows use the original fingerprint that omitted project_id.
                # Keep them distinguishable so only legacy rows may be bound once.
                db.execute(
                    "ALTER TABLE requests ADD COLUMN fingerprint_version INTEGER NOT NULL DEFAULT 0"
                )
            db.execute("CREATE INDEX IF NOT EXISTS idx_requests_state ON requests(state)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS lane_leases ("
                "mission_id TEXT NOT NULL DEFAULT '', "
                "lane_id TEXT NOT NULL DEFAULT '', "
                "owner_id TEXT NOT NULL DEFAULT '', "
                "epoch INTEGER NOT NULL DEFAULT 1, "
                "lease_until REAL NOT NULL DEFAULT 0.0, "
                "quota_remaining INTEGER NOT NULL DEFAULT -1, "
                "cancelled INTEGER NOT NULL DEFAULT 0, "
                "updated REAL NOT NULL DEFAULT 0.0, "
                "PRIMARY KEY (mission_id, lane_id))"
            )
            db.commit()

    def _connect_db(self, isolation_level: str | None = None) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5.0, isolation_level=isolation_level)
        try:
            db.execute("PRAGMA journal_mode=WAL;")
        except Exception:
            pass
        db.execute("PRAGMA busy_timeout=5000;")
        return db

    def claim(
        self,
        request_id: str,
        fingerprint: str,
        legacy_fingerprint: str = "",
    ) -> dict[str, Any]:
        with closing(self._connect_db(isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT fingerprint,state,cascade_id,marker,receipt,fingerprint_version "
                "FROM requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row:
                stored_fingerprint, state, cascade_id, marker, receipt, fingerprint_version = row
                if int(fingerprint_version) == 0:
                    legacy_expected = legacy_fingerprint or fingerprint
                    if stored_fingerprint != legacy_expected:
                        db.execute("COMMIT")
                        return {"kind": "conflict"}
                    # Bind the legacy request to the first project-aware retry.
                    # Subsequent retries are compared using the versioned hash.
                    db.execute(
                        "UPDATE requests SET fingerprint=?, fingerprint_version=1 "
                        "WHERE request_id=? AND fingerprint_version=0",
                        (fingerprint, request_id),
                    )
                elif stored_fingerprint != fingerprint:
                    db.execute("COMMIT")
                    return {"kind": "conflict"}
                if str(state) == "NOT_SENT":
                    db.execute(
                        "UPDATE requests SET state='IN_PROGRESS', cascade_id='', marker='', receipt='', updated=? WHERE request_id=?",
                        (time.time(), request_id),
                    )
                    db.execute("COMMIT")
                    return {"kind": "retry", "state": "IN_PROGRESS", "cascade_id": "", "marker": "", "receipt": {}}
                db.execute("COMMIT")
                return {"kind": "replay", "state": state, "cascade_id": cascade_id, "marker": marker, "receipt": json.loads(receipt) if receipt else {}}
            db.execute(
                "INSERT INTO requests(request_id,fingerprint,state,updated,fingerprint_version) "
                "VALUES(?,?,?,?,1)",
                (request_id, fingerprint, "IN_PROGRESS", time.time()),
            )
            db.execute("COMMIT")
        return {"kind": "new"}

    def prepare_delivery(self, request_id: str, cascade_id: str, marker: str, state: str = "DELIVERING") -> None:
        with closing(self._connect_db()) as db:
            db.execute(
                "UPDATE requests SET state=?,cascade_id=?,marker=?,updated=? WHERE request_id=?",
                (state, cascade_id, marker, time.time(), request_id),
            )
            db.commit()

    def finish(self, request_id: str, receipt: dict[str, Any]) -> None:
        with closing(self._connect_db()) as db:
            sanitized_receipt = sanitize_journal_receipt(receipt)
            db.execute("UPDATE requests SET state=?,receipt=?,updated=? WHERE request_id=?", (str(sanitized_receipt.get("delivery_state") or sanitized_receipt.get("status") or "DELIVERY_UNKNOWN"), json.dumps(sanitized_receipt, ensure_ascii=False, separators=(",", ":")), time.time(), request_id))
            db.commit()

    def reserve_agy_dispatch(
        self,
        request_id: str,
        fingerprint: str,
        pending_receipt: dict[str, Any],
        legacy_fingerprint: str = "",
    ) -> dict[str, Any]:
        """Reserve an agy dispatch without crossing an existing delivery fence."""
        pending_state = pending_receipt["delivery_state"]
        now = time.time()
        sanitized_receipt = sanitize_journal_receipt(pending_receipt)
        serialized_receipt = json.dumps(sanitized_receipt, ensure_ascii=False, separators=(",", ":"))
        with closing(self._connect_db(isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT fingerprint, state, receipt, fingerprint_version "
                "FROM requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row:
                stored_fingerprint, state, receipt, fingerprint_version = row
                if int(fingerprint_version) == 0:
                    legacy_expected = legacy_fingerprint or fingerprint
                    if stored_fingerprint != legacy_expected:
                        db.execute("COMMIT")
                        return {"kind": "conflict"}
                    db.execute(
                        "UPDATE requests SET fingerprint=?, fingerprint_version=1 "
                        "WHERE request_id=? AND fingerprint_version=0",
                        (fingerprint, request_id),
                    )
                elif stored_fingerprint != fingerprint:
                    db.execute("COMMIT")
                    return {"kind": "conflict"}
                saved = json.loads(receipt) if receipt else {}
                if state == "NOT_SENT" and (
                    pending_state == "AGY_FALLBACK_PENDING"
                    or saved.get("transport") == "agy"
                    or saved.get("safe_to_fallback") is True
                ):
                    cursor = db.execute(
                        "UPDATE requests SET state=?, cascade_id='', marker='', receipt=?, updated=? WHERE request_id=? AND state='NOT_SENT'",
                        (pending_state, serialized_receipt, now, request_id),
                    )
                    if cursor.rowcount == 1:
                        db.execute("COMMIT")
                        return {"kind": "reserved", "state": pending_state}
                db.execute("COMMIT")
                return {"kind": "replay", "state": state, "receipt": saved}

            db.execute(
                "INSERT INTO requests(request_id,fingerprint,state,receipt,updated,fingerprint_version) VALUES(?,?,?,?,?,1)",
                (request_id, fingerprint, pending_state, serialized_receipt, now),
            )
            db.execute("COMMIT")
            return {"kind": "reserved", "state": pending_state}

    def claim_lane_lease(
        self,
        mission_id: str,
        lane_id: str,
        owner_id: str,
        lease_seconds: float = 60.0,
        initial_quota: int = -1,
        epoch: int = 0,
    ) -> dict[str, Any]:
        now = time.time()
        with closing(self._connect_db(isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT owner_id, epoch, lease_until, quota_remaining, cancelled FROM lane_leases WHERE mission_id=? AND lane_id=?",
                (mission_id, lane_id),
            ).fetchone()
            if not row:
                granted_epoch = epoch if epoch > 0 else 1
                lease_until = now + lease_seconds
                db.execute(
                    "INSERT INTO lane_leases (mission_id, lane_id, owner_id, epoch, lease_until, quota_remaining, cancelled, updated) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                    (mission_id, lane_id, owner_id, granted_epoch, lease_until, initial_quota, now),
                )
                db.execute("COMMIT")
                return {
                    "kind": "granted",
                    "owner_id": owner_id,
                    "epoch": granted_epoch,
                    "lease_until": lease_until,
                    "quota_remaining": initial_quota,
                    "cancelled": False,
                    "lane_state": "ACTIVE",
                }

            curr_owner, curr_epoch, curr_lease_until, curr_quota, cancelled = row
            if cancelled:
                db.execute("COMMIT")
                return {
                    "kind": "cancelled",
                    "owner_id": curr_owner,
                    "epoch": curr_epoch,
                    "quota_remaining": curr_quota,
                    "cancelled": True,
                    "lane_state": "CANCELLED",
                }

            if now < curr_lease_until:
                if curr_owner == owner_id:
                    if epoch != curr_epoch:
                        db.execute("COMMIT")
                        return {
                            "kind": "fenced",
                            "reason": "epoch_mismatch",
                            "owner_id": curr_owner,
                            "epoch": curr_epoch,
                            "lane_state": "BUSY",
                        }
                    new_lease_until = now + lease_seconds
                    db.execute(
                        "UPDATE lane_leases SET lease_until=?, updated=? WHERE mission_id=? AND lane_id=?",
                        (new_lease_until, now, mission_id, lane_id),
                    )
                    db.execute("COMMIT")
                    return {
                        "kind": "active",
                        "owner_id": curr_owner,
                        "epoch": curr_epoch,
                        "lease_until": new_lease_until,
                        "quota_remaining": curr_quota,
                        "cancelled": False,
                        "lane_state": "ACTIVE",
                    }
                else:
                    db.execute("COMMIT")
                    return {
                        "kind": "busy",
                        "reason": "lease_held_by_other_owner",
                        "owner_id": curr_owner,
                        "epoch": curr_epoch,
                        "lease_until": curr_lease_until,
                        "lane_state": "BUSY",
                    }
            else:
                new_epoch = max(curr_epoch + 1, epoch if epoch > 0 else curr_epoch + 1)
                new_lease_until = now + lease_seconds
                new_quota = initial_quota if initial_quota >= 0 else curr_quota
                db.execute(
                    "UPDATE lane_leases SET owner_id=?, epoch=?, lease_until=?, quota_remaining=?, cancelled=0, updated=? WHERE mission_id=? AND lane_id=?",
                    (owner_id, new_epoch, new_lease_until, new_quota, now, mission_id, lane_id),
                )
                db.execute("COMMIT")
                return {
                    "kind": "taken_over",
                    "owner_id": owner_id,
                    "epoch": new_epoch,
                    "lease_until": new_lease_until,
                    "quota_remaining": new_quota,
                    "cancelled": False,
                    "lane_state": "ACTIVE",
                }

    def renew_lane_lease(
        self,
        mission_id: str,
        lane_id: str,
        owner_id: str,
        epoch: int = 0,
        lease_seconds: float = 60.0,
    ) -> dict[str, Any]:
        now = time.time()
        with closing(self._connect_db(isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT owner_id, epoch, lease_until, quota_remaining, cancelled FROM lane_leases WHERE mission_id=? AND lane_id=?",
                (mission_id, lane_id),
            ).fetchone()
            if not row:
                db.execute("COMMIT")
                return {"kind": "not_found", "lane_state": "UNBOUND"}
            curr_owner, curr_epoch, curr_lease_until, curr_quota, cancelled = row
            if cancelled:
                db.execute("COMMIT")
                return {"kind": "cancelled", "lane_state": "CANCELLED"}
            if curr_owner != owner_id or curr_epoch != epoch:
                db.execute("COMMIT")
                return {"kind": "fenced", "owner_id": curr_owner, "epoch": curr_epoch, "lane_state": "BUSY"}
            if now >= curr_lease_until:
                db.execute("COMMIT")
                return {"kind": "expired", "owner_id": curr_owner, "epoch": curr_epoch, "lane_state": "EXPIRED"}
            new_lease_until = now + lease_seconds
            db.execute(
                "UPDATE lane_leases SET lease_until=?, updated=? WHERE mission_id=? AND lane_id=?",
                (new_lease_until, now, mission_id, lane_id),
            )
            db.execute("COMMIT")
            return {"kind": "renewed", "owner_id": owner_id, "epoch": curr_epoch, "lease_until": new_lease_until, "lane_state": "ACTIVE"}

    def cancel_lane(self, mission_id: str, lane_id: str) -> dict[str, Any]:
        now = time.time()
        with closing(self._connect_db(isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT owner_id, epoch FROM lane_leases WHERE mission_id=? AND lane_id=?",
                (mission_id, lane_id),
            ).fetchone()
            if row:
                db.execute(
                    "UPDATE lane_leases SET cancelled=1, updated=? WHERE mission_id=? AND lane_id=?",
                    (now, mission_id, lane_id),
                )
            else:
                db.execute(
                    "INSERT INTO lane_leases (mission_id, lane_id, owner_id, epoch, lease_until, quota_remaining, cancelled, updated) VALUES (?, ?, '', 1, 0.0, -1, 1, ?)",
                    (mission_id, lane_id, now),
                )
            db.execute("COMMIT")
            return {"kind": "cancelled", "mission_id": mission_id, "lane_id": lane_id, "lane_state": "CANCELLED"}

    def consume_lane_quota(
        self,
        mission_id: str,
        lane_id: str,
        owner_id: str,
        epoch: int = 0,
        amount: int = 1,
    ) -> dict[str, Any]:
        now = time.time()
        with closing(self._connect_db(isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT owner_id, epoch, lease_until, quota_remaining, cancelled FROM lane_leases WHERE mission_id=? AND lane_id=?",
                (mission_id, lane_id),
            ).fetchone()
            if not row:
                db.execute("COMMIT")
                return {"kind": "not_found", "lane_state": "UNBOUND"}
            curr_owner, curr_epoch, curr_lease_until, curr_quota, cancelled = row
            if cancelled:
                db.execute("COMMIT")
                return {"kind": "cancelled", "lane_state": "CANCELLED"}
            if curr_owner != owner_id or curr_epoch != epoch:
                db.execute("COMMIT")
                return {"kind": "fenced", "owner_id": curr_owner, "epoch": curr_epoch, "lane_state": "BUSY"}
            if now >= curr_lease_until:
                db.execute("COMMIT")
                return {"kind": "expired", "owner_id": curr_owner, "epoch": curr_epoch, "lane_state": "EXPIRED"}
            if curr_quota < 0:
                db.execute("COMMIT")
                return {"kind": "ok", "quota_remaining": -1, "lane_state": "ACTIVE"}
            if curr_quota < amount:
                db.execute("COMMIT")
                return {"kind": "exhausted", "quota_remaining": curr_quota, "lane_state": "EXHAUSTED"}
            new_quota = curr_quota - amount
            db.execute(
                "UPDATE lane_leases SET quota_remaining=?, updated=? WHERE mission_id=? AND lane_id=?",
                (new_quota, now, mission_id, lane_id),
            )
            db.execute("COMMIT")
            return {"kind": "ok", "quota_remaining": new_quota, "lane_state": "ACTIVE"}

    def release_lane_lease(
        self,
        mission_id: str,
        lane_id: str,
        owner_id: str,
        epoch: int = 0,
    ) -> dict[str, Any]:
        now = time.time()
        with closing(self._connect_db(isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT owner_id, epoch FROM lane_leases WHERE mission_id=? AND lane_id=?",
                (mission_id, lane_id),
            ).fetchone()
            if not row:
                db.execute("COMMIT")
                return {"kind": "not_found", "lane_state": "UNBOUND"}
            curr_owner, curr_epoch = row
            if curr_owner != owner_id or curr_epoch != epoch:
                db.execute("COMMIT")
                return {"kind": "fenced", "owner_id": curr_owner, "epoch": curr_epoch, "lane_state": "BUSY"}
            db.execute(
                "UPDATE lane_leases SET lease_until=0.0, updated=? WHERE mission_id=? AND lane_id=?",
                (now, mission_id, lane_id),
            )
            db.execute("COMMIT")
            return {"kind": "released", "lane_state": "EXPIRED"}

    def authorize_lane_prompt(
        self,
        mission_id: str,
        lane_id: str,
        owner_id: str,
        epoch: int = 0,
        lease_seconds: float = 60.0,
        quota: int = -1,
        consume_quota: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        with closing(self._connect_db(isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT owner_id, epoch, lease_until, quota_remaining, cancelled FROM lane_leases WHERE mission_id=? AND lane_id=?",
                (mission_id, lane_id),
            ).fetchone()

            if not row:
                effective_epoch = epoch if epoch > 0 else 1
                lease_until = now + lease_seconds
                remaining_quota = quota
                if consume_quota and remaining_quota > 0:
                    remaining_quota -= 1
                elif remaining_quota == 0:
                    db.execute(
                        "INSERT INTO lane_leases (mission_id, lane_id, owner_id, epoch, lease_until, quota_remaining, cancelled, updated) VALUES (?, ?, ?, ?, ?, 0, 0, ?)",
                        (mission_id, lane_id, owner_id, effective_epoch, lease_until, now),
                    )
                    db.execute("COMMIT")
                    return {
                        "authorized": False,
                        "status": "QUOTA_EXCEEDED",
                        "error": f"Lane quota exhausted for '{lane_id}'",
                        "owner_id": owner_id,
                        "epoch": effective_epoch,
                        "lane_state": "EXHAUSTED",
                    }
                db.execute(
                    "INSERT INTO lane_leases (mission_id, lane_id, owner_id, epoch, lease_until, quota_remaining, cancelled, updated) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                    (mission_id, lane_id, owner_id, effective_epoch, lease_until, remaining_quota, now),
                )
                db.execute("COMMIT")
                return {
                    "authorized": True,
                    "status": "AUTHORIZED",
                    "owner_id": owner_id,
                    "epoch": effective_epoch,
                    "lease_until": lease_until,
                    "quota_remaining": remaining_quota,
                    "lane_state": "ACTIVE",
                }

            curr_owner, curr_epoch, curr_lease_until, curr_quota, cancelled = row

            if cancelled:
                db.execute("COMMIT")
                return {
                    "authorized": False,
                    "status": "CANCELLED",
                    "error": f"Lane '{lane_id}' is cancelled",
                    "owner_id": curr_owner,
                    "epoch": curr_epoch,
                    "lane_state": "CANCELLED",
                }

            if now < curr_lease_until:
                if curr_owner != owner_id:
                    db.execute("COMMIT")
                    return {
                        "authorized": False,
                        "status": "LANE_BUSY",
                        "error": f"Lane busy: held by owner '{curr_owner}' (epoch {curr_epoch})",
                        "owner_id": curr_owner,
                        "epoch": curr_epoch,
                        "lane_state": "BUSY",
                    }
                if epoch != curr_epoch:
                    db.execute("COMMIT")
                    return {
                        "authorized": False,
                        "status": "LANE_BUSY",
                        "error": f"Epoch mismatch: expected {curr_epoch}, got {epoch}",
                        "owner_id": curr_owner,
                        "epoch": curr_epoch,
                        "lane_state": "BUSY",
                    }
                effective_epoch = curr_epoch
                remaining_quota = curr_quota
            else:
                # Authorization must never revive an expired worker's token.
                # A caller must first claim the lane, which fences the stale
                # epoch, then authorize with the newly issued epoch.
                db.execute("COMMIT")
                return {
                    "authorized": False,
                    "status": "LEASE_EXPIRED",
                    "error": f"Lane lease expired for '{lane_id}'; claim the lane to obtain a new epoch",
                    "owner_id": curr_owner,
                    "epoch": curr_epoch,
                    "lane_state": "EXPIRED",
                }

            if remaining_quota >= 0:
                if remaining_quota <= 0:
                    db.execute("COMMIT")
                    return {
                        "authorized": False,
                        "status": "QUOTA_EXCEEDED",
                        "error": f"Lane quota exhausted for '{lane_id}'",
                        "owner_id": owner_id,
                        "epoch": effective_epoch,
                        "lane_state": "EXHAUSTED",
                    }
                if consume_quota:
                    remaining_quota -= 1

            new_lease_until = now + lease_seconds
            db.execute(
                "UPDATE lane_leases SET owner_id=?, epoch=?, lease_until=?, quota_remaining=?, cancelled=0, updated=? WHERE mission_id=? AND lane_id=?",
                (owner_id, effective_epoch, new_lease_until, remaining_quota, now, mission_id, lane_id),
            )
            db.execute("COMMIT")
            return {
                "authorized": True,
                "status": "AUTHORIZED",
                "owner_id": owner_id,
                "epoch": effective_epoch,
                "lease_until": new_lease_until,
                "quota_remaining": remaining_quota,
                "lane_state": "ACTIVE",
            }

@dataclass
class AntigravitySession:
    csrf_token: str
    local_url: str
    https_port: int
    http_port: int
    process_id: int
    main_log_path: str
    language_server_log_path: str

    def public_dict(self, show_secret: bool = False) -> dict[str, Any]:
        data = asdict(self)
        data["csrf_token"] = self.csrf_token if show_secret else "<redacted>"
        return data


@dataclass
class ModelSelection:
    model_id: str = ""
    model_enum: str = ""


@dataclass
class ModelPolicyResult:
    model_id: str
    source: str
    reason: str
    model_enum: str = ""


_CATALOG_CACHE: dict[str, Any] = {
    "executable": "",
    "version": "",
    "key": "",
    "timestamp": 0.0,
    "models": [],
}
_CATALOG_CACHE_TTL = 300.0  # 5 minutes


def get_cli_version(executable: str = "") -> str:
    try:
        res = subprocess.run(
            [executable, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    try:
        if executable and os.path.exists(executable):
            return str(os.path.getmtime(executable))
    except Exception:
        pass
    return "unknown"


def parse_model_catalog_output(stdout: str) -> list[dict[str, str]]:
    if not stdout or not stdout.strip():
        return []
    start = stdout.find("{")
    end = stdout.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            json_str = stdout[start : end + 1]
            data = json.loads(json_str)
            models_raw = []
            if isinstance(data, dict):
                models_raw = (
                    data.get("data", {}).get("models")
                    or data.get("models")
                    or data.get("command", {}).get("data", {}).get("models")
                    or []
                )
            elif isinstance(data, list):
                models_raw = data

            results = []
            for item in models_raw:
                if isinstance(item, dict):
                    m_id = str(item.get("id") or item.get("name") or "").strip()
                    m_label = str(item.get("label") or item.get("title") or m_id).strip()
                    if m_id:
                        results.append({"id": m_id, "label": m_label})
                elif isinstance(item, str) and item.strip():
                    results.append({"id": item.strip(), "label": item.strip()})
            if results:
                return results
        except Exception:
            pass

    # TSV Fallback for older CLI output
    results = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        m_id = parts[0].strip()
        if m_id and m_id.lower() != "id":
            m_label = parts[1].strip() if len(parts) > 1 else m_id
            results.append({"id": m_id, "label": m_label})

    return results


def fetch_model_catalog(executable: str = "", force_refresh: bool = False) -> list[dict[str, str]]:
    global _CATALOG_CACHE
    now = time.monotonic()
    try:
        resolved_exe = resolve_agy_executable(executable)
    except Exception:
        return []

    if not force_refresh and _CATALOG_CACHE.get("executable") == resolved_exe:
        if now - _CATALOG_CACHE.get("timestamp", 0.0) < _CATALOG_CACHE_TTL:
            return _CATALOG_CACHE.get("models", [])

    version = get_cli_version(resolved_exe)
    cache_key = f"{resolved_exe}:{version}"

    if not force_refresh and _CATALOG_CACHE.get("key") == cache_key:
        if now - _CATALOG_CACHE.get("timestamp", 0.0) < _CATALOG_CACHE_TTL:
            _CATALOG_CACHE["executable"] = resolved_exe
            _CATALOG_CACHE["timestamp"] = now
            return _CATALOG_CACHE.get("models", [])

    try:
        res = subprocess.run(
            [resolved_exe, "--output-format", "json", "models"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        stdout = res.stdout or ""
        models = parse_model_catalog_output(stdout)
    except Exception:
        models = []

    _CATALOG_CACHE = {
        "executable": resolved_exe,
        "version": version,
        "key": cache_key,
        "timestamp": now,
        "models": models,
    }
    return models


def fetch_rpc_model_catalog(timeout_seconds: float = 5.0) -> list[dict[str, str]]:
    """Read the live model registry when the optional agy CLI is unavailable."""
    try:
        session = get_session_info()
        payload = invoke_rpc(
            "GetAvailableModels",
            {},
            session=session,
            deadline=time.monotonic() + max(1.0, timeout_seconds),
        )
        root = payload.get("response", payload) if isinstance(payload, dict) else {}
        models = root.get("models", {}) if isinstance(root, dict) else {}
        if not isinstance(models, dict):
            return []
        return [
            {
                "id": str(model_id),
                "label": str(
                    item.get("label") or item.get("displayName") or model_id
                )
                if isinstance(item, dict)
                else str(model_id),
            }
            for model_id, item in models.items()
            if str(model_id).strip()
        ]
    except Exception:
        return []


def prioritize_live_rpc_catalog(models: list[dict[str, str]]) -> list[dict[str, str]]:
    """Put the newest Gemini generation first for live RPC fallback."""
    return sorted(models, key=lambda item: parse_gemini_model_rank(item), reverse=True)


def invalidate_model_catalog_cache() -> None:
    global _CATALOG_CACHE
    _CATALOG_CACHE = {"executable": "", "version": "", "key": "", "timestamp": 0.0, "models": []}


def lookup_rpc_model_enum(model_id: str, timeout_seconds: float = 5.0) -> str:
    """Resolve a public catalog id through the live planner model registry."""
    try:
        session = get_session_info()
        payload = invoke_rpc(
            "GetAvailableModels",
            {},
            session=session,
            deadline=time.monotonic() + max(1.0, timeout_seconds),
        )
        root = payload.get("response", payload) if isinstance(payload, dict) else {}
        models = root.get("models", {}) if isinstance(root, dict) else {}
        item = models.get(model_id) if isinstance(models, dict) else None
        enum = item.get("model", "") if isinstance(item, dict) else ""
        return enum if isinstance(enum, str) and re.match(r"^MODEL_PLACEHOLDER_M\d+$", enum) else ""
    except Exception:
        return ""


def parse_gemini_version(model_id: str) -> tuple[int, ...]:
    """Return a numeric version tuple so 3.10 correctly sorts after 3.9."""
    match = re.search(r"gemini-(\d+(?:\.\d+)*)", model_id.lower())
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


def parse_gemini_model_rank(
    model_dict: dict[str, str], lane_id: str = ""
) -> tuple[tuple[int, ...], int, int]:
    model_id = model_dict.get("id", "").lower()
    is_pro = 1 if "pro" in model_id else 0
    version = parse_gemini_version(model_id)

    is_worker = lane_id.lower() in {"worker", "subagent"} or "worker" in lane_id.lower()

    if "high" in model_id:
        tier_score = 2 if is_worker else 3
    elif "medium" in model_id:
        tier_score = 3 if is_worker else 2
    elif "low" in model_id:
        tier_score = 1
    else:
        tier_score = 2

    return (version, is_pro, tier_score)


def filter_and_rank_catalog_models(models: list[dict[str, str]], lane_id: str = "") -> list[dict[str, str]]:
    candidates = []
    for item in models:
        m_id = item.get("id", "")
        m_id_lower = m_id.lower()
        if "gemini" not in m_id_lower:
            continue
        if re.search(r"gemini-3\.1-pro", m_id_lower):
            continue
        candidates.append(item)

    if not candidates:
        return []

    # Catalog order is not a contract. Rank numerically so an unordered live
    # catalog still selects 3.10 ahead of 3.9 and all older generations.
    candidates.sort(key=lambda m: parse_gemini_model_rank(m, lane_id), reverse=True)
    return candidates


def resolve_model_policy(
    model: str = "",
    lane_id: str = "",
    conversation_directory: str = "",
    executable: str = "",
    for_rpc: bool = False,
    force_refresh_catalog: bool = False,
) -> ModelPolicyResult:
    explicit_model = model.strip()
    env_model = os.environ.get("ANTIGRAVITY_MODEL", "").strip()
    recent = find_recent_model_selection(conversation_directory)

    if explicit_model:
        if re.match(r"^MODEL_PLACEHOLDER_M\d+$", explicit_model):
            matched_id = recent.model_id if recent.model_enum == explicit_model else explicit_model
            return ModelPolicyResult(matched_id, "explicit", f"explicit model enum {explicit_model} requested", explicit_model)
        enum = recent.model_enum if recent.model_id == explicit_model and recent.model_enum else KNOWN_MODEL_ENUMS.get(explicit_model, "")
        if for_rpc and not enum:
            enum = lookup_rpc_model_enum(explicit_model)
        return ModelPolicyResult(explicit_model, "explicit", f"explicit --model {explicit_model} requested", enum)

    if env_model:
        enum = recent.model_enum if recent.model_id == env_model and recent.model_enum else KNOWN_MODEL_ENUMS.get(env_model, "")
        if for_rpc and not enum:
            enum = lookup_rpc_model_enum(env_model)
        return ModelPolicyResult(env_model, "environment", f"ANTIGRAVITY_MODEL environment variable {env_model} set", enum)

    catalog_models = fetch_model_catalog(executable, force_refresh=force_refresh_catalog)
    if for_rpc and not catalog_models:
        catalog_models = prioritize_live_rpc_catalog(fetch_rpc_model_catalog())
    ranked_candidates = filter_and_rank_catalog_models(catalog_models, lane_id=lane_id)
    if ranked_candidates:
        best = ranked_candidates[0]["id"]
        proven_enum = ""
        if best in KNOWN_MODEL_ENUMS:
            proven_enum = KNOWN_MODEL_ENUMS[best]
        elif recent.model_id == best and recent.model_enum:
            proven_enum = recent.model_enum
        if for_rpc and not proven_enum:
            proven_enum = lookup_rpc_model_enum(best)

        if for_rpc:
            if proven_enum:
                return ModelPolicyResult(best, "catalog", f"catalog selected {best} for {lane_id or 'main'} lane", proven_enum)
            return ModelPolicyResult(
                best,
                "catalog",
                f"catalog selected {best} using its public model id because no verified RPC enum is known",
                "",
            )
        else:
            return ModelPolicyResult(best, "catalog", f"catalog selected {best} for {lane_id or 'main'} lane", proven_enum)

    if recent.model_id:
        return ModelPolicyResult(recent.model_id, "recent_conversation", f"recent conversation selection {recent.model_id}", recent.model_enum)

    default_enum = KNOWN_MODEL_ENUMS.get(DEFAULT_AGY_MODEL, "MODEL_PLACEHOLDER_M318")
    return ModelPolicyResult(DEFAULT_AGY_MODEL, "default", f"DEFAULT_AGY_MODEL fallback {DEFAULT_AGY_MODEL}", default_enum)


def get_platform(value: str = "") -> str:
    if value:
        return value
    system = platform.system()
    if system == "Darwin":
        return "macOS"
    if system == "Linux":
        return "Linux"
    return "Windows"


def last_regex_value(text: str, pattern: str, group: int = 1) -> str | None:
    matches = list(re.finditer(pattern, text, re.MULTILINE))
    if not matches:
        return None
    return matches[-1].group(group)


def session_from_text(main_log_text: str, language_server_log_text: str) -> dict[str, Any]:
    csrf_token = last_regex_value(main_log_text, r"--csrf_token\s+([0-9a-fA-F-]{36})")
    local_url = last_regex_value(main_log_text, r"Local:\s+(https://127\.0\.0\.1:(\d+)/)", 1)
    if not local_url:
        local_url = last_regex_value(main_log_text, r"URL:\s+(https://127\.0\.0\.1:(\d+)/)", 1)

    local_https_port = last_regex_value(main_log_text, r"Local:\s+https://127\.0\.0\.1:(\d+)/", 1)
    if not local_https_port:
        local_https_port = last_regex_value(main_log_text, r"URL:\s+https://127\.0\.0\.1:(\d+)/", 1)

    process_id = last_regex_value(language_server_log_text, r"process with pid\s+(\d+)", 1)
    https_port = last_regex_value(language_server_log_text, r"port at\s+(\d+)\s+for HTTPS", 1)
    http_port = last_regex_value(language_server_log_text, r"port at\s+(\d+)\s+for HTTP", 1)

    if not local_url:
        raise RuntimeError("Unable to locate Antigravity local URL in main.log")

    https_port = https_port or local_https_port
    if not https_port or not http_port:
        raise RuntimeError("Unable to locate Antigravity HTTP/HTTPS ports in language_server.log")
    if not process_id:
        raise RuntimeError("Unable to locate Antigravity language server pid in language_server.log")

    return {
        "csrf_token": csrf_token or "",
        "local_url": local_url,
        "https_port": int(https_port),
        "http_port": int(http_port),
        "process_id": int(process_id),
    }


def default_log_path_candidates(
    platform_name: str = "",
    home_directory: str | Path | None = None,
    appdata_directory: str | Path | None = None,
) -> dict[str, Any]:
    resolved_platform = get_platform(platform_name)
    home = Path(home_directory).expanduser() if home_directory else Path.home()
    appdata = Path(appdata_directory).expanduser() if appdata_directory else None
    main_candidates: list[Path] = []
    language_candidates: list[Path] = []

    if resolved_platform == "Windows":
        if appdata:
            base = appdata / "Antigravity" / "logs"
        else:
            base = home / "AppData" / "Roaming" / "Antigravity" / "logs"
        main_candidates.append(base / "main.log")
        language_candidates.append(base / "language_server.log")
    elif resolved_platform == "macOS":
        main_candidates.append(home / "Library" / "Logs" / "Antigravity" / "main.log")
        language_candidates.append(home / "Library" / "Logs" / "Antigravity" / "language_server.log")

        snapshot_root = home / "Library" / "Application Support" / "Antigravity" / "logs"
        if snapshot_root.exists():
            for directory in sorted((p for p in snapshot_root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
                main_candidates.append(directory / "main.log")
                language_candidates.append(directory / "ls-main.log")
                language_candidates.extend(sorted(directory.glob("ls-main.*.log"), key=lambda p: p.name, reverse=True))
    elif resolved_platform == "Linux":
        config_base = home / ".config" / "Antigravity" / "logs"
        main_candidates.append(config_base / "main.log")
        language_candidates.append(config_base / "language_server.log")
        local_base = home / ".local" / "share" / "Antigravity" / "logs"
        main_candidates.append(local_base / "main.log")
        language_candidates.append(local_base / "language_server.log")

    return {
        "platform": resolved_platform,
        "main_log_candidates": unique_paths(main_candidates),
        "language_server_log_candidates": unique_paths(language_candidates),
    }


def unique_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def resolve_log_path(provided_path: str = "", candidates: list[Path] | None = None, label: str = "log") -> Path:
    if provided_path:
        path = Path(provided_path).expanduser()
        if not path.exists():
            raise RuntimeError(f"Antigravity {label} not found: {path}")
        return path

    for candidate in candidates or []:
        if candidate.exists():
            return candidate

    checked = ", ".join(str(path) for path in candidates or []) or "<none>"
    raise RuntimeError(f"Antigravity {label} not found. Checked: {checked}")


def get_session_info(
    main_log_path: str = "",
    language_server_log_path: str = "",
    platform_name: str = "",
    home_directory: str | Path | None = None,
    appdata_directory: str | Path | None = None,
) -> AntigravitySession:
    candidates = default_log_path_candidates(platform_name, home_directory, appdata_directory)
    main_path = resolve_log_path(main_log_path, candidates["main_log_candidates"], "main log")
    language_path = resolve_log_path(language_server_log_path, candidates["language_server_log_candidates"], "language server log")

    data = session_from_text(
        main_path.read_text(encoding="utf-8", errors="replace"),
        language_path.read_text(encoding="utf-8", errors="replace"),
    )
    # Antigravity 2.17 no longer logs the token when it restarts the language
    # server. Prefer the token of the exact live PID over an older log entry.
    live_token = live_process_csrf_token(data["process_id"], candidates["platform"])
    csrf_token = live_token or data["csrf_token"]
    if not csrf_token:
        raise RuntimeError("Unable to locate Antigravity CSRF token for the live session")
    return AntigravitySession(
        csrf_token=csrf_token,
        local_url=data["local_url"],
        https_port=data["https_port"],
        http_port=data["http_port"],
        process_id=data["process_id"],
        main_log_path=str(main_path),
        language_server_log_path=str(language_path),
    )


def conversation_directory_candidates(
    platform_name: str = "",
    home_directory: str | Path | None = None,
    user_profile_directory: str | Path | None = None,
) -> list[Path]:
    resolved_platform = get_platform(platform_name)
    home = Path(home_directory or user_profile_directory or Path.home()).expanduser()
    candidates = [home / ".gemini" / "antigravity" / "conversations"]
    if resolved_platform == "Windows":
        candidates.append(home / ".gemini\\antigravity\\conversations")
    return unique_paths(candidates)


def binary_ascii(bytes_value: bytes) -> str:
    return "".join(chr(byte) if (32 <= byte <= 126 or byte in (9, 10, 13)) else " " for byte in bytes_value)


def find_recent_model_selection(
    conversation_directory: str = "",
    platform_name: str = "",
    home_directory: str | Path | None = None,
    user_profile_directory: str | Path | None = None,
    max_files: int = 8,
) -> ModelSelection:
    directories = [Path(conversation_directory).expanduser()] if conversation_directory else conversation_directory_candidates(
        platform_name, home_directory, user_profile_directory
    )
    model_pattern = re.compile(r"(?<![A-Za-z0-9])(?:gemini|claude|gpt|gemma|openrouter)(?:[a-z0-9./:-]*[a-z0-9])")
    enum_pattern = re.compile(r"MODEL_PLACEHOLDER_M\d+")
    composite_pattern = re.compile(
        r"(?s)(?P<model>(?<![A-Za-z0-9])(?:gemini|claude|gpt|gemma|openrouter)(?:[a-z0-9./:-]*[a-z0-9])).{0,220}?model_enum\s+(?P<enum>MODEL_PLACEHOLDER_M\d+)"
    )

    for directory in directories:
        if not directory.exists():
            continue
        files = sorted(
            [path for path in directory.iterdir() if path.is_file() and path.suffix in {".db", ".pb"}],
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )[:max_files]

        for file_path in files:
            try:
                content = binary_ascii(file_path.read_bytes())
            except OSError:
                continue

            composite = composite_pattern.search(content)
            if composite:
                return ModelSelection(composite.group("model").strip(), composite.group("enum").strip())

            for match in model_pattern.finditer(content):
                candidate = match.group(0).strip()
                if not re.search(r"[-/:]", candidate):
                    continue
                start = max(0, match.start() - 220)
                window = content[start : start + 440]
                enum = enum_pattern.search(window)
                return ModelSelection(candidate, enum.group(0).strip() if enum else "")

    return ModelSelection()


def resolve_model_selection(model: str = "", conversation_directory: str = "") -> ModelSelection:
    policy = resolve_model_policy(
        model=model,
        conversation_directory=conversation_directory,
        for_rpc=True,
    )
    return ModelSelection(policy.model_id, policy.model_enum)


def live_process_csrf_token(process_id: int, platform_name: str = "") -> str:
    """Read only the current Antigravity language server's local CSRF token."""
    platform = get_platform(platform_name)
    if platform not in {"Windows", "macOS", "Linux"} or process_id <= 0:
        return ""
    if platform == "Windows":
        powershell = shutil.which("pwsh") or str(
            PureWindowsPath(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        )
        # Query only the PID discovered from the language-server log. Keep the
        # command line in memory; it contains credentials and must not be logged.
        script = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new(); "
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId = {int(process_id)}' "
            "-ErrorAction Stop; "
            "if ($p.Name -eq 'language_server.exe') { $p.CommandLine }"
        )
        query = [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script]
    else:
        query = ["ps", "-ww", "-p", str(process_id), "-o", "command="]
    try:
        result = subprocess.run(
            query,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            **({"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if platform == "Windows" else {}),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    command = result.stdout.strip() if result.returncode == 0 else ""
    executable = re.match(r'^\s*(?:"([^"]+)"|(\S+))', command)
    if not executable:
        return ""
    name = re.split(r"[\\/]", executable.group(1) or executable.group(2))[-1]
    if name.lower() != ("language_server.exe" if platform == "Windows" else "language_server"):
        return ""
    if not re.search(r"(?:^|\s)--standalone(?:\s|$)", command) or not re.search(
        r'(?:^|\s)--override_ide_name\s+(?:antigravity|hub|"antigravity"|"hub")(?:\s|$)', command
    ):
        return ""
    matches = re.findall(
        r"(?:^|\s)--csrf_token\s+([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})(?=\s|$)",
        command,
    )
    return matches[0] if len(matches) == 1 else ""


def convert_to_file_uri(path_value: str) -> str:
    if re.match(r"^[\\/]{2}[^\\/]", path_value):
        raise RuntimeError(f"UNC paths are currently not supported: {path_value}")

    if re.match(r"^[A-Za-z]:[\\/]", path_value):
        normalized = path_value.replace("\\", "/")
        return "file:///" + urllib.parse.quote(normalized, safe="/:")

    if path_value.startswith("/"):
        return "file://" + urllib.parse.quote(path_value, safe="/:")

    resolved = os.path.abspath(os.path.expanduser(path_value))
    if re.match(r"^[\\/]{2}[^\\/]", resolved):
        raise RuntimeError(f"UNC paths are currently not supported: {resolved}")
    if re.match(r"^[A-Za-z]:[\\/]", resolved):
        normalized = resolved.replace("\\", "/")
        return "file:///" + urllib.parse.quote(normalized, safe="/:")
    if resolved.startswith("/"):
        return "file://" + urllib.parse.quote(resolved, safe="/:")

    raise RuntimeError(f"Only Windows drive-letter and POSIX absolute paths are currently supported: {resolved}")


def resolve_agy_executable(explicit: str = "") -> str:
    candidates = [explicit.strip(), os.environ.get("ANTIGRAVITY_AGY_PATH", "").strip()]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(str(Path(local_app_data) / "agy" / "bin" / "agy.exe"))
    path_match = shutil.which("agy")
    if path_match:
        candidates.append(path_match)
    if os.name != "nt":
        candidates.append(str(Path.home() / ".local" / "bin" / "agy"))
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            return str(path.resolve())
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    raise FileNotFoundError("Official agy CLI was not found. Install agy or pass --agy-executable.")


def terminate_process_tree(process: subprocess.Popen[str], grace_seconds: int = 5) -> bool:
    if process.poll() is not None:
        return True
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=grace_seconds,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=grace_seconds)
        return True
    except (OSError, subprocess.SubprocessError):
        try:
            if os.name != "nt":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.wait(timeout=grace_seconds)
            return True
        except (OSError, subprocess.SubprocessError):
            return process.poll() is not None


def agy_receipt(
    *,
    conversation_id: str = "",
    status: str = "ERROR",
    response: str = "",
    error: Any = None,
    error_code: str = "",
    model: str = "",
    model_source: str = "",
    model_reason: str = "",
    workspace_path: str = "",
    exit_code: int | None = None,
    timed_out: bool = False,
    elapsed_seconds: float = 0.0,
    post_result_cleanup: str = "",
) -> dict[str, Any]:
    usable = (
        status == "SUCCESS" and not timed_out and not error
        and (exit_code == 0 or bool(post_result_cleanup))
    )
    return {
        "transport": "agy",
        "legacy": False,
        "conversation_id": conversation_id,
        "status": status,
        "response": response,
        "error": error,
        "error_code": error_code,
        "model": model,
        "model_source": model_source,
        "model_reason": model_reason,
        "workspace_path": workspace_path,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": round(elapsed_seconds, 3),
        "post_result_cleanup": post_result_cleanup,
        "usable": usable,
        "resume_command": f"agy --conversation {conversation_id}" if conversation_id else "",
    }


def communicate_agy(process: subprocess.Popen[str], timeout_seconds: float) -> tuple[str, str, str]:
    """Accept a terminal agy JSON envelope even if CLI shutdown is delayed."""
    if os.name == "nt":
        stdout, stderr = process.communicate(timeout=timeout_seconds)
        return stdout, stderr, ""

    deadline = time.monotonic() + timeout_seconds
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        interval = min(1.0, remaining)
        try:
            stdout, stderr = process.communicate(timeout=interval)
            return stdout, stderr, ""
        except subprocess.TimeoutExpired as exc:
            # POSIX communicate() retains captured output across retries. agy
            # emits one final JSON document before its Git/MCP workers exit.
            stdout = (exc.output or b"").decode("utf-8", errors="replace")
            stderr = (exc.stderr or b"").decode("utf-8", errors="replace")
            try:
                result = json.loads(stdout) if stdout else None
            except ValueError:
                result = None
            if (
                isinstance(result, dict)
                and result.get("status") == "SUCCESS"
                and isinstance(result.get("conversation_id"), str)
                and result["conversation_id"].strip()
                and isinstance(result.get("response"), str)
                and result["response"].strip()
                and not result.get("error")
            ):
                try:
                    process.wait(timeout=min(2.0, max(0.0, deadline - time.monotonic())))
                    return stdout, stderr, ""
                except subprocess.TimeoutExpired:
                    cleaned = terminate_process_tree(process)
                    return stdout, stderr, "terminated" if cleaned else "pending"
                finally:
                    for pipe in (process.stdout, process.stderr):
                        if pipe is not None:
                            pipe.close()
            if interval >= remaining:
                raise


def transcript_root() -> Path:
    explicit = os.environ.get("ANTIGRAVITY_BRIDGE_TRANSCRIPT_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "AntigravityBridge" / "conversations"
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "antigravity-bridge" / "conversations"


def select_agy_project(workspace_path: str, requested_project_id: str = "") -> tuple[str, str]:
    if requested_project_id.strip():
        return requested_project_id.strip(), "explicit"
    projects_root = Path.home() / ".gemini" / "config" / "projects"
    best_score = 0
    best_projects: set[str] = set()
    workspace = Path(workspace_path).resolve()
    try:
        config_paths = list(projects_root.glob("*.json"))
    except OSError:
        config_paths = []
    for config_path in config_paths:
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        for resource in config.get("projectResources", {}).get("resources", []):
            uri = resource.get("folderUri") or resource.get("gitFolder", {}).get("folderUri", "") or resource.get("localFolder", {}).get("folderUri", "")
            if not isinstance(uri, str) or not uri.startswith("file:"):
                continue
            try:
                uri_path = urllib.parse.unquote(urllib.parse.urlparse(uri).path)
                if re.match(r"^/[A-Za-z]:[\\/]", uri_path):
                    uri_path = uri_path[1:]
                candidate = Path(uri_path).resolve()
            except (OSError, ValueError):
                continue
            if workspace == candidate or candidate in workspace.parents:
                score = len(str(candidate))
                project_id = str(config.get("id") or config_path.stem)
                if score > best_score:
                    best_score = score
                    best_projects.clear()
                if score == best_score:
                    best_projects.add(project_id)
    if len(best_projects) == 1:
        return best_projects.pop(), "workspace_match"
    if best_projects:
        # Equally specific matches can have different files and permissions.
        return "", "ambiguous_workspace_match"
    return "", ""


def protect_transcript_text(value: Any) -> str:
    safe = str(value or "")
    safe = re.sub(
        r"(?im)\b(csrf(?:[_-]?token)?|api[_-]?key|access[_-]?token|authorization)\b\s*[:=]\s*\S+",
        r"\1: <redacted>",
        safe,
    )
    return re.sub(r"(?i)\bBearer\s+\S+", "Bearer <redacted>", safe)

def finalize_agy_receipt(receipt: dict[str, Any], prompt: str, no_transcript: bool, project_id: str = "", project_source: str = "") -> dict[str, Any]:
    receipt["project_id"] = project_id
    receipt["project_source"] = project_source
    receipt["project_binding_requested"] = bool(project_id)
    receipt["ui_project_visibility"] = "not_verified"
    receipt["ui_note"] = (
        "Antigravity 2.4.3 may label agy SQLite conversations Outside of Project "
        "even when agy logs confirm the project id."
    )
    receipt["transcript_path"] = ""
    receipt["transcript_error"] = ""
    if no_transcript or not receipt["conversation_id"]:
        return receipt
    try:
        root = transcript_root()
        root.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", receipt["conversation_id"])
        path = root / f"{safe_name}.md"
        error = receipt["error"] or ""
        entry = (
            f"\n## {datetime.now(timezone.utc).isoformat()} UTC\n"
            f"- model: {protect_transcript_text(receipt['model'])}\n"
            f"- workspace: {protect_transcript_text(receipt['workspace_path'])}\n"
            f"- status: {protect_transcript_text(receipt['status'])}\n\n"
            f"### Prompt\n{protect_transcript_text(prompt)}\n\n### Response\n{protect_transcript_text(receipt['response'])}\n\n### Error\n{protect_transcript_text(error)}\n"
        )
        with path.open("a", encoding="utf-8", newline="\n") as transcript:
            transcript.write(entry)
        receipt["transcript_path"] = str(path)
    except Exception as exc:
        receipt["transcript_error"] = str(exc)
    return receipt
def run_agy_prompt(
    prompt: str,
    conversation_id: str = "",
    model: str = "",
    timeout_seconds: int = 90,
    executable: str = "",
    workspace_path: str = "",
    no_transcript: bool = False,
    project_id: str = "",
    lane_id: str = "",
) -> dict[str, Any]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be greater than zero")
    resolved_workspace = validate_workspace_boundary(workspace_path)
    if not Path(resolved_workspace).is_dir():
        raise ValueError(f"workspace_path must be an existing directory: {resolved_workspace}")

    policy = resolve_model_policy(model=model, lane_id=lane_id, executable=executable, for_rpc=False)
    selected_model = policy.model_id
    selected_source = policy.source
    selected_reason = policy.reason

    selected_project_id, selected_project_source = ("", "") if conversation_id else select_agy_project(resolved_workspace, project_id)
    started = time.monotonic()
    try:
        resolved_executable = resolve_agy_executable(executable)
    except OSError as exc:
        return finalize_agy_receipt(agy_receipt(
            error={"code": "agy_unavailable", "message": str(exc)},
            error_code="agy_unavailable",
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            elapsed_seconds=time.monotonic() - started,
        ), prompt, no_transcript, selected_project_id, selected_project_source)
    command = [
        resolved_executable,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--model",
        selected_model,
        "--add-dir",
        resolved_workspace,
        "--print-timeout",
        f"{max(1, timeout_seconds - 5)}s",
    ]
    if selected_project_id:
        command.extend(["--project", selected_project_id])
    if conversation_id:
        command.extend(["--conversation", conversation_id])
    popen_options: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": resolved_workspace,
    }
    if os.name == "nt":
        popen_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_options["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **popen_options)
    except OSError as exc:
        return finalize_agy_receipt(agy_receipt(
            error={"code": "agy_unavailable", "message": str(exc)},
            error_code="agy_unavailable",
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            elapsed_seconds=time.monotonic() - started,
        ), prompt, no_transcript, selected_project_id, selected_project_source)
    try:
        stdout, stderr, post_result_cleanup = communicate_agy(process, timeout_seconds)
    except subprocess.TimeoutExpired:
        terminated = terminate_process_tree(process)
        return finalize_agy_receipt(agy_receipt(
            conversation_id=conversation_id,
            status="TIMEOUT",
            error={
                "code": "deadline_exceeded" if terminated else "kill_failed",
                "message": f"agy exceeded {timeout_seconds} seconds",
            },
            error_code="deadline_exceeded" if terminated else "kill_failed",
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            exit_code=process.poll(),
            timed_out=True,
            elapsed_seconds=time.monotonic() - started,
        ), prompt, no_transcript, selected_project_id, selected_project_source)
    elapsed = time.monotonic() - started
    try:
        raw = json.loads(stdout) if stdout.strip() else {}
    except json.JSONDecodeError:
        return finalize_agy_receipt(agy_receipt(
            conversation_id=conversation_id,
            error={"code": "invalid_agy_json", "message": stderr.strip() or "agy did not produce JSON output"},
            error_code="invalid_agy_json",
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            exit_code=process.returncode,
            elapsed_seconds=elapsed,
        ), prompt, no_transcript, selected_project_id, selected_project_source)
    if not isinstance(raw, dict):
        return finalize_agy_receipt(agy_receipt(
            conversation_id=conversation_id,
            error={"code": "invalid_agy_receipt", "message": "agy JSON output must be an object"},
            error_code="invalid_agy_receipt",
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            exit_code=process.returncode,
            elapsed_seconds=elapsed,
        ), prompt, no_transcript, selected_project_id, selected_project_source)
    raw_error = raw.get("error")
    error_text = str(raw_error or stderr).strip()
    if "unknown model" in error_text.lower() or "invalid model" in error_text.lower():
        invalidate_model_catalog_cache()
    status = str(raw.get("status") or ("SUCCESS" if process.returncode == 0 else "ERROR")).upper()
    # A natural nonzero exit still wins over any captured success JSON.
    exited_with_error = process.returncode != 0 and (
        not post_result_cleanup or (process.returncode is not None and process.returncode > 0)
    )
    error_code = ""
    if "timeout waiting for response" in error_text.lower():
        error_code = "agy_response_timeout"
    elif exited_with_error or status != "SUCCESS":
        error_code = "agy_failed"
    if exited_with_error:
        status = "ERROR"
    error: Any = raw_error
    if error_code and not error:
        error = {"code": error_code, "message": stderr.strip() or f"agy exited with code {process.returncode}"}
    return finalize_agy_receipt(
        agy_receipt(
            conversation_id=str(raw.get("conversation_id") or conversation_id),
            status=status,
            response=str(raw.get("response") or ""),
            error=error,
            error_code=error_code,
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            exit_code=process.returncode,
            elapsed_seconds=elapsed,
            post_result_cleanup=post_result_cleanup,
        ),
        prompt,
        no_transcript,
        selected_project_id,
        selected_project_source,
    )

def service_uri(session: AntigravitySession, method: str) -> str:
    return SERVICE_PREFIX.format(port=session.http_port, method=method)


class RpcError(RuntimeError):
    """Keep actionable RPC facts without exposing arbitrary server payloads."""

    def __init__(self, method: str, http_status: int, *, trajectory_missing: bool = False) -> None:
        self.http_status = http_status
        self.error_code = "trajectory_not_found" if trajectory_missing else "rpc_http_error"
        if http_status in (401, 403):
            message = "session expired or is not authorized; rediscover the local session"
        else:
            message = f"HTTP {http_status}"
            if trajectory_missing:
                message += "; trajectory not found"
        super().__init__(f"Antigravity RPC {method} failed: {message}")


def invoke_rpc(method: str, body: dict[str, Any], session: AntigravitySession | None = None, deadline: float | None = None, *, _rediscover_auth: bool = True) -> Any:
    if deadline is None:
        deadline = time.monotonic() + 30.0
    resolved_session = session or get_session_info()
    request = urllib.request.Request(
        service_uri(resolved_session, method),
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-codeium-csrf-token": resolved_session.csrf_token,
        },
    )
    if deadline is None:
        timeout = 30.0
    else:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("RPC deadline exceeded before request dispatch")
        timeout = min(30.0, remaining)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read()
    except urllib.error.HTTPError as exc:
        # Only read-only calls may retry a rotated session automatically.
        # A send/create failure stays with the delivery state machine.
        if exc.code in (401, 403) and _rediscover_auth and method in {"GetUserStatus", "GetCascadeTrajectory"}:
            exc.close()
            try:
                fresh_session = get_session_info()
            except Exception:
                raise RpcError(method, exc.code) from exc
            if (fresh_session.http_port, fresh_session.csrf_token) != (resolved_session.http_port, resolved_session.csrf_token):
                return invoke_rpc(method, body, fresh_session, deadline, _rediscover_auth=False)
        trajectory_missing = False
        if method == "GetCascadeTrajectory" and exc.code in (404, 500):
            try:
                payload = json.loads(exc.read(8192).decode("utf-8"))
                trajectory_missing = isinstance(payload, dict) and str(payload.get("message", "")).lower().startswith("trajectory not found")
            except (ValueError, OSError):
                pass
        exc.close()
        raise RpcError(method, exc.code, trajectory_missing=trajectory_missing) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError) or isinstance(exc, TimeoutError):
            message = "request timed out; check that Antigravity is running and retry"
        else:
            message = "local session is unavailable; rediscover the session and retry"
        raise RuntimeError(f"Antigravity RPC {method} failed: {message}") from exc

    if not data:
        return {}
    return json.loads(data.decode("utf-8"))


def new_cascade(
    workspace_paths: list[str] | None = None,
    model: str = "",
    cascade_id: str = "",
    session: AntigravitySession | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    import uuid

    resolved_model = resolve_model_selection(model)
    body: dict[str, Any] = {
        "source": 1,
        "cascadeId": cascade_id or str(uuid.uuid4()),
        "requestedModel": resolved_model.model_enum or resolved_model.model_id,
    }
    if workspace_paths:
        body["workspaceUris"] = [convert_to_file_uri(path) for path in workspace_paths]

    response = invoke_rpc("StartCascade", body, session, deadline)
    return {
        "cascadeId": response.get("cascadeId") or body["cascadeId"],
        "workspaceUris": body.get("workspaceUris", []),
        "response": response,
    }


def send_message(
    cascade_id: str,
    text: str,
    model: str = "",
    omit_requested_model: bool = False,
    session: AntigravitySession | None = None,
    deadline: float | None = None,
) -> Any:
    body: dict[str, Any] = {"cascadeId": cascade_id, "items": [{"text": text}]}
    if not omit_requested_model:
        resolved_model = resolve_model_selection(model)
        body["cascadeConfig"] = {
            "plannerConfig": {
                # Current Antigravity executors require the planner to be
                # explicitly declarative. An empty mixin keeps the built-in
                # components while requestedModel selects the generator.
                "declarativeMixinConfig": {},
                "requestedModel": {
                    "model": resolved_model.model_enum or resolved_model.model_id,
                },
            }
        }
    return invoke_rpc("SendUserCascadeMessage", body, session, deadline)


def _rpc_receipt(
    *,
    cascade_id: str,
    marker: str,
    status: str,
    response: str,
    error: str | None,
    model: str,
    model_source: str = "",
    model_reason: str = "",
    workspace_path: str,
    started: float,
    timed_out: bool = False,
    delivery_state: str = "NOT_SENT",
    safe_to_fallback: bool = True,
    request_id: str = "",
    request_id_source: str = "provided",
    mission_id: str = "",
    lane_id: str = "",
    owner_id: str = "",
    lane_epoch: int = 0,
    lane_state: str = "",
    dispatch_phase: str = "",
) -> dict[str, Any]:
    terminal = status in {"COMPLETED", "ERROR", "CONFLICT"}
    return {
        "transport": "rpc",
        "legacy": False,
        "private": True,
        "conversation_id": cascade_id,
        "cascade_id": cascade_id,
        "marker": marker,
        "request_id": request_id,
        "request_id_source": request_id_source,
        "mission_id": mission_id,
        "lane_id": lane_id,
        "owner_id": owner_id,
        "lane_epoch": lane_epoch,
        "lane_state": lane_state or ("ACTIVE" if owner_id else "UNBOUND"),
        "status": status,
        "delivery_state": delivery_state,
        "dispatch_phase": dispatch_phase,
        "safe_to_fallback": safe_to_fallback,
        "retryable": not terminal,
        "response": response,
        "error": error,
        "model": model,
        "model_source": model_source,
        "model_reason": model_reason,
        "workspace_path": workspace_path,
        "timed_out": timed_out,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "usable": status == "COMPLETED",
        "visibility": "hub_visible" if status == "COMPLETED" else "not_verified",
        "visibility_evidence": (
            "native cascade indexed by Antigravity Hub"
            if status == "COMPLETED"
            else "RPC attempt did not complete"
        ),
        "fallback_used": False,
        "attempted_transports": ["rpc"],
        "resume_command": f"rpc cascade {cascade_id}" if cascade_id else "",
    }


def _reconcile_delivery(
    cascade_id: str,
    marker: str,
    deadline: float,
    session: AntigravitySession,
    model: str,
    workspace_path: str,
    started: float,
    request_id: str,
    request_id_source: str,
    mission_id: str,
    lane_id: str,
    model_source: str = "",
    model_reason: str = "",
    owner_id: str = "",
    lane_epoch: int = 0,
    lane_state: str = "",
) -> dict[str, Any]:
    try:
        outcome = wait_trajectory_outcome(
            cascade_id,
            re.escape(marker),
            session=session,
            deadline=deadline,
            turn_marker=marker,
        )
        if outcome.get("matched"):
            return _rpc_receipt(
                cascade_id=cascade_id,
                marker=marker,
                status="COMPLETED",
                response=str(outcome.get("response") or ""),
                error=None,
                model=model,
                model_source=model_source,
                model_reason=model_reason,
                workspace_path=workspace_path,
                started=started,
                delivery_state="COMPLETED",
                safe_to_fallback=False,
                request_id=request_id,
                request_id_source=request_id_source,
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=owner_id,
                lane_epoch=lane_epoch,
                lane_state=lane_state,
            )
        failure = str(outcome.get("failure") or "")
        if failure and classify_predispatch_failure(failure) == HealthState.INPUT_REQUIRED:
            return _rpc_receipt(
                cascade_id=cascade_id,
                marker=marker,
                status="INPUT_REQUIRED",
                response=str(outcome.get("response") or ""),
                error=failure,
                model=model,
                model_source=model_source,
                model_reason=model_reason,
                workspace_path=workspace_path,
                started=started,
                delivery_state="INPUT_REQUIRED",
                safe_to_fallback=False,
                request_id=request_id,
                request_id_source=request_id_source,
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=owner_id,
                lane_epoch=lane_epoch,
                lane_state=lane_state,
            )
        return _rpc_receipt(
            cascade_id=cascade_id,
            marker=marker,
            status="ACCEPTED_PENDING",
            response=str(outcome.get("response") or ""),
            error=str(outcome.get("failure") or "") or None,
            model=model,
            model_source=model_source,
            model_reason=model_reason,
            workspace_path=workspace_path,
            started=started,
            timed_out=True,
            delivery_state="ACCEPTED_PENDING",
            safe_to_fallback=False,
            request_id=request_id,
            request_id_source=request_id_source,
            mission_id=mission_id,
            lane_id=lane_id,
            owner_id=owner_id,
            lane_epoch=lane_epoch,
            lane_state=lane_state,
            dispatch_phase="reconcile",
        )
    except Exception as exc:
        permission_required = classify_predispatch_failure(exc) == HealthState.INPUT_REQUIRED
        receipt = _rpc_receipt(
            cascade_id=cascade_id,
            marker=marker,
            status="INPUT_REQUIRED" if permission_required else "DELIVERY_UNKNOWN",
            response="",
            error=str(exc),
            model=model,
            model_source=model_source,
            model_reason=model_reason,
            workspace_path=workspace_path,
            started=started,
            delivery_state="INPUT_REQUIRED" if permission_required else "DELIVERY_UNKNOWN",
            safe_to_fallback=False,
            request_id=request_id,
            request_id_source=request_id_source,
            mission_id=mission_id,
            lane_id=lane_id,
            owner_id=owner_id,
            lane_epoch=lane_epoch,
            lane_state=lane_state,
            dispatch_phase="reconcile",
        )
        if isinstance(exc, RpcError):
            receipt["error_code"] = exc.error_code
            receipt["http_status"] = exc.http_status
            if exc.error_code == "trajectory_not_found":
                receipt["recovery_action"] = "reconcile_original_request; missing trajectory does not prove NOT_SENT"
        return receipt


def run_visible_rpc_prompt(
    prompt: str,
    *,
    conversation_id: str = "",
    model: str = "",
    timeout_seconds: int = 90,
    workspace_path: str = "",
    request_id: str = "",
    mission_id: str = "",
    lane_id: str = "",
    project_id: str = "",
    journal_path: str = "",
    executable: str = "",
    owner_id: str = "",
    lane_epoch: int = 0,
    lane_lease_seconds: float = 60.0,
    lane_quota: int = -1,
    auto_launch: bool = False,
    auto_launch_timeout_seconds: float = 30.0,
    auto_launch_poll_interval_seconds: float = 0.5,
    gui_path: str = "",
    platform_name: str = "",
    gui_launcher: Callable[[list[str]], Any] | None = None,
    process_scanner: Callable[[], bool | None] | None = None,
) -> dict[str, Any]:
    """Send one idempotent Hub-native prompt; ambiguous delivery never falls back."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be greater than zero")

    import uuid

    started = time.monotonic()
    deadline = started + timeout_seconds
    resolved_workspace = validate_workspace_boundary(workspace_path)

    policy = resolve_model_policy(
        model=model,
        lane_id=lane_id,
        executable=executable,
        for_rpc=True,
    )
    selected_model = policy.model_id
    selected_source = policy.source
    selected_reason = policy.reason

    effective_owner_id = owner_id.strip() if owner_id else ""
    lane_state = "ACTIVE" if effective_owner_id else "UNBOUND"
    if effective_owner_id and (not mission_id.strip() or not lane_id.strip()):
        raise ValueError("owner_id coordination requires non-empty mission_id and lane_id")

    if not _GLOBAL_CIRCUIT_BREAKER.allow_request():
        return _rpc_receipt(
            cascade_id="",
            marker="",
            status="UNAVAILABLE",
            response="",
            error="Circuit breaker is OPEN; pre-dispatch request rejected fast",
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            started=started,
            delivery_state="NOT_SENT",
            safe_to_fallback=True,
            request_id=request_id.strip() or str(uuid.uuid4()),
            request_id_source="provided" if request_id.strip() else "generated",
            mission_id=mission_id,
            lane_id=lane_id,
            owner_id=effective_owner_id,
            lane_epoch=lane_epoch,
            lane_state=lane_state,
        )

    effective_request_id = request_id.strip() or str(uuid.uuid4())
    request_id_source = "provided" if request_id.strip() else "generated"
    cascade_id = conversation_id.strip() or str(uuid.uuid4())
    marker = f"ANTIGRAVITY_BRIDGE_MARKER_{uuid.uuid4().hex}"
    journal = RequestJournal(journal_path)
    fingerprint = request_fingerprint(
        prompt,
        conversation_id,
        model,
        resolved_workspace,
        mission_id,
        lane_id,
        project_id,
    )
    legacy_fingerprint = request_fingerprint(
        prompt,
        conversation_id,
        model,
        resolved_workspace,
        mission_id,
        lane_id,
    )
    claim = journal.claim(effective_request_id, fingerprint, legacy_fingerprint)

    if claim["kind"] == "conflict":
        return _rpc_receipt(
            cascade_id="",
            marker="",
            status="CONFLICT",
            response="",
            error="request_id was already used with different request content",
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            started=started,
            delivery_state="CONFLICT",
            safe_to_fallback=False,
            request_id=effective_request_id,
            request_id_source=request_id_source,
            mission_id=mission_id,
            lane_id=lane_id,
            owner_id=effective_owner_id,
            lane_epoch=lane_epoch,
            lane_state=lane_state,
        )

    if claim["kind"] == "replay":
        saved = claim.get("receipt") or {}
        if saved.get("transport") == "agy" or claim.get("state") == "AGY_FALLBACK_PENDING":
            saved["replayed"] = True
            return saved
        prior_state = str(saved.get("delivery_state") or claim.get("state") or "")
        if prior_state not in DELIVERY_PENDING:
            saved["replayed"] = True
            return saved

        cascade_id = str(saved.get("cascade_id") or claim.get("cascade_id") or "")
        marker = str(saved.get("marker") or claim.get("marker") or "")
        if not cascade_id or not marker:
            return _rpc_receipt(
                cascade_id=cascade_id,
                marker=marker,
                status="IN_PROGRESS",
                response="",
                error="an identical request is already being prepared",
                model=selected_model,
                model_source=selected_source,
                model_reason=selected_reason,
                workspace_path=resolved_workspace,
                started=started,
                delivery_state="IN_PROGRESS",
                safe_to_fallback=False,
                request_id=effective_request_id,
                request_id_source=request_id_source,
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=effective_owner_id,
                lane_epoch=lane_epoch,
                lane_state=lane_state,
            )
        try:
            session = get_session_info()
        except Exception:
            return _rpc_receipt(
                cascade_id=cascade_id,
                marker=marker,
                status="DELIVERY_UNKNOWN",
                response="",
                error="delivery is pending and session discovery failed",
                model=selected_model,
                model_source=selected_source,
                model_reason=selected_reason,
                workspace_path=resolved_workspace,
                started=started,
                delivery_state="DELIVERY_UNKNOWN",
                safe_to_fallback=False,
                request_id=effective_request_id,
                request_id_source=request_id_source,
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=effective_owner_id,
                lane_epoch=lane_epoch,
                lane_state=lane_state,
            )
        receipt = _reconcile_delivery(
            cascade_id,
            marker,
            deadline,
            session,
            selected_model,
            resolved_workspace,
            started,
            effective_request_id,
            request_id_source,
            mission_id,
            lane_id,
            model_source=selected_source,
            model_reason=selected_reason,
            owner_id=effective_owner_id,
            lane_epoch=lane_epoch,
            lane_state=lane_state,
        )
        journal.finish(effective_request_id, receipt)
        if receipt.get("delivery_state") == "COMPLETED":
            _GLOBAL_CIRCUIT_BREAKER.record_success()
        return receipt

    if effective_owner_id:
        auth = journal.authorize_lane_prompt(
            mission_id=mission_id,
            lane_id=lane_id,
            owner_id=effective_owner_id,
            epoch=lane_epoch,
            lease_seconds=lane_lease_seconds,
            quota=lane_quota,
            consume_quota=False,
        )
        if not auth["authorized"]:
            receipt = _rpc_receipt(
                cascade_id="",
                marker="",
                status=auth["status"],
                response="",
                error=auth.get("error"),
                model=selected_model,
                model_source=selected_source,
                model_reason=selected_reason,
                workspace_path=resolved_workspace,
                started=started,
                delivery_state="NOT_SENT",
                safe_to_fallback=False,
                request_id=effective_request_id,
                request_id_source=request_id_source,
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=effective_owner_id,
                lane_epoch=auth.get("epoch", lane_epoch),
                lane_state=auth.get("lane_state", "BUSY"),
            )
            journal.finish(effective_request_id, receipt)
            return receipt
        lane_epoch = auth.get("epoch", lane_epoch)
        lane_state = auth.get("lane_state", "ACTIVE")

    auto_launch_info: dict[str, Any] = {"enabled": bool(auto_launch), "attempted": False, "status": "SKIPPED"}
    session: AntigravitySession | None = None
    if auto_launch:
        remaining = max(0.0, deadline - time.monotonic())
        session, auto_launch_info = prepare_session_for_dispatch(
            auto_launch=True,
            auto_launch_timeout_seconds=min(max(0.1, auto_launch_timeout_seconds), remaining),
            auto_launch_poll_interval_seconds=auto_launch_poll_interval_seconds,
            gui_path=gui_path,
            platform_name=platform_name,
            gui_launcher=gui_launcher,
            process_scanner=process_scanner,
        )
        if auto_launch_info.get("status") == HealthState.INPUT_REQUIRED:
            receipt = _rpc_receipt(
                cascade_id=cascade_id,
                marker=marker,
                status=HealthState.INPUT_REQUIRED,
                response="",
                error=auto_launch_info.get("reason") or auto_launch_info.get("probe_error") or "Antigravity requires user authorization",
                model=selected_model,
                model_source=selected_source,
                model_reason=selected_reason,
                workspace_path=resolved_workspace,
                started=started,
                delivery_state="NOT_SENT",
                safe_to_fallback=False,
                request_id=effective_request_id,
                request_id_source=request_id_source,
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=effective_owner_id,
                lane_epoch=lane_epoch,
                lane_state=lane_state,
                dispatch_phase="prepare",
            )
            receipt["auto_launch"] = auto_launch_info
            journal.finish(effective_request_id, receipt)
            return receipt
        if session is None and auto_launch_info.get("status") == HealthState.UNAVAILABLE:
            receipt = _rpc_receipt(
                cascade_id=cascade_id,
                marker=marker,
                status="ERROR",
                response="",
                error=auto_launch_info.get("reason") or "Antigravity GUI did not become ready before the auto-launch deadline",
                model=selected_model,
                model_source=selected_source,
                model_reason=selected_reason,
                workspace_path=resolved_workspace,
                started=started,
                delivery_state="NOT_SENT",
                safe_to_fallback=True,
                request_id=effective_request_id,
                request_id_source=request_id_source,
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=effective_owner_id,
                lane_epoch=lane_epoch,
                lane_state=lane_state,
            )
            receipt["auto_launch"] = auto_launch_info
            journal.finish(effective_request_id, receipt)
            return receipt

    # Persist caller-visible IDs before StartCascade so a Start timeout is recoverable.
    journal.prepare_delivery(effective_request_id, cascade_id, marker, state="PREPARING")
    try:
        session = session or get_session_info()
        if not conversation_id.strip():
            cascade = new_cascade(
                [resolved_workspace],
                model=selected_model,
                cascade_id=cascade_id,
                session=session,
                deadline=deadline,
            )
            # The server's acknowledged ID is authoritative. Persist it before
            # any message can be delivered or another process can reconcile it.
            cascade_id = str(cascade.get("cascadeId") or cascade_id)
            journal.prepare_delivery(effective_request_id, cascade_id, marker, state="PREPARING")
    except Exception as exc:
        failure_class = classify_predispatch_failure(exc)
        if failure_class == HealthState.UNAVAILABLE:
            _GLOBAL_CIRCUIT_BREAKER.record_failure(failure_class)
        receipt = _rpc_receipt(
            cascade_id=cascade_id,
            marker=marker,
            status=failure_class if failure_class == HealthState.INPUT_REQUIRED else "ERROR",
            response="",
            error=str(exc),
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            started=started,
            delivery_state="NOT_SENT",
            safe_to_fallback=failure_class != HealthState.INPUT_REQUIRED,
            request_id=effective_request_id,
            request_id_source=request_id_source,
            mission_id=mission_id,
            lane_id=lane_id,
            owner_id=effective_owner_id,
            lane_epoch=lane_epoch,
            lane_state=lane_state,
            dispatch_phase="prepare",
        )
        receipt["auto_launch"] = auto_launch_info
        receipt["recovery_action"] = "retry_same_request_after_session_recovery" if failure_class == HealthState.INPUT_REQUIRED else "retry_same_request; prompt was not sent"
        journal.finish(effective_request_id, receipt)
        return receipt

    if effective_owner_id:
        quota_result = journal.consume_lane_quota(
            mission_id=mission_id,
            lane_id=lane_id,
            owner_id=effective_owner_id,
            epoch=lane_epoch,
            amount=1,
        )
        if quota_result.get("kind") != "ok":
            receipt = _rpc_receipt(
                cascade_id=cascade_id,
                marker=marker,
                status="QUOTA_EXCEEDED" if quota_result.get("kind") == "exhausted" else "LANE_BUSY",
                response="",
                error=quota_result.get("reason") or f"Lane coordination rejected dispatch: {quota_result.get('kind', 'unknown')}",
                model=selected_model,
                model_source=selected_source,
                model_reason=selected_reason,
                workspace_path=resolved_workspace,
                started=started,
                delivery_state="NOT_SENT",
                safe_to_fallback=False,
                request_id=effective_request_id,
                request_id_source=request_id_source,
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=effective_owner_id,
                lane_epoch=lane_epoch,
                lane_state=quota_result.get("lane_state", "BUSY"),
            )
            receipt["quota"] = quota_result
            receipt["auto_launch"] = auto_launch_info
            journal.finish(effective_request_id, receipt)
            return receipt

    journal.prepare_delivery(effective_request_id, cascade_id, marker, state="DELIVERING")
    marked_prompt = (
        f"{prompt.rstrip()}\n\n"
        f"Please finish your reply with this exact marker on its own line: {marker}"
    )
    try:
        send_message(
            cascade_id,
            marked_prompt,
            model=selected_model,
            session=session,
            deadline=deadline,
        )
    except Exception as exc:
        _GLOBAL_CIRCUIT_BREAKER.record_failure("DELIVERY_UNKNOWN")
        receipt = _rpc_receipt(
            cascade_id=cascade_id,
            marker=marker,
            status="DELIVERY_UNKNOWN",
            response="",
            error=str(exc),
            model=selected_model,
            model_source=selected_source,
            model_reason=selected_reason,
            workspace_path=resolved_workspace,
            started=started,
            delivery_state="DELIVERY_UNKNOWN",
            safe_to_fallback=False,
            request_id=effective_request_id,
            request_id_source=request_id_source,
            mission_id=mission_id,
            lane_id=lane_id,
            owner_id=effective_owner_id,
            lane_epoch=lane_epoch,
            lane_state=lane_state,
        )
        receipt["auto_launch"] = auto_launch_info
        journal.finish(effective_request_id, receipt)
        return receipt

    receipt = _reconcile_delivery(
        cascade_id,
        marker,
        deadline,
        session,
        selected_model,
        resolved_workspace,
        started,
        effective_request_id,
        request_id_source,
        mission_id,
        lane_id,
        model_source=selected_source,
        model_reason=selected_reason,
        owner_id=effective_owner_id,
        lane_epoch=lane_epoch,
        lane_state=lane_state,
    )
    receipt["auto_launch"] = auto_launch_info
    if receipt.get("delivery_state") == "COMPLETED":
        _GLOBAL_CIRCUIT_BREAKER.record_success()
    journal.finish(effective_request_id, receipt)
    return receipt


def run_prompt(
    prompt: str,
    *,
    transport: str = DEFAULT_PROMPT_TRANSPORT,
    conversation_id: str = "",
    model: str = "",
    timeout_seconds: int = 90,
    executable: str = "",
    workspace_path: str = "",
    no_transcript: bool = False,
    project_id: str = "",
    request_id: str = "",
    mission_id: str = "",
    lane_id: str = "",
    journal_path: str = "",
    owner_id: str = "",
    lane_epoch: int = 0,
    lane_lease_seconds: float = 60.0,
    lane_quota: int = -1,
    auto_launch: bool = True,
    auto_launch_timeout_seconds: float = 30.0,
    auto_launch_poll_interval_seconds: float = 0.5,
    gui_path: str = "",
    platform_name: str = "",
    gui_launcher: Callable[[list[str]], Any] | None = None,
    process_scanner: Callable[[], bool | None] | None = None,
) -> dict[str, Any]:
    if transport not in {"auto", "rpc", "agy"}:
        raise ValueError("transport must be one of: auto, rpc, agy")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be greater than zero")
    if transport == "agy" and owner_id.strip():
        raise ValueError("owner_id lane coordination is unavailable for direct agy transport")

    deadline = time.monotonic() + timeout_seconds
    if transport in {"auto", "rpc"}:
        rpc_receipt = run_visible_rpc_prompt(
            prompt,
            conversation_id=conversation_id,
            model=model,
            timeout_seconds=deadline - time.monotonic(),
            workspace_path=workspace_path,
            request_id=request_id,
            mission_id=mission_id,
            lane_id=lane_id,
            project_id=project_id,
            journal_path=journal_path,
            executable=executable,
            owner_id=owner_id,
            lane_epoch=lane_epoch,
            lane_lease_seconds=lane_lease_seconds,
            lane_quota=lane_quota,
            auto_launch=auto_launch,
            auto_launch_timeout_seconds=auto_launch_timeout_seconds,
            auto_launch_poll_interval_seconds=auto_launch_poll_interval_seconds,
            gui_path=gui_path,
            platform_name=platform_name,
            gui_launcher=gui_launcher,
            process_scanner=process_scanner,
        )
        if (
            transport == "rpc"
            or rpc_receipt["usable"]
            or not rpc_receipt.get("safe_to_fallback", True)
        ):
            return rpc_receipt

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            rpc_receipt["fallback_skipped"] = "global_deadline_exceeded"
            return rpc_receipt

        fallback_request_id = str(rpc_receipt.get("request_id") or request_id).strip()
        fallback_workspace = validate_workspace_boundary(workspace_path)
        fallback_fingerprint = request_fingerprint(
            prompt,
            conversation_id,
            model,
            fallback_workspace,
            mission_id,
            lane_id,
            project_id,
        )
        legacy_fallback_fingerprint = request_fingerprint(
            prompt,
            conversation_id,
            model,
            fallback_workspace,
            mission_id,
            lane_id,
        )
        journal = RequestJournal(journal_path)
        pending_receipt = dict(rpc_receipt)
        pending_receipt.update(
            {
                "transport": "agy",
                "status": "AGY_FALLBACK_PENDING",
                "delivery_state": "AGY_FALLBACK_PENDING",
                "conversation_id": "",
                "cascade_id": "",
                "marker": "",
                "response": "",
                "error": None,
                "usable": False,
                "safe_to_fallback": False,
                "fallback_used": True,
                "attempted_transports": ["rpc", "agy"],
                "rpc_cascade_id": rpc_receipt.get("cascade_id", ""),
            }
        )
        reservation = journal.reserve_agy_dispatch(
            fallback_request_id,
            fallback_fingerprint,
            pending_receipt,
            legacy_fallback_fingerprint,
        )
        if reservation.get("kind") != "reserved":
            if reservation.get("kind") == "replay" and reservation.get("receipt"):
                replay = reservation["receipt"]
                replay["replayed"] = True
                return replay
            rpc_receipt["safe_to_fallback"] = False
            rpc_receipt["fallback_skipped"] = str(reservation.get("kind") or "reservation_failed")
            return rpc_receipt

        fallback_lane_epoch = int(rpc_receipt.get("lane_epoch", lane_epoch) or 0)
        fallback_lane_state = str(rpc_receipt.get("lane_state") or "UNBOUND")
        if owner_id.strip():
            auth = journal.authorize_lane_prompt(
                mission_id=mission_id,
                lane_id=lane_id,
                owner_id=owner_id.strip(),
                epoch=fallback_lane_epoch,
                lease_seconds=lane_lease_seconds,
                quota=lane_quota,
                consume_quota=True,
            )
            if not auth.get("authorized"):
                blocked = dict(rpc_receipt)
                blocked.update(
                    {
                        "status": auth.get("status", "LANE_BUSY"),
                        "delivery_state": "NOT_SENT",
                        "error": auth.get("error") or "Lane coordination rejected AGY fallback",
                        "safe_to_fallback": False,
                        "lane_epoch": auth.get("epoch", fallback_lane_epoch),
                        "lane_state": auth.get("lane_state", "BUSY"),
                        "fallback_skipped": "lane_authorization_failed",
                    }
                )
                journal.finish(fallback_request_id, blocked)
                return blocked
            fallback_lane_epoch = int(auth.get("epoch", fallback_lane_epoch) or 0)
            fallback_lane_state = str(auth.get("lane_state") or "ACTIVE")

        try:
            agy_receipt_value = run_agy_prompt(
                prompt,
                model=model,
                timeout_seconds=remaining,
                executable=executable,
                workspace_path=workspace_path,
                no_transcript=no_transcript,
                project_id=project_id,
                lane_id=lane_id,
            )
        except Exception as exc:
            unknown = dict(pending_receipt)
            unknown.update(
                {
                    "status": "DELIVERY_UNKNOWN",
                    "delivery_state": "DELIVERY_UNKNOWN",
                    "error": str(exc),
                    "usable": False,
                    "retryable": False,
                    "owner_id": owner_id.strip(),
                    "lane_epoch": fallback_lane_epoch,
                    "lane_state": fallback_lane_state,
                }
            )
            journal.finish(fallback_request_id, unknown)
            return unknown
        agy_receipt_value.update(
            {
                "request_id": fallback_request_id,
                "request_id_source": rpc_receipt.get("request_id_source", "provided"),
                "mission_id": mission_id,
                "lane_id": lane_id,
                "owner_id": owner_id.strip(),
                "lane_epoch": fallback_lane_epoch,
                "lane_state": fallback_lane_state,
                "delivery_state": "COMPLETED" if agy_receipt_value.get("usable") else str(agy_receipt_value.get("status") or "ERROR"),
                "safe_to_fallback": False,
                "retryable": False,
                "fallback_used": True,
                "attempted_transports": ["rpc", "agy"],
                "rpc_cascade_id": rpc_receipt.get("cascade_id", ""),
                "rpc_failure": rpc_receipt.get("error"),
                "auto_launch": rpc_receipt.get("auto_launch", {}),
                "fallback_continuation": (
                    "new_conversation" if conversation_id else "native_agy"
                ),
                "visibility": "not_verified",
                "visibility_evidence": "agy fallback is not a Hub-native visible cascade",
            }
        )
        journal.finish(fallback_request_id, agy_receipt_value)
        return agy_receipt_value

    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    resolved_workspace = validate_workspace_boundary(workspace_path)
    direct_request_id = request_id.strip() or str(uuid.uuid4())
    request_fields = (prompt, conversation_id, model, resolved_workspace, mission_id, lane_id)
    delivery = {
        "request_id": direct_request_id,
        "request_id_source": "provided" if request_id.strip() else "generated",
        "mission_id": mission_id,
        "lane_id": lane_id,
        "safe_to_fallback": False,
        "fallback_used": False,
        "attempted_transports": ["agy"],
        "delivery_guarantee": "at_most_once",
    }
    pending = agy_receipt(status="DELIVERING", model=model, workspace_path=resolved_workspace)
    pending.update(delivery, delivery_state="DELIVERING", retryable=False)
    journal = RequestJournal(journal_path)
    reservation = journal.reserve_agy_dispatch(
        direct_request_id,
        request_fingerprint(*request_fields, project_id),
        pending,
        request_fingerprint(*request_fields),
    )
    if reservation["kind"] == "conflict":
        return {
            **pending,
            "status": "CONFLICT",
            "delivery_state": "CONFLICT",
            "error": "request_id was already used with different request content",
            "attempted_transports": [],
        }
    if reservation["kind"] == "replay":
        saved = reservation["receipt"]
        if saved:
            return {**saved, "replayed": True}
        state = reservation["state"]
        return {
            **pending,
            "status": state,
            "delivery_state": state,
            "transport": "",
            "attempted_transports": [],
            "replayed": True,
        }

    try:
        direct_receipt = run_agy_prompt(
            prompt,
            conversation_id=conversation_id,
            model=model,
            timeout_seconds=timeout_seconds,
            executable=executable,
            workspace_path=resolved_workspace,
            no_transcript=no_transcript,
            project_id=project_id,
            lane_id=lane_id,
        )
    except Exception as exc:
        direct_receipt = agy_receipt(error=str(exc), model=model, workspace_path=resolved_workspace)
    if direct_receipt.get("usable"):
        delivery_state = "COMPLETED"
    elif direct_receipt.get("error_code") == "agy_unavailable":
        delivery_state = "NOT_SENT"
    else:
        delivery_state = "DELIVERY_UNKNOWN"
    direct_receipt.update(delivery, delivery_state=delivery_state, retryable=delivery_state == "NOT_SENT")
    journal.finish(direct_request_id, direct_receipt)
    return direct_receipt

def get_trajectory(cascade_id: str, verbosity: int = 2, session: AntigravitySession | None = None, deadline: float | None = None) -> Any:
    envelope = invoke_rpc("GetCascadeTrajectory", {"cascadeId": cascade_id, "verbosity": verbosity}, session, deadline)
    return envelope.get("trajectory")


def trajectory_steps(trajectory: Any) -> list[Any]:
    if not isinstance(trajectory, dict):
        return []
    steps = trajectory.get("steps")
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def trajectory_turn_steps(trajectory: Any, turn_marker: str = "") -> list[Any]:
    steps = trajectory_steps(trajectory)
    if not turn_marker:
        return steps
    for index in range(len(steps) - 1, -1, -1):
        step = steps[index]
        if step.get("type") == "CORTEX_STEP_TYPE_USER_INPUT" and turn_marker in json.dumps(
            step.get("userInput", {}), ensure_ascii=False
        ):
            return steps[index + 1 :]
    return []


def latest_planner_response_text(trajectory: Any, turn_marker: str = "") -> str:
    for step in reversed(trajectory_turn_steps(trajectory, turn_marker)):
        if step.get("type") == "CORTEX_STEP_TYPE_PLANNER_RESPONSE":
            return str(step.get("plannerResponse", {}).get("response", ""))
    return ""


def latest_error_text(trajectory: Any, turn_marker: str = "") -> str:
    for step in reversed(trajectory_turn_steps(trajectory, turn_marker)):
        if step.get("type") == "CORTEX_STEP_TYPE_ERROR_MESSAGE":
            error_message = step.get("errorMessage", {})
            error = error_message.get("error", {})
            return str(error.get("shortError") or error.get("userErrorMessage") or json.dumps(error_message, separators=(",", ":")))
    return ""


def wait_trajectory_outcome(
    cascade_id: str,
    pattern: str,
    timeout_seconds: int = 90,
    poll_interval_seconds: int = 3,
    session: AntigravitySession | None = None,
    deadline: float | None = None,
    turn_marker: str = "",
) -> dict[str, Any]:
    deadline = deadline if deadline is not None else time.monotonic() + timeout_seconds
    last_trajectory: Any = None
    last_response = ""
    last_error = ""
    last_combined = ""
    compiled = re.compile(pattern)

    while True:
        last_trajectory = get_trajectory(cascade_id, session=session, deadline=deadline)
        last_response = latest_planner_response_text(last_trajectory, turn_marker)
        last_error = latest_error_text(last_trajectory, turn_marker)
        last_combined = "\n".join([last_response, last_error])

        if last_error:
            return {
                "cascadeId": cascade_id,
                "pattern": pattern,
                "matched": False,
                "timedOut": False,
                "trajectory": last_trajectory,
                "response": last_response,
                "failure": last_error,
                "observedText": last_combined,
            }

        if compiled.search(last_response):
            return {
                "cascadeId": cascade_id,
                "pattern": pattern,
                "matched": True,
                "timedOut": False,
                "trajectory": last_trajectory,
                "response": last_response,
                "failure": "",
                "observedText": last_combined,
            }
        if time.monotonic() >= deadline:
            break
        time.sleep(min(poll_interval_seconds, max(0.0, deadline-time.monotonic())))

    return {
        "cascadeId": cascade_id,
        "pattern": pattern,
        "matched": False,
        "timedOut": True,
        "trajectory": last_trajectory,
        "response": last_response,
        "failure": last_error,
        "observedText": last_combined,
    }


def compact_outcome(outcome: dict[str, Any], include_trajectory: bool = False) -> dict[str, Any]:
    compact = dict(outcome)
    if not include_trajectory:
        compact.pop("trajectory", None)
    return compact


def print_json(value: Any) -> None:
    sys.stdout.buffer.write((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Talk to a locally logged-in Antigravity session.")
    subparsers = parser.add_subparsers(dest="action", required=True)

    discover = subparsers.add_parser("discover")
    discover.add_argument("--show-secret", action="store_true")

    prompt = subparsers.add_parser("prompt", help="Run a prompt through the official agy CLI by default.")
    prompt.add_argument("--prompt", required=True)
    prompt.add_argument("--conversation", default="")
    prompt.add_argument("--model", default="")
    prompt.add_argument("--transport", choices=["auto", "rpc", "agy"], default=DEFAULT_PROMPT_TRANSPORT)
    prompt.add_argument("--timeout-seconds", type=int, default=90)
    prompt.add_argument("--agy-executable", default="")
    prompt.add_argument("--no-transcript", action="store_true")
    prompt.add_argument("--project-id", default="")
    prompt.add_argument("--request-id", default="", help="Keep this value for retries to avoid duplicate delivery.")
    prompt.add_argument("--mission-id", default="")
    prompt.add_argument("--lane-id", default="")
    prompt.add_argument("--owner-id", default="")
    prompt.add_argument("--lane-epoch", type=int, default=0)
    prompt.add_argument("--lane-lease-seconds", type=float, default=60.0)
    prompt.add_argument("--lane-quota", type=int, default=-1)
    prompt.add_argument(
        "--no-auto-launch",
        dest="auto_launch",
        action="store_false",
        default=True,
        help="Do not open the Antigravity GUI when the pre-dispatch session is unavailable.",
    )
    prompt.add_argument("--auto-launch-timeout-seconds", type=float, default=30.0)
    prompt.add_argument("--auto-launch-poll-interval-seconds", type=float, default=0.5)
    prompt.add_argument("--gui-path", default="", help="Optional Antigravity GUI executable/app path.")
    prompt.add_argument("--workspace-path", default=os.getcwd())

    lane = subparsers.add_parser("lane", help="Manage lane leases and coordination.")
    lane_sub = lane.add_subparsers(dest="lane_action", required=True)

    c_claim = lane_sub.add_parser("claim")
    c_claim.add_argument("--mission-id", required=True)
    c_claim.add_argument("--lane-id", required=True)
    c_claim.add_argument("--owner-id", required=True)
    c_claim.add_argument("--lease-seconds", type=float, default=60.0)
    c_claim.add_argument("--quota", type=int, default=-1)
    c_claim.add_argument("--epoch", type=int, default=0)
    c_claim.add_argument("--journal-path", default="")

    c_renew = lane_sub.add_parser("renew")
    c_renew.add_argument("--mission-id", required=True)
    c_renew.add_argument("--lane-id", required=True)
    c_renew.add_argument("--owner-id", required=True)
    c_renew.add_argument("--epoch", type=int, default=0)
    c_renew.add_argument("--lease-seconds", type=float, default=60.0)
    c_renew.add_argument("--journal-path", default="")

    c_cancel = lane_sub.add_parser("cancel")
    c_cancel.add_argument("--mission-id", required=True)
    c_cancel.add_argument("--lane-id", required=True)
    c_cancel.add_argument("--journal-path", default="")

    c_release = lane_sub.add_parser("release")
    c_release.add_argument("--mission-id", required=True)
    c_release.add_argument("--lane-id", required=True)
    c_release.add_argument("--owner-id", required=True)
    c_release.add_argument("--epoch", type=int, default=0)
    c_release.add_argument("--journal-path", default="")

    start = subparsers.add_parser("start")
    start.add_argument("--workspace-path", default=os.getcwd())
    start.add_argument("--opening-prompt", required=True)
    start.add_argument("--model", default="")
    start.add_argument("--wait-pattern", default="")
    start.add_argument("--timeout-seconds", type=int, default=90)
    start.add_argument("--allow-timeout", action="store_true")
    start.add_argument("--include-trajectory", action="store_true")

    send = subparsers.add_parser("send")
    send.add_argument("--cascade-id", required=True)
    send.add_argument("--text", required=True)
    send.add_argument("--model", default="")
    send.add_argument("--wait-pattern", default="")
    send.add_argument("--timeout-seconds", type=int, default=90)
    send.add_argument("--allow-timeout", action="store_true")
    send.add_argument("--include-trajectory", action="store_true")
    send.add_argument("--omit-requested-model", action="store_true")

    trajectory = subparsers.add_parser("trajectory")
    trajectory.add_argument("--cascade-id", required=True)
    trajectory.add_argument("--verbosity", type=int, default=2)

    smoke = subparsers.add_parser("smoke")
    smoke.add_argument("--workspace-path", default=os.getcwd())
    smoke.add_argument("--prompt", default="Please reply only BRIDGE_OK")
    smoke.add_argument("--pattern", default="BRIDGE_OK")
    smoke.add_argument("--model", default="")
    smoke.add_argument("--timeout-seconds", type=int, default=90)
    smoke.add_argument("--allow-timeout", action="store_true")
    smoke.add_argument("--include-trajectory", action="store_true")

    health = subparsers.add_parser("health", help="Run read-only health assessment.")
    health.add_argument("--journal-path", default="")
    health.add_argument("--workspace-path", default=os.getcwd())
    health.add_argument("--no-probe", action="store_true")
    health.add_argument("--restart", action="store_true", default=False)

    return parser


def run(args: argparse.Namespace) -> Any:
    if args.action == "health":
        h_res = assess_health(journal_path=args.journal_path, probe=not args.no_probe)
        pid = h_res["details"].get("process_id", 0)
        rec = get_process_ownership(pid)
        decision = assess_recovery_decision(
            h_res["status"],
            h_res["details"].get("has_pending_delivery", False),
            process_record=rec,
        )
        rec_dict = asdict(decision)
        if args.restart:
            exec_res = execute_recovery_restart(decision, rec, dry_run=True)
            rec_dict["execution"] = exec_res
        return {
            "status": h_res["status"],
            "details": h_res["details"],
            "circuit_breaker": _GLOBAL_CIRCUIT_BREAKER.current_state(),
            "recovery": rec_dict,
        }
    if args.action == "lane":
        journal = RequestJournal(args.journal_path)
        if args.lane_action == "claim":
            return journal.claim_lane_lease(
                mission_id=args.mission_id,
                lane_id=args.lane_id,
                owner_id=args.owner_id,
                lease_seconds=args.lease_seconds,
                initial_quota=args.quota,
                epoch=args.epoch,
            )
        elif args.lane_action == "renew":
            return journal.renew_lane_lease(
                mission_id=args.mission_id,
                lane_id=args.lane_id,
                owner_id=args.owner_id,
                epoch=args.epoch,
                lease_seconds=args.lease_seconds,
            )
        elif args.lane_action == "cancel":
            return journal.cancel_lane(
                mission_id=args.mission_id,
                lane_id=args.lane_id,
            )
        elif args.lane_action == "release":
            return journal.release_lane_lease(
                mission_id=args.mission_id,
                lane_id=args.lane_id,
                owner_id=args.owner_id,
                epoch=args.epoch,
            )
    if args.action == "prompt":
        return run_prompt(
            args.prompt,
            conversation_id=args.conversation,
            model=args.model,
            transport=args.transport,
            timeout_seconds=args.timeout_seconds,
            executable=args.agy_executable,
            workspace_path=args.workspace_path,
            no_transcript=args.no_transcript,
            project_id=args.project_id,
            request_id=args.request_id,
            mission_id=args.mission_id,
            lane_id=args.lane_id,
            owner_id=args.owner_id,
            lane_epoch=args.lane_epoch,
            lane_lease_seconds=args.lane_lease_seconds,
            lane_quota=args.lane_quota,
            auto_launch=args.auto_launch,
            auto_launch_timeout_seconds=args.auto_launch_timeout_seconds,
            auto_launch_poll_interval_seconds=args.auto_launch_poll_interval_seconds,
            gui_path=args.gui_path,
        )
    session = get_session_info()
    if args.action == "discover":
        return session.public_dict(show_secret=args.show_secret)
    if args.action == "start":
        pattern = args.wait_pattern.strip() if getattr(args, "wait_pattern", None) else ""
        if not pattern:
            marker = f"ANTIGRAVITY_BRIDGE_MARKER_{uuid.uuid4().hex}"
            prompt = f"{args.opening_prompt.rstrip()}\n\nPlease finish your reply with this exact marker on its own line: {marker}"
            pattern = re.escape(marker)
        else:
            prompt = args.opening_prompt

        cascade = new_cascade([args.workspace_path], model=args.model, session=session)
        send_message(
            cascade["cascadeId"],
            prompt,
            model=args.model,
            session=session,
        )
        outcome = wait_trajectory_outcome(cascade["cascadeId"], pattern, args.timeout_seconds, session=session)
        if (outcome.get("timedOut") or outcome.get("failure")) and not args.allow_timeout:
            err_msg = outcome.get("failure") or f"Action 'start' timed out waiting for pattern {pattern} in cascade {cascade['cascadeId']}. Re-run with --allow-timeout to inspect partial output."
            raise RuntimeError(err_msg)
        return {
            "action": "start",
            "cascadeId": cascade["cascadeId"],
            "workspacePath": args.workspace_path,
            **compact_outcome(outcome, args.include_trajectory),
        }
    if args.action == "send":
        pattern = args.wait_pattern.strip() if getattr(args, "wait_pattern", None) else ""
        marker = f"ANTIGRAVITY_BRIDGE_MARKER_{uuid.uuid4().hex}"
        if not pattern:
            text = f"{args.text.rstrip()}\n\nPlease finish your reply with this exact marker on its own line: {marker}"
            pattern = re.escape(marker)
        else:
            text = f"{args.text.rstrip()}\n\nPlease finish your reply with this exact marker on its own line: {marker}"

        send_message(args.cascade_id, text, model=args.model, omit_requested_model=args.omit_requested_model, session=session)
        outcome = wait_trajectory_outcome(args.cascade_id, pattern, args.timeout_seconds, session=session, turn_marker=marker)
        if (outcome.get("timedOut") or outcome.get("failure")) and not args.allow_timeout:
            err_msg = outcome.get("failure") or f"Action 'send' timed out waiting for pattern {pattern} in cascade {args.cascade_id}. Re-run with --allow-timeout to inspect partial output."
            raise RuntimeError(err_msg)
        return {"action": "send", **compact_outcome(outcome, args.include_trajectory)}
    if args.action == "trajectory":
        return get_trajectory(args.cascade_id, args.verbosity, session=session)
    if args.action == "smoke":
        cascade = new_cascade([args.workspace_path], model=args.model, session=session)
        send_message(
            cascade["cascadeId"],
            args.prompt,
            model=args.model,
            session=session,
        )
        outcome = wait_trajectory_outcome(cascade["cascadeId"], args.pattern, args.timeout_seconds, session=session)
        if outcome["timedOut"] and not args.allow_timeout:
            raise RuntimeError(
                f"Action 'smoke' timed out waiting for pattern {outcome['pattern']} in cascade {outcome['cascadeId']}. "
                "Re-run with --allow-timeout to inspect partial output."
            )
        return {
            "action": "smoke",
            "cascadeId": cascade["cascadeId"],
            "workspacePath": args.workspace_path,
            **compact_outcome(outcome, args.include_trajectory),
        }
    raise RuntimeError(f"Unsupported action: {args.action}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        print_json(run(args))
        return 0
    except Exception as exc:
        print_json({"error": str(exc), "action": args.action})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
