#requires -Version 7.4
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Launcher, [Parameter(Mandatory)][string]$EvidenceRoot)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$tokens = $null
$parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Launcher, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw 'Launcher syntax failed.' }

foreach ($name in @('Write-LauncherDiagnostic', 'Write-Receipt', 'Close-OwnedApp', 'Release-OwnedRemoteHelperFilePin',
                    'Resolve-LocalPath', 'Read-BoundedLocalBytes',
                    'Read-OwnedRemoteDiscovery', 'Test-OwnedRemoteProcess', 'Test-OwnedRemoteWindows',
                    'Get-LaunchMode', 'New-ChildInfo', 'New-AppChildInfo', 'Initialize-OwnedProcessInterop')) {
    $definition = $ast.Find({
        param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $true)
    if ($null -eq $definition) { throw ('Missing production helper: ' + $name) }
    . ([scriptblock]::Create($definition.Extent.Text))
}
Initialize-OwnedProcessInterop

# Execute the exact readiness branch with an inert status callback and owned fixture files.
$branchNode = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.IfStatementAst] -and
        $node.Clauses[0].Item1.Extent.Text -eq 'Test-Path -LiteralPath $discoveryPath'
}, $true)
if ($null -eq $branchNode) { throw 'Missing production Remote readiness branch.' }
$readinessBranch = [scriptblock]::Create($branchNode.Extent.Text)
$readinessLoop = $branchNode.Parent.Parent
$readinessReceipt = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -ceq '$receipt.startup_qualified' -and
        $node.Right.Extent.Text -ceq '$true'
}, $true)
if ($readinessLoop -isnot [Management.Automation.Language.WhileStatementAst] -or $null -eq $readinessReceipt) {
    throw 'Missing production Remote readiness admission.'
}
$readinessBegin = $readinessLoop.Extent.StartOffset - $ast.Extent.StartOffset
$readinessLength = $readinessReceipt.Extent.EndOffset - $readinessLoop.Extent.StartOffset
$readinessAdmission = [scriptblock]::Create($ast.Extent.Text.Substring($readinessBegin, $readinessLength))
$mcpLoopNode = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.WhileStatementAst] -and
        $node.Body.Extent.Text.Contains('$inputPump.GetAwaiter().GetResult()')
}, $true)
if ($null -eq $mcpLoopNode) { throw 'Missing production MCP wait loop.' }
$mcpWaitLoop = [scriptblock]::Create($mcpLoopNode.Extent.Text)
$exitRecord = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -ceq '$receipt.mcp_exit_code' -and
        $node.Extent.StartOffset -gt $mcpLoopNode.Extent.EndOffset
}, $true)
if ($null -eq $exitRecord) { throw 'Missing production MCP exit publication.' }
$outputStart = $mcpLoopNode.Extent.EndOffset - $ast.Extent.StartOffset
$outputLength = $exitRecord.Extent.StartOffset - $mcpLoopNode.Extent.EndOffset
$mcpOutputCompletion = [scriptblock]::Create($ast.Extent.Text.Substring($outputStart, $outputLength))

$relaySetup = foreach ($variable in @('$inputRelay', '$inputPump')) {
    $assignment = $ast.Find({
        param($node)
        $node -is [Management.Automation.Language.AssignmentStatementAst] -and
            $node.Left.Extent.Text -ceq $variable
    }, $true)
    if ($null -ne $assignment) {
        $assignment.Extent.Text.Replace('[Console]::OpenStandardInput()', '$relaySource')
    } elseif ($variable -ceq '$inputPump') {
        throw 'Missing production MCP input pump.'
    }
}
$mcpInputSetup = [scriptblock]::Create($relaySetup -join [Environment]::NewLine)

