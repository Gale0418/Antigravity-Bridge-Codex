# Changelog

## Unreleased

- 新的 CLI 與 MCP prompt 預設走 Antigravity 官方 `agy` CLI。既有 RPC 請求可指定 `rpc` 續接，原本的 RPC-first 路徑可指定 `auto`。

## Unreleased — 2026-10-04

- 修復建立前認證失敗被誤記為待交付，導致同請求重試讀取不存在的軌跡；建立前標記 `NOT_SENT`，送出後保留防重送限制。
- 採用並持久化伺服器回傳的 cascade ID；軌跡缺失回報結構化診斷，不暴露原始錯誤內容。
- 唯讀 RPC 遇到憑證輪替時，限一次重新探測與重試，共用原期限；建立與送出不自動重試。
- 憑證探索相容新版 `hub` 啟動識別；有限延長程序查詢期限，降低慢速 CIM 查詢退回舊日誌憑證的機率。
- 補上軌跡缺失、認證恢復、ID 差異與歷史交付未知的回歸測試及技能操作指引。

## Unreleased — 2026-10-02

- 修復 Windows Python／PowerShell session 憑證輪替，以及舊 MCP 程序的 CLI 恢復指引。
- 強化 RPC／AGY 切換時的請求預留、租約期限、配額與交付目標指紋，避免併發重送。
- 阻擋仍可恢復工作的寫入者交接；分離回應預算與閒置監督，保留內容變更的進度判定。
- MCP 在遠端操作前驗證參數型別與回覆 pattern；舊版 send 只讀取本次回覆，錯誤不再冒充成功。
- 安裝來源預檢、完整套件註冊順序與失敗備份保留，並補上隔離故障注入測試。
- 補齊離線契約檢查、併發與逾時回歸測試；實機 smoke 明確區分失敗與略過。
- PowerShell discovery 會繼續解析同一 snapshot 的候選 logs；實機 smoke 必須通過有憑證的唯讀 RPC，TCP 連通不足以判定成功。
- 過期工作者必須重新 claim 租約；舊版日誌指紋在交易內一次升級，保留原請求重試並阻擋後續跨 project 重播。

## 0.2.1 - 2026-09-05

- Rewrote English and Traditional Chinese READMEs around the actual 0.2.x hybrid architecture.
- Replaced the stale SKILL workflow with the progress-aware supervisor, scoped trust, and safe handoff contract.
- Updated packaging documentation to distinguish primary v2 entry points from intentionally retained compatibility transport files.
- Removed obsolete July implementation plans/specs, redundant workflow/examples docs, temporary strict-review notes, and visual-only identity notes.
- Removed the obsolete Pester GitHub Actions workflow; local verification plus explicit remote commit verification remain the maintenance acceptance gate.
- Clarified that the project is not yet a pure-Rust rewrite: Rust 1.98.1 owns supervisor/policy while mature Python remains responsible for proven transport/journal semantics.

## 0.2.0 - 2026-09-05

- Added Rust 1.98.1 `abc-core` and persistent `abc-supervisor` watchdog.
- Added progress-aware trajectory waiting so long searches/tool runs do not become false stalls.
- Added explicit read/write handoff safety facts and fenced ambiguous deliveries from same-workspace takeover.
- Added v2 MCP adapter without duplicating the mature MCP framing implementation.
- Added marker-scoped, idempotent task-level delegation trust capsule installer.
- Added Luna/secondary-writer routing guidance to `agents/openai.yaml`.
- Kept mature Python private RPC and delivery journal as a compatibility transport rather than performing an unsafe big-bang rewrite.
