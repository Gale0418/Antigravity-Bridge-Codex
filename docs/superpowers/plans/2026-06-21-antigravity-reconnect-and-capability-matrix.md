# Antigravity Reconnect And Capability Matrix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 建立一套可在重新開機後重新探測 Antigravity 本機 session，並可重跑 Gemini 3.1 Pro Low 能力矩陣測試的腳本流程。

**Architecture:** 以 PowerShell 腳本拆成三層：session discovery、RPC helper、capability matrix runner。discovery 專責從官方 log 擷取最新 CSRF token 與動態埠；RPC helper 封裝 `StartCascade` / `SendUserCascadeMessage` / `GetCascadeTrajectory`；matrix runner 只描述測試案例與結果輸出，避免把流程和傳輸細節混在一起。

**Tech Stack:** PowerShell 7.4、Antigravity 本機 language server HTTP RPC、MissionCenter Markdown 紀錄

---

### Task 1: Session Discovery Parser

**Files:**
- Create: `D:\MyGame\antigravity-bridge-codex\tests\Test-Discover-AntigravitySession.ps1`
- Create: `D:\MyGame\antigravity-bridge-codex\scripts\Discover-AntigravitySession.ps1`

- [ ] **Step 1: Write the failing test**

```powershell
. "$PSScriptRoot\..\scripts\Discover-AntigravitySession.ps1"

$mainLog = @'
[2026-06-21 14:08:00.705] [info]
Spawning: ... --csrf_token 67e9756a-599c-4c46-a6df-ea7e714b7d8f ...
[2026-06-21 14:08:00.932] [info]  [Auto-Restart] Port changed! Reloading all windows with URL: https://127.0.0.1:50608/
'@

$languageLog = @'
I0621 14:08:00.827049 30980 server.go:1296] Starting language server process with pid 30980
I0621 14:08:00.932924 30980 server.go:493] Language server listening on random port at 50608 for HTTPS (gRPC)
I0621 14:08:00.933429 30980 server.go:500] Language server listening on random port at 50609 for HTTP
'@

$session = Get-AntigravitySessionInfoFromText -MainLogText $mainLog -LanguageServerLogText $languageLog

if ($session.CsrfToken -ne '67e9756a-599c-4c46-a6df-ea7e714b7d8f') { throw 'csrf token parse failed' }
if ($session.HttpsPort -ne 50608) { throw 'https port parse failed' }
if ($session.HttpPort -ne 50609) { throw 'http port parse failed' }
if ($session.ProcessId -ne 30980) { throw 'pid parse failed' }
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pwsh -NoLogo -NoProfile -File .\tests\Test-Discover-AntigravitySession.ps1`
Expected: FAIL because `Discover-AntigravitySession.ps1` or `Get-AntigravitySessionInfoFromText` does not exist yet

- [ ] **Step 3: Write minimal implementation**

```powershell
function Get-AntigravitySessionInfoFromText {
    param(
        [string]$MainLogText,
        [string]$LanguageServerLogText
    )

    # Parse the latest csrf token and local URL from main.log,
    # then prefer HTTP/HTTPS ports from language_server.log.
}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pwsh -NoLogo -NoProfile -File .\tests\Test-Discover-AntigravitySession.ps1`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add tests/Test-Discover-AntigravitySession.ps1 scripts/Discover-AntigravitySession.ps1
git commit -m "feat: add antigravity session discovery parser"
```

### Task 2: RPC Helper

**Files:**
- Modify: `D:\MyGame\antigravity-bridge-codex\scripts\Discover-AntigravitySession.ps1`
- Create: `D:\MyGame\antigravity-bridge-codex\scripts\Invoke-AntigravityRpc.ps1`

- [ ] **Step 1: Write the failing test**

```powershell
. "$PSScriptRoot\..\scripts\Invoke-AntigravityRpc.ps1"

$uri = Get-AntigravityServiceUri -HttpPort 50609 -Method 'GetCascadeTrajectory'
if ($uri -ne 'http://127.0.0.1:50609/exa.language_server_pb.LanguageServerService/GetCascadeTrajectory') {
    throw 'service uri builder failed'
}

