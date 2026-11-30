$ErrorActionPreference = 'Stop'

. "$PSScriptRoot\..\scripts\Discover-AntigravitySession.ps1"

$mainLog = @'
[2026-06-21 14:08:00.705] [info]
Spawning: C:\Users\USER\AppData\Local\Programs\Antigravity\resources\bin\language_server.exe --standalone --csrf_token 67e9756a-599c-4c46-a6df-ea7e714b7d8f --app_data_dir antigravity
[2026-06-21 14:08:00.932] [info]  [Auto-Restart] Port changed! Reloading all windows with URL: https://127.0.0.1:50608/
'@

$languageLog = @'
I0621 14:08:00.827049 30980 server.go:1296] Starting language server process with pid 30980
I0621 14:08:00.932924 30980 server.go:493] Language server listening on random port at 50608 for HTTPS (gRPC)
I0621 14:08:00.933429 30980 server.go:500] Language server listening on random port at 50609 for HTTP
'@

$session = Get-AntigravitySessionInfoFromText -MainLogText $mainLog -LanguageServerLogText $languageLog

if ($session.CsrfToken -ne '67e9756a-599c-4c46-a6df-ea7e714b7d8f') {
    throw "Expected csrf token to parse, got '$($session.CsrfToken)'"
}

if ($session.HttpsPort -ne 50608) {
    throw "Expected https port 50608, got '$($session.HttpsPort)'"
}

if ($session.HttpPort -ne 50609) {
    throw "Expected http port 50609, got '$($session.HttpPort)'"
}

if ($session.ProcessId -ne 30980) {
    throw "Expected pid 30980, got '$($session.ProcessId)'"
}

if ($session.LocalUrl -ne 'https://127.0.0.1:50608/') {
    throw "Expected local url to parse, got '$($session.LocalUrl)'"
}


$publicSession = ConvertTo-AntigravitySessionPublicInfo -Session $session
if ($publicSession.CsrfToken -ne '<redacted>') {
    throw "Expected csrf token to be redacted, got '$($publicSession.CsrfToken)'"
}

$secretSession = ConvertTo-AntigravitySessionPublicInfo -Session $session -ShowSecret
if ($secretSession.CsrfToken -ne $session.CsrfToken) {
    throw 'Expected ShowSecret to preserve csrf token'
}

$systemTemp = [System.IO.Path]::GetTempPath()
$homeRoot = Join-Path $systemTemp 'antigravity-discovery-home'
$null = New-Item -ItemType Directory -Force -Path (Join-Path $homeRoot 'Library/Logs/Antigravity')
$null = New-Item -ItemType Directory -Force -Path (Join-Path $homeRoot 'Library/Application Support/Antigravity/logs/20260629T101500')

$mainLogPath = Join-Path $homeRoot 'Library/Logs/Antigravity/main.log'
$languageLogPath = Join-Path $homeRoot 'Library/Logs/Antigravity/language_server.log'
Set-Content -LiteralPath $mainLogPath -Value $mainLog -Encoding utf8
Set-Content -LiteralPath $languageLogPath -Value $languageLog -Encoding utf8

$macCandidates = Get-AntigravityDefaultLogPathCandidates -Platform macOS -HomeDirectory $homeRoot
if ($macCandidates.MainLogCandidates[0] -ne $mainLogPath) {
    throw "Expected mac main log candidate first, got '$($macCandidates.MainLogCandidates[0])'"
}
if ($macCandidates.LanguageServerLogCandidates[0] -ne $languageLogPath) {
    throw "Expected mac language log candidate first, got '$($macCandidates.LanguageServerLogCandidates[0])'"
}

$macSession = Get-AntigravitySessionInfo -Platform macOS -HomeDirectory $homeRoot
if ($macSession.MainLogPath -ne $mainLogPath) {
    throw "Expected mac discovery to use main.log from Library/Logs, got '$($macSession.MainLogPath)'"
}
if ($macSession.LanguageServerLogPath -ne $languageLogPath) {
    throw "Expected mac discovery to use language_server.log from Library/Logs, got '$($macSession.LanguageServerLogPath)'"
}
if ($macSession.HttpPort -ne 50609) {
    throw "Expected mac discovery http port 50609, got '$($macSession.HttpPort)'"
}

$fallbackRoot = Join-Path $systemTemp 'antigravity-discovery-fallback'
$snapshotDir = Join-Path $fallbackRoot 'Library/Application Support/Antigravity/logs/20260629T102000'
$null = New-Item -ItemType Directory -Force -Path $snapshotDir
Set-Content -LiteralPath (Join-Path $snapshotDir 'main.log') -Value $mainLog -Encoding utf8
Set-Content -LiteralPath (Join-Path $snapshotDir 'ls-main.log') -Value $languageLog -Encoding utf8

$fallbackSession = Get-AntigravitySessionInfo -Platform macOS -HomeDirectory $fallbackRoot
$expectedFallbackMainLog = Join-Path $snapshotDir 'main.log'
if ($fallbackSession.MainLogPath -ne $expectedFallbackMainLog) {
    throw "Expected fallback main log to come from snapshot directory, got '$($fallbackSession.MainLogPath)'"
}
if ($fallbackSession.LanguageServerLogPath -notmatch 'ls-main\.log$') {
    throw "Expected fallback language log to come from snapshot directory, got '$($fallbackSession.LanguageServerLogPath)'"
}

