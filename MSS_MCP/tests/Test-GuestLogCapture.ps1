#requires -Version 7.4
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Launcher,
    [Parameter(Mandatory)][string]$EvidenceRoot,
    [switch]$DiagnosticPipeProbe
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$run = Join-Path $EvidenceRoot ('guest-log-capture-' + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($run)
$results = [ordered]@{
    status = 'FAIL'
    launcher_sha256 = (Get-FileHash -LiteralPath $Launcher -Algorithm SHA256).Hash
    checks = @()
}

function Check([bool]$Condition, [string]$Name) {
    if (-not $Condition) { throw ('Check failed: ' + $Name) }
    $script:results.checks += $Name
}

try {
    $tokens = $null
    $parseErrors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile($Launcher, [ref]$tokens, [ref]$parseErrors)
    Check ($parseErrors.Count -eq 0) 'launcher parses'
    foreach ($name in @('Write-LauncherDiagnostic', 'Initialize-OwnedProcessInterop', 'Initialize-GuestLogCapture', 'Start-GuestLogCapture', 'Complete-GuestLogCapture', 'Get-LauncherFinalOutcome')) {
        $definition = $ast.Find({
            param($node)
            $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
        }, $true)
        if ($null -eq $definition) { throw ('Missing production helper: ' + $name) }
        . ([scriptblock]::Create($definition.Extent.Text))
    }
    Initialize-OwnedProcessInterop
    Initialize-GuestLogCapture
    $limit = 65550
    $pattern = [byte[]]::new(200000)
    for ($i = 0; $i -lt $pattern.Length; $i++) { $pattern[$i] = [byte]($i % 251) }
    $prefix = [Convert]::ToBase64String($pattern, 0, $limit)
    $stdout = Join-Path $run 'app-stdout.log'
    $stderr = Join-Path $run 'app-stderr.log'

    $large = [IO.MemoryStream]::new($pattern, $false)
    $exact = [IO.MemoryStream]::new($pattern, 0, $limit, $false)
    try {
        $captures = @{
            stdout = Start-GuestLogCapture $large $stdout $limit
            stderr = Start-GuestLogCapture $exact $stderr $limit
        }
        $observed = Complete-GuestLogCapture $captures
        Check ($observed.status -eq 'TRUNCATED_BY_LIMIT') 'stdout exceeds cap while stderr exactly reaches its independent cap'
        Check ($observed.streams.stdout.drained -and $observed.streams.stdout.observed_bytes -eq $pattern.Length -and
            $large.Position -eq $pattern.Length) 'stdout drains across several chunks to EOF after reaching cap'
        Check ($observed.streams.stdout.written_bytes -eq $limit -and $observed.streams.stdout.discarded_by_limit_bytes -eq ($pattern.Length - $limit) -and
            $observed.streams.stdout.unconfirmed_bytes -eq 0) 'stdout records exact kept and discarded byte counts'
        Check ($observed.streams.stderr.drained -and $observed.streams.stderr.observed_bytes -eq $limit -and
            $observed.streams.stderr.written_bytes -eq $limit -and $observed.streams.stderr.discarded_by_limit_bytes -eq 0) 'exact cap has no truncation'
        $samePrefix = ([Convert]::ToBase64String([IO.File]::ReadAllBytes($stdout)) -ceq $prefix) -and
            ([Convert]::ToBase64String([IO.File]::ReadAllBytes($stderr)) -ceq $prefix)
        Check $samePrefix 'byte prefix is exact in both files'
        $existing = $false
        try { Start-GuestLogCapture $large $stdout $limit } catch {
            $existing = $_.Exception.GetBaseException() -is [IO.IOException]
        }
        Check ($existing -and [Convert]::ToBase64String([IO.File]::ReadAllBytes($stdout)) -ceq $prefix) 'a prior file cannot be replaced or clipped'
    } finally {
        $large.Dispose()
        $exact.Dispose()
    }

    # The real kernel pipe is deliberately smaller than the payload. The writer
    # cannot finish unless the reader keeps draining beyond the file limit.
    $pipeName = 'mss-guest-log-fixture-' + [Guid]::NewGuid().ToString('N')
    $pipeOptions = [IO.Pipes.PipeOptions]::Asynchronous -bor [IO.Pipes.PipeOptions]::CurrentUserOnly
    $reader = [IO.Pipes.NamedPipeServerStream]::new($pipeName, [IO.Pipes.PipeDirection]::In, 1,
        [IO.Pipes.PipeTransmissionMode]::Byte, $pipeOptions, 4096, 4096)
    $writer = [IO.Pipes.NamedPipeClientStream]::new('.', $pipeName, [IO.Pipes.PipeDirection]::Out, $pipeOptions)
    $pipeLog = Join-Path $run 'pipe-stdout.log'
    try {
        $connect = $reader.WaitForConnectionAsync()
        $writer.Connect(3000)
        Check ($connect.Wait(3000)) 'Windows fixture pipe connects'
        $capture = Start-GuestLogCapture $reader $pipeLog $limit
        $write = $writer.WriteAsync($pattern, 0, $pattern.Length)
        Check ($write.Wait(3000)) 'Windows pipe producer completes after the reader reaches its log limit'
        $writer.Dispose()
        $read = (Complete-GuestLogCapture @{ stdout = $capture }).streams.stdout
        Check ($read.drained -and $read.observed_bytes -eq $pattern.Length -and
            $read.discarded_by_limit_bytes -eq ($pattern.Length - $limit) -and
            [Convert]::ToBase64String([IO.File]::ReadAllBytes($pipeLog)) -ceq $prefix) 'Windows pipe reaches EOF and keeps the expected bounded prefix'
    } finally {
        $writer.Dispose()
        $reader.Dispose()
    }

    $small = [IO.MemoryStream]::new([byte[]](0, 90, 255), $false)
    $empty = [IO.MemoryStream]::new()
    try {
        $captures = @{
            stdout = Start-GuestLogCapture $small (Join-Path $run 'small-stdout.log') 8
            stderr = Start-GuestLogCapture $empty (Join-Path $run 'empty-stderr.log') 8
        }
        $observed = Complete-GuestLogCapture $captures
        Check ($observed.status -eq 'COMPLETE' -and $observed.streams.stdout.written_bytes -eq 3 -and
            $observed.streams.stderr.drained -and $observed.streams.stderr.observed_bytes -eq 0) 'small and empty streams complete'
    } finally {
        $small.Dispose()
        $empty.Dispose()
    }

    $large = [IO.MemoryStream]::new($pattern, $false)
    $unwritable = [IO.MemoryStream]::new([byte[]]::new(8), $false)
    try {
        $capture = @{ stream = $unwritable; task = [MssGuestLog]::Start($large, $unwritable, 8); limit_bytes = 8 }
        $observed = Complete-GuestLogCapture @{ stdout = $capture }
        $failedWrite = $observed.streams.stdout
        Check ($observed.status -eq 'INCOMPLETE' -and $failedWrite.drained -and $large.Position -eq $pattern.Length -and
            $failedWrite.error -eq 'LOG_WRITE_FAILED') 'injected output I/O failure drains source and remains incomplete'
        Check ($failedWrite.observed_bytes -eq $pattern.Length -and $failedWrite.discarded_by_limit_bytes -eq ($pattern.Length - 8) -and
            $failedWrite.written_bytes -eq 0 -and $failedWrite.unconfirmed_bytes -eq 8) 'I/O loss is separate from policy discard'
        Check ($observed.streams.stderr.error -eq 'LOG_NOT_STARTED') 'missing stream cannot report success'
    } finally {
        $large.Dispose()
        $unwritable.Dispose()
    }

    $outside = [IO.MemoryStream]::new($pattern, $false)
    try {
        $capture = @{stream = $null; task = [MssGuestLog]::Start($outside, $null, $limit); limit_bytes = $limit}
        $read = (Complete-GuestLogCapture @{ stdout = $capture }).streams.stdout
        Check ($read.drained -and $read.observed_bytes -eq $pattern.Length -and
            $read.error -eq 'LOG_OPEN_FAILED' -and $read.unconfirmed_bytes -eq $limit) 'failed file creation can still drain the pipe with explicit evidence loss'
    } finally {
        $outside.Dispose()
    }

    $broken = [IO.MemoryStream]::new()
    $broken.Dispose()
    $sink = [IO.MemoryStream]::new()
    $capture = @{ stream = $sink; task = [MssGuestLog]::Start($broken, $sink, 8); limit_bytes = 8 }
    $observed = Complete-GuestLogCapture @{ stdout = $capture }
    Check ($observed.status -eq 'INCOMPLETE' -and -not $observed.streams.stdout.drained -and
        $observed.streams.stdout.error -eq 'LOG_READ_FAILED') 'input I/O failure cannot report EOF'

    $stream = [IO.MemoryStream]::new()
    $pending = [Threading.Tasks.TaskCompletionSource[MssGuestLogResult]]::new()
    $capture = @{ stream = $stream; task = $pending.Task; limit_bytes = 8 }
    $observed = Complete-GuestLogCapture @{ stdout = $capture } 5
    Check ($observed.status -eq 'INCOMPLETE' -and $observed.streams.stdout.error -eq 'LOG_DRAIN_TIMEOUT' -and
        $null -eq $observed.streams.stdout.observed_bytes -and -not $stream.CanWrite) 'timeout is bounded and unobserved counts stay null'

    $receipt = @{ startup_qualified = $true; remote_cleanup = 'REMOVED'; cleanup = 'GRACEFUL'; log_capture = 'COMPLETE' }
    $outcome = Get-LauncherFinalOutcome $receipt $true $true 0
    Check ($outcome.status -eq 'CLOSED' -and $outcome.exit_code -eq 0) 'complete evidence and confirmed exits allow CLOSED'
    foreach ($state in @('TRUNCATED_BY_LIMIT', 'INCOMPLETE')) {
        $receipt.log_capture = $state
        $outcome = Get-LauncherFinalOutcome $receipt $true $true 0
        Check ($outcome.status -eq 'FAILED_CLOSED' -and $outcome.cleanup -eq 'GRACEFUL' -and $outcome.exit_code -eq 1) ('confirmed exit with ' + $state + ' remains a failed lifecycle')
    }
    $outcome = Get-LauncherFinalOutcome $receipt $false $true 0
    Check ($outcome.status -eq 'CLEANUP_PENDING' -and $outcome.cleanup -eq 'CLEANUP_PENDING' -and $outcome.exit_code -eq 1) 'unconfirmed process exit stays pending'

    $beforeStart = @{startup_qualified=$false; remote_cleanup='REMOVED'; cleanup='NOT_RUN'; log_capture='NOT_RUN';
        app_start_attempted=$false; process_started=$false; mcp_started=$false;
        app_pid=$null; app_birth_filetime=$null; app_birth_utc=$null; app_image=$null; app_exit_code=$null; exit_proof=$null;
        mcp_exit_code=$null; mcp_exit_observed=$false; close_request='NOT_SENT';
        remote_helper_exit_confirmed=$true; remote_helper_release_failed=$false}
    $outcome = Get-LauncherFinalOutcome $beforeStart $false $true 1
    Check ($outcome.status -eq 'FAILED_CLOSED' -and $outcome.cleanup -eq 'APP_START_NOT_ATTEMPTED' -and
        $outcome.exit_code -eq 1) 'final refusal before guest start can confirm failed closure'
    foreach ($field in @('app_start_attempted', 'mcp_started', 'remote_helper_exit_confirmed', 'remote_cleanup')) {
        $contradictory = $beforeStart.Clone()
        $contradictory[$field] = switch ($field) {
            'remote_helper_exit_confirmed' { $false }
            'remote_cleanup' { 'CLEANUP_PENDING' }
            default { $true }
        }
        $outcome = Get-LauncherFinalOutcome $contradictory $false $true 1
        Check ($outcome.status -eq 'CLEANUP_PENDING') ('pre-start cleanup refuses contradictory ' + $field)
    }

    $mcpAttempt = @{startup_qualified=$true; remote_cleanup='REMOVED'; cleanup='GRACEFUL'; log_capture='COMPLETE';
        mcp_start_attempted=$true; mcp_started=$false; mcp_exit_observed=$false; mcp_exit_code=$null}
    $outcome = Get-LauncherFinalOutcome $mcpAttempt $true $true 1
    Check ($outcome.status -eq 'CLEANUP_PENDING') 'MCP start without a retained handle keeps cleanup pending'
    $mcpAttempt.mcp_started = $true
    $outcome = Get-LauncherFinalOutcome $mcpAttempt $true $true 1
    Check ($outcome.status -eq 'CLEANUP_PENDING') 'MCP start without observed exit keeps cleanup pending'
    $mcpAttempt.mcp_exit_observed = $true
    $mcpAttempt.mcp_exit_code = 1
    $outcome = Get-LauncherFinalOutcome $mcpAttempt $true $true 1
    Check ($outcome.status -eq 'FAILED_CLOSED') 'retained MCP exit allows failed closure'
    $mcpAttempt.mcp_start_attempted = $false
    $outcome = Get-LauncherFinalOutcome $mcpAttempt $true $true 1
    Check ($outcome.status -eq 'CLEANUP_PENDING') 'MCP exit contradicts no start attempt'


    $launcherTry = $ast.Find({
        param($node)
        $node -is [Management.Automation.Language.TryStatementAst] -and $null -ne $node.Finally -and
            $node.Finally.Extent.Text.Contains('$serverExitConfirmed =') -and
            $node.Finally.Extent.Text.Contains('Clear-OwnedRemoteDirectory')
    }, $true)
    if ($null -eq $launcherTry) { throw 'Launcher cleanup block not found.' }
    $cleanupBlock = [scriptblock]::Create($launcherTry.Finally.Extent.Text.Trim().Substring(
        1, $launcherTry.Finally.Extent.Text.Trim().Length - 2))

    function Invoke-McpCleanupFixture([bool]$Attempted, [bool]$Exited, [switch]$QuietClient) {
        $mcpStartAttempted = $Attempted
        $appStartAttempted = $true
        $appExitConfirmed = $false
        $exitCode = 1
        $app = [IO.MemoryStream]::new()
        $server = $null
        if ($Exited -or $QuietClient) {
            $server = [pscustomobject]@{
                HasExited = $Exited -and -not $QuietClient; ExitCode = 1
                ExitsWhenTerminated = $Exited; Kills = 0; Waits = [Collections.Generic.List[int]]::new()
                Disposals = 0
                DiagnosticReady = if ($DiagnosticPipeProbe) { Join-Path $run 'diagnostic-ready' } else { $null }
            }
            $server | Add-Member -MemberType ScriptMethod -Name Dispose -Value { $this.Disposals++ }
            $server | Add-Member -MemberType ScriptMethod -Name Kill -Value {
                $this.Kills++
                $this.HasExited = $this.ExitsWhenTerminated
            }
            $server | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value {
                param([int]$Milliseconds)
                $this.Waits.Add($Milliseconds)
                if ($null -ne $this.DiagnosticReady) { [IO.File]::WriteAllText($this.DiagnosticReady, '') }
                return $this.HasExited
            }
        }
        $serverExitConfirmed = $false
        $remoteDirectory = Join-Path $run 'fixture-remote'
        $remoteHelper = $remoteHelperFilePin = $remotePin = $appPin = $stdoutSink = $launcherProcess = $null
        $remoteHelperReleaseFailed = $false
        $guestLogs = @{}
        $calls = @{ removed=0; published=0; appClosed=0 }
        $receipt = @{startup_qualified=$true; mcp_started=$null -ne $server; mcp_exit_observed=$false;
            mcp_exit_code=$null; remote_cleanup='IN_USE'; cleanup='NOT_RUN'}
        function Close-OwnedApp {
            $calls.appClosed++
            $receipt.app_exit_code = 0
            $receipt.cleanup = 'GRACEFUL'
        }
        function Complete-GuestLogCapture { @{status='COMPLETE'; streams=@{}} }
        function Confirm-OwnedRemoteHelperExit { $true }
        function Clear-OwnedRemoteDirectory([string]$Path) {
            if ($Path -cne $remoteDirectory) { throw 'Unexpected cleanup path.' }
            $calls.removed++
        }
        function Write-Receipt { $calls.published++ }

        & $cleanupBlock
        return @{receipt=$receipt; calls=$calls; server=$server; appDisposed=-not $app.CanRead}
    }

    function Check-PendingMcpCleanup($Result, [string]$Name) {
        Check ($Result.server.Kills -eq 1 -and ($Result.server.Waits -join ',') -ceq '5000' -and
            $Result.calls.appClosed -eq 1 -and $Result.calls.published -eq 1 -and
            $Result.receipt.status -eq 'CLEANUP_PENDING' -and -not $Result.receipt.mcp_exit_observed -and
            $Result.receipt.remote_cleanup -eq 'CLEANUP_PENDING' -and $Result.calls.removed -eq 0 -and
            $Result.receipt.launcher_exit_code -eq 1 -and $Result.server.Disposals -eq 1 -and
            $Result.appDisposed) $Name
    }
    if ($DiagnosticPipeProbe) {
        $result = Invoke-McpCleanupFixture $true $false -QuietClient
        Check-PendingMcpCleanup $result 'diagnostic pipe leaves owned close, pending receipt and disposal independent'
        $results.status = 'PASS'
        exit 0
    }

    foreach ($case in @(@{attempted=$false; exited=$false}, @{attempted=$true; exited=$false},
                        @{attempted=$true; exited=$true})) {
        $result = Invoke-McpCleanupFixture $case.attempted $case.exited
        $pending = $case.attempted -and -not $case.exited
        $expectedState = if ($pending) { 'CLEANUP_PENDING' } else { 'FAILED_CLOSED' }
        Check ($result.receipt.status -eq $expectedState -and $result.calls.published -eq 1 -and
            $result.receipt.mcp_start_attempted -eq $case.attempted -and
            $result.receipt.mcp_exit_observed -eq $case.exited -and
            $result.calls.removed -eq [int](-not $pending)) ('production finalizer: ' + ($case | ConvertTo-Json -Compress))
    }

    Add-Type -TypeDefinition @'
using System.IO;
using System.Text;
using System.Threading.Tasks;

public sealed class MssThrowingLauncherDiagnostic : TextWriter
{
    public override Encoding Encoding => System.Text.Encoding.UTF8;
    private readonly TaskCompletionSource<bool> attempted = new TaskCompletionSource<bool>();
    public Task Attempted => attempted.Task;
    public int Attempts { get; private set; }

    public override void WriteLine(string value)
    {
        Attempts++;
        attempted.TrySetResult(true);
        throw new IOException("Injected launcher diagnostic write failure.");
    }
}
'@
    $previousError = [Console]::Error
    $failedError = [MssThrowingLauncherDiagnostic]::new()
    try {
        [Console]::SetError($failedError)
        $result = Invoke-McpCleanupFixture $true $false -QuietClient
        $writeObserved = $failedError.Attempted.Wait(3000)
    } finally {
        [Console]::SetError($previousError)
        $failedError.Dispose()
    }
    Check ($writeObserved -and $failedError.Attempts -eq 1) 'the owned MCP cleanup warning encountered the injected error'
    Check-PendingMcpCleanup $result 'stderr failure leaves owned close, pending receipt and resource disposal independent'

    foreach ($exitObserved in @($true, $false)) {
        $result = Invoke-McpCleanupFixture $true $exitObserved -QuietClient
        $expectedState = if ($exitObserved) { 'FAILED_CLOSED' } else { 'CLEANUP_PENDING' }
        Check ($result.server.Kills -eq 1 -and ($result.server.Waits -join ',') -ceq '5000' -and
            $result.calls.appClosed -eq 1 -and $result.calls.published -eq 1 -and
            $result.receipt.status -eq $expectedState -and $result.receipt.mcp_exit_observed -eq $exitObserved -and
            $result.calls.removed -eq [int]$exitObserved) ('quiet client finalizer with exit observed: ' + $exitObserved)
    }

    $results.status = 'PASS'
} catch {
    $results.error = $_.Exception.Message
} finally {
    [IO.File]::WriteAllText((Join-Path $run 'results.json'), ($results | ConvertTo-Json -Depth 6) + [Environment]::NewLine)
}
@{ status = $results.status; evidence = $run; checks = $results.checks.Count } | ConvertTo-Json -Compress
if ($results.status -ne 'PASS') { exit 1 }