$sessionDirectory = Join-Path $EvidenceRoot ('launcher-lifecycle-' + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($sessionDirectory)
$results = [ordered]@{
    status = 'FAIL'
    launcher_sha256 = (Get-FileHash -LiteralPath $Launcher -Algorithm SHA256).Hash
    checks = @()
}

function Check([bool]$Condition, [string]$Name) {
    if (-not $Condition) { throw ('Check failed: ' + $Name) }
    $script:results.checks += $Name
}

function Confirm-OwnedApp {
    if ($script:exitOnConfirm -gt 0) {
        $script:exitOnConfirm--
        if ($script:exitOnConfirm -eq 0) { $script:live = $false }
    }
    return $script:live
}

function Test-OwnedVisibleWindow([int]$BudgetMilliseconds) {
    $script:visibilityProbes++
    $script:visibilityBudget = $BudgetMilliseconds
    if ($null -ne $script:visibilityHook) { & $script:visibilityHook }
    return $script:visibleWindow
}

function Confirm-OwnedRemoteHelperExit {
    return $script:helperExitConfirmed
}

function Invoke-OwnedRemote([string[]]$Words, [Alias('DiscoveryPath')][string]$TargetPath,
    [switch]$CloseRequest, [int]$ReplyTimeoutMilliseconds = 10000) {
    if ($Words.Count -eq 1 -and $Words[0] -ceq 'status') {
        $script:discoveryProbes++
        $script:statusReplyBudget = $ReplyTimeoutMilliseconds
        if ($null -ne $script:statusHook) { & $script:statusHook }
        return $script:statusResponse
    }
    if (-not $CloseRequest) { throw 'Fixture requires an explicit close attempt.' }
    if ($script:helperOutcome -eq 'prestart_refused') { throw 'Synthetic pre-start refusal.' }
    $script:receipt.close_request = 'OUTCOME_UNKNOWN'
    $script:commands += $Words
    $script:closeTarget = $TargetPath
    if ($null -ne $script:closeHook) { & $script:closeHook }
    switch ($script:helperOutcome) {
        'response_lost' { throw 'Synthetic helper response loss.' }
        'ack' { @{ExitCode = 0; Output = '{"quit":1,"png":[]}' } }
        'error' { @{ExitCode = 1; Output = '{"err":"synthetic unavailable"}' } }
        'malformed' { @{ExitCode = 0; Output = 'invalid' } }
        default { throw 'Unexpected fixture mode.' }
    }
}

function Read-OwnedApp {
    return @{Exited = -not $script:live}
}

function New-InertMcpServer([int]$ExitOnPoll, [bool]$InputFinished, [bool]$WaitAfterEof) {
    $inputTask = if ($InputFinished) { [Threading.Tasks.Task]::CompletedTask }
        else { [Threading.Tasks.TaskCompletionSource[bool]]::new().Task }
    $stdin = [pscustomobject]@{Closes = 0}
    $stdin | Add-Member -MemberType ScriptMethod -Name Close -Value { $this.Closes++ }
    $process = [pscustomobject]@{
        StandardInput = $stdin; InputTask = $inputTask; ExitOnPoll = $ExitOnPoll
        WaitAfterEof = $WaitAfterEof; Waits = [Collections.Generic.List[int]]::new()
    }
    $process | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value {
        param([int]$Milliseconds)
        $this.Waits.Add($Milliseconds)
        if ($this.Waits.Count -gt 8) { throw 'Fixture detected unbounded MCP wait.' }
        if ($this.ExitOnPoll -eq $this.Waits.Count) { return $true }
        if ($this.WaitAfterEof -and $this.StandardInput.Closes -gt 0 -and $Milliseconds -gt 0) {
            Start-Sleep -Milliseconds $Milliseconds
        }
        return $false
    }
    return $process
}

function Invoke-PrivateMcpRelay([string]$Mode) {
    $info = [Diagnostics.ProcessStartInfo]::new([Environment]::ProcessPath)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $info.RedirectStandardOutput = $info.RedirectStandardError = $true
    $childBody = switch ($Mode) {
        'reading' {
            '[Console]::WriteLine("READY"); [Threading.Thread]::Sleep(150); ' +
            '$bytes = [IO.MemoryStream]::new(); [Console]::OpenStandardInput().CopyTo($bytes); ' +
            '[Console]::WriteLine([Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes.ToArray())))'
        }
        'stalled' { '[Console]::WriteLine("READY"); [Threading.Thread]::Sleep(4000)' }
        'late' {
            '[Console]::WriteLine("READY"); [Threading.Thread]::Sleep(600); ' +
            '$bytes = [byte[]]::new(64KB); [Console]::OpenStandardInput().ReadExactly($bytes); ' +
            '[Console]::WriteLine([Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes)))'
        }
        default { throw 'Unknown private relay fixture mode.' }
    }
    foreach ($argument in @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', $childBody)) {
        $info.ArgumentList.Add($argument)
    }
    $server = [Diagnostics.Process]::Start($info)
    $relaySource = $null
    $inputPump = $null
    try {
        [void]$server.SafeHandle
        if ($server.StandardOutput.ReadLineAsync().WaitAsync([TimeSpan]::FromSeconds(5)).GetAwaiter().GetResult() -cne 'READY') {
            throw 'Private MCP fixture did not report readiness.'
        }
        $outputPump = $server.StandardOutput.ReadToEndAsync()
        $errorPump = $server.StandardError.ReadToEndAsync()
        $payload = [byte[]]::new(512KB)
        [Random]::new(7157).NextBytes($payload)
        $expected = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($payload))
        $relaySource = [IO.MemoryStream]::new($payload, $false)
        $mcpInputWriteTimeoutMilliseconds = if ($Mode -ceq 'reading') { 2000 } else { 250 }
        $mcpEofTimeoutMilliseconds = 2000
        $mcpEofClock = $null
        $watch = [Diagnostics.Stopwatch]::StartNew()
        . $mcpInputSetup
        if ($Mode -ceq 'late') {
            # Leave the relay to observe its own late completion before the normal monitor runs.
            if (-not $server.WaitForExit(5000)) { throw 'The delayed reader did not exit.' }
            try { $settled = $inputPump.Wait(5000) } catch [AggregateException] { $settled = $true }
            if (-not $settled) { throw 'Late write completion was unavailable.' }
            $expected = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($payload[0..65535]))
        }
        $failure = $null
        try {
            & $mcpWaitLoop
            & $mcpOutputCompletion
        } catch { $failure = $_.Exception.Message }
        $elapsed = $watch.ElapsedMilliseconds
        $liveAtReturn = -not $server.HasExited
        $observed = @{
            child_pid = $server.Id
            elapsed_ms = $elapsed
            expected_sha256 = $expected
            child_sha256 = if ($liveAtReturn) { $null } else { $outputPump.GetAwaiter().GetResult().Trim() }
            child_live_at_return = $liveAtReturn
            pump_completed_at_return = $inputPump.IsCompleted
            input_read_bytes = $relaySource.Position
            failure = $failure
        }
    } finally {
        if (-not $server.HasExited) { $server.Kill() }
        if (-not $server.WaitForExit(5000)) { throw 'Private MCP fixture exit could not be observed.' }
        if ($null -ne $inputPump) {
            try { $pumpSettled = $inputPump.Wait(5000) }
            catch [AggregateException] { $pumpSettled = $true }
            if (-not $pumpSettled) { throw 'Private MCP fixture input did not settle after child exit.' }
        }
        if ($null -ne $relaySource) { $relaySource.Dispose() }
        $childCode = $server.ExitCode
        $server.Dispose()
    }
    $observed.exit_observed = $true
    $observed.exit_code = $childCode
    return $observed
}

function Confirm-IdleMcpRelay {
    $name = 'mss-idle-relay-' + [Guid]::NewGuid().ToString('N')
    $pipeMode = [IO.Pipes.PipeOptions]::Asynchronous -bor [IO.Pipes.PipeOptions]::CurrentUserOnly
    $source = [IO.Pipes.NamedPipeServerStream]::new($name, [IO.Pipes.PipeDirection]::In, 1,
        [IO.Pipes.PipeTransmissionMode]::Byte, $pipeMode)
    $writer = [IO.Pipes.NamedPipeClientStream]::new('.', $name, [IO.Pipes.PipeDirection]::Out,
        [IO.Pipes.PipeOptions]::Asynchronous)
    $destination = [IO.MemoryStream]::new()
    try {
        $accept = $source.WaitForConnectionAsync()
        $writer.Connect(1000)
        if (-not $accept.Wait(1000)) { throw 'Idle relay fixture could not bind its private pipe.' }
        $relay = [MssMcpInputRelay]::new($source, $destination, 100)
        [Threading.Thread]::Sleep(250)
        $idle = -not $relay.WriteTimedOut() -and -not $relay.Completion.IsCompleted
        [byte[]]$bytes = @(10, 0, 255, 127)
        $writer.Write($bytes, 0, $bytes.Length)
        $writer.Dispose()
        $finished = $relay.Completion.Wait(2000)
        Check ($idle -and $finished -and -not $relay.WriteTimedOut() -and
            [Convert]::ToHexString($destination.ToArray()) -ceq [Convert]::ToHexString($bytes)) (
            'an idle open private upstream input can later forward bytes and EOF')
    } finally {
        $writer.Dispose()
        $source.Dispose()
        $destination.Dispose()
    }
}

