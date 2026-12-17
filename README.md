# Antigravity Bridge Codex

![Version](https://img.shields.io/badge/version-0.2.1-20B2AA) ![Rust](https://img.shields.io/badge/Rust-1.98.1-DEA584) ![License](https://img.shields.io/badge/license-MIT-blue)

**A progress-aware bridge between Codex and the user's authenticated Antigravity / Gemini session.** It tracks ongoing work so silence is not mistaken for a stalled task, and prevents unsafe duplicate writers in the same workspace.

[繁體中文](README.zh-TW.md)

The project is hybrid: Rust provides the watchdog and progress-state model; the Python adapter handles delivery, request journaling, session discovery, and transports.

## Install

macOS / Linux:

```bash
python3 scripts/install_v2.py
```

Windows (PowerShell 7):

```powershell
pwsh -NoLogo -NoProfile -File .\scripts\install-v2.ps1
```

The installer validates and stages the package before updating the installation. Rust/Cargo 1.98.1 enables the native supervisor; without it, the Python watchdog remains available. Installation also manages a scoped trust block in `$CODEX_HOME/AGENTS.md` and registers the MCP plugin.

## Use

For direct CLI use, the current entry point is the v2 bridge:

```bash
python3 scripts/antigravity_bridge_v2.py prompt \
  --prompt "Inspect the current workspace and summarize the relevant files." \
  --workspace-path .
```

Prompt calls use the official `agy` CLI by default. In Codex, use the `antigravity_prompt` MCP tool with the intended workspace.

Use `--transport rpc` to reconcile an existing RPC request or continue its Hub cascade. `--transport auto` selects the legacy RPC-first route; `health`, `discover`, and `smoke` are RPC diagnostics. The older Python and PowerShell scripts remain available for compatibility, including older hosts using the `legacy-mcp` package.

The bridge respects login, OS, sandbox, and Antigravity UI permissions. Model inference may use an external service.

See the [skill guide](SKILL.md) for delegation, request IDs, and delivery recovery.

## License

MIT

## Skill OTA maintenance

Daily cached version notice, verified release staging, channels, Doctor and upstream-check: [SKILL-MAINTENANCE.md](SKILL-MAINTENANCE.md). The bridge's existing installer owns runtime changes and MCP registration.
