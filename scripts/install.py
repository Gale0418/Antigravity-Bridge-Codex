#!/usr/bin/env python3
"""Install the Antigravity bridge skill and local plugin package into Codex."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path


REQUIRED_SKILL_ITEMS = ("SKILL.md", "scripts", "mcp")
OPTIONAL_SKILL_ITEMS = ("agents", "assets", "references", ".mcp.json")
SKILL_ITEMS = REQUIRED_SKILL_ITEMS + OPTIONAL_SKILL_ITEMS
PLUGIN_ITEMS = (
    ".codex-plugin",
    "SKILL.md",
    "agents",
    "assets",
    "references",
    "scripts",
    "skills",
    "mcp",
    ".mcp.json",
)
STABLE_MCP_SERVER_NAME = "antigravity_bridge_codex"


def validate_source_items(source_root: Path, items: tuple[str, ...], label: str) -> None:
    missing = [item for item in items if not (source_root / item).exists()]
    if missing:
        raise RuntimeError(f"Missing required {label} item(s): {', '.join(missing)}")


def create_stage_directory(parent: Path, prefix: str) -> Path:
    """Create a unique workspace directory without tempfile's restrictive Windows ACL."""
    for _ in range(10):
        path = parent / f"{prefix}{uuid.uuid4().hex}"
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue
    raise RuntimeError(f"Unable to create a unique staging directory in {parent}")


def unique_backup_path(parent: Path, prefix: str) -> Path:
    for _ in range(10):
        path = parent / f"{prefix}{uuid.uuid4().hex}"
        if not path.exists():
            return path
    raise RuntimeError(f"Unable to reserve a unique backup path in {parent}")


def sync_staged_items_transactional(stage: Path, destination_root: Path, items: tuple[str, ...]) -> None:
    """Replace managed top-level items when Windows locks the plugin root directory."""
    backup_root = create_stage_directory(destination_root.parent, f"hot-backup-{destination_root.name}-")
    applied: list[tuple[Path, Path, bool]] = []
    try:
        for item in items:
            staged = stage / item
            current = destination_root / item
            backup = backup_root / item
            had_current = current.exists() or current.is_symlink()
            if had_current:
                backup.parent.mkdir(parents=True, exist_ok=True)
                current.replace(backup)
            try:
                if staged.exists() or staged.is_symlink():
                    staged.replace(current)
            except Exception:
                if had_current and (backup.exists() or backup.is_symlink()):
                    backup.replace(current)
                raise
            applied.append((current, backup, had_current))
    except Exception:
        for current, backup, had_current in reversed(applied):
            try:
                remove_path_strict(current)
                if had_current and (backup.exists() or backup.is_symlink()):
                    backup.replace(current)
            except Exception as rollback_error:
                print(f"Warning: hot-sync rollback failed for {current}: {rollback_error}", file=sys.stderr)
        raise
    finally:
        remove_path_best_effort(backup_root)


def sync_items_transactional(source_root: Path, destination_root: Path, items: tuple[str, ...]) -> None:
    """Stage a complete copy, restoring an existing install if copying fails."""
    destination_root.parent.mkdir(parents=True, exist_ok=True)
    stage = create_stage_directory(destination_root.parent, f"stage-{destination_root.name}-")
    backup = None
    try:
        for item in items:
            source = source_root / item
            if source.exists():
                copy_fresh_item(source, stage / item)
        if destination_root.exists():
            backup = unique_backup_path(destination_root.parent, f"backup-{destination_root.name}-")
            try:
                destination_root.replace(backup)
            except PermissionError:
                backup = None
                sync_staged_items_transactional(stage, destination_root, items)
                return
        stage.replace(destination_root)
    except Exception as original_error:
        if backup is not None and backup.exists():
            try:
                remove_path_strict(destination_root)
                backup.replace(destination_root)
            except Exception as rollback_error:
                print(
                    f"Warning: rollback cleanup failed for {destination_root}: {rollback_error}",
                    file=sys.stderr,
                )
        raise
    finally:
        remove_path_best_effort(stage)
        if backup is not None:
            remove_path_best_effort(backup)