function Confirm-ActiveWriteAtMcpExit {
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Threading;
using System.Threading.Tasks;

public sealed class MssHeldInputWrite : MemoryStream {
    private readonly TaskCompletionSource<bool> started = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly TaskCompletionSource<bool> release = new(TaskCreationOptions.RunContinuationsAsynchronously);
    public Task Started => started.Task;
    public void Release() { release.TrySetResult(true); }
    public override ValueTask WriteAsync(ReadOnlyMemory<byte> bytes, CancellationToken token = default) {
        started.TrySetResult(true);
        return new ValueTask(release.Task);
    }
}
'@
    $relaySource = [IO.MemoryStream]::new([byte[]]@(1, 2, 3), $false)
    $destination = [MssHeldInputWrite]::new()
    $inputRelay = [MssMcpInputRelay]::new($relaySource, $destination, 5000)
    $inputPump = $inputRelay.Completion
    $server = New-InertMcpServer 1 $false $false
    $outputPump = $errorPump = [Threading.Tasks.Task]::CompletedTask
    $mcpEofClock = $null
    $mcpEofTimeoutMilliseconds = 25
    try {
        if (-not $destination.Started.Wait(1000)) { throw 'Fixture write did not start.' }
        $phase = 'wait'
        $failure = $null
        try {
            & $mcpWaitLoop
            $phase = 'output'
            & $mcpOutputCompletion
        } catch { $failure = $_.Exception.Message }
        $script:results.mcp_input_active_at_exit = @{
            wait_polls = $server.Waits.Count
            phase = $phase
            pump_completed = $inputPump.IsCompleted
            failure = $failure
        }
        Check ($phase -ceq 'output' -and $server.Waits.Count -eq 1 -and
            -not $inputPump.IsCompleted -and $failure -like 'MCP input unconfirmed at client exit*OUTCOME_UNKNOWN*') (
            'process exit with an unresolved active input write does not qualify as a clean transfer')
    } finally {
        $destination.Release()
        if (-not $inputPump.Wait(1000)) { throw 'Held write fixture did not settle after release.' }
        $destination.Dispose()
        $relaySource.Dispose()
    }
}

function Save-OwnedExitProof {
    if ($script:live -and -not $script:appExits) { throw 'Fixture has no exit proof.' }
    $script:exitQueries++
}

function Reset-CloseFixture([bool]$Live, [bool]$Exits, [string]$Outcome) {
    $script:live = $Live
    $script:appExits = $Exits
    $script:exitOnConfirm = 0
    $script:helperOutcome = $Outcome
    $script:helperExitConfirmed = $true
    $script:remoteHelperReleaseFailed = $false
    $script:remoteCloseIdentityUnverified = $false
    $script:remoteHelperFilePin = $null
    $script:remoteHelperPending = $false
    $script:readyRemoteDiscovery = Read-OwnedRemoteDiscovery $script:closeFixturePath
    $script:readyRemoteDiscovery.Path = $script:closeFixturePath
    $script:closeHook = $null
    $script:closeTarget = $null
    $script:commands = @()
    $script:exitQueries = 0
    $script:waits = @()
    $script:receipt = @{ close_request = 'NOT_SENT'; cleanup = 'CLEANUP_PENDING' }
}

