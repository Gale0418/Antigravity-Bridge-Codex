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
from typing import Callable


REQUIRED_SKILL_ITEMS = ("SKILL.md", "scripts", "mcp")
OPTIONAL_SKILL_ITEMS = ("agents", "assets", "references", ".mcp.json", "skill-update.json", "SKILL-MAINTENANCE.md", "LICENSE")
SKILL_ITEMS = REQUIRED_SKILL_ITEMS + OPTIONAL_SKILL_ITEMS
PLUGIN_ITEMS = (
    ".codex-plugin",
    "SKILL.md",
    "skill-update.json",
    "SKILL-MAINTENANCE.md",
    "LICENSE",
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
    preserve_backup = False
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
                    try:
                        backup.replace(current)
                    except Exception as rollback_error:
                        preserve_backup = True
                        print(
                            f"Warning: hot-sync rollback failed for {current}; recovery backup remains at {backup}: {rollback_error}",
                            file=sys.stderr,
                        )
                raise
            applied.append((current, backup, had_current))
    except Exception:
        for current, backup, had_current in reversed(applied):
            try:
                remove_path_strict(current)
                if had_current and (backup.exists() or backup.is_symlink()):
                    backup.replace(current)
            except Exception as rollback_error:
                preserve_backup = True
                print(f"Warning: hot-sync rollback failed for {current}: {rollback_error}", file=sys.stderr)
        raise
    finally:
        if preserve_backup:
            print(f"Warning: preserving hot-sync recovery backup at {backup_root}", file=sys.stderr)
        else:
            remove_path_best_effort(backup_root)


def sync_items_transactional(
    source_root: Path,
    destination_root: Path,
    items: tuple[str, ...],
    *,
    prepare_stage: Callable[[Path, Path], None] | None = None,
) -> None:
    """Stage a complete copy, restoring an existing install if copying fails."""
    destination_root.parent.mkdir(parents=True, exist_ok=True)
    stage = create_stage_directory(destination_root.parent, f"stage-{destination_root.name}-")
    backup = None
    preserve_backup = False
    try:
        for item in items:
            source = source_root / item
            if source.exists():
                copy_fresh_item(source, stage / item)
        if prepare_stage is not None:
            prepare_stage(stage, destination_root)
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
                preserve_backup = True
                print(
                    f"Warning: rollback failed for {destination_root}; recovery backup remains at {backup}: {rollback_error}",
                    file=sys.stderr,
                )
        raise
    finally:
        remove_path_best_effort(stage)
        if backup is not None and not preserve_backup:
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


def validate_mcp_manifest_source(manifest_path: Path) -> None:
    """Fail before installation if the packaged MCP script cannot be resolved."""
    if not manifest_path.exists():
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    server = manifest.get("mcpServers", {}).get("antigravity-bridge-codex")
    if not isinstance(server, dict):
        raise RuntimeError(f"MCP server declaration is missing from {manifest_path}")
    args = server.get("args")
    if not isinstance(args, list) or not args or not isinstance(args[0], str) or not args[0].strip():
        raise RuntimeError(f"MCP server script path is missing from {manifest_path}")
    script_path = Path(args[0]).expanduser()
    if not script_path.is_absolute():
        script_path = manifest_path.parent / script_path
    if not script_path.is_file():
        raise RuntimeError(f"MCP server script not found: {script_path}")


def validate_plugin_manifest_source(manifest_path: Path) -> dict:
    """Require a JSON object before the installer starts replacing roots."""
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Unable to read plugin manifest object from {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise RuntimeError(f"Plugin manifest must be a JSON object: {manifest_path}")
    return manifest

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
        if source.name == "rust":
            shutil.copytree(source, destination, ignore=shutil.ignore_patterns("target"))
        else:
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
    server_path = plugin_root / "mcp" / "antigravity_bridge_server_v2.py"
    if not server_path.exists():
        server_path = plugin_root / "mcp" / "antigravity_bridge_server.py"
    if not server_path.exists():
        print(
            f"Warning: skipping stable MCP registration because neither v2 nor compatibility server exists under {plugin_root / 'mcp'}.",
            file=sys.stderr,
        )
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


def register_installation(
    codex_home: Path,
    marketplace_root: Path,
    plugin_root: Path,
    codex_executable: Path | None = None,
) -> bool:
    """Register a fully synchronized package; return false when Codex is absent."""
    executable = codex_executable or get_codex_executable(codex_home)
    if executable is None:
        print("Warning: Codex executable not found; local plugin files were synced but not registered.", file=sys.stderr)
        return False
    print(f"Registering marketplace with {executable}")
    run_native_or_throw(executable, "plugin", "marketplace", "add", str(marketplace_root))
    print("Installing or refreshing local plugin antigravity-bridge-codex@antigravity-bridge-codex-local")
    run_native_or_throw(
        executable,
        "plugin",
        "add",
        "antigravity-bridge-codex@antigravity-bridge-codex-local",
    )
    register_stable_mcp_server(executable, plugin_root)
    return True


def main(
    *,
    register: bool = True,
    cleanup_legacy: bool = True,
    prepare_stage: Callable[[str, Path, Path], None] | None = None,
    extra_items: tuple[str, ...] = (),
) -> int:
    source_root = Path(__file__).resolve().parent.parent
    codex_home = get_codex_home()
    codex_executable = get_codex_executable(codex_home)

    skill_root = codex_home / "skills" / "antigravity-bridge-codex"
    marketplace_root = codex_home / "local-marketplaces" / "antigravity-bridge-codex"
    marketplace_manifest_path = marketplace_root / ".agents" / "plugins" / "marketplace.json"
    plugin_root = marketplace_root / "plugins" / "antigravity-bridge-codex"
    repo_plugin_manifest_path = source_root / ".codex-plugin" / "plugin.json"
    installed_plugin_manifest_path = plugin_root / ".codex-plugin" / "plugin.json"

    # Validate every source used by this install before any destination or
    # legacy state is changed. A missing plugin manifest retains skill-only
    # installation behavior, but malformed managed manifests fail closed.
    validate_source_items(source_root, REQUIRED_SKILL_ITEMS, "skill")
    validate_mcp_manifest_source(source_root / ".mcp.json")
    has_plugin = repo_plugin_manifest_path.exists()
    if has_plugin:
        validate_source_items(source_root, (".codex-plugin", "SKILL.md", "scripts", "mcp"), "plugin")
        validate_plugin_manifest_source(repo_plugin_manifest_path)

    print(f"Installing personal skill from {source_root} to {skill_root}")
    sync_items_transactional(
        source_root,
        skill_root,
        SKILL_ITEMS + extra_items,
        prepare_stage=(lambda stage, destination: prepare_stage("skill", stage, destination))
        if prepare_stage is not None
        else None,
    )
    normalize_mcp_manifest(skill_root / ".mcp.json")

    if not has_plugin:
        print(f"Warning: skipping local plugin sync because {repo_plugin_manifest_path} is missing.", file=sys.stderr)
        print("Install completed.")
        return 0

    print(f"Syncing local plugin package to {plugin_root}")
    sync_items_transactional(
        source_root,
        plugin_root,
        PLUGIN_ITEMS + extra_items,
        prepare_stage=(lambda stage, destination: prepare_stage("plugin", stage, destination))
        if prepare_stage is not None
        else None,
    )
    normalize_mcp_manifest(plugin_root / ".mcp.json")

    plugin_manifest = json.loads(installed_plugin_manifest_path.read_text(encoding="utf-8"))
    plugin_manifest["version"] = plugin_manifest.get("version", "0.1.0").split("+", 1)[0] + f"+codex.{datetime.now().strftime('%Y%m%d%H%M%S')}"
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

    if not register:
        print("Install completed.")
        return 0

    registered = register_installation(codex_home, marketplace_root, plugin_root, codex_executable)
    if registered and cleanup_legacy:
        remove_legacy_install(codex_home, codex_executable)
    print("Install completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