def legacy_plugin_name() -> str:
    return "antigravity-" + "gemini" + "-bridge"


def is_windows_store_python_alias(path: str | os.PathLike[str]) -> bool:
    normalized = str(path).replace("/", "\\").lower()
    return os.name == "nt" and "\\microsoft\\windowsapps\\python" in normalized and normalized.endswith(".exe")


def resolve_mcp_python_command() -> str:
    if sys.executable:
        executable = Path(sys.executable).resolve()
        if executable.exists() and not is_windows_store_python_alias(executable):
            return str(executable)

    for name in ("python3", "python"):
        resolved = shutil.which(name)
        if resolved and not is_windows_store_python_alias(resolved):
            return resolved

    return "python" if os.name == "nt" else "python3"


def normalize_mcp_manifest(manifest_path: Path) -> None:
    if not manifest_path.exists():
        return

    manifest_root = manifest_path.parent.resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    server = manifest.get("mcpServers", {}).get("antigravity-bridge-codex")
    if not isinstance(server, dict):
        return

    server.setdefault("type", "stdio")
    if server.get("command") in {"python3", "python"}:
        server["command"] = resolve_mcp_python_command()

    args = server.get("args")
    if isinstance(args, list) and args and isinstance(args[0], str):
        if not Path(args[0]).is_absolute():
            args[0] = str((manifest_root / args[0]).resolve())

    cwd_value = server.get("cwd")
    if isinstance(cwd_value, str) and cwd_value:
        if not Path(cwd_value).is_absolute():
            server["cwd"] = str((manifest_root / cwd_value).resolve())
    else:
        server["cwd"] = str(manifest_root)

    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{manifest_path.name}.",
        suffix=".tmp",
        dir=manifest_path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8", newline="\n") as temporary_file:
            json.dump(manifest, temporary_file, indent=2, ensure_ascii=False)
            temporary_file.write("\n")
        os.replace(temporary_path, manifest_path)
    finally:
        temporary_path.unlink(missing_ok=True)

def copy_fresh_item(source: Path, destination: Path) -> None:
    if not source.exists():
        return

    if destination.exists() or destination.is_symlink():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        else:
            destination.unlink()

    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, destination)
    else:
        shutil.copy2(source, destination)


def get_codex_home() -> Path:
    env_path = os.environ.get("CODEX_HOME")
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".codex"


def get_codex_executable(codex_home: Path) -> Path | None:
    for candidate in (
        codex_home / ".sandbox-bin" / "codex",
        codex_home / ".sandbox-bin" / "codex.exe",
    ):
        if candidate.exists():
            return candidate

    for name in ("codex", "codex.exe"):
        resolved = shutil.which(name)
        if resolved:
            return Path(resolved)

    return None


def run_native_or_throw(executable: Path, *arguments: str) -> None:
    command = [str(executable), *arguments]
    subprocess.run(command, check=True)