try {
    $receipt = @{receipt_revision = 0; status = 'READY'; payload = 'a' * 65536}
    Write-Receipt
    $path = Join-Path $sessionDirectory 'session.json'
    $original = [IO.File]::ReadAllText($path)
    $initial = ConvertFrom-Json -InputObject $original -AsHashtable
    Check ($initial.receipt_revision -eq 1 -and $initial.payload -ceq $receipt.payload) 'initial receipt is complete and sequenced'

    # Simulate an interrupted publication. A reader that denies delete sharing
    # holds the published name while the next snapshot is staged.
    $held = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
    try {
        $receipt.status = 'CLOSED'
        $receipt.payload = 'b' * 65536
        $blocked = $false
        try { Write-Receipt } catch {
            $blocked = ($_.Exception.GetBaseException().HResult -band 0xffff) -in @(5, 32, 33)
        }
        Check ($blocked -and $receipt.receipt_revision -eq 1 -and [IO.File]::ReadAllText($path) -ceq $original) 'blocked replacement preserves the previous complete snapshot'
        Check (@([IO.Directory]::EnumerateFiles($sessionDirectory, 'session-*.tmp')).Count -eq 0) 'failed publication releases its temporary file'
    } finally {
        $held.Dispose()
    }

    $started = [Threading.ManualResetEventSlim]::new()
    $reader = [powershell]::Create()
    $pending = $null
    try {
        [void]$reader.AddScript({
            param($FilePath, $Started)
            $oldReads = 0
            $newReads = 0
            $clock = [Diagnostics.Stopwatch]::StartNew()
            while ($clock.ElapsedMilliseconds -lt 4000) {
                $snapshot = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($FilePath)) -AsHashtable
                if ($snapshot.receipt_revision -eq 1 -and $snapshot.status -eq 'READY' -and $snapshot.payload -ceq ('a' * 65536)) {
                    $oldReads++
                    $Started.Set()
                } elseif ($snapshot.receipt_revision -eq 2 -and $snapshot.status -eq 'CLOSED' -and $snapshot.payload -ceq ('b' * 65536)) {
                    $newReads++
                    break
                } else {
                    throw 'Reader observed an incomplete or inconsistent snapshot.'
                }
                [Threading.Thread]::Sleep(5)
            }
            @{ old_reads = $oldReads; new_reads = $newReads }
        }).AddArgument($path).AddArgument($started)
        $pending = $reader.BeginInvoke()
        Check ($started.Wait(4000)) 'concurrent reader saw initial receipt'
        Write-Receipt
        $observation = @($reader.EndInvoke($pending))[0]
        $pending = $null
        Check (-not $reader.HadErrors -and $observation.old_reads -gt 0 -and $observation.new_reads -eq 1) 'concurrent reader saw only complete generations'
        Check ($receipt.receipt_revision -eq 2) 'successful replacement advances revision once'
    } finally {
        if ($null -ne $pending -and -not $pending.IsCompleted) { $reader.Stop() }
        $reader.Dispose()
        $started.Dispose()
    }

    $script:closeFixturePath = Join-Path $sessionDirectory 'owned close fixture.json'
    $closeRecord = '{"pid":321,"app":"example.exe","socket":"tcp:127.0.0.1:1234","token":"' + ('a' * 64) + '"}'
    [IO.File]::WriteAllText($script:closeFixturePath, $closeRecord)
    $app = [pscustomobject]@{Id=321}
    $app | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value {
        param($Milliseconds)
        $script:waits += $Milliseconds
        return $script:appExits
    }

    foreach ($outcome in @('response_lost', 'error', 'malformed', 'ack')) {
        Reset-CloseFixture $true $false $outcome
        $expected = if ($outcome -eq 'ack') { 'ACKNOWLEDGED' } else { 'OUTCOME_UNKNOWN' }
        $failed = $false
        try { Close-OwnedApp } catch { $failed = $_.Exception.Message -match 'exit is unconfirmed' }
        Check ($failed -and $receipt.cleanup -eq 'CLEANUP_PENDING' -and $receipt.close_request -eq $expected -and
            $exitQueries -eq 0 -and ($commands -join ',') -ceq 'gq' -and ($waits -join ',') -ceq '8000') ('one close, bounded observation, no false exit: ' + $outcome)
    }

    foreach ($exitsAfterRefusal in @($false, $true)) {
        Reset-CloseFixture $true $false 'prestart_refused'
        if ($exitsAfterRefusal) { $script:exitOnConfirm = 3 }
        $failure = $null
        try { Close-OwnedApp } catch { $failure = $_.Exception.Message }
        Check ($receipt.close_request -ceq 'NOT_SENT' -and $commands.Count -eq 0 -and
            $waits.Count -eq 0 -and $null -eq $script:remoteHelperFilePin) (
            'pre-start refusal sends no gq and releases discovery, exits=' + $exitsAfterRefusal)
        if ($exitsAfterRefusal) {
            Check ($null -eq $failure -and $receipt.cleanup -ceq 'ALREADY_EXITED' -and $exitQueries -eq 1) (
                'exit observed after pre-start refusal is independent of gq')
        } else {
            Check ($failure -like '*no close was sent*' -and $receipt.cleanup -ceq 'CLEANUP_PENDING' -and
                $exitQueries -eq 0) 'live app after pre-start refusal stays pending'
        }
    }

    Reset-CloseFixture $true $false 'response_lost'
    try { Close-OwnedApp } catch {}
    try { Close-OwnedApp } catch {}
    Check (($commands -join ',') -ceq 'gq' -and ($waits -join ',') -ceq '8000') 'same cleanup cannot redispatch a close'

    Reset-CloseFixture $true $true 'response_lost'
    Close-OwnedApp
    Check ($receipt.cleanup -eq 'GRACEFUL' -and $receipt.close_request -eq 'OUTCOME_UNKNOWN' -and
        $exitQueries -eq 1 -and ($commands -join ',') -ceq 'gq') 'lost reply does not hide independently observed exit'

    foreach ($cause in @('exit', 'release')) {
        Reset-CloseFixture $true $false 'ack'
        if ($cause -eq 'exit') { $script:helperExitConfirmed = $false }
        else { $script:remoteHelperReleaseFailed = $true }
        $refused = $false
        try { Close-OwnedApp } catch { $refused = $_.Exception.Message -like '*no close was sent*' }
        Check ($refused -and $receipt.close_request -eq 'NOT_SENT' -and $commands.Count -eq 0 -and
            $waits.Count -eq 0 -and $exitQueries -eq 0) ('pending helper refuses close before dispatch: ' + $cause)
    }

    Reset-CloseFixture $false $true 'ack'
    Close-OwnedApp
    Check ($receipt.cleanup -eq 'ALREADY_EXITED' -and $receipt.close_request -eq 'NOT_SENT' -and
        $exitQueries -eq 1 -and $commands.Count -eq 0) 'already exited guest is observed without dispatch'
    $script:discoveryProbes = 0
    $script:statusResponse = @{ExitCode=1; Output=''}
    $script:statusHook = $null
    $script:readinessClock = [pscustomobject]@{ElapsedMilliseconds = 0}
    $readinessBudgetMilliseconds = 30000
    $launchMode = 'hidden'
    $script:visibilityProbes = 0
    $script:visibilityBudget = $null
    $script:visibilityHook = $null
    $script:visibleWindow = $false
    $script:live = $true
    $ready = $false
    $appExecutable = Join-Path $sessionDirectory 'пример.exe'
    $discoveryPath = Join-Path $sessionDirectory 'makepad-remote-321.json'
    $validDiscovery = @{pid=321; app='пример.exe'; socket='tcp:127.0.0.1:1234'; token=('a' * 64)} |
        ConvertTo-Json -Compress
    $utf8 = [Text.Encoding]::UTF8
    $exact = $validDiscovery + (' ' * (256KB - $utf8.GetByteCount($validDiscovery)))
    [IO.File]::WriteAllBytes($discoveryPath, $utf8.GetBytes($exact))
    & $readinessBranch
    Check ($script:discoveryProbes -eq 1) 'exact discovery byte limit reaches the status gate'

    # Substitute only the Win32 open. The path to verify still comes from the production argument.
    $alternateDiscovery = Join-Path $sessionDirectory 'копия discovery.json'
    [IO.File]::WriteAllBytes($alternateDiscovery, [IO.File]::ReadAllBytes($discoveryPath))
    $readDefinition = $ast.Find({
        param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
            $node.Name -ceq 'Read-OwnedRemoteDiscovery'
    }, $true)
    $openAssignment = $readDefinition.Body.Find({
        param($node)
        $node -is [Management.Automation.Language.AssignmentStatementAst] -and
            $node.Left.Extent.Text -ceq '$file' -and $node.Right.Extent.Text -like '*::OpenDiscoveryFile(*'
    }, $true)
    if ($null -eq $openAssignment) { throw 'Missing production discovery open.' }
    $origin = $readDefinition.Extent.StartOffset
    $start = $openAssignment.Right.Extent.StartOffset - $origin
    $end = $openAssignment.Right.Extent.EndOffset - $origin
    $definition = $readDefinition.Extent.Text
    $wrongOpenedDiscovery = [scriptblock]::Create($definition.Substring(0, $start) +
        '[MssOwnedProcess]::OpenDiscoveryFile($alternateDiscovery, $HoldFile.IsPresent)' +
        $definition.Substring($end))
    & {
        . $wrongOpenedDiscovery
        foreach ($holdFile in @($false, $true)) {
            $opened = $null
            $failure = $null
            try { $opened = Read-OwnedRemoteDiscovery $discoveryPath -HoldFile:$holdFile }
            catch { $failure = $_.Exception.Message }
            finally {
                if ($null -ne $opened -and $opened.ContainsKey('File')) { $opened.File.Dispose() }
            }
            Check ($failure -ceq 'Owned Remote discovery could not be read.') (
                'different opened discovery path is refused, HoldFile=' + $holdFile)
            $released = [IO.File]::Open($alternateDiscovery, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite,
                [IO.FileShare]::None)
            $released.Dispose()
        }
        $before = $script:discoveryProbes
        $failure = $null
        try { & $readinessBranch } catch { $failure = $_.Exception.Message }
        Check ($failure -ceq 'Owned Remote discovery could not be read.' -and $script:discoveryProbes -eq $before) (
            'wrong opened discovery path sends no status request')
    }

    foreach ($encoding in @([Text.UTF8Encoding]::new($true), [Text.Encoding]::Unicode, [Text.UTF32Encoding]::new($true, $true))) {
        [byte[]]$encoded = $encoding.GetPreamble() + $encoding.GetBytes($validDiscovery)
        [IO.File]::WriteAllBytes($discoveryPath, $encoded)
        $before = $script:discoveryProbes
        & $readinessBranch
        Check ($script:discoveryProbes -eq $before + 1) ('discovery preserves BOM decoding: ' + $encoding.WebName)
    }

    foreach ($inputText in @(($exact + ' '), $validDiscovery.Substring(0, $validDiscovery.Length - 1))) {
        [IO.File]::WriteAllBytes($discoveryPath, $utf8.GetBytes($inputText))
        $before = $script:discoveryProbes
        $failure = $null
        try { & $readinessBranch } catch { $failure = $_.Exception.Message }
        Check ($failure -ceq 'Owned Remote discovery could not be read.' -and $script:discoveryProbes -eq $before) (
            'discovery read refuses before status without exposing parser or token details: ' + $inputText.Length)
    }

    $invalidDiscovery = [ordered]@{
        'fractional pid' = ($validDiscovery -replace '"pid":321', '"pid":321.0')
        'string pid' = ($validDiscovery -replace '"pid":321', '"pid":"321"')
        'one-object array' = ('[' + $validDiscovery + ']')
        'token array' = ($validDiscovery -replace '("token":)("[a-f0-9]+")', '$1[$2]')
    }
    foreach ($case in $invalidDiscovery.GetEnumerator()) {
        [IO.File]::WriteAllBytes($discoveryPath, $utf8.GetBytes($case.Value))
        $before = $script:discoveryProbes
        $failure = $null
        try { do { . $readinessBranch } while ($false) } catch { $failure = $_.Exception.Message }
        Check ($failure -ceq 'Discovery did not match the owned app.' -and $script:discoveryProbes -eq $before) (
            'discovery refuses before status: ' + $case.Key)
    }

    [IO.File]::WriteAllBytes($discoveryPath, $utf8.GetBytes($validDiscovery))
    $validStatus = '{"pid":321,"app":"ПРИМЕР.EXE","w":[{"i":0}]}'
    $invalidStatus = [ordered]@{
        'fractional pid' = $validStatus.Replace('"pid":321', '"pid":321.0')
        'wrong image' = $validStatus.Replace('ПРИМЕР.EXE', 'neighbor.exe')
        'no windows' = $validStatus.Replace('[{"i":0}]', '[]')
        'missing window array' = '{"pid":321,"app":"ПРИМЕР.EXE"}'
        'non-array window' = $validStatus.Replace('[{"i":0}]', '{"i":0}')
        'fractional window' = $validStatus.Replace('"i":0', '"i":0.0')
        'duplicate window' = $validStatus.Replace('[{"i":0}]', '[{"i":0},{"i":0}]')
        'window without ID' = $validStatus.Replace('[{"i":0}]', '[{}]')
    }
    foreach ($case in $invalidStatus.GetEnumerator()) {
        $script:statusResponse = @{ExitCode=0; Output=$case.Value}
        $before = $script:discoveryProbes
        $ready = $false
        do { . $readinessBranch } while ($false)
        Check (-not $ready -and $script:discoveryProbes -eq $before + 1) ('status is not ready: ' + $case.Key)
    }
    $script:statusResponse = @{ExitCode=0; Output=$validStatus}
    $ready = $false
    # Preserve the production branch's loop exit without leaving this test script.
    do { . $readinessBranch } while ($false)
    Check ($ready -and $script:readyRemoteDiscovery.Sha256 -ceq (Get-FileHash -LiteralPath $discoveryPath -Algorithm SHA256).Hash) (
        'exact PID, image name and window index qualify readiness with the admitted discovery digest')

    $productionDiscovery = $(Get-Command Read-OwnedRemoteDiscovery).ScriptBlock
    $readinessEvidence = [ordered]@{}
    foreach ($case in @('timely', 'late-status', 'late-discovery')) {
        $ready = $false
        $deadline = [DateTime]::UtcNow.AddSeconds(2)
        $script:readinessClock.ElapsedMilliseconds = 29875
        $script:readyRemoteDiscovery = $null
        $script:statusReplyBudget = $null
        $script:statusHook = if ($case -ceq 'late-status') {
            { $script:readinessClock.ElapsedMilliseconds = 30000 }
        } else { $null }
        $before = $script:discoveryProbes
        $readinessEvidence[$case] = & {
            if ($case -ceq 'late-discovery') {
                function Read-OwnedRemoteDiscovery([string]$Path) {
                    $snapshot = & $productionDiscovery $Path
                    $script:readinessClock.ElapsedMilliseconds = 30000
                    return $snapshot
                }
            }
            $failure = $null
            try { . $readinessAdmission } catch { $failure = $_.Exception.Message }
            @{
                ready=$ready; failure=$failure; probes=$script:discoveryProbes - $before
                helper_budget_ms=$script:statusReplyBudget
                discovery_sha256=if ($null -ne $script:readyRemoteDiscovery) { $script:readyRemoteDiscovery.Sha256 }
            }
        }
    }
    $script:readinessClock.ElapsedMilliseconds = 0
    $script:statusHook = $null
    $results.readiness_deadline = $readinessEvidence
    $expectedDiscovery = (Get-FileHash -LiteralPath $discoveryPath -Algorithm SHA256).Hash
    $late = $readinessEvidence['late-status']
    Check (-not $late.ready -and $late.failure -like 'BLOCKED:*readiness was not established*' -and
        $late.probes -eq 1 -and $late.helper_budget_ms -eq 125 -and $late.discovery_sha256 -ceq $expectedDiscovery) (
        'late valid status retains an exact cleanup witness and refuses READY')
    $late = $readinessEvidence['late-discovery']
    Check (-not $late.ready -and $late.failure -like 'BLOCKED:*readiness was not established*' -and
        $late.probes -eq 0 -and $null -eq $late.discovery_sha256) (
        'expiry during discovery refuses the status helper and READY')
    $timely = $readinessEvidence['timely']
    Check ($timely.ready -and $null -eq $timely.failure -and $timely.probes -eq 1 -and
        $timely.helper_budget_ms -eq 125 -and $timely.discovery_sha256 -ceq $expectedDiscovery) (
        'valid status within the remaining readiness budget still qualifies')

    Check ((Get-LaunchMode @{}) -ceq 'hidden' -and
        (Get-LaunchMode @{launch_mode='hidden'}) -ceq 'hidden' -and
        (Get-LaunchMode @{launch_mode='visible'}) -ceq 'visible') 'launch mode defaults to exact hidden or admits explicit visible'
    $invalidModes = [ordered]@{nullValue=$null; list=@('visible'); wrongCase='Visible'; boolean=$true; empty=''}
    foreach ($case in $invalidModes.GetEnumerator()) {
        $failure = $null
        try { $null = Get-LaunchMode @{launch_mode=$case.Value} } catch { $failure = $_.Exception.Message }
        Check ($failure -ceq 'Invalid native launch mode.') ('launch mode rejects ' + $case.Key)
    }
    $script:workingDirectory = $sessionDirectory
    $script:remoteDirectory = $sessionDirectory
    $hidden = New-AppChildInfo $appExecutable @('--remote') 'hidden'
    $visible = New-AppChildInfo $appExecutable @('--remote') 'visible'
    $helper = New-ChildInfo $appExecutable @('status') $true
    Check ($hidden.Environment['MAKEPAD_HIDE_WINDOWS'] -ceq '1' -and
        -not $visible.Environment.ContainsKey('MAKEPAD_HIDE_WINDOWS') -and
        $helper.Environment['MAKEPAD_HIDE_WINDOWS'] -ceq '1' -and
        $hidden.RedirectStandardInput -and $visible.RedirectStandardInput -and
        $hidden.CreateNoWindow -and $visible.CreateNoWindow) 'visible omits the guest hide flag and preserves helper and console policy'

    $visibilityEvidence = [ordered]@{}
    foreach ($case in @('hidden', 'visible-ready', 'visible-unconfirmed', 'visible-late', 'visible-app-exit')) {
        $script:readinessClock.ElapsedMilliseconds = 29875
        $script:readyRemoteDiscovery = $null
        $script:visibilityBudget = $null
        $script:visibilityProbes = 0
        $script:visibleWindow = $case -cne 'visible-unconfirmed'
        $script:live = $true
        $script:visibilityHook = switch -CaseSensitive ($case) {
            'visible-unconfirmed' { { $script:readinessClock.ElapsedMilliseconds = 30000 } }
            'visible-late' { { $script:readinessClock.ElapsedMilliseconds = 30000 } }
            'visible-app-exit' { { $script:live = $false } }
            default { $null }
        }
        $launchMode = if ($case -ceq 'hidden') { 'hidden' } else { 'visible' }
        $visibilityEvidence[$case] = & {
            $ready = $false
            $receipt = @{status='STARTING'; startup_qualified=$false; launch_mode=$launchMode}
            $failure = $null
            try { . $readinessAdmission } catch { $failure = $_.Exception.Message }
            @{
                status=$receipt.status; qualified=$receipt.startup_qualified
                window_visibility=$receipt['window_visibility']; failure=$failure
                probes=$script:visibilityProbes; budget_ms=$script:visibilityBudget
                discovery_sha256=if ($null -ne $script:readyRemoteDiscovery) { $script:readyRemoteDiscovery.Sha256 }
            }
        }
    }
    $launchMode = 'hidden'
    $script:readinessClock.ElapsedMilliseconds = 0
    $script:visibilityHook = $null
    $script:live = $true
    $results.window_visibility = $visibilityEvidence
    $hidden = $visibilityEvidence['hidden']
    Check ($hidden.status -ceq 'READY' -and $hidden.qualified -and $null -eq $hidden.failure -and
        $hidden.probes -eq 0 -and $null -eq $hidden.window_visibility) 'hidden readiness does not query Windows visibility'
    $visible = $visibilityEvidence['visible-ready']
    Check ($visible.status -ceq 'READY' -and $visible.qualified -and $null -eq $visible.failure -and
        $visible.probes -eq 1 -and $visible.budget_ms -eq 125 -and
        $visible.window_visibility -ceq 'VISIBLE_AT_READY' -and $visible.discovery_sha256 -ceq $expectedDiscovery) (
        'visible readiness records the owned window observation inside the remaining budget')
    foreach ($case in @('visible-unconfirmed', 'visible-late', 'visible-app-exit')) {
        $observed = $visibilityEvidence[$case]
        $expectedFailure = if ($case -ceq 'visible-app-exit') { 'Owned app exited before readiness.' }
                           else { 'BLOCKED:*readiness was not established*' }
        Check ($observed.status -ceq 'STARTING' -and -not $observed.qualified -and $observed.probes -eq 1 -and
            $observed.budget_ms -eq 125 -and $null -eq $observed.window_visibility -and
            $observed.failure -clike $expectedFailure -and $observed.discovery_sha256 -ceq $expectedDiscovery) (
            'visible refuses startup but retains the cleanup witness: ' + $case)
    }

    $replacement = $discoveryPath + '.replacement'
    $discoveryDuringStatus = [ordered]@{
        'replacement with identical bytes' = { [IO.File]::Move($replacement, $discoveryPath, $true) }
        'same-size rewrite' = {
            [IO.File]::WriteAllBytes($discoveryPath, $utf8.GetBytes($validDiscovery.Replace(':1234', ':4321')))
            [IO.File]::SetLastWriteTimeUtc($discoveryPath, $originalWriteTime)
        }
        'removal' = { [IO.File]::Delete($discoveryPath) }
        'app exit' = { $script:live = $false }
    }
    $observations = @()
    foreach ($case in $discoveryDuringStatus.GetEnumerator()) {
        [IO.File]::WriteAllBytes($discoveryPath, $utf8.GetBytes($validDiscovery))
        [IO.File]::WriteAllBytes($replacement, $utf8.GetBytes($validDiscovery))
        $originalWriteTime = [IO.File]::GetLastWriteTimeUtc($discoveryPath)
        Reset-CloseFixture $true $false 'ack'
        $script:statusHook = $case.Value
        $before = $script:discoveryProbes
        $ready = $false
        $failure = $null
        try { do { . $readinessBranch } while ($false) } catch { $failure = $_.Exception.Message }
        $removed = -not (Test-Path -LiteralPath $discoveryPath)
        if ($case.Key -eq 'same-size rewrite') {
            [IO.File]::WriteAllBytes($discoveryPath, $utf8.GetBytes($validDiscovery))
            [IO.File]::SetLastWriteTimeUtc($discoveryPath, $originalWriteTime)
        }
        $closeFailure = $null
        try { Close-OwnedApp } catch { $closeFailure = $_.Exception.Message }
        $observations += @{ case = $case.Key; ready = $ready; failure = $failure
                            status_calls = $script:discoveryProbes - $before; removed = $removed
                            close_failure = $closeFailure; close_calls = $script:commands.Count
                            close_request = $receipt.close_request; cleanup = $receipt.cleanup
                            exit_proofs = $script:exitQueries }
    }
    $script:statusHook = $null
    $script:live = $true
    $results.discovery_during_status = $observations
    foreach ($observation in $observations) {
        $expected = if ($observation.case -eq 'app exit') {
            'Owned app exited before readiness.'
        } elseif ($observation.case -eq 'removal') {
            'Owned Remote discovery could not be read.'
        } else {
            'Owned Remote discovery changed during status.'
        }
        Check (-not $observation.ready -and $observation.status_calls -eq 1 -and
            $observation.failure -ceq $expected -and
            ($observation.case -ne 'removal' -or $observation.removed)) (
            'readiness refuses ' + $observation.case + ' during status')
        if ($observation.case -eq 'app exit') {
            Check ($null -eq $observation.close_failure -and $observation.close_calls -eq 0 -and
                $observation.close_request -eq 'NOT_SENT' -and $observation.cleanup -eq 'ALREADY_EXITED' -and
                $observation.exit_proofs -eq 1) 'retained exit after status is recorded without a close'
        } else {
            Check ($observation.close_failure -like '*no close was sent*' -and $observation.close_calls -eq 0 -and
                $observation.close_request -eq 'NOT_SENT' -and $observation.cleanup -eq 'CLEANUP_PENDING' -and
                $observation.exit_proofs -eq 0) ('cleanup refuses to close after discovery drift: ' + $observation.case)
        }
    }

    $postReady = @()
    foreach ($variant in @('stable', 'replacement', 'rewrite', 'removed', 'never ready', 'exit while probing')) {
        [IO.File]::WriteAllText($script:closeFixturePath, $closeRecord)
        Reset-CloseFixture $true $true 'ack'
        $script:lockObservation = @{}
        $script:closeHook = {
            $path = $script:closeFixturePath
            $script:lockObservation.read = [IO.File]::ReadAllText($path).Length -gt 0
            try {
                $writer = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
                $writer.Dispose()
                $script:lockObservation.write = $true
            } catch { $script:lockObservation.write = $false }
            try {
                [IO.File]::Move($path, ($path + '.moved'))
                $script:lockObservation.rename = $true
                [IO.File]::Move(($path + '.moved'), $path)
            } catch { $script:lockObservation.rename = $false }
        }
        switch ($variant) {
            'replacement' {
                $new = $script:closeFixturePath + '.new'
                [IO.File]::WriteAllText($new, $closeRecord)
                [IO.File]::Move($new, $script:closeFixturePath, $true)
            }
            'rewrite' { [IO.File]::WriteAllText($script:closeFixturePath, $closeRecord.Replace(':1234', ':4321')) }
            'removed' { [IO.File]::Delete($script:closeFixturePath) }
            'never ready' { $script:readyRemoteDiscovery = $null }
            'exit while probing' {
                [IO.File]::Delete($script:closeFixturePath)
                $script:exitOnConfirm = 2
            }
        }
        $closeFailure = $null
        try { Close-OwnedApp } catch { $closeFailure = $_.Exception.Message }
        $postReady += @{ case=$variant; failure=$closeFailure; calls=$script:commands.Count
                         request=$receipt.close_request; cleanup=$receipt.cleanup
                         exit_proofs=$script:exitQueries
                         target_matched=$script:closeTarget -ceq $script:closeFixturePath
                         lock=$script:lockObservation }
        [IO.File]::WriteAllText($script:closeFixturePath, $closeRecord)
    }
    $results.close_after_ready = $postReady
    foreach ($observation in $postReady) {
        if ($observation.case -eq 'stable') {
            Check ($null -eq $observation.failure -and $observation.calls -eq 1 -and
                $observation.request -eq 'ACKNOWLEDGED' -and $observation.cleanup -eq 'GRACEFUL' -and
                $observation.target_matched -and $observation.lock['read'] -eq $true -and
                $observation.lock['write'] -eq $false -and $observation.lock['rename'] -eq $false) (
                'close holds the same file and sends only its explicit path')
        } elseif ($observation.case -eq 'exit while probing') {
            Check ($null -eq $observation.failure -and $observation.calls -eq 0 -and
                $observation.request -eq 'NOT_SENT' -and $observation.cleanup -eq 'ALREADY_EXITED' -and
                $observation.exit_proofs -eq 1) 'discovery loss during proven guest exit records the exit without dispatch'
        } else {
            Check ($observation.failure -like '*no close was sent*' -and $observation.calls -eq 0 -and
                $observation.request -eq 'NOT_SENT' -and $observation.cleanup -eq 'CLEANUP_PENDING') (
                'close refuses discovery that differs from READY: ' + $observation.case)
        }
    }

    $script:live = $true
    $quiet = [Threading.Tasks.TaskCompletionSource[bool]]::new()
    $outputPump = $errorPump = $quiet.Task
    $mcpEofTimeoutMilliseconds = 25
    $inputRelay = [pscustomobject]@{}
    $inputRelay | Add-Member -MemberType ScriptMethod -Name WriteTimedOut -Value { $false }
    $inputRelay | Add-Member -MemberType ScriptMethod -Name StopForwarding -Value {}

    $server = New-InertMcpServer 0 $true $true
    $inputPump = $server.InputTask
    $mcpEofClock = $null
    $failure = $null
    try { & $mcpWaitLoop } catch { $failure = $_.Exception.Message }
    $results.mcp_eof = @{wait_ms = $server.Waits.ToArray(); stdin_closes = $server.StandardInput.Closes;
                        observed_error = $failure}
    Check ($failure -like '*did not exit after stdin EOF*OUTCOME_UNKNOWN*') 'quiet live MCP reaches EOF timeout'
    Check ($server.StandardInput.Closes -eq 1 -and $server.Waits[0] -eq 100 -and
        $server.Waits[-1] -eq 0 -and @($server.Waits | Select-Object -Skip 1 |
            Where-Object { $_ -lt 0 -or $_ -gt $mcpEofTimeoutMilliseconds }).Count -eq 0) (
        'after one EOF the remaining wait is clamped and ends with an exit probe')

    $server = New-InertMcpServer 2 $true $false
    $inputPump = $server.InputTask
    $mcpEofClock = $null
    $waitOutput = @(& $mcpWaitLoop)
    Check ($server.StandardInput.Closes -eq 1 -and $server.Waits.Count -eq 2 -and
        $server.Waits[1] -le $mcpEofTimeoutMilliseconds) 'natural client exit follows one stdin close'
    Check ($waitOutput.Count -eq 0) 'stdin pump completion emits nothing into the raw MCP stream'

    $server = New-InertMcpServer 4 $false $false
    $inputPump = $server.InputTask
    $mcpEofClock = $null
    & $mcpWaitLoop
    Check ($server.StandardInput.Closes -eq 0 -and ($server.Waits -join ',') -ceq '100,100,100,100') (
        'pending stdin keeps the normal unbounded runtime polling cadence')

    $server = New-InertMcpServer 0 $true $false
    $inputPump = $server.InputTask
    $mcpEofClock = $null
    $outputPump = [Threading.Tasks.Task]::FromException([IO.IOException]::new('Fixture output fault'))
    $failure = $null
    try { & $mcpWaitLoop } catch { $failure = $_.Exception.Message }
    Check ($failure -like 'MCP output transport lost*OUTCOME_UNKNOWN*' -and $server.StandardInput.Closes -eq 0) (
        'output failure keeps the previous unknown classification')

    $server = New-InertMcpServer 1 $true $false
    $inputPump = [Threading.Tasks.Task]::FromException([IO.IOException]::new('Fixture input fault'))
    $outputPump = $quiet.Task
    $mcpEofClock = $null
    $failure = $null
    try { & $mcpWaitLoop } catch { $failure = $_.Exception.Message }
    Check ($failure -like 'MCP input transport lost*OUTCOME_UNKNOWN*' -and $server.StandardInput.Closes -eq 0) (
        'observed input fault remains unknown at natural client exit')

    Confirm-IdleMcpRelay
    $results.mcp_input_stalled = Invoke-PrivateMcpRelay 'stalled'
    $results.mcp_input_reading = Invoke-PrivateMcpRelay 'reading'
    $results.mcp_input_late = Invoke-PrivateMcpRelay 'late'
    $stalled = $results.mcp_input_stalled
    Check ($stalled.child_live_at_return -and $stalled.exit_observed -and
        $stalled.failure -like 'MCP input write timed out*OUTCOME_UNKNOWN*no replay*' -and
        $stalled.input_read_bytes -gt 0 -and $stalled.elapsed_ms -lt 3000) (
        'a full owned MCP stdin pipe reaches the input write deadline before the child exits')
    $reading = $results.mcp_input_reading
    Check ($null -eq $reading.failure -and -not $reading.child_live_at_return -and
        $reading.exit_observed -and $reading.exit_code -eq 0 -and $reading.pump_completed_at_return -and
        $reading.input_read_bytes -eq 512KB -and $reading.child_sha256 -ceq $reading.expected_sha256) (
        'a delayed MCP reader receives the original bytes before one EOF')

    $late = $results.mcp_input_late
    Check ($late.failure -like 'MCP input write timed out*OUTCOME_UNKNOWN*no replay*' -and
        -not $late.child_live_at_return -and $late.exit_observed -and $late.exit_code -eq 0 -and
        $late.pump_completed_at_return -and $late.input_read_bytes -eq 64KB -and
        $late.child_sha256 -ceq $late.expected_sha256) (
        'late delivery of the first chunk remains unknown and no further chunk is read')

    Confirm-ActiveWriteAtMcpExit

    $profileFixture = Join-Path $sessionDirectory 'profile-read'
    $profileDirectory = Join-Path $profileFixture 'admitted'
    $alternateDirectory = Join-Path $profileFixture 'alternate'
    $retainedDirectory = Join-Path $profileFixture 'retained'
    [void][IO.Directory]::CreateDirectory($profileDirectory)
    [void][IO.Directory]::CreateDirectory($alternateDirectory)
    $profilePath = Join-Path $profileDirectory 'profile.json'
    $alternateProfile = Join-Path $alternateDirectory 'profile.json'
    $profileData = [Text.Encoding]::UTF8.GetBytes('{"id":"profile-fixture"}')
    $profileDigest = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($profileData))
    [IO.File]::WriteAllBytes($profilePath, $profileData)
    [IO.File]::WriteAllBytes($alternateProfile, $profileData)
    $admittedProfile = Resolve-LocalPath $profilePath $false
    $ordinary = Read-BoundedLocalBytes $admittedProfile 2MB
    Check ($ordinary -is [byte[]] -and [Convert]::ToHexString($ordinary) -ceq [Convert]::ToHexString($profileData)) (
        'bounded profile read preserves the exact admitted bytes')

    $boundaryProfile = Join-Path $profileFixture 'bounded-profile.json'
    [IO.File]::WriteAllBytes($boundaryProfile, [byte[]]::new(2MB))
    $boundaryProfile = Resolve-LocalPath $boundaryProfile $false
    $atLimit = Read-BoundedLocalBytes $boundaryProfile 2MB
    Check ($atLimit -is [byte[]] -and $atLimit.Length -eq 2MB) 'bounded profile read accepts exactly 2 MiB'
    [IO.File]::WriteAllBytes($boundaryProfile, [byte[]]::new(2MB + 1))
    $limitError = $null
    try { [void](Read-BoundedLocalBytes $boundaryProfile 2MB) }
    catch { $limitError = $_.Exception.GetBaseException().Message }
    Check ($limitError -ceq 'Input exceeds the MSS byte budget.') 'bounded profile read rejects a byte above 2 MiB'

    # Retarget the admitted path after its preflight using only this fixture's directories.
    $profileFixture = Resolve-LocalPath $profileFixture $true
    $profileDirectory = Resolve-LocalPath $profileDirectory $true
    $alternateDirectory = Resolve-LocalPath $alternateDirectory $true
    $retainedDirectory = Join-Path $profileFixture 'retained'
    Check ([IO.Directory]::GetParent($profileDirectory).FullName -ceq $profileFixture -and
        [IO.Directory]::GetParent($alternateDirectory).FullName -ceq $profileFixture) 'profile substitution stays in its fixture'
    [IO.Directory]::Move($profileDirectory, $retainedDirectory)
    $openedError = $reroutedDigest = $null
    $junction = New-Item -ItemType Junction -Path $profileDirectory -Target $alternateDirectory
    try {
        $rerouted = Read-BoundedLocalBytes $admittedProfile 2MB
        $reroutedDigest = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($rerouted))
    } catch {
        $openedError = $_.Exception.GetBaseException().Message
    } finally {
        # Remove just the fixture's junction. Both ordinary roots remain available.
        [IO.Directory]::Delete($junction.FullName)
    }
    $results.opened_profile_path = [ordered]@{
        admitted_hash = $profileDigest; rerouted_hash = $reroutedDigest; opened_error = $openedError
        exact_limit_bytes = $atLimit.Length; one_byte_over_error = $limitError
        retained_hash = (Get-FileHash -LiteralPath (Join-Path $retainedDirectory 'profile.json') -Algorithm SHA256).Hash
        alternate_hash = (Get-FileHash -LiteralPath $alternateProfile -Algorithm SHA256).Hash
    }
    Check ($openedError -ceq 'Opened file path does not match the admitted path.' -and $null -eq $reroutedDigest) (
        'bounded profile read rejects equal bytes through a changed opened path')
    Check ($results.opened_profile_path.retained_hash -ceq $profileDigest -and
        $results.opened_profile_path.alternate_hash -ceq $profileDigest) 'profile path refusal preserves both fixture files'

    $results.status = 'PASS'
} catch {
    $results.error = $_.Exception.Message
} finally {
    [IO.File]::WriteAllText((Join-Path $sessionDirectory 'results.json'),
        ($results | ConvertTo-Json -Depth 8) + [Environment]::NewLine)
}
@{ status = $results.status; evidence = $sessionDirectory; checks = $results.checks.Count } | ConvertTo-Json -Compress
if ($results.status -ne 'PASS') { exit 1 }
