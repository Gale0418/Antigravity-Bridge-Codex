$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$skillText = Get-Content (Join-Path $repoRoot 'SKILL.md') -Raw
$legacyName = ('antigravity-', 'gemini', '-bridge') -join ''

if ($skillText -notmatch 'Platform Scope') {
    throw 'SKILL.md should document the current platform scope explicitly'
}
if ($skillText -notmatch 'Antigravity localhost RPC' -or $skillText -notmatch 'current task/workspace scope') {
    throw 'SKILL.md should document localhost transport and task-scoped trust'
}
if ($skillText -notmatch 'Antigravity UI approval prompts') {
    throw 'SKILL.md should tell agents to check Antigravity UI permission prompts on timeout'
}
if ($skillText -notmatch 'compatibility transport / diagnostic layer') {
    throw 'SKILL.md should retain the compatibility recovery surface'
}
if ($skillText -match $legacyName) {
    throw "SKILL.md should not use the legacy $legacyName name"
}

if (Test-Path (Join-Path $repoRoot '.github/workflows/pester.yml')) {
    throw 'The obsolete Pester workflow should stay removed; local verification is the maintained gate'
}

Write-Host 'PASS: repository contract docs and CI files look correct'
