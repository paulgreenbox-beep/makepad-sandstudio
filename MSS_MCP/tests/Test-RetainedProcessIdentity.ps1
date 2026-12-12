#requires -Version 7.4
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Launcher,[Parameter(Mandatory)][string]$EvidenceRoot)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'
$tokens=$null;$parseErrors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile($Launcher,[ref]$tokens,[ref]$parseErrors)
if($parseErrors.Count){throw 'Launcher syntax failed.'}
foreach($name in @('Write-LauncherDiagnostic','Initialize-OwnedProcessInterop','Read-OwnedApp','Set-OwnedImage','Wait-OwnedImage',
                   'Save-OwnedExitProof','Get-LauncherFinalOutcome')) {
    $definition=$ast.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name},$true)
    if($null -eq $definition){throw ('Missing production helper: '+$name)}
    . ([scriptblock]::Create($definition.Extent.Text))
}
Initialize-OwnedProcessInterop

$guestFinalizerNode = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.IfStatementAst] -and
        $node.Clauses[0].Item1.Extent.Text -eq '$app' -and
        $node.Clauses[0].Item2.Extent.Text.Contains('Complete-GuestLogCapture')
}, $true)
if ($null -eq $guestFinalizerNode) { throw 'Missing production guest finalizer.' }
$guestFinalizer = [scriptblock]::Create($guestFinalizerNode.Extent.Text)

function Close-OwnedApp {
    $script:closeAttempts++
    if ((Read-OwnedApp).Exited) { throw 'Fixture exited before the first close observation.' }
    if ($script:mode -eq 'after-attempt') { $script:receipt.close_request = 'OUTCOME_UNKNOWN' }
    throw 'Synthetic initial close refusal or lost acknowledgement.'
}

