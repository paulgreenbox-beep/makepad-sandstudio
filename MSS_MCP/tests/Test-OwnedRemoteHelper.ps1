#requires -Version 7.4
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Launcher, [Parameter(Mandatory)][string]$EvidenceRoot)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$root = Join-Path $EvidenceRoot ('remote-helper-' + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($root)
$results = [ordered]@{status='FAIL'; launcher_sha256=(Get-FileHash -LiteralPath $Launcher).Hash; cases=@()}
$tokens = $parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Launcher, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw 'Launcher syntax failed.' }
foreach ($name in @('Write-LauncherDiagnostic', 'Invoke-OwnedRemote', 'Confirm-OwnedRemoteHelperExit', 'Release-OwnedRemoteHelperFilePin',
                    'Get-LauncherFinalOutcome', 'Initialize-GuestLogCapture',
                    'Initialize-OwnedProcessInterop', 'Open-PinnedExecutable')) {
    $definition = $ast.Find({
        param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $true)
    if ($definition) { . ([scriptblock]::Create($definition.Extent.Text)) }
}
$script:app = [Diagnostics.Process]::GetCurrentProcess()
$script:remoteExecutable = $script:app.MainModule.FileName
$script:remotePin = $null
$script:remoteHelper = $null
$script:remoteHelperPending = $false
$script:remoteHelperReleaseFailed = $false
$script:remoteHelperFilePin = $null
$script:discoveryFixturePath = Join-Path $root 'owned discovery fixture.json'
[IO.File]::WriteAllText($script:discoveryFixturePath, 'fixture')
$script:starts = 0
$script:mode = 'normal'
$script:marker = Join-Path $root 'timeout-child.json'

function Invoke-FixtureRemote([string[]]$Words, [int]$Timeout = 10000) {
    Invoke-OwnedRemote $Words $Timeout -DiscoveryPath $script:discoveryFixturePath
}

function New-ChildInfo([string]$Executable, [string[]]$Arguments, [bool]$Capture) {
    if ($Arguments.Count -ne 3 -or $Arguments[0] -cne 'app' -or
        $Arguments[1] -cne $script:discoveryFixturePath.Replace('\', '/') -or $Arguments[2] -cnotin @('status', 'gq')) {
        throw 'The launcher must target exactly the owned discovery path as one argument.'
    }
    $script:starts++
    $info = [Diagnostics.ProcessStartInfo]::new($Executable)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.WorkingDirectory = $root
    $info.RedirectStandardOutput = $script:mode -ne 'stream-fault'
    $info.RedirectStandardError = $true
    foreach ($word in @('-NoLogo','-NoProfile','-NonInteractive','-Command')) { $info.ArgumentList.Add($word) }
    $payload = switch ($script:mode) {
        'normal' { '[void][Console]::In.ReadToEnd(); [Console]::Error.Write("fixture"); [Console]::Write("ready")' }
        'noisy-stderr' {
            '$chunk = [byte[]]::new(65536); $sink = [Console]::OpenStandardError(); ' +
            'for ($i = 0; $i -lt 64; $i++) { $sink.Write($chunk) }; ' +
            '[Console]::OutputEncoding = [Text.UTF8Encoding]::new($true); [Console]::Write([string][char]0x2713)'
        }
        'exact-reply' {
            '$chunk = [byte[]]::new(65536); [Array]::Fill[byte]($chunk, 97); $sink = [Console]::OpenStandardOutput(); ' +
            'for ($i = 0; $i -lt 384; $i++) { $sink.Write($chunk) }'
        }
        'oversized-reply' {
            '[Console]::WriteLine("{`"quit`":1}"); [Console]::Out.Flush(); ' +
            '$chunk = [byte[]]::new(65536); [Array]::Fill[byte]($chunk, 32); $sink = [Console]::OpenStandardOutput(); ' +
            'for ($i = 0; $i -lt 384; $i++) { $sink.Write($chunk) }'
        }
        'stream-fault' { 'Start-Sleep -Seconds 2' }
        'timeout' {
            '$p=[Diagnostics.Process]::GetCurrentProcess(); ' +
            '@{pid=$PID;birth=$p.StartTime.ToFileTimeUtc()} | ConvertTo-Json -Compress | Set-Content -LiteralPath ' +
            "'" + $script:marker.Replace("'","''") + "'; Start-Sleep -Seconds 12"
        }
        'failed-start' {
            $info.WorkingDirectory = Join-Path $root 'missing-working-directory'
            'exit 0'
        }
        default { throw 'The test must not start another helper.' }
    }
    $info.ArgumentList.Add($payload)
    return $info
}

function Check([bool]$Condition, [string]$Name) {
    if (-not $Condition) { throw ('Check failed: ' + $Name) }
    $script:results.cases += $Name
}

try {
    Initialize-GuestLogCapture
    Initialize-OwnedProcessInterop
    $digest = (Get-FileHash -LiteralPath $script:remoteExecutable -Algorithm SHA256).Hash
    $script:remotePin = Open-PinnedExecutable $script:remoteExecutable $digest
    $other = Join-Path $root 'copied-fixture.exe'
    [IO.File]::Copy($script:remoteExecutable, $other)
    $wrongPin = Open-PinnedExecutable $other $digest
    $originalPin = $script:remotePin
    $script:receipt = @{ close_request='NOT_SENT' }
    try {
        $script:remotePin = $wrongPin
        $failure = $null
        try { $null = Invoke-OwnedRemote @('gq') -DiscoveryPath $script:discoveryFixturePath -CloseRequest }
        catch { $failure = $_.Exception.GetBaseException().Message }
        Check ($failure -like '*Pinned executable identity changed*' -and
            $script:receipt.close_request -eq 'NOT_SENT' -and -not $script:remoteHelperPending -and
            $null -eq $script:remoteHelper) 'different file identity with identical bytes refuses helper before start'
    } finally {
        $script:remotePin = $originalPin
        $wrongPin.Dispose()
    }
    $script:remoteHelperFilePin = [IO.File]::OpenRead($script:discoveryFixturePath)
    $answer = Invoke-FixtureRemote @('status')
    Check ($answer.ExitCode -eq 0 -and $answer.Output -ceq 'ready') 'normal response requires EOF and both output drains'
    Check ($null -eq $script:remoteHelperFilePin) 'confirmed helper exit releases the retained discovery handle'
    [IO.File]::WriteAllText($script:discoveryFixturePath, 'fixture')
    $script:mode = 'noisy-stderr'
    $answer = Invoke-FixtureRemote @('status')
    Check ($answer.ExitCode -eq 0 -and $answer.Output -ceq [string][char]0x2713) 'large stderr is drained independently of UTF-8 stdout'
    $script:mode = 'exact-reply'
    $answer = Invoke-FixtureRemote @('status')
    Check ($answer.ExitCode -eq 0 -and $answer.Output.Length -eq 24MB) 'exact stdout byte limit preserves the full reply'
    $answer = $null
    $script:mode = 'oversized-reply'
    $before = $script:starts
    $failure = $null
    try { $null = Invoke-FixtureRemote @('gq') }
    catch { $failure = $_.Exception.GetBaseException().Message }
    Check ($failure -like '*reply exceeds*' -and $script:starts -eq $before + 1) 'oversized stdout refuses even a valid quit prefix without replay'
    Check ((Confirm-OwnedRemoteHelperExit) -and $null -eq $script:remoteHelper) 'oversized reply still confirms helper exit'

    foreach ($mode in @('stream-fault', 'timeout')) {
        $script:mode = $mode
        $before = $script:starts
        $failure = $null
        $clock = [Diagnostics.Stopwatch]::StartNew()
        try { $null = Invoke-FixtureRemote @('gq') 4000 }
        catch { $failure = $_.Exception.GetBaseException().Message }
        Check ($null -ne $failure -and $script:starts -eq $before + 1) ($mode + ' does not replay')
        if ($mode -eq 'timeout') {
            Check ($failure -like '*timed out*') 'bounded wait reports timeout'
            $identity = Get-Content -LiteralPath $script:marker -Raw | ConvertFrom-Json
            $observed = $null
            try {
                $observed = [Diagnostics.Process]::GetProcessById([int]$identity.pid)
            } catch {
                if ($_.Exception.GetBaseException() -isnot [ArgumentException]) { throw }
            }
            try {
                Check ($null -eq $observed -or $observed.HasExited -or
                    $observed.StartTime.ToFileTimeUtc() -ne $identity.birth) 'timed-out exact child is no longer running'
            } finally { if ($observed) { $observed.Dispose() } }
            Check ($clock.ElapsedMilliseconds -lt 10000) 'timeout and owned cleanup return within the configured budgets'
        }
        $release = Get-Command Confirm-OwnedRemoteHelperExit -ErrorAction SilentlyContinue
        Check ($release -and (Confirm-OwnedRemoteHelperExit) -and $null -eq $script:remoteHelper) ($mode + ' releases its confirmed child')
    }
    $script:mode = 'failed-start'
    $script:remoteHelperFilePin = [IO.File]::OpenRead($script:discoveryFixturePath)
    $failure = $null
    $script:receipt = @{ close_request='NOT_SENT' }
    try { $null = Invoke-OwnedRemote @('gq') -DiscoveryPath $script:discoveryFixturePath -CloseRequest }
    catch { $failure = $_.Exception }
    Check ($failure -and $script:remoteHelperPending -and $null -eq $script:remoteHelper) 'start failure without retained process stays unresolved'
    Check ($script:receipt.close_request -eq 'OUTCOME_UNKNOWN') 'failed attempt keeps the close outcome unknown'
    $before = $script:starts
    $script:mode = 'unexpected'
    try { $null = Invoke-FixtureRemote @('gq') } catch {}
    Check ($script:starts -eq $before -and -not (Confirm-OwnedRemoteHelperExit)) 'unconfirmed helper prevents a new invocation'
    $writeDenied = $false
    try {
        $writer = [IO.File]::Open($script:discoveryFixturePath, [IO.FileMode]::Open, [IO.FileAccess]::Write)
        $writer.Dispose()
    } catch [IO.IOException] { $writeDenied = $true }
    Check ($null -ne $script:remoteHelperFilePin -and $writeDenied) 'unconfirmed helper keeps the discovery handle while the launcher is live'
    $receipt = @{ startup_qualified=$true; remote_cleanup='REMOVED'; cleanup='GRACEFUL'; log_capture='COMPLETE';
                  remote_helper_exit_confirmed=$false; remote_helper_release_failed=$false }
    $outcome = Get-LauncherFinalOutcome $receipt $true $true 0
    Check ($outcome.status -eq 'CLEANUP_PENDING') 'unconfirmed helper exit overrides other successful cleanup facts'
    $results.status = 'PASS'
} catch {
    $results.error = $_.Exception.Message
} finally {
    if ($script:remoteHelper) {
        try {
            if (-not $script:remoteHelper.HasExited) { $script:remoteHelper.Kill(); [void]$script:remoteHelper.WaitForExit(5000) }
        } finally { $script:remoteHelper.Dispose() }
    }
    Release-OwnedRemoteHelperFilePin
    if ($null -ne $script:remotePin) { $script:remotePin.Dispose() }
    $script:app.Dispose()
    $results | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $root 'results.json')
}
$results | ConvertTo-Json -Compress
if ($results.status -ne 'PASS') { exit 1 }