$workspaceUri = ConvertTo-AntigravityFileUri -Path 'D:\MyGame'
if ($workspaceUri -ne 'file:///d:/MyGame') { throw 'workspace uri conversion failed' }
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pwsh -NoLogo -NoProfile -Command ". .\scripts\Invoke-AntigravityRpc.ps1; Get-AntigravityServiceUri -HttpPort 50609 -Method 'GetCascadeTrajectory'"`
Expected: FAIL because helper functions do not exist yet

- [ ] **Step 3: Write minimal implementation**

```powershell
function Get-AntigravityServiceUri {
    param([int]$HttpPort, [string]$Method)
    "http://127.0.0.1:$HttpPort/exa.language_server_pb.LanguageServerService/$Method"
}

function ConvertTo-AntigravityFileUri {
    param([string]$Path)
    "file:///$($Path.Substring(0,1).ToLower()):$($Path.Substring(2).Replace('\','/'))"
}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pwsh -NoLogo -NoProfile -File .\tests\Test-Invoke-AntigravityRpc.ps1`
Expected: PASS for RPC service URI and file URI helpers

- [ ] **Step 5: Commit**

```bash
git add scripts/Invoke-AntigravityRpc.ps1 scripts/Discover-AntigravitySession.ps1 tests/Test-Discover-AntigravitySession.ps1
git commit -m "feat: add antigravity rpc helpers"
```

### Task 3: Capability Matrix Runner

**Files:**
- Create: `D:\MyGame\antigravity-bridge-codex\scripts\Run-AntigravityCapabilityMatrix.ps1`
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\tasks.md`
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\progress.md`

- [ ] **Step 1: Write the failing test**

```powershell
pwsh -NoLogo -NoProfile -File .\scripts\Run-AntigravityCapabilityMatrix.ps1 -WorkspacePath 'D:\MyGame' -DryRun
```

Expected: FAIL because runner does not exist yet

- [ ] **Step 2: Run test to verify it fails**

Run: `pwsh -NoLogo -NoProfile -File .\scripts\Run-AntigravityCapabilityMatrix.ps1 -WorkspacePath 'D:\MyGame' -DryRun`
Expected: file not found

- [ ] **Step 3: Write minimal implementation**

```powershell
$tests = @(
    'roundtrip-response',
    'workspace-awareness',
    'read-existing-file',
    'write-new-file',
    'modify-existing-file',
    'multi-turn-memory',
    'web-access-probe',
    'missing-model-negative-check'
)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pwsh -NoLogo -NoProfile -File .\scripts\Run-AntigravityCapabilityMatrix.ps1 -WorkspacePath 'D:\MyGame' -DryRun`
Expected: prints planned test ids without contacting Antigravity

- [ ] **Step 5: Commit**

```bash
git add scripts/Run-AntigravityCapabilityMatrix.ps1 MissionCenter/tasks.md MissionCenter/progress.md
git commit -m "feat: add antigravity capability matrix runner"
```

### Task 4: Verification And MissionCenter Sync

**Files:**
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\project.md`
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\progress.md`
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\tasks.md`
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\decisions.md`
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\notes.md`
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\smoke-tests.md`
- Modify: `D:\MyGame\antigravity-bridge-codex\MissionCenter\snapshot.md`

- [ ] **Step 1: Run the real capability matrix**

Run: `pwsh -NoLogo -NoProfile -File .\scripts\Run-AntigravityCapabilityMatrix.ps1 -WorkspacePath 'D:\MyGame'`
Expected: JSON or table output with pass/fail status per test and concrete cascade ids / output files

- [ ] **Step 2: Verify artifacts**

Run:
```powershell
Get-Content 'D:\MyGame\本週天氣.md'
Get-Content 'D:\MyGame\fix_garbled_summary.md'
```

Expected: files exist and reflect the matrix run observations

- [ ] **Step 3: Sync MissionCenter**

```text
更新任務狀態、最新可重連流程、動態埠/權杖重抓策略、已知限制與煙霧測試結果。
```

- [ ] **Step 4: Re-run the exact verification command before claiming success**

Run: `pwsh -NoLogo -NoProfile -File .\scripts\Run-AntigravityCapabilityMatrix.ps1 -WorkspacePath 'D:\MyGame'`
Expected: exit code 0 and complete results

- [ ] **Step 5: Commit**

```bash
git add MissionCenter/project.md MissionCenter/progress.md MissionCenter/tasks.md MissionCenter/decisions.md MissionCenter/notes.md MissionCenter/smoke-tests.md MissionCenter/snapshot.md
git commit -m "docs: record antigravity reconnect workflow and matrix results"
```