# Existing incomplete default logs must not hide a valid snapshot, or mix PIDs.
$staleDefault = Join-Path $fallbackRoot 'Library/Logs/Antigravity'
$null = New-Item -ItemType Directory -Force -Path $staleDefault
Set-Content -LiteralPath (Join-Path $staleDefault 'main.log') -Value 'startup incomplete' -Encoding utf8
Set-Content -LiteralPath (Join-Path $staleDefault 'language_server.log') -Value ($languageLog -replace '30980', '12345') -Encoding utf8
$recoveredSnapshot = Get-AntigravitySessionInfo -Platform macOS -HomeDirectory $fallbackRoot
if ($recoveredSnapshot.MainLogPath -ne $expectedFallbackMainLog -or $recoveredSnapshot.ProcessId -ne 30980) {
    throw 'Incomplete default logs must recover using a coherent snapshot pair'
}
try {
    $null = Get-AntigravitySessionInfo -MainLogPath (Join-Path $staleDefault 'main.log') -LanguageServerLogPath (Join-Path $staleDefault 'language_server.log') -Platform macOS
    throw 'Explicit invalid logs must fail without selecting other files'
} catch {
    if ($_.Exception.Message -notmatch 'Unable to locate Antigravity local URL') { throw }
}
$customLogDir = Join-Path $fallbackRoot 'custom'
$null = New-Item -ItemType Directory -Force -Path $customLogDir
Set-Content -LiteralPath (Join-Path $customLogDir 'main.log') -Value $mainLog -Encoding utf8
Set-Content -LiteralPath (Join-Path $customLogDir 'language_server.log') -Value $languageLog -Encoding utf8
foreach ($explicitSide in @('MainLogPath', 'LanguageServerLogPath')) {
    $partial = @{ Platform = 'macOS'; HomeDirectory = $fallbackRoot }
    $partial[$explicitSide] = Join-Path $customLogDir $(if ($explicitSide -eq 'MainLogPath') { 'main.log' } else { 'language_server.log' })
    foreach ($unspecified in @('', '   ')) {
        $partial[$(if ($explicitSide -eq 'MainLogPath') { 'LanguageServerLogPath' } else { 'MainLogPath' })] = $unspecified
        try {
            $null = Get-AntigravitySessionInfo @partial
            throw 'A single explicit path must not mix with an unrelated automatic snapshot'
        } catch {
            if ($_.Exception.Message -notmatch 'No matching Antigravity log pair') { throw }
        }
    }
}

$currentToken = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
$validCommand = '"C:\Program Files\Antigravity\language_server.exe" --standalone --override_ide_name antigravity --csrf_token ' + $currentToken
if ((ConvertFrom-AntigravityProcessCommandLine -CommandLine $validCommand -Platform Windows) -ne $currentToken) {
    throw 'Live token parser should accept a quoted Windows executable'
}
foreach ($taskHubName in @('hub', '"hub"')) {
    $taskHubCommand = $validCommand -replace '--override_ide_name antigravity', "--override_ide_name $taskHubName"
    if ((ConvertFrom-AntigravityProcessCommandLine -CommandLine $taskHubCommand -Platform Windows) -ne $currentToken) {
        throw 'Live token parser should accept the Antigravity Hub executable'
    }
}
foreach ($invalidCommand in @(
    ('python.exe --standalone --override_ide_name antigravity --csrf_token ' + $currentToken),
    ($validCommand -replace '--standalone ', '--standalone-other '),
    ($validCommand -replace 'antigravity --csrf', 'antigravity-other --csrf'),
    ($validCommand + ' --csrf_token ' + $currentToken),
    ($validCommand + 'extra')
)) {
    if (ConvertFrom-AntigravityProcessCommandLine -CommandLine $invalidCommand -Platform Windows) {
        throw 'Live token parser accepted an unrelated or malformed process'
    }
}
$originalLiveQuery = ${function:Get-AntigravityLiveProcessCsrfToken}
try {
    ${function:Get-AntigravityLiveProcessCsrfToken} = { param($ProcessId, $Platform) return 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee' }
    $rotatedSession = Get-AntigravitySessionInfo -MainLogPath $mainLogPath -LanguageServerLogPath $languageLogPath -Platform Windows
    if ($rotatedSession.CsrfToken -ne $currentToken) { throw 'Live token must override the stale log token' }
    Set-Content -LiteralPath $mainLogPath -Value 'Local: https://127.0.0.1:50608/' -Encoding utf8
    $missingTokenSession = Get-AntigravitySessionInfo -MainLogPath $mainLogPath -LanguageServerLogPath $languageLogPath -Platform Windows
    if ($missingTokenSession.CsrfToken -ne $currentToken) { throw 'Live token must recover a token-free log' }
    ${function:Get-AntigravityLiveProcessCsrfToken} = { param($ProcessId, $Platform) return '' }
    try {
        $null = Get-AntigravitySessionInfo -MainLogPath $mainLogPath -LanguageServerLogPath $languageLogPath -Platform Windows
        throw 'Missing both live and log tokens should fail'
    } catch {
        if ($_.Exception.Message -notmatch 'Unable to locate Antigravity CSRF token for the live session') { throw }
    }
    Set-Content -LiteralPath $mainLogPath -Value $mainLog -Encoding utf8
    $logFallback = Get-AntigravitySessionInfo -MainLogPath $mainLogPath -LanguageServerLogPath $languageLogPath -Platform Windows
    if ($logFallback.CsrfToken -ne $session.CsrfToken) { throw 'Unavailable live query should retain log fallback' }
} finally { ${function:Get-AntigravityLiveProcessCsrfToken} = $originalLiveQuery }

Write-Host 'PASS: discovery parser, rotated credentials, and fallback fixtures look correct'
