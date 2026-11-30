$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) ('abc-smoke-contract-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $root
$main = Join-Path $root 'main.log'
$language = Join-Path $root 'language_server.log'
Set-Content -LiteralPath $main -Value 'malformed log without URL' -Encoding utf8
Set-Content -LiteralPath $language -Value 'malformed language server log' -Encoding utf8
$runtime = (Get-Process -Id $PID).Path
$smoke = Join-Path $PSScriptRoot 'Test-E2E-Smoke.ps1'
try {
    $result = & $runtime -NoLogo -NoProfile -File $smoke -SkipRpcMessage -MainLogPath $main -LanguageServerLogPath $language 2>&1
    if ($LASTEXITCODE -eq 0) { throw 'Malformed discovery logs must fail E2E verification' }
    if (($result | Out-String) -match 'test PASSED|Completed Successfully') { throw 'A discovery failure must never be called a passing smoke test' }

    # Run the actual script in a fresh child with a known empty process scan.
    $quotedSmoke = $smoke.Replace("'", "''")
    $quotedMain = $main.Replace("'", "''")
    $quotedLanguage = $language.Replace("'", "''")
    $command = "function Get-Process { param(`$ErrorAction) return @() }; & '$quotedSmoke' -SkipRpcMessage -AllowUnavailable -MainLogPath '$quotedMain' -LanguageServerLogPath '$quotedLanguage'"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
    $skip = & $runtime -NoLogo -NoProfile -EncodedCommand $encoded 2>&1
    if ($LASTEXITCODE -ne 0 -or ($skip | Out-String) -notmatch 'SKIP:') { throw 'Explicit unavailable mode should report a skip when the scan proves no process exists' }
    $tcp = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $http = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    try {
        $tcp.Start(); $http.Start()
        $httpsPort = $tcp.LocalEndpoint.Port
        $httpPort = $http.LocalEndpoint.Port
        Set-Content -LiteralPath $main -Encoding utf8 -Value "--csrf_token aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee`nLocal: https://127.0.0.1:$httpsPort/"
        Set-Content -LiteralPath $language -Encoding utf8 -Value "process with pid 999999`nport at $httpsPort for HTTPS`nport at $httpPort for HTTP"
        $tcpOnly = & $runtime -NoLogo -NoProfile -File $smoke -SkipRpcMessage -MainLogPath $main -LanguageServerLogPath $language 2>&1
        if ($LASTEXITCODE -eq 0 -or ($tcpOnly | Out-String) -match 'Completed Successfully|RPC probe PASSED') {
            throw 'A TCP-only listener must not pass authenticated RPC verification'
        }
    } finally { $tcp.Stop(); $http.Stop() }
    Write-Host 'PASS: E2E distinguishes discovery failure, TCP-only listeners, and an explicit offline skip'
} finally {
    $resolvedRoot = [IO.Path]::GetFullPath($root)
    if ($resolvedRoot.StartsWith([IO.Path]::GetFullPath([IO.Path]::GetTempPath()), [StringComparison]::OrdinalIgnoreCase)) {
        Remove-Item -LiteralPath $resolvedRoot -Recurse -Force
    }
}