def run_native_best_effort(executable: Path, *arguments: str) -> None:
    command = [str(executable), *arguments]
    try:
        subprocess.run(command, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return


def remove_path_strict(path: Path) -> None:
    if path.exists() or path.is_symlink():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    if path.exists() or path.is_symlink():
        raise OSError(f"Path still exists after removal: {path}")


def remove_path_best_effort(path: Path) -> None:
    try:
        remove_path_strict(path)
    except Exception as error:
        print(f"Warning: cleanup failed for {path}: {error}", file=sys.stderr)


def remove_legacy_install(codex_home: Path, codex_executable: Path | None) -> None:
    legacy_name = legacy_plugin_name()
    legacy_marketplace = f"{legacy_name}-local"

    if codex_executable is not None:
        run_native_best_effort(codex_executable, "plugin", "remove", f"{legacy_name}@{legacy_marketplace}")
        run_native_best_effort(codex_executable, "plugin", "marketplace", "remove", legacy_marketplace)

    for path in (
        codex_home / "skills" / legacy_name,
        codex_home / "local-marketplaces" / legacy_name,
        codex_home / "plugins" / "cache" / legacy_marketplace,
    ):
        remove_path_best_effort(path)


def register_stable_mcp_server(codex_executable: Path, plugin_root: Path) -> None:
    server_path = plugin_root / "mcp" / "antigravity_bridge_server.py"
    if not server_path.exists():
        print(f"Warning: skipping stable MCP registration because {server_path} is missing.", file=sys.stderr)
        return

    python_command = resolve_mcp_python_command()
    print(f"Registering stable MCP server {STABLE_MCP_SERVER_NAME} with {codex_executable}")
    run_native_best_effort(codex_executable, "mcp", "remove", STABLE_MCP_SERVER_NAME)
    run_native_or_throw(
        codex_executable,
        "mcp",
        "add",
        STABLE_MCP_SERVER_NAME,
        "--",
        python_command,
        str(server_path),
    )


def main() -> int:
    source_root = Path(__file__).resolve().parent.parent
    codex_home = get_codex_home()
    codex_executable = get_codex_executable(codex_home)
    remove_legacy_install(codex_home, codex_executable)

    skill_root = codex_home / "skills" / "antigravity-bridge-codex"
    marketplace_root = codex_home / "local-marketplaces" / "antigravity-bridge-codex"
    marketplace_manifest_path = marketplace_root / ".agents" / "plugins" / "marketplace.json"
    plugin_root = marketplace_root / "plugins" / "antigravity-bridge-codex"
    repo_plugin_manifest_path = source_root / ".codex-plugin" / "plugin.json"
    installed_plugin_manifest_path = plugin_root / ".codex-plugin" / "plugin.json"

    validate_source_items(source_root, REQUIRED_SKILL_ITEMS, "skill")
    print(f"Installing personal skill from {source_root} to {skill_root}")
    sync_items_transactional(source_root, skill_root, SKILL_ITEMS)
    normalize_mcp_manifest(skill_root / ".mcp.json")

    if not repo_plugin_manifest_path.exists():
        print(f"Warning: skipping local plugin sync because {repo_plugin_manifest_path} is missing.", file=sys.stderr)
        print("Install completed.")
        return 0

    validate_source_items(source_root, (".codex-plugin", "SKILL.md", "scripts", "mcp"), "plugin")
    print(f"Syncing local plugin package to {plugin_root}")
    sync_items_transactional(source_root, plugin_root, PLUGIN_ITEMS)
    normalize_mcp_manifest(plugin_root / ".mcp.json")

    plugin_manifest = json.loads(installed_plugin_manifest_path.read_text(encoding="utf-8"))
    plugin_manifest["version"] = f"0.1.0+codex.{datetime.now().strftime('%Y%m%d%H%M%S')}"
    installed_plugin_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    installed_plugin_manifest_path.write_text(
        json.dumps(plugin_manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    marketplace_manifest = {
        "name": "antigravity-bridge-codex-local",
        "interface": {"displayName": "Local Antigravity Bridge Codex"},
        "plugins": [
            {
                "name": "antigravity-bridge-codex",
                "source": {
                    "source": "local",
                    "path": "./plugins/antigravity-bridge-codex",
                },
                "policy": {
                    "installation": "AVAILABLE",
                    "authentication": "ON_INSTALL",
                },
                "category": "Productivity",
            }
        ],
    }
    marketplace_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    marketplace_manifest_path.write_text(
        json.dumps(marketplace_manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    if codex_executable is None:
        print("Warning: Codex executable not found; local plugin files were synced but not registered.", file=sys.stderr)
        print("Install completed.")
        return 0

    print(f"Registering marketplace with {codex_executable}")
    run_native_or_throw(codex_executable, "plugin", "marketplace", "add", str(marketplace_root))
    print("Installing or refreshing local plugin antigravity-bridge-codex@antigravity-bridge-codex-local")
    run_native_or_throw(codex_executable, "plugin", "add", "antigravity-bridge-codex@antigravity-bridge-codex-local")
    register_stable_mcp_server(codex_executable, plugin_root)
    print("Install completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
