from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load test module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InstallerSafetyTests(unittest.TestCase):
    def test_invalid_plugin_manifest_json_type_preserves_existing_install(self):
        installer = load_module("install_invalid_manifest_preflight", REPO_ROOT / "scripts" / "install.py")
        installer_v2 = load_module("install_v2_invalid_manifest_preflight", REPO_ROOT / "scripts" / "install_v2.py")
        legacy = load_module("install_invalid_manifest_legacy", REPO_ROOT / "scripts" / "install.py")

        for raw_manifest in ("[]", "null"):
            with self.subTest(manifest=raw_manifest), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                source_root = root / "source"
                scripts_root = source_root / "scripts"
                scripts_root.mkdir(parents=True)
                (source_root / "mcp").mkdir()
                (source_root / "rust").mkdir()
                (source_root / "SKILL.md").write_text("skill", encoding="utf-8")
                (source_root / ".codex-plugin").mkdir()
                (source_root / ".codex-plugin" / "plugin.json").write_text(raw_manifest, encoding="utf-8")
                codex_home = root / "codex-home"
                plugin_root = (
                    codex_home
                    / "local-marketplaces"
                    / "antigravity-bridge-codex"
                    / "plugins"
                    / "antigravity-bridge-codex"
                )
                plugin_root.mkdir(parents=True)
                (plugin_root / "old-marker").write_text("old install", encoding="utf-8")

                legacy.__file__ = str(scripts_root / "install.py")
                with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}), patch.object(
                    legacy, "get_codex_executable", return_value=None
                ):
                    with self.assertRaisesRegex(RuntimeError, "Plugin manifest must be a JSON object"):
                        legacy.main(register=False)
                self.assertEqual((plugin_root / "old-marker").read_text(encoding="utf-8"), "old install")

                v2_home = root / "v2-codex-home"
                legacy_v2 = load_module("install_v2_invalid_manifest_legacy", REPO_ROOT / "scripts" / "install.py")
                legacy_v2.__file__ = str(scripts_root / "install.py")
                installer_v2.__file__ = str(scripts_root / "install_v2.py")
                v2_plugin_root = (
                    v2_home
                    / "local-marketplaces"
                    / "antigravity-bridge-codex"
                    / "plugins"
                    / "antigravity-bridge-codex"
                )
                v2_plugin_root.mkdir(parents=True)
                (v2_plugin_root / "old-marker").write_text("old v2 install", encoding="utf-8")
                with patch.dict(os.environ, {"CODEX_HOME": str(v2_home)}), patch.object(
                    installer_v2, "_load_legacy_installer", return_value=legacy_v2
                ), patch.object(installer_v2, "build_supervisor") as build:
                    with self.assertRaisesRegex(RuntimeError, "Plugin manifest must be a JSON object"):
                        installer_v2.main()
                build.assert_not_called()
                self.assertEqual((v2_plugin_root / "old-marker").read_text(encoding="utf-8"), "old v2 install")

    def test_source_preflight_failure_does_not_remove_legacy_install(self):
        installer = load_module("install_preflight_safety", REPO_ROOT / "scripts" / "install.py")
        with tempfile.TemporaryDirectory() as temp:
            codex_home = Path(temp) / "codex-home"
            with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}), patch.object(
                installer, "validate_source_items", side_effect=RuntimeError("missing source")
            ), patch.object(installer, "get_codex_executable", return_value=Path("codex")), patch.object(
                installer, "remove_legacy_install"
            ) as remove_legacy:
                with self.assertRaisesRegex(RuntimeError, "missing source"):
                    installer.main()
            remove_legacy.assert_not_called()
            self.assertFalse(codex_home.exists())

    def test_legacy_cleanup_runs_only_after_plugin_and_mcp_registration(self):
        installer = load_module("install_cleanup_order", REPO_ROOT / "scripts" / "install.py")
        with tempfile.TemporaryDirectory() as temp:
            codex_home = Path(temp) / "codex-home"
            events: list[str] = []
            executable = Path("codex")

            def native_or_throw(_executable, *arguments):
                events.append("native:" + " ".join(arguments))

            def native_best_effort(_executable, *arguments):
                events.append("best-effort:" + " ".join(arguments))

            with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}), patch.object(
                installer, "get_codex_executable", return_value=executable
            ), patch.object(installer, "run_native_or_throw", side_effect=native_or_throw), patch.object(
                installer, "run_native_best_effort", side_effect=native_best_effort
            ), patch.object(
                installer,
                "remove_legacy_install",
                side_effect=lambda *_args: events.append("remove-legacy"),
            ):
                self.assertEqual(installer.main(), 0)

            plugin_add = next(i for i, event in enumerate(events) if event.startswith("native:plugin add "))
            stable_mcp_add = next(
                i for i, event in enumerate(events) if event.startswith("native:mcp add antigravity_bridge_codex ")
            )
            cleanup = events.index("remove-legacy")
            self.assertLess(plugin_add, cleanup)
            self.assertLess(stable_mcp_add, cleanup)
            plugin_root = codex_home / "local-marketplaces" / "antigravity-bridge-codex" / "plugins" / "antigravity-bridge-codex"
            for manifest_path in (
                codex_home / "skills" / "antigravity-bridge-codex" / ".mcp.json",
                plugin_root / ".mcp.json",
            ):
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                server = manifest["mcpServers"]["antigravity-bridge-codex"]
                self.assertEqual(server["command"], installer.resolve_mcp_python_command())
                self.assertTrue(Path(server["args"][0]).is_absolute())
                self.assertTrue(Path(server["cwd"]).is_absolute())

    def test_stable_mcp_prefers_v2_server_and_falls_back_to_compatibility(self):
        installer = load_module("install_mcp_route_safety", REPO_ROOT / "scripts" / "install.py")
        with tempfile.TemporaryDirectory() as temp:
            plugin_root = Path(temp) / "plugin"
            mcp_root = plugin_root / "mcp"
            mcp_root.mkdir(parents=True)
            legacy_server = mcp_root / "antigravity_bridge_server.py"
            v2_server = mcp_root / "antigravity_bridge_server_v2.py"
            legacy_server.write_text("legacy", encoding="utf-8")
            commands: list[tuple[str, ...]] = []
            with patch.object(installer, "resolve_mcp_python_command", return_value="python-absolute"), patch.object(
                installer, "run_native_best_effort", side_effect=lambda _exe, *args: commands.append(tuple(args))
            ), patch.object(
                installer, "run_native_or_throw", side_effect=lambda _exe, *args: commands.append(tuple(args))
            ):
                installer.register_stable_mcp_server(Path("codex"), plugin_root)
                self.assertEqual(commands[-1][-1], str(legacy_server))
                commands.clear()
                v2_server.write_text("v2", encoding="utf-8")
                installer.register_stable_mcp_server(Path("codex"), plugin_root)
                self.assertEqual(commands[-1][-1], str(v2_server))

    def test_failed_root_swap_restore_keeps_recovery_backup(self):
        installer = load_module("install_rollback_safety", REPO_ROOT / "scripts" / "install.py")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            destination = root / "installed"
            source.mkdir()
            destination.mkdir()
            (source / "new.txt").write_text("new", encoding="utf-8")
            (destination / "old.txt").write_text("old", encoding="utf-8")
            original_replace = Path.replace

            def fail_deploy_and_restore(path: Path, target: Path):
                path = Path(path)
                target = Path(target)
                if path == source or path.name.startswith("stage-installed-"):
                    if target == destination:
                        raise OSError("simulated staged commit failure")
                if path.name.startswith("backup-installed-") and target == destination:
                    raise OSError("simulated rollback failure")
                return original_replace(path, target)

            with patch.object(Path, "replace", new=fail_deploy_and_restore):
                with self.assertRaisesRegex(OSError, "simulated staged commit failure"):
                    installer.sync_items_transactional(source, destination, ("new.txt",))

            backups = list(root.glob("backup-installed-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "old.txt").read_text(encoding="utf-8"), "old")

    def test_failed_hot_sync_rollback_keeps_recovery_backup(self):
        installer = load_module("install_hot_rollback_safety", REPO_ROOT / "scripts" / "install.py")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "stage"
            destination = root / "installed"
            (source / "first").parent.mkdir(parents=True)
            destination.mkdir()
            (source / "first").write_text("new-first", encoding="utf-8")
            (source / "second").write_text("new-second", encoding="utf-8")
            (destination / "first").write_text("old-first", encoding="utf-8")
            (destination / "second").write_text("old-second", encoding="utf-8")
            original_replace = Path.replace
            backup_restores = 0

            def fail_second_deploy_and_first_restore(path: Path, target: Path):
                nonlocal backup_restores
                path = Path(path)
                target = Path(target)
                if path == source / "second" and target == destination / "second":
                    raise OSError("simulated second item deployment failure")
                if path.parent.name.startswith("hot-backup-installed-") and target == destination / "first":
                    backup_restores += 1
                    raise OSError("simulated first item rollback failure")
                return original_replace(path, target)

            with patch.object(Path, "replace", new=fail_second_deploy_and_first_restore):
                with self.assertRaisesRegex(OSError, "simulated second item deployment failure"):
                    installer.sync_staged_items_transactional(source, destination, ("first", "second"))

            self.assertEqual(backup_restores, 1)
            backups = list(root.glob("hot-backup-installed-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "first").read_text(encoding="utf-8"), "old-first")

    def test_failed_hot_sync_current_item_restore_keeps_recovery_backup(self):
        installer = load_module("install_hot_current_rollback_safety", REPO_ROOT / "scripts" / "install.py")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "stage"
            destination = root / "installed"
            source.mkdir()
            destination.mkdir()
            (source / "payload").write_text("new", encoding="utf-8")
            (destination / "payload").write_text("old", encoding="utf-8")
            original_replace = Path.replace

            def fail_deploy_and_current_restore(path: Path, target: Path):
                path = Path(path)
                target = Path(target)
                if path == source / "payload" and target == destination / "payload":
                    raise OSError("simulated item deployment failure")
                if path.parent.name.startswith("hot-backup-installed-"):
                    raise OSError("simulated current item rollback failure")
                return original_replace(path, target)

            with patch.object(Path, "replace", new=fail_deploy_and_current_restore):
                with self.assertRaisesRegex(OSError, "simulated item deployment failure"):
                    installer.sync_staged_items_transactional(source, destination, ("payload",))

            backups = list(root.glob("hot-backup-installed-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "payload").read_text(encoding="utf-8"), "old")

    def test_v2_registers_only_after_all_extras_and_trust_are_installed(self):
        installer_v2 = load_module("install_v2_order_safety", REPO_ROOT / "scripts" / "install_v2.py")
        with tempfile.TemporaryDirectory() as temp:
            codex_home = Path(temp) / "codex-home"
            skill_root = codex_home / "skills" / "antigravity-bridge-codex"
            plugin_root = (
                codex_home
                / "local-marketplaces"
                / "antigravity-bridge-codex"
                / "plugins"
                / "antigravity-bridge-codex"
            )
            events: list[str] = []

            def legacy_main(*, register, cleanup_legacy, prepare_stage, extra_items):
                events.append("compat-sync")
                self.assertFalse(register)
                self.assertFalse(cleanup_legacy)
                self.assertEqual(extra_items, ("rust", "bin"))
                skill_root.mkdir(parents=True)
                plugin_root.mkdir(parents=True)
                for kind, destination in (("skill", skill_root), ("plugin", plugin_root)):
                    stage = Path(temp) / f"{kind}-stage"
                    stage.mkdir()
                    prepare_stage(kind, stage, destination)
                return 0

            legacy = SimpleNamespace(
                get_codex_home=lambda: codex_home,
                main=legacy_main,
                validate_source_items=lambda *_args: None,
                validate_mcp_manifest_source=lambda *_args: None,
                validate_plugin_manifest_source=lambda *_args: {},
                get_codex_executable=lambda _home: Path("codex"),
                register_installation=lambda *_args: events.append("register") or True,
                remove_legacy_install=lambda *_args: events.append("cleanup-legacy"),
            )

            with patch.object(installer_v2, "_load_legacy_installer", return_value=legacy), patch.object(
                installer_v2, "build_supervisor", return_value=None
            ), patch.object(installer_v2, "_prepare_v2_stage", side_effect=lambda *_args: events.append("stage-extras")), patch.object(
                installer_v2, "install_supervisor", side_effect=lambda *_args: events.append("supervisor") or False
            ), patch.object(
                installer_v2, "install_trust_capsule", side_effect=lambda *_args: events.append("trust") or Path(temp) / "AGENTS.md"
            ), patch.object(
                installer_v2, "refresh_installed_plugin_version", side_effect=lambda *_args: events.append("version")
            ):
                self.assertEqual(installer_v2.main(), 0)

            self.assertLess(events.index("compat-sync"), events.index("stage-extras"))
            self.assertLess(events.index("stage-extras"), events.index("trust"))
            self.assertLess(events.index("trust"), events.index("version"))
            self.assertLess(events.index("version"), events.index("register"))
            self.assertLess(events.index("register"), events.index("cleanup-legacy"))

    def test_v2_extras_failure_does_not_register_or_remove_legacy_install(self):
        installer_v2 = load_module("install_v2_failure_order_safety", REPO_ROOT / "scripts" / "install_v2.py")
        with tempfile.TemporaryDirectory() as temp:
            codex_home = Path(temp) / "codex-home"
            skill_root = codex_home / "skills" / "antigravity-bridge-codex"
            plugin_root = (
                codex_home
                / "local-marketplaces"
                / "antigravity-bridge-codex"
                / "plugins"
                / "antigravity-bridge-codex"
            )
            events: list[str] = []

            def legacy_main(*, register, cleanup_legacy, prepare_stage, extra_items):
                events.append("compat-sync")
                self.assertEqual(extra_items, ("rust", "bin"))
                skill_root.mkdir(parents=True)
                plugin_root.mkdir(parents=True)
                stage = Path(temp) / "plugin-stage"
                stage.mkdir()
                prepare_stage("plugin", stage, plugin_root)
                return 0

            legacy = SimpleNamespace(
                get_codex_home=lambda: codex_home,
                main=legacy_main,
                validate_source_items=lambda *_args: None,
                validate_mcp_manifest_source=lambda *_args: None,
                validate_plugin_manifest_source=lambda *_args: {},
                get_codex_executable=lambda _home: Path("codex"),
                register_installation=lambda *_args: events.append("register") or True,
                remove_legacy_install=lambda *_args: events.append("cleanup-legacy"),
            )
            with patch.object(installer_v2, "_load_legacy_installer", return_value=legacy), patch.object(
                installer_v2, "build_supervisor", return_value=None
            ), patch.object(
                installer_v2, "_prepare_v2_stage", side_effect=OSError("simulated Rust sync failure")
            ):
                with self.assertRaisesRegex(OSError, "simulated Rust sync failure"):
                    installer_v2.main()

            self.assertEqual(events, ["compat-sync"])

    def test_v2_requires_plugin_manifest_before_build_or_install(self):
        installer_v2 = load_module("install_v2_manifest_preflight", REPO_ROOT / "scripts" / "install_v2.py")
        with tempfile.TemporaryDirectory() as temp:
            codex_home = Path(temp) / "codex-home"
            legacy = SimpleNamespace(
                get_codex_home=lambda: codex_home,
                validate_source_items=lambda *_args: (_ for _ in ()).throw(RuntimeError("Missing plugin manifest")),
                validate_mcp_manifest_source=lambda *_args: None,
                validate_plugin_manifest_source=lambda *_args: {},
                main=lambda **_kwargs: self.fail("legacy install must not run"),
            )
            with patch.object(installer_v2, "_load_legacy_installer", return_value=legacy), patch.object(
                installer_v2, "build_supervisor"
            ) as build:
                with self.assertRaisesRegex(RuntimeError, "Missing plugin manifest"):
                    installer_v2.main()
            build.assert_not_called()
            self.assertFalse(codex_home.exists())

    def test_legacy_main_stage_failure_preserves_old_plugin_runtime(self):
        installer = load_module("install_root_stage_fault", REPO_ROOT / "scripts" / "install.py")
        installer_v2 = load_module("install_v2_root_stage_fault", REPO_ROOT / "scripts" / "install_v2.py")
        with tempfile.TemporaryDirectory() as temp:
            codex_home = Path(temp) / "codex-home"
            plugin_root = (
                codex_home
                / "local-marketplaces"
                / "antigravity-bridge-codex"
                / "plugins"
                / "antigravity-bridge-codex"
            )
            skill_root = codex_home / "skills" / "antigravity-bridge-codex"
            (plugin_root / "bin").mkdir(parents=True)
            (plugin_root / "bin" / "abc-supervisor.exe").write_bytes(b"old-runtime")
            (plugin_root / "rust").mkdir()
            (plugin_root / "rust" / "old-marker").write_text("old-rust", encoding="utf-8")
            skill_root.mkdir(parents=True)
            (skill_root / "bin").mkdir()
            (skill_root / "bin" / "abc-supervisor.exe").write_bytes(b"old-skill-runtime")

            def fail_plugin_stage(kind: str, stage: Path, destination: Path) -> None:
                installer_v2._prepare_v2_stage(stage, destination, None)
                if kind == "plugin":
                    self.assertTrue((stage / "rust").is_dir())
                    self.assertTrue((stage / "bin" / "abc-supervisor.exe").is_file())
                    raise OSError("simulated v2 payload staging failure")

            with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}), patch.object(
                installer, "get_codex_executable", return_value=None
            ):
                with self.assertRaisesRegex(OSError, "simulated v2 payload staging failure"):
                    installer.main(
                        register=False,
                        prepare_stage=fail_plugin_stage,
                        extra_items=("rust", "bin"),
                    )

            self.assertEqual((plugin_root / "bin" / "abc-supervisor.exe").read_bytes(), b"old-runtime")
            self.assertEqual((plugin_root / "rust" / "old-marker").read_text(encoding="utf-8"), "old-rust")

    def test_rust_workspace_copy_failure_leaves_installed_trees_untouched(self):
        installer_v2 = load_module("install_v2_copy_safety", REPO_ROOT / "scripts" / "install_v2.py")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source" / "rust"
            source.mkdir(parents=True)
            (source / "new.txt").write_text("new", encoding="utf-8")
            destinations = [root / "skill", root / "plugin"]
            for destination in destinations:
                (destination / "rust").mkdir(parents=True)
                (destination / "rust" / "old.txt").write_text("old", encoding="utf-8")

            original_copytree = installer_v2.shutil.copytree
            calls = 0

            def fail_second_copy(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("simulated rust staging failure")
                return original_copytree(*args, **kwargs)

            with patch.object(installer_v2.shutil, "copytree", side_effect=fail_second_copy):
                with self.assertRaisesRegex(OSError, "simulated rust staging failure"):
                    installer_v2._copy_rust_workspace(root / "source", destinations)

            for destination in destinations:
                self.assertEqual((destination / "rust" / "old.txt").read_text(encoding="utf-8"), "old")
                self.assertFalse(list(destination.glob(".rust-stage-*")))

    def test_rust_workspace_failed_current_restore_keeps_recovery_backup(self):
        installer_v2 = load_module("install_v2_rollback_safety", REPO_ROOT / "scripts" / "install_v2.py")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source" / "rust"
            source.mkdir(parents=True)
            (source / "new.txt").write_text("new", encoding="utf-8")
            destination_root = root / "plugin"
            destination = destination_root / "rust"
            destination.mkdir(parents=True)
            (destination / "old.txt").write_text("old", encoding="utf-8")
            original_replace = Path.replace

            def fail_rust_deploy_and_restore(path: Path, target: Path):
                path = Path(path)
                target = Path(target)
                if path.parent.name.startswith(".rust-stage-") and target == destination:
                    raise OSError("simulated staged rust commit failure")
                if path.name.startswith(".rust-backup-") and target == destination:
                    raise OSError("simulated rust rollback failure")
                return original_replace(path, target)

            with patch.object(Path, "replace", new=fail_rust_deploy_and_restore):
                with self.assertRaisesRegex(OSError, "simulated staged rust commit failure"):
                    installer_v2._copy_rust_workspace(root / "source", [destination_root])

            backups = list(destination_root.glob(".rust-backup-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "old.txt").read_text(encoding="utf-8"), "old")


if __name__ == "__main__":
    unittest.main()