function Complete-GuestLogCapture([hashtable]$Captures) {
    if ((Read-OwnedApp).Exited) { throw 'Fixture did not remain live until log drainage.' }
    if ($script:mode -ne 'still-live') {
        $script:app.StandardInput.Close()
        if (-not $script:app.WaitForExit(10000)) { throw 'Owned test child did not exit on stdin EOF.' }
    }
    if ($script:mode -eq 'stale-birth') { $script:birthFileTime += 1 }
    return @{status='COMPLETE';streams=@{}}
}
$run=Join-Path $EvidenceRoot ('retained-handle-'+[guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($run)
$results=@{status='FAIL';checks=@();launcher_sha256=(Get-FileHash -LiteralPath $Launcher -Algorithm SHA256).Hash;processes=@()}
function Check([bool]$Value,[string]$Name){if(-not $Value){throw ('Check failed: '+$Name)};$script:results.checks+=@{name=$Name;status='PASS'}}
$app=$null
try {
    $current=[Diagnostics.Process]::GetCurrentProcess()
    try{$currentImage=[MssOwnedProcess]::Image($current.SafeHandle)}finally{$current.Dispose()}
    Check (-not [string]::IsNullOrEmpty($currentImage)) 'current image queried through retained handle'
    $info=[Diagnostics.ProcessStartInfo]::new($currentImage)
    $info.UseShellExecute=$false;$info.CreateNoWindow=$true
    foreach($argument in @('-NoProfile','-NonInteractive','-Command','exit 0')){$info.ArgumentList.Add($argument)}
    $app=[Diagnostics.Process]::Start($info)
    $appHandle=$app.SafeHandle
    $initial=[MssOwnedProcess]::Read($appHandle)
    $birthFileTime=$initial.BirthFileTime
    $appExecutable=$currentImage
    $receipt=@{app_pid=[int]$initial.Pid;app_birth_filetime=$birthFileTime;app_image_expected=$currentImage;app_image=$null;app_image_verified=$false;exit_proof=$null}
    Check ($app.WaitForExit(10000)) 'own fast-exit fixture exited before image readiness check'
    Check (-not (Wait-OwnedImage)) 'exited fixture is not claimed image ready'
    Save-OwnedExitProof
    Check ($receipt.app_image -eq $null -and -not $receipt.app_image_verified) 'unobserved image remains null'
    Check ($receipt.exit_proof.kind -eq 'retained_process_handle' -and $receipt.exit_proof.exit_observed -and $receipt.exit_proof.exit_code -eq 0) 'exit proof comes from same retained handle'
    Check ($receipt.exit_proof.pid -eq $initial.Pid -and $receipt.exit_proof.birth_filetime -eq $initial.BirthFileTime) 'PID and kernel birth preserved after exit'
    $results.processes+=@{pid=[int]$initial.Pid;birth_filetime=$initial.BirthFileTime;expected_image=$currentImage;exit_code=$receipt.app_exit_code;exit_proof=$receipt.exit_proof}
    $oldPid=$receipt.app_pid
    $receipt.app_pid=$oldPid+1
    $rejected=$false
    try{[void](Read-OwnedApp)}catch{$rejected=$_.Exception.Message -match 'identity mismatch'}
    Check $rejected 'foreign or stale PID metadata rejected without signalling'
    $receipt.app_pid=$oldPid
    $before=$receipt.exit_proof|ConvertTo-Json -Compress
    Save-OwnedExitProof
    Check (($receipt.exit_proof|ConvertTo-Json -Compress) -ceq $before) 'repeated proof query is observational and idempotent'

    $app.Dispose()
    $app = $null
    $info = [Diagnostics.ProcessStartInfo]::new($currentImage)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    foreach ($argument in @('-NoProfile', '-NonInteractive', '-Command', '[void][Console]::ReadLine(); exit 23')) {
        $info.ArgumentList.Add($argument)
    }
    foreach ($mode in @('after-attempt', 'after-refusal', 'still-live', 'stale-birth')) {
        $app = [Diagnostics.Process]::Start($info)
        $appHandle = $app.SafeHandle
        $initial = [MssOwnedProcess]::Read($appHandle)
        $birthFileTime = $initial.BirthFileTime
        $receipt = @{
            app_pid=[int]$initial.Pid;app_birth_filetime=$birthFileTime
            app_image_verified=$true;close_request='NOT_SENT';app_exit_code=$null;exit_proof=$null
            startup_qualified=$true;cleanup='NOT_RUN'
        }
        $guestLogs = @{}
        $appExitConfirmed = $false
        $exitCode = 0
        $closeAttempts = 0
        . $guestFinalizer

        $expectedExit = $mode -in @('after-attempt', 'after-refusal')
        $expectedRequest = if ($mode -eq 'after-attempt') {'OUTCOME_UNKNOWN'} else {'NOT_SENT'}
        Check ($exitCode -eq 1 -and $closeAttempts -eq 1 -and $receipt.close_request -eq $expectedRequest) (
            "late exit keeps the original failure and single close attempt: $mode")
        Check ($appExitConfirmed -eq $expectedExit) "late exit requires the retained process identity: $mode"
        if ($expectedExit) {
            Check ($receipt.exit_proof.kind -eq 'retained_process_handle' -and $receipt.exit_proof.exit_observed -and
                $receipt.exit_proof.pid -eq $initial.Pid -and $receipt.exit_proof.birth_filetime -eq $initial.BirthFileTime -and
                $receipt.app_exit_code -eq 23) "late exit proof uses the exact retained process: $mode"
            $receipt.remote_cleanup = 'REMOVED'
            $outcome = Get-LauncherFinalOutcome $receipt $appExitConfirmed $true $exitCode
            Check ($outcome.status -eq 'FAILED_CLOSED' -and $outcome.exit_code -eq 1 -and
                $outcome.cleanup -eq 'EXIT_OBSERVED_AFTER_LOG_DRAIN') "late exit preserves FAILED_CLOSED: $mode"
        } else {
            Check ($null -eq $receipt.exit_proof -and $receipt.cleanup -eq 'CLEANUP_PENDING') (
                "unconfirmed late observation keeps cleanup pending: $mode")
        }
        $results.processes += @{mode=$mode;pid=[int]$initial.Pid;birth_filetime=$initial.BirthFileTime
                                exit_confirmed=$appExitConfirmed;close_request=$receipt.close_request;exit_proof=$receipt.exit_proof}
        if (-not $app.HasExited) {
            $app.StandardInput.Close()
            if (-not $app.WaitForExit(10000)) { throw 'Owned test child did not close.' }
        }
        $app.Dispose()
        $app = $null
    }
    $results.status='PASS'
} catch {$results.error=$_.Exception.Message}
finally {
    if ($app) {
        try {
            if (-not $app.HasExited) {
                $app.StandardInput.Close()
                if (-not $app.WaitForExit(10000)) { $app.Kill(); [void]$app.WaitForExit(3000) }
            }
        } finally { $app.Dispose() }
    }
    [IO.File]::WriteAllText((Join-Path $run 'results.json'),($results|ConvertTo-Json -Depth 8)+[Environment]::NewLine)
}
@{status=$results.status;evidence=$run;checks=$results.checks.Count}|ConvertTo-Json -Compress
if($results.status -ne 'PASS'){exit 1}
