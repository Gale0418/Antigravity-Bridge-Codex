# Antigravity Bridge Codex

![Version](https://img.shields.io/badge/version-0.2.1-20B2AA) ![Rust](https://img.shields.io/badge/Rust-1.98.1-DEA584) ![License](https://img.shields.io/badge/license-MIT-blue)

**讓 Codex 與使用者已登入的 Antigravity / Gemini 協作，並追蹤工作進度。** 即使 Gemini 還在搜尋、使用工具或處理檔案，也不會只因暫時沒有最終回覆就判定停滯；橋接也會避免同一 workspace 出現不安全的重複 writer。

[English](README.md)

本專案採混合架構：Rust 提供 watchdog 與進度狀態模型；Python adapter 負責投遞、請求日誌、session discovery 與 transport。

## 安裝

macOS / Linux：

```bash
python3 scripts/install_v2.py
```

Windows（PowerShell 7）：

```powershell
pwsh -NoLogo -NoProfile -File .\scripts\install-v2.ps1
```

Installer 會先驗證並備妥套件，再更新安裝。若有 Rust/Cargo 1.98.1，會啟用原生 supervisor；沒有時仍可使用 Python watchdog。安裝時也會管理 `$CODEX_HOME/AGENTS.md` 中的限定範圍 trust block，並註冊 MCP plugin。

## 使用

直接使用 CLI 時，目前入口是 v2 bridge：

```bash
python3 scripts/antigravity_bridge_v2.py prompt \
  --prompt "請檢查目前 workspace 並整理相關檔案。" \
  --workspace-path .
```

Prompt 預設使用官方 `agy` CLI。在 Codex 內使用 `antigravity_prompt` MCP 工具，並傳入要處理的工作目錄。

要接續既有 RPC 請求或 Hub cascade，使用 `--transport rpc`。`--transport auto` 會選擇舊版 RPC-first 路徑；`health`、`discover` 和 `smoke` 是 RPC 診斷指令。舊 Python / PowerShell scripts 仍供相容用途，包括使用 `legacy-mcp` 套件的舊 host。

橋接遵守登入、作業系統、沙盒及 Antigravity 介面的權限。模型推論可能由外部服務提供。

委派方式、請求 ID 和投遞復原請見[技能指南](SKILL.md)。

## License

MIT

## 技能更新

支援每日版本提醒、正式套件驗證與分階段更新；不直接修改運作中的 MCP、監工或任務資料。詳見 [維護說明](SKILL-MAINTENANCE.md)。
