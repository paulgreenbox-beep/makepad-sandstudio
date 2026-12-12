#requires -Version 7.4
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Profile,
    [switch]$ValidateOnly
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Development launcher only. MCP and app commands are implemented by Makepad.
# stdout belongs exclusively to the official MCP process.
function Write-LauncherDiagnostic([string]$Message) {
    # Diagnostic I/O is best effort. The Windows pipe can stay full indefinitely.
    try { [MssLauncherDiagnostic]::TryWrite($Message) } catch {}
}
function Resolve-LocalPath([string]$Value, [bool]$Directory) {
    if (-not [IO.Path]::IsPathFullyQualified($Value) -or $Value.StartsWith('\\')) { throw 'Paths must be absolute local paths, not UNC/device paths.' }
    $item = Get-Item -LiteralPath $Value -Force
    if ($item.PSIsContainer -ne $Directory) { throw 'Unexpected path type.' }
    $node = $item
    while ($null -ne $node) {
        if (($node.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw 'Reparse points are not admitted by this launcher.'
        }
        $node = if ($node -is [IO.FileInfo]) { $node.Directory } else { $node.Parent }
    }
    return $item.FullName
}
function Read-BoundedLocalBytes([string]$Path, [int]$Limit) {
    $file = [MssOwnedProcess]::OpenPinnedReadFile($Path)
    try {
        [MssOwnedProcess]::RequireRegularFilePath($file, $Path)
        $reader = [IO.BinaryReader]::new($file, [Text.Encoding]::UTF8, $true)
        try { $bytes = $reader.ReadBytes($Limit + 1) }
        finally { $reader.Dispose() }
    } finally { $file.Dispose() }
    if ($bytes.Length -gt $Limit) { throw 'Input exceeds the MSS byte budget.' }
    return ,$bytes
}
function Read-OwnedRemoteDiscovery([string]$Path, [switch]$HoldFile) {
    $file = $null
    try {
        $admittedPath = Resolve-LocalPath $Path $false
        $file = [MssOwnedProcess]::OpenDiscoveryFile($admittedPath, $HoldFile.IsPresent)
        [MssOwnedProcess]::RequireRegularFilePath($file, $admittedPath)
        $snapshot = [MssOwnedProcess]::ReadDiscoveryFile($file, 256KB)

        # Preserve ReadAllText's default UTF-8 and BOM detection on the admitted bytes.
        $memory = [IO.MemoryStream]::new($snapshot.Bytes, $false)
        $text = [IO.StreamReader]::new($memory, [Text.Encoding]::UTF8, $true)
        try {
            # Keep the JSON root shape even for a one-element array.
            $record = ConvertFrom-Json -InputObject ($text.ReadToEnd()) -AsHashtable -NoEnumerate
            $result = @{Record = $record; Stamp = $snapshot.Stamp
                        Sha256 = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($snapshot.Bytes))}
            if ($HoldFile) {
                $result.File = $file
                $file = $null
            }
            return $result
        }
        finally { $text.Dispose() }
    } catch { throw 'Owned Remote discovery could not be read.' }
    finally { if ($null -ne $file) { $file.Dispose() } }
}
function Test-OwnedRemoteProcess([object]$Record, [int]$ProcessId, [string]$ImageName) {
    if ($Record -isnot [Collections.IDictionary]) { return $false }
    $remotePid = $Record['pid']
    $remoteImage = $Record['app']
    return (($remotePid -is [int] -or $remotePid -is [long]) -and $remotePid -eq $ProcessId -and
        $remoteImage -is [string] -and $remoteImage -ieq $ImageName)
}
function Test-OwnedRemoteWindows([object]$Windows) {
    if ($Windows -isnot [array] -or $Windows.Count -eq 0) { return $false }
    $ids = [Collections.Generic.HashSet[long]]::new()
    foreach ($window in $Windows) {
        if ($window -isnot [Collections.IDictionary]) { return $false }
        $id = $window['i']
        if (($id -isnot [int] -and $id -isnot [long]) -or $id -lt 0 -or -not $ids.Add($id)) {
            return $false
        }
    }
    return $true
}
function New-OwnedRemoteDirectory([string]$SessionId) {
    # Windows Makepad uses its process temp directory for Remote discovery. The
    # Token-bound profile path stays independent of the synthetic USERPROFILE,
    # LOCALAPPDATA and TEMP that isolate each admitted guest's other data.
    $local = Resolve-LocalPath (Join-Path ([MssOwnedProcess]::UserProfileDirectory()) 'AppData\Local') $true
    $parent = Join-Path $local 'MSS-Remote'
    $path = Join-Path $parent $SessionId
    # A conservative budget for this layout, not an upstream Windows path limit.
    if ($path.Length -gt 200) { throw 'BLOCKED: MSS Remote temp path exceeds its short-path budget.' }
    [void][IO.Directory]::CreateDirectory($parent)
    $parent = Resolve-LocalPath $parent $true
    $path = Join-Path $parent $SessionId
    [MssOwnedProcess]::CreateNewDirectory($path)
    return $path
}
function Clear-OwnedRemoteDirectory([string]$Path) {
    # This is the create-only directory for one launch. Walk literal children
    # and refuse reparse points; never recurse into a different app's directory.
    $directory = Resolve-LocalPath $Path $true
    foreach ($child in Get-ChildItem -LiteralPath $directory -Force) {
        if ($child.PSIsContainer) {
            Clear-OwnedRemoteDirectory $child.FullName
        } else {
            [IO.File]::Delete((Resolve-LocalPath $child.FullName $false))
        }
    }
    [IO.Directory]::Delete((Resolve-LocalPath $directory $true))
}
function Open-PinnedExecutable([string]$Path, [string]$ExpectedHash) {
    if ($ExpectedHash -notmatch '^[a-fA-F0-9]{64}$') { throw 'Missing executable SHA-256.' }
    if ([IO.Path]::GetExtension($Path) -ine '.exe') { throw 'Only native Windows executables are admitted.' }
    # .NET Process.Start passes the module name in the command line on Windows.
    if ($Path.Length -ge 260) {
        throw 'LAUNCH_PATH_UNSUPPORTED: Use an executable path shorter than 260 UTF-16 units.'
    }
    $stream = [MssOwnedProcess]::OpenPinnedReadFile($Path)
    try {
        [MssOwnedProcess]::RequireRegularFilePath($stream, $Path)
        $actual = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($stream))
        if ($actual -ine $ExpectedHash) { throw 'Executable SHA-256 mismatch; admission must be reviewed.' }
        $stream.Position = 0
        return $stream
    } catch { $stream.Dispose(); throw }
}
function Get-LaunchMode([Collections.IDictionary]$Configuration) {
    if (-not $Configuration.Contains('launch_mode')) { return 'hidden' }
    $mode = $Configuration['launch_mode']
    if ($mode -isnot [string] -or $mode -cnotin @('hidden', 'visible')) {
        throw 'Invalid native launch mode.'
    }
    return $mode
}
function New-ChildInfo([string]$Executable, [string[]]$Arguments, [bool]$Capture) {
    $info = [Diagnostics.ProcessStartInfo]::new($Executable)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.WorkingDirectory = $script:workingDirectory
    foreach ($argument in $Arguments) { $info.ArgumentList.Add($argument) }
    $info.Environment['TEMP'] = $script:remoteDirectory
    $info.Environment['TMP'] = $script:remoteDirectory
    $info.Environment['MAKEPAD_HIDE_WINDOWS'] = '1'
    [void]$info.Environment.Remove('MAKEPAD_FOCUS')
    [void]$info.Environment.Remove('MAKEPAD_HAL_BACKEND')
    $info.RedirectStandardOutput = $Capture
    $info.RedirectStandardError = $Capture
    return $info
}
function New-AppChildInfo([string]$Executable, [string[]]$Arguments, [string]$LaunchMode) {
    $info = New-ChildInfo $Executable $Arguments $true
    $info.RedirectStandardInput = $true
    if ($LaunchMode -ceq 'visible') {
        [void]$info.Environment.Remove('MAKEPAD_HIDE_WINDOWS')
    }
    return $info
}
function Release-OwnedRemoteHelperFilePin {
    if ($null -eq $script:remoteHelperFilePin) { return }
    try { $script:remoteHelperFilePin.Dispose() }
    catch { $script:remoteHelperReleaseFailed = $true }
    finally { $script:remoteHelperFilePin = $null }
}
function Confirm-OwnedRemoteHelperExit {
    if (-not $script:remoteHelperPending) { return $true }
    if ($null -eq $script:remoteHelper) { return $false }
    try {
        if (-not $script:remoteHelper.WaitForExit(0)) { return $false }
    } catch { return $false }
    try { $script:remoteHelper.Dispose() }
    catch { $script:remoteHelperReleaseFailed = $true }
    $script:remoteHelper = $null
    $script:remoteHelperPending = $false
    Release-OwnedRemoteHelperFilePin
    return $true
}

function Invoke-OwnedRemote([string[]]$Words, [int]$ReplyTimeoutMilliseconds = 10000, [string]$DiscoveryPath,
    [switch]$CloseRequest) {
    if (-not (Confirm-OwnedRemoteHelperExit) -or $script:remoteHelperReleaseFailed) {
        throw 'Previous owned Remote client cleanup is unconfirmed.'
    }
    if (-not [IO.Path]::IsPathFullyQualified($DiscoveryPath)) { throw 'Owned Remote requires an absolute discovery path.' }
    # The pinned official client recognizes a forward slash as a literal file target on Windows.
    $target = $DiscoveryPath.Replace('\', '/')
    $info = New-ChildInfo $script:remoteExecutable (@('app', $target) + $Words) $true
    $info.RedirectStandardInput = $true
    $inputStream = $outputStream = $errorStream = $replyBytes = $null
    [MssOwnedProcess]::RequirePinnedExecutableAtPath($script:remotePin, $info.FileName)
    if ($CloseRequest) {
        # A failed start or missing reply after this point cannot prove no quit was sent.
        $script:receipt.close_request = 'OUTCOME_UNKNOWN'
    }
    $script:remoteHelperPending = $true
    try {
        $script:remoteHelper = [Diagnostics.Process]::Start($info)
        $client = $script:remoteHelper
        if ($null -eq $client) { throw 'Owned Remote client identity is unavailable.' }
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $inputStream = $client.StandardInput
        $inputStream.Close()
        $inputStream = $null
        $outputStream = $client.StandardOutput
        $errorStream = $client.StandardError
        $replyBytes = [IO.MemoryStream]::new()
        # Match the router reply budget. Drain excess without accepting a partial response.
        $output = [MssGuestLog]::Start($outputStream.BaseStream, $replyBytes, 24MB)
        $errors = [MssGuestLog]::Start($errorStream.BaseStream, [IO.Stream]::Null, 0)
        if (-not $client.WaitForExit([int][Math]::Max(0, $ReplyTimeoutMilliseconds - $clock.ElapsedMilliseconds))) {
            throw 'Remote client timed out; no mutation is replayed.'
        }
        $drains = [Threading.Tasks.Task[]]@($output, $errors)
        if (-not [Threading.Tasks.Task]::WaitAll($drains, [int][Math]::Max(0, $ReplyTimeoutMilliseconds - $clock.ElapsedMilliseconds))) {
            throw 'Remote client output timed out; no mutation is replayed.'
        }
        $reply = $output.GetAwaiter().GetResult()
        $diagnostics = $errors.GetAwaiter().GetResult()
        if (-not $reply.Drained -or $reply.Error -or -not $diagnostics.Drained -or $diagnostics.Error) {
            throw 'Remote client output did not drain completely; no mutation is replayed.'
        }
        if ($reply.DiscardedByLimitBytes -ne 0) {
            throw 'Remote client reply exceeds the output budget; no mutation is replayed.'
        }
        if ($reply.WrittenBytes -ne $reply.ObservedBytes) { throw 'Remote client reply was not captured completely.' }
        $replyBytes.Position = 0
        $reader = [IO.StreamReader]::new($replyBytes, $outputStream.CurrentEncoding, $true)
        try { return @{ ExitCode = $client.ExitCode; Output = $reader.ReadToEnd() } }
        finally { $reader.Dispose() }
    } finally {
        if ($script:remoteHelper) {
            try {
                if (-not $script:remoteHelper.WaitForExit(0)) {
                    # Terminate only the process created by this invocation.
                    $script:remoteHelper.Kill()
                    [void]$script:remoteHelper.WaitForExit(5000)
                }
            } catch {
                Write-LauncherDiagnostic ('[MSS] Owned Remote client exit must be confirmed.')
            }
        }
        foreach ($stream in @($inputStream, $outputStream, $errorStream, $replyBytes)) {
            if ($null -ne $stream) {
                try { $stream.Dispose() }
                catch { $script:remoteHelperReleaseFailed = $true }
            }
        }
        [void](Confirm-OwnedRemoteHelperExit)
    }
}
function Initialize-OwnedProcessInterop {
    if ('MssOwnedProcess' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Win32.SafeHandles;
public sealed class MssMcpInputRelay {
    private readonly object gate = new object();
    private readonly TimeSpan writeBudget;
    private long? writeStarted;
    private bool writeTimedOut;
    private bool writeFailed;
    private bool stopped;
    public Task Completion { get; }

    public MssMcpInputRelay(Stream source, Stream destination, int writeTimeoutMilliseconds) {
        writeBudget = TimeSpan.FromMilliseconds(writeTimeoutMilliseconds);
        Completion = Task.Run(() => ForwardAsync(source, destination));
    }

    // Timing state is synchronized independently of native pipe I/O.
    private bool ObserveWriteDeadline() {
        if (writeStarted is long started && Stopwatch.GetElapsedTime(started) >= writeBudget)
            writeTimedOut = true;
        return writeTimedOut;
    }

    public bool WriteTimedOut() {
        lock (gate) { return ObserveWriteDeadline(); }
    }

    public void StopForwarding() {
        lock (gate) { stopped = true; }
    }

    public bool HasUnconfirmedWrite() {
        lock (gate) { return ObserveWriteDeadline() || writeFailed || writeStarted.HasValue; }
    }

    private async Task ForwardAsync(Stream source, Stream destination) {
        byte[] buffer = new byte[64 * 1024];
        while (true) {
            int count = await source.ReadAsync(buffer.AsMemory()).ConfigureAwait(false);
            if (count == 0) return;
            lock (gate) {
                if (stopped) return;
                writeStarted = Stopwatch.GetTimestamp();
            }
            bool expired;
            bool written = false;
            try {
                await destination.WriteAsync(buffer.AsMemory(0, count)).ConfigureAwait(false);
                written = true;
            } finally {
                lock (gate) {
                    expired = ObserveWriteDeadline();
                    writeFailed = !written;
                    writeStarted = null;
                }
            }
            // A late write can still have delivered bytes. Do not forward the next chunk.
            if (expired) throw new TimeoutException("MCP input write timed out.");
        }
    }
}
public static class MssLauncherDiagnostic {
    private static int writing;

    public static void TryWrite(string message) {
        // Retain only the warning already in flight. Never queue a second blocked write.
        if (Interlocked.CompareExchange(ref writing, 1, 0) != 0) return;
        Task write;
        try {
            write = Task.Run(() => {
                try { Console.Error.WriteLine(message); }
                catch { }
                finally { Volatile.Write(ref writing, 0); }
            });
        } catch {
            Volatile.Write(ref writing, 0);
            return;
        }
        // Give the ordinary stderr path time to deliver before a fast launcher exit.
        // The worker is a background thread and a stalled sink does not own cleanup.
        write.Wait(50);
    }
}
public sealed class MssOwnedSnapshot {
    public uint Pid;
    public long BirthFileTime;
    public bool Exited;
    public int? ExitCode;
}
public sealed class MssDiscoveryFileSnapshot {
    public string Stamp;
    public byte[] Bytes;
}
public static class MssOwnedProcess {
    [StructLayout(LayoutKind.Sequential)]
    private struct FileIdInfo {
        public ulong Volume, Low, High;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct FileBasicInfo {
        public long Creation, Access, Write, Change;
        public uint Attributes;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern SafeFileHandle CreateFileW(string path, uint access, uint share,
        IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern uint GetFileType(SafeFileHandle file);
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int kind,
        out FileIdInfo info, uint size);
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int kind,
        out FileBasicInfo info, uint size);
    private static string DiscoveryStamp(FileStream stream) {
        FileIdInfo id;
        FileBasicInfo basic;
        if (GetFileType(stream.SafeFileHandle) != 1 ||
            !GetFileInformationByHandleEx(stream.SafeFileHandle, 18, out id, (uint)Marshal.SizeOf<FileIdInfo>()) ||
            !GetFileInformationByHandleEx(stream.SafeFileHandle, 0, out basic, (uint)Marshal.SizeOf<FileBasicInfo>()) ||
            (id.Low | id.High) == 0 ||
            (basic.Attributes & (uint)(FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0) {
            throw new IOException("Discovery file identity unavailable.");
        }
        return $"{id.Volume:X16}:{id.High:X16}{id.Low:X16}:{basic.Write:X16}:{stream.Length:X16}";
    }
    private static FileStream OpenLocalReadFile(string path, uint share) {
        // GENERIC_READ, OPEN_EXISTING, open the reparse point itself.
        var handle = CreateFileW(path, 0x80000000, share, IntPtr.Zero, 3, 0x00200000, IntPtr.Zero);
        try {
            if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
            return new FileStream(handle, FileAccess.Read);
        } catch {
            handle.Dispose();
            throw;
        }
    }
    public static FileStream OpenDiscoveryFile(string path, bool holdForHelper) {
        // A close helper retains read sharing only. Observations allow writes and deletes.
        return OpenLocalReadFile(path, holdForHelper ? 1u : 7u);
    }
    public static FileStream OpenPinnedReadFile(string path) {
        return OpenLocalReadFile(path, 1);
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, ExactSpelling=true, SetLastError=true)]
    private static extern uint GetFinalPathNameByHandleW(SafeFileHandle file, StringBuilder path,
        uint capacity, uint flags);
    public static void RequireRegularFilePath(FileStream stream, string expected) {
        var file = stream.SafeFileHandle;
        FileBasicInfo basic;
        if (GetFileType(file) != 1 ||
            !GetFileInformationByHandleEx(file, 0, out basic, (uint)Marshal.SizeOf<FileBasicInfo>()) ||
            (basic.Attributes & (uint)(FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0) {
            throw new IOException("Opened file is not a regular local file.");
        }

        const uint capacity = 32768;
        var buffer = new StringBuilder((int)capacity);
        uint length = GetFinalPathNameByHandleW(file, buffer, capacity, 0); // normalized DOS path
        if (length == 0)
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Opened file path unavailable.");
        if (length >= capacity)
            throw new IOException("Opened file path exceeds the Windows path budget.");

        const string extendedPrefix = @"\\?\";
        string opened = buffer.ToString();
        if (!opened.StartsWith(extendedPrefix, StringComparison.Ordinal))
            throw new IOException("Opened file path is not a normalized DOS path.");
        opened = opened.Substring(extendedPrefix.Length);
        // Only the drive letter is case-insensitive. Directory entries may be case-sensitive.
        if (expected.Length < 3 || !char.IsAsciiLetter(expected[0]) || expected[1] != ':' || expected[2] != '\\' ||
            opened.Length < 3 ||
            !string.Equals(opened.Substring(0, 2), expected.Substring(0, 2), StringComparison.OrdinalIgnoreCase) ||
            !string.Equals(opened.Substring(2), expected.Substring(2), StringComparison.Ordinal)) {
            throw new IOException("Opened file path does not match the admitted path.");
        }
    }
    public static void RequirePinnedExecutableAtPath(FileStream admitted, string path) {
        using var current = OpenPinnedReadFile(path);
        RequireRegularFilePath(current, path);
        uint size = (uint)Marshal.SizeOf<FileIdInfo>();
        if (!GetFileInformationByHandleEx(admitted.SafeFileHandle, 18, out FileIdInfo originalId, size) ||
            !GetFileInformationByHandleEx(current.SafeFileHandle, 18, out FileIdInfo currentId, size) ||
            (originalId.Low | originalId.High) == 0 || (currentId.Low | currentId.High) == 0) {
            throw new IOException("Pinned executable identity could not be verified.");
        }
        if (originalId.Volume != currentId.Volume || originalId.High != currentId.High ||
            originalId.Low != currentId.Low) {
            throw new IOException("Pinned executable identity changed before process start.");
        }
    }
    public static MssDiscoveryFileSnapshot ReadDiscoveryFile(FileStream stream, int limit) {
        using (var reader = new BinaryReader(stream, Encoding.UTF8, leaveOpen: true)) {
            string stamp = DiscoveryStamp(stream);
            byte[] bytes = reader.ReadBytes(limit + 1);
            if (bytes.Length > limit || bytes.LongLength != stream.Length || stamp != DiscoveryStamp(stream))
                throw new IOException("Discovery file exceeded the budget or changed during read.");
            return new MssDiscoveryFileSnapshot { Stamp = stamp, Bytes = bytes };
        }
    }
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern uint GetProcessId(SafeProcessHandle process);
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern bool GetProcessTimes(SafeProcessHandle process, out long creation,
        out long exit, out long kernel, out long user);
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern uint WaitForSingleObject(SafeProcessHandle process, uint milliseconds);
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern bool GetExitCodeProcess(SafeProcessHandle process, out uint code);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern bool QueryFullProcessImageNameW(SafeProcessHandle process, uint flags,
        StringBuilder image, ref uint length);
    private delegate bool WindowVisitor(IntPtr window, IntPtr data);
    [DllImport("user32.dll")]
    private static extern bool EnumWindows(WindowVisitor visitor, IntPtr data);
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")]
    private static extern bool IsIconic(IntPtr window);
    [DllImport("dwmapi.dll")]
    private static extern int DwmGetWindowAttribute(IntPtr window, uint attribute, out uint value, uint size);

    private static bool IsVisibleOwnedWindow(IntPtr window, uint pid) {
        uint thread = GetWindowThreadProcessId(window, out uint owner);
        return thread != 0 && owner == pid && IsWindowVisible(window) && !IsIconic(window)
            && DwmGetWindowAttribute(window, 14 /* DWMWA_CLOAKED */, out uint cloak, sizeof(uint)) >= 0
            && cloak == 0 && GetWindowThreadProcessId(window, out uint currentOwner) == thread
            && currentOwner == pid;
    }

    public static bool HasVisibleWindow(SafeProcessHandle process, uint pid, long birth,
                                        int budgetMilliseconds) {
        var clock = Stopwatch.StartNew();
        var before = Read(process);
        if (before.Exited || before.Pid != pid || before.BirthFileTime != birth)
            return false;

        IntPtr matchedWindow = IntPtr.Zero;
        // EnumWindows enumerates top-level windows in the current desktop. Only the
        // retained process' windows reach the visibility queries.
        EnumWindows((window, _) => {
            if (clock.ElapsedMilliseconds >= budgetMilliseconds)
                return false;
            if (!IsVisibleOwnedWindow(window, pid))
                return true;
            matchedWindow = window;
            return false;
        }, IntPtr.Zero);

        if (matchedWindow == IntPtr.Zero || clock.ElapsedMilliseconds >= budgetMilliseconds)
            return false;
        var after = Read(process);
        return !after.Exited && after.Pid == pid && after.BirthFileTime == birth
            && IsVisibleOwnedWindow(matchedWindow, pid)
            && clock.ElapsedMilliseconds < budgetMilliseconds;
    }
    [DllImport("userenv.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern bool GetUserProfileDirectoryW(SafeAccessTokenHandle token, StringBuilder directory,
        ref uint length);
    public static string UserProfileDirectory() {
        using (var identity = System.Security.Principal.WindowsIdentity.GetCurrent()) {
            uint size = 32768;
            var path = new StringBuilder((int)size);
            if (!GetUserProfileDirectoryW(identity.AccessToken, path, ref size))
                throw new Win32Exception(Marshal.GetLastWin32Error(), "Windows user profile directory unavailable.");
            return path.ToString();
        }
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern bool CreateDirectoryW(string path, IntPtr securityAttributes);
    public static void CreateNewDirectory(string path) {
        if (!CreateDirectoryW(path, IntPtr.Zero))
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Owned Remote temp directory could not be created.");
    }
    public static MssOwnedSnapshot Read(SafeProcessHandle process) {
        uint pid = GetProcessId(process);
        long born, exited, kernel, user;
        if (pid == 0 || !GetProcessTimes(process, out born, out exited, out kernel, out user))
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Retained process identity unavailable.");
        uint wait = WaitForSingleObject(process, 0);
        if (wait != 0 && wait != 258)
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Retained process wait failed.");
        var value = new MssOwnedSnapshot { Pid=pid, BirthFileTime=born, Exited=(wait == 0) };
        if (value.Exited) {
            uint code;
            if (!GetExitCodeProcess(process, out code))
                throw new Win32Exception(Marshal.GetLastWin32Error(), "Retained exit code unavailable.");
            value.ExitCode = unchecked((int)code);
        }
        return value;
    }
    public static string Image(SafeProcessHandle process) {
        var current = Read(process);
        if (current.Exited) return null;
        uint size = 32768;
        var image = new StringBuilder((int)size);
        if (!QueryFullProcessImageNameW(process, 0, image, ref size)) return null;
        return image.ToString();
    }
}
'@
}
function Read-OwnedApp {
    if ($null -eq $script:appHandle) { throw 'No retained application handle.' }
    $current = [MssOwnedProcess]::Read($script:appHandle)
    if ($current.Pid -ne $script:receipt.app_pid -or $current.BirthFileTime -ne $script:birthFileTime) {
        throw 'Retained app PID or birth identity mismatch.'
    }
    return $current
}
function Set-OwnedImage {
    $image = [MssOwnedProcess]::Image($script:appHandle)
    if ([string]::IsNullOrEmpty($image)) { return $false }
    if ($image -ine $script:appExecutable) { throw 'App image identity mismatch.' }
    if ($script:receipt.app_image_verified -and $script:receipt.app_image -ine $image) {
        throw 'Confirmed app image changed.'
    }
    $script:receipt.app_image = $image
    $script:receipt.app_image_verified = $true
    return $true
}
function Wait-OwnedImage {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    do {
        $current = Read-OwnedApp
        if ($current.Exited) { return $false }
        if (Set-OwnedImage) { return $true }
        Start-Sleep -Milliseconds 20
    } while ($clock.ElapsedMilliseconds -lt 2000)
    return $false
}
function Confirm-OwnedApp {
    $current = Read-OwnedApp
    if ($current.Exited) { return $false }
    if (-not (Set-OwnedImage)) { throw 'Owned live app image identity is unavailable.' }
    return $true
}
function Test-OwnedVisibleWindow([int]$BudgetMilliseconds) {
    return [MssOwnedProcess]::HasVisibleWindow($script:appHandle, [uint32]$script:receipt.app_pid,
        [long]$script:receipt.app_birth_filetime, $BudgetMilliseconds)
}
function Save-OwnedExitProof {
    $current = Read-OwnedApp
    if (-not $current.Exited) { throw 'Retained owned process has not exited.' }
    $script:receipt.app_exit_code = $current.ExitCode
    $script:receipt.exit_proof = @{
        kind='retained_process_handle';pid=[int]$current.Pid
        birth_filetime=$current.BirthFileTime;exit_observed=$true
        exit_code=$current.ExitCode;image_verified=$script:receipt.app_image_verified
    }
}
function Close-OwnedApp {
    if (Confirm-OwnedApp) {
        if ($script:receipt.close_request -ne 'NOT_SENT') {
            throw 'A previous close request has already been attempted.'
        }
        if ($script:remoteCloseIdentityUnverified) {
            throw 'Owned Remote discovery changed or became unavailable; no close was sent.'
        }
        if (-not (Confirm-OwnedRemoteHelperExit) -or $script:remoteHelperReleaseFailed) {
            throw 'Previous owned Remote client cleanup is unconfirmed; no close was sent.'
        }
        $expected = $script:readyRemoteDiscovery
        if ($null -eq $expected) { throw 'Owned Remote never established readiness; no close was sent.' }
        try {
            try {
                $discovery = Read-OwnedRemoteDiscovery $expected.Path -HoldFile
                $script:remoteHelperFilePin = $discovery.File
                if ($discovery.Stamp -cne $expected.Stamp -or $discovery.Sha256 -cne $expected.Sha256) {
                    throw 'Owned Remote discovery no longer matches readiness.'
                }
            } catch {
                $script:remoteCloseIdentityUnverified = $true
            }
            if (-not (Confirm-OwnedApp)) {
                $script:receipt.cleanup = 'ALREADY_EXITED'
                Save-OwnedExitProof
                return
            }
            if ($script:remoteCloseIdentityUnverified) {
                throw 'Owned Remote discovery changed or became unavailable; no close was sent.'
            }
            # gq takes a final frame and then sends quit.
            try {
                $answer = Invoke-OwnedRemote @('gq') -DiscoveryPath $expected.Path -CloseRequest
                if ($answer.ExitCode -eq 0) {
                    $reply = ConvertFrom-Json -InputObject $answer.Output -AsHashtable
                    if ($reply -is [Collections.IDictionary] -and
                        ($reply.quit -is [int] -or $reply.quit -is [long]) -and $reply.quit -eq 1) {
                        $script:receipt.close_request = 'ACKNOWLEDGED'
                    }
                }
            } catch {
                if ($script:receipt.close_request -eq 'NOT_SENT') {
                    if (Confirm-OwnedApp) {
                        throw 'Owned Remote client refused before start; no close was sent.'
                    }
                    $script:receipt.cleanup = 'ALREADY_EXITED'
                    Save-OwnedExitProof
                    return
                }
                Write-LauncherDiagnostic ('[MSS] gq response unavailable; checking owned process exit.')
            }
        } finally {
            if (-not $script:remoteHelperPending) { Release-OwnedRemoteHelperFilePin }
        }
        if (-not $script:app.WaitForExit(8000)) {
            throw 'Owned app exit is unconfirmed after one close request.'
        }
        $script:receipt.cleanup = 'GRACEFUL'
    } else {
        $script:receipt.cleanup = 'ALREADY_EXITED'
    }
    Save-OwnedExitProof
}
function Initialize-GuestLogCapture {
    if ('MssGuestLog' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Threading.Tasks;

public sealed class MssGuestLogResult {
    public bool Drained { get; internal set; }
    public long ObservedBytes { get; internal set; }
    public long? WrittenBytes { get; internal set; } = 0;
    public long DiscardedByLimitBytes { get; internal set; }
    public string Error { get; internal set; }
}

public static class MssGuestLog {
    public static Task<MssGuestLogResult> Start(Stream source, Stream sink, int limit) =>
        Task.Run(() => DrainAsync(source, sink, limit));

    private static async Task<MssGuestLogResult> DrainAsync(Stream source, Stream sink, int limit) {
        var result = new MssGuestLogResult();
        var buffer = new byte[64 * 1024];
        bool canWrite = sink != null;
        if (!canWrite) result.Error = "LOG_OPEN_FAILED";
        while (true) {
            int count;
            try {
                count = await source.ReadAsync(buffer.AsMemory()).ConfigureAwait(false);
            }
            catch (Exception error) when (error is IOException or InvalidOperationException or NotSupportedException) {
                result.Error = result.Error ?? "LOG_READ_FAILED";
                break;
            }
            if (count == 0) {
                result.Drained = true;
                break;
            }

            int keep = (int)Math.Min(count, Math.Max(0, limit - result.ObservedBytes));
            result.ObservedBytes += count;
            result.DiscardedByLimitBytes += count - keep;
            // A full log or a broken output file cannot be allowed to fill the guest pipe.
            if (!canWrite || keep == 0) continue;
            try {
                await sink.WriteAsync(buffer.AsMemory(0, keep)).ConfigureAwait(false);
                result.WrittenBytes += keep;
            }
            catch (Exception error) when (error is IOException or InvalidOperationException or NotSupportedException or UnauthorizedAccessException) {
                canWrite = false;
                result.Error = "LOG_WRITE_FAILED";
            }
        }
        if (sink != null) {
            try {
                await sink.FlushAsync().ConfigureAwait(false);
            }
            catch (Exception error) when (error is IOException or InvalidOperationException or NotSupportedException or UnauthorizedAccessException) {
                result.WrittenBytes = null;
                result.Error = result.Error ?? "LOG_FLUSH_FAILED";
            }
        }
        return result;
    }
}
'@
}

function Start-GuestLogCapture([IO.Stream]$Source, [string]$Path, [int]$LimitBytes) {
    $options = [IO.FileStreamOptions]@{
        Mode = [IO.FileMode]::CreateNew
        Access = [IO.FileAccess]::Write
        Share = [IO.FileShare]::Read
        Options = [IO.FileOptions]::Asynchronous
        BufferSize = 1
    }
    $stream = [IO.FileStream]::new($Path, $options)
    try {
        return @{stream = $stream; task = [MssGuestLog]::Start($Source, $stream, $LimitBytes); limit_bytes = $LimitBytes}
    } catch {
        $stream.Dispose()
        throw
    }
}

function Complete-GuestLogCapture([hashtable]$Captures, [int]$WaitMilliseconds = 5000) {
    $status = 'COMPLETE'
    $streams = @{}
    $clock = [Diagnostics.Stopwatch]::StartNew()
    foreach ($name in @('stdout', 'stderr')) {
        $entry = @{
            limit_bytes = $null; observed_bytes = $null; written_bytes = $null
            discarded_by_limit_bytes = $null; unconfirmed_bytes = $null
            drained = $false; error = 'LOG_NOT_STARTED'
        }
        $capture = $Captures[$name]
        if ($null -ne $capture) {
            $entry.limit_bytes = $capture.limit_bytes
            try {
                if ($capture.task.Wait([int][Math]::Max(0, $WaitMilliseconds - $clock.ElapsedMilliseconds))) {
                    $result = $capture.task.GetAwaiter().GetResult()
                    $entry.observed_bytes = $result.ObservedBytes
                    $entry.written_bytes = $result.WrittenBytes
                    $entry.discarded_by_limit_bytes = $result.DiscardedByLimitBytes
                    if ($null -ne $result.WrittenBytes) {
                        $entry.unconfirmed_bytes = $result.ObservedBytes - $result.DiscardedByLimitBytes - $result.WrittenBytes
                    }
                    $entry.drained = $result.Drained
                    $entry.error = $result.Error
                } else {
                    $entry.error = 'LOG_DRAIN_TIMEOUT'
                }
            } catch {
                $entry.error = 'LOG_CAPTURE_FAILED'
            } finally {
                if ($null -ne $capture.stream) {
                    try { $capture.stream.Dispose() } catch {
                        if (-not $entry.error) { $entry.error = 'LOG_CLOSE_FAILED' }
                    }
                }
            }
        }
        if ($entry.error -or -not $entry.drained) {
            $status = 'INCOMPLETE'
        } elseif ($status -ne 'INCOMPLETE' -and $entry.discarded_by_limit_bytes -gt 0) {
            $status = 'TRUNCATED_BY_LIMIT'
        }
        $streams[$name] = $entry
    }
    return @{status = $status; streams = $streams}
}

function Get-LauncherFinalOutcome([hashtable]$Snapshot, [bool]$AppExited, [bool]$ServerExited, [int]$ExitCode) {
    if ($Snapshot.ContainsKey('mcp_start_attempted')) {
        $attempted = $Snapshot.mcp_start_attempted
        if ($attempted -isnot [bool] -or $Snapshot['mcp_started'] -isnot [bool] -or
            $Snapshot['mcp_exit_observed'] -isnot [bool] -or
            $attempted -ne $Snapshot.mcp_started -or $attempted -ne $Snapshot.mcp_exit_observed -or
            ($attempted -and $Snapshot['mcp_exit_code'] -isnot [int]) -or
            (-not $attempted -and $null -ne $Snapshot['mcp_exit_code'])) {
            return @{status = 'CLEANUP_PENDING'; cleanup = 'CLEANUP_PENDING'; exit_code = 1}
        }
    }
    # A final pre-start refusal has no guest exit to observe.
    if (-not $AppExited -and $ServerExited -and $ExitCode -ne 0 -and $Snapshot.remote_cleanup -eq 'REMOVED' -and
        $Snapshot['app_start_attempted'] -is [bool] -and -not $Snapshot.app_start_attempted -and
        $Snapshot['process_started'] -is [bool] -and -not $Snapshot.process_started -and
        $Snapshot['mcp_started'] -is [bool] -and -not $Snapshot.mcp_started -and
        $Snapshot['remote_helper_exit_confirmed'] -eq $true -and $Snapshot['remote_helper_release_failed'] -eq $false -and
        -not $Snapshot.startup_qualified) {
        return @{status = 'FAILED_CLOSED'; cleanup = 'APP_START_NOT_ATTEMPTED'; exit_code = $ExitCode}
    }
    # Process exit proof remains independent of log completeness.
    if (-not ($AppExited -and $ServerExited -and $Snapshot.remote_cleanup -eq 'REMOVED') -or
        $Snapshot['remote_helper_exit_confirmed'] -eq $false -or $Snapshot['remote_helper_release_failed'] -eq $true) {
        return @{status = 'CLEANUP_PENDING'; cleanup = 'CLEANUP_PENDING'; exit_code = 1}
    }
    if ($Snapshot.log_capture -ne 'COMPLETE') { $ExitCode = 1 }
    $status = if ($Snapshot.startup_qualified -and $ExitCode -eq 0) { 'CLOSED' } else { 'FAILED_CLOSED' }
    return @{status = $status; cleanup = $Snapshot.cleanup; exit_code = $ExitCode}
}

function Write-Receipt {
    $path = Join-Path $script:sessionDirectory 'session.json'
    $temporary = Join-Path $script:sessionDirectory ('session-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    $snapshot = $script:receipt.Clone()
    $snapshot.receipt_revision = $script:receipt.receipt_revision + 1
    $bytes = [Text.Encoding]::UTF8.GetBytes(($snapshot | ConvertTo-Json -Depth 8) + [Environment]::NewLine)
    $created = $false
    try {
        $stream = [IO.File]::Open($temporary, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        $created = $true
        try {
            $stream.Write($bytes, 0, $bytes.Length)
        } finally {
            $stream.Dispose()
        }
        # Replace within this directory only. A short-lived reader may deny
        # delete sharing on Windows. Never fall back to truncating session.json.
        $clock = [Diagnostics.Stopwatch]::StartNew()
        while ($true) {
            try {
                [IO.File]::Move($temporary, $path, $true)
                $created = $false
                break
            } catch {
                $cause = $_.Exception.GetBaseException()
                $win32 = $cause.HResult -band 0xffff
                if ($win32 -notin @(5, 32, 33) -or $clock.ElapsedMilliseconds -ge 500) { throw }
                Start-Sleep -Milliseconds 20
            }
        }
        $script:receipt.receipt_revision = $snapshot.receipt_revision
    } finally {
        if ($created) { [IO.File]::Delete($temporary) }
    }
}

$appPin = $null
$stdoutSink = $null
$remotePin = $null
$app = $null
$appHandle = $null
$launcherProcess = $null
$birthFileTime = $null
$server = $null
$mcpStartAttempted = $false
$remoteHelper = $null
$remoteHelperPending = $false
$remoteHelperReleaseFailed = $false
$remoteHelperFilePin = $null
$remoteCloseIdentityUnverified = $false
$readyRemoteDiscovery = $null
$remoteDirectory = $null
$appStartAttempted = $false
$appExitConfirmed = $false
$guestLogs = @{}
$exitCode = 1
try {
    Initialize-OwnedProcessInterop
    # The router supplies this only to the launcher. Keep direct validation without a pin supported.
    $pinName = 'MSS_EXPECTED_PROFILE_SHA256'
    $launcherEnvironment = [Environment]::GetEnvironmentVariables([EnvironmentVariableTarget]::Process)
    $pinSupplied = $launcherEnvironment.Contains($pinName)
    $expectedProfileDigest = $launcherEnvironment[$pinName]
    if ($pinSupplied) {
        Remove-Item -LiteralPath "Env:$pinName"
        if ($expectedProfileDigest -cnotmatch '\A[0-9A-Fa-f]{64}\z') {
            throw 'Invalid expected profile SHA-256.'
        }
    }
    $profilePath = Resolve-LocalPath $Profile $false
    $profileBytes = Read-BoundedLocalBytes $profilePath 2MB
    $profileDigest = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($profileBytes))
    if ($pinSupplied -and -not [string]::Equals($profileDigest, $expectedProfileDigest, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Expected profile SHA-256 mismatch.'
    }
    $configuration = [Text.Encoding]::UTF8.GetString($profileBytes) | ConvertFrom-Json -AsHashtable -NoEnumerate
    if ($configuration -isnot [Collections.IDictionary]) { throw 'Profile must be a JSON object.' }
    if (($configuration.schema_version -isnot [long] -and $configuration.schema_version -isnot [int]) -or
        $configuration.schema_version -ne 1) { throw 'Unsupported profile schema.' }
    foreach ($key in @('id','admission','makepad_revision','app_executable','app_sha256',
        'remote_executable','remote_sha256','working_directory','session_root')) {
        if ($configuration[$key] -isnot [string] -or [string]::IsNullOrWhiteSpace($configuration[$key])) {
            throw ('Missing or incorrectly typed profile field: ' + $key)
        }
    }
    if ($configuration.id -cnotmatch '^[a-z][a-z0-9_-]{0,63}$') { throw 'Invalid application profile ID.' }
    if ($configuration.admission -ne 'TRUSTED_DEVELOPMENT') { throw 'BLOCKED: application is not admitted.' }
    if ($configuration.remote_supported -isnot [bool] -or $configuration.hidden_native_supported -isnot [bool] -or
        $configuration.remote_supported -ne $true -or $configuration.hidden_native_supported -ne $true) {
        throw 'BLOCKED: Remote and native hidden mode must be source-qualified before execution.'
    }
    if ($configuration.makepad_revision -notmatch '^[a-fA-F0-9]{40}$') { throw 'Exact Makepad revision is required.' }
    $launchMode = Get-LaunchMode $configuration
    if ($launchMode -ceq 'visible' -and
        (-not $pinSupplied -or $configuration['visible_native_supported'] -isnot [bool] -or
            -not $configuration['visible_native_supported'])) {
        throw 'BLOCKED: native visible mode requires an admitted, digest-pinned profile.'
    }
    $appExecutable = Resolve-LocalPath $configuration.app_executable $false
    $remoteExecutable = Resolve-LocalPath $configuration.remote_executable $false
    $workingDirectory = Resolve-LocalPath $configuration.working_directory $true
    $sessionRoot = Resolve-LocalPath $configuration.session_root $true
    $appArguments = @('--remote')
    if ($configuration.ContainsKey('app_arguments')) {
        if ($configuration.app_arguments -isnot [Collections.IList]) { throw 'App arguments must be an array.' }
        foreach ($argument in $configuration.app_arguments) {
            if ($argument -isnot [string] -or $argument.Contains([char]0)) { throw 'App arguments must be literal strings.' }
            if ($argument -match '^--(remote|stdin-loop)(=|$)') { throw 'Reserved launch argument.' }
            $appArguments += $argument
        }
    }
    if (-not $IsWindows) { throw 'This launcher is qualified for native Windows only.' }
    # Deny executable write/delete while this launcher retains the admitted files.
    $appPin = Open-PinnedExecutable $appExecutable $configuration.app_sha256
    $remotePin = Open-PinnedExecutable $remoteExecutable $configuration.remote_sha256
    if ($ValidateOnly) {
        @{status='VALIDATED';id=$configuration.id;makepad_revision=$configuration.makepad_revision} |
            ConvertTo-Json -Compress
        $exitCode = 0
    } else {
        Initialize-GuestLogCapture
        $launcherProcess = [Diagnostics.Process]::GetCurrentProcess()
        $launcherState = [MssOwnedProcess]::Read($launcherProcess.SafeHandle)
        $launcherImage = [MssOwnedProcess]::Image($launcherProcess.SafeHandle)
        if ([string]::IsNullOrEmpty($launcherImage)) { throw 'Launcher process identity unavailable.' }
        $sessionId = [Guid]::NewGuid().ToString('N')
        $sessionDirectory = Join-Path $sessionRoot ($configuration.id + '-' + $sessionId)
        [void][IO.Directory]::CreateDirectory($sessionDirectory)
        $receipt = @{
            schema_version=1;receipt_revision=0;session_id=$sessionId;profile_id=$configuration.id
            profile_sha256=$profileDigest;launch_mode=$launchMode;window_visibility=$null
            makepad_revision_declared=$configuration.makepad_revision
            app_sha256=$configuration.app_sha256;remote_sha256=$configuration.remote_sha256
            started_utc=[DateTime]::UtcNow.ToString('o');status='STARTING'
            cleanup='NOT_RUN';close_request='NOT_SENT';mcp_exit_code=$null;app_exit_code=$null
            log_capture='NOT_RUN';guest_log_capture=$null
            remote_directory=$null;remote_cleanup='NOT_RUN'
            app_pid=$null;app_birth_utc=$null;app_birth_filetime=$null
            app_image_expected=$appExecutable;app_image=$null;app_image_verified=$false
            launch_intent_utc=[DateTime]::UtcNow.ToString('o');process_started=$false
            startup_qualified=$false;exit_proof=$null;mcp_started=$false;mcp_exit_observed=$false
            launcher_pid=[int]$launcherState.Pid;launcher_birth_filetime=$launcherState.BirthFileTime
            launcher_birth_utc=[DateTime]::FromFileTimeUtc($launcherState.BirthFileTime).ToString('o')
            launcher_image=$launcherImage;launcher_image_sha256=(Get-FileHash -LiteralPath $launcherImage -Algorithm SHA256).Hash
            launcher_script_path=$PSCommandPath;launcher_script_sha256=(Get-FileHash -LiteralPath $PSCommandPath -Algorithm SHA256).Hash
            limitations=@('trusted development only','same-user OS isolation NOT_VERIFIED',
                'supervisor crash cleanup NOT_VERIFIED','descendant containment NOT_VERIFIED',
                'filesystem/network confinement and aggregate runtime storage quotas NOT_IMPLEMENTED')
        }
        $remoteDirectory = New-OwnedRemoteDirectory $sessionId
        $receipt.remote_directory = $remoteDirectory
        $receipt.remote_cleanup = 'IN_USE'
        # Persist launch intent before Process.Start. A PID alone never grants cleanup authority.
        Write-Receipt
        $appInfo = New-AppChildInfo $appExecutable $appArguments $launchMode
        [MssOwnedProcess]::RequirePinnedExecutableAtPath($appPin, $appInfo.FileName)
        $appStartAttempted = $true
        $app = [Diagnostics.Process]::Start($appInfo)
        $appHandle = $app.SafeHandle
        $created = [MssOwnedProcess]::Read($appHandle)
        $birthFileTime = $created.BirthFileTime
        $receipt.process_started = $true
        $receipt.app_pid = [int]$created.Pid
        $receipt.app_birth_filetime = $birthFileTime
        $receipt.app_birth_utc = [DateTime]::FromFileTimeUtc($birthFileTime).ToString('o')
        Write-Receipt
        $app.StandardInput.Close()
        $guestLogLimitBytes = 2MB
        $logOpenFailed = $false
        foreach ($name in @('stdout','stderr')) {
            $reader = if ($name -eq 'stdout') { $app.StandardOutput } else { $app.StandardError }
            try {
                $guestLogs[$name] = Start-GuestLogCapture $reader.BaseStream (Join-Path $sessionDirectory ('app-' + $name + '.log')) $guestLogLimitBytes
            } catch {
                $logOpenFailed = $true
                $guestLogs[$name] = @{
                    stream = $null; limit_bytes = $guestLogLimitBytes
                    task = [MssGuestLog]::Start($reader.BaseStream, $null, $guestLogLimitBytes)
                }
            }
        }
        if ($logOpenFailed) { throw 'Owned guest logs could not be created.' }
        if (-not (Wait-OwnedImage)) {
            throw 'Owned app exited or image identity was unavailable within 2000 ms; no Remote request was sent.'
        }
        Write-Receipt
        $discoveryPath = Join-Path $remoteDirectory ('makepad-remote-' + $app.Id + '.json')
        $readinessBudgetMilliseconds = 30000
        $readinessClock = [Diagnostics.Stopwatch]::StartNew()
        $ready = $false
        while ($readinessClock.ElapsedMilliseconds -lt $readinessBudgetMilliseconds) {
            if (-not (Confirm-OwnedApp)) { throw 'Owned app exited before readiness.' }
            if (Test-Path -LiteralPath $discoveryPath) {
                $discoverySnapshot = Read-OwnedRemoteDiscovery $discoveryPath
                $discovery = $discoverySnapshot.Record
                $appImageName = [IO.Path]::GetFileName($appExecutable)
                if (-not (Test-OwnedRemoteProcess $discovery $app.Id $appImageName) -or
                    $discovery['socket'] -isnot [string] -or
                    $discovery['socket'] -cnotmatch '\Atcp:127\.0\.0\.1:[0-9]+\z' -or
                    $discovery['token'] -isnot [string] -or
                    $discovery['token'] -cnotmatch '\A[0-9a-f]{64}\z') { throw 'Discovery did not match the owned app.' }
                $remaining = $readinessBudgetMilliseconds - $readinessClock.ElapsedMilliseconds
                if ($remaining -le 0) { break }
                $replyBudget = [int][Math]::Min(10000, $remaining)
                $answer = Invoke-OwnedRemote @('status') -DiscoveryPath $discoveryPath -ReplyTimeoutMilliseconds $replyBudget
                if ($answer.ExitCode -eq 0) {
                    foreach ($line in ($answer.Output -split "\r?\n")) {
                        if ($line.StartsWith('{')) {
                            $state = ConvertFrom-Json -InputObject $line -AsHashtable -NoEnumerate
                            if ((Test-OwnedRemoteProcess $state $app.Id $appImageName) -and
                                (Test-OwnedRemoteWindows $state['w'])) {
                                try {
                                    $currentDiscovery = Read-OwnedRemoteDiscovery $discoveryPath
                                    if ($currentDiscovery.Stamp -cne $discoverySnapshot.Stamp -or
                                        $currentDiscovery.Sha256 -cne $discoverySnapshot.Sha256) {
                                        throw 'Owned Remote discovery changed during status.'
                                    }
                                } catch {
                                    # A fresh helper would resolve discovery again during cleanup.
                                    $script:remoteCloseIdentityUnverified = $true
                                    throw
                                }
                                if (-not (Confirm-OwnedApp)) { throw 'Owned app exited before readiness.' }
                                # An exact witness can still support teardown after admission expires.
                                $script:readyRemoteDiscovery = @{
                                    Path = $discoveryPath; Stamp = $currentDiscovery.Stamp; Sha256 = $currentDiscovery.Sha256
                                }
                                if ($launchMode -ceq 'visible') {
                                    $visibilityBudget = $readinessBudgetMilliseconds - $readinessClock.ElapsedMilliseconds
                                    if ($visibilityBudget -le 0 -or -not (Test-OwnedVisibleWindow ([int]$visibilityBudget))) {
                                        break
                                    }
                                    if (-not (Confirm-OwnedApp)) { throw 'Owned app exited before readiness.' }
                                }
                                $ready = $readinessClock.ElapsedMilliseconds -lt $readinessBudgetMilliseconds
                                break
                            }
                        }
                    }
                }
                if ($ready) { break }
            }
            $remaining = $readinessBudgetMilliseconds - $readinessClock.ElapsedMilliseconds
            if ($remaining -le 0) { break }
            Start-Sleep -Milliseconds ([int][Math]::Min(100, $remaining))
        }
        if (-not $ready -or $readinessClock.ElapsedMilliseconds -ge $readinessBudgetMilliseconds) {
            throw 'BLOCKED: owned app Remote/window readiness was not established.'
        }
        $receipt.remote_discovery_sha256 = $script:readyRemoteDiscovery.Sha256
        if ($launchMode -ceq 'visible') { $receipt.window_visibility = 'VISIBLE_AT_READY' }
        $receipt.status = 'READY'
        $receipt.startup_qualified = $true
        Write-Receipt
        Write-LauncherDiagnostic ('[MSS] Profile ' + $configuration.id + '; session ' + $sessionId + '; owned pid ' + $app.Id)
        # Copy raw bytes: no PowerShell text pipeline or JSON-RPC implementation.
        # Console's output stream suppresses broken-pipe errors on Windows.
        # FileStream over the same inherited stdout handle preserves disconnect errors.
        Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class MssMcpStdout {
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern IntPtr GetStdHandle(int name);
    public static Stream Open() {
        return new FileStream(new SafeFileHandle(GetStdHandle(-11), false), FileAccess.Write, 1, false);
    }
}
'@
        $stdoutSink = [MssMcpStdout]::Open()
        $serverInfo = New-ChildInfo $remoteExecutable @('mcp',[string]$app.Id) $true
        $serverInfo.RedirectStandardInput = $true
        [MssOwnedProcess]::RequirePinnedExecutableAtPath($remotePin, $serverInfo.FileName)
        $mcpStartAttempted = $true
        $server = [Diagnostics.Process]::Start($serverInfo)
        if ($null -eq $server) { throw 'Owned MCP client identity is unavailable.' }
        $receipt.mcp_started = $true
        [void]$server.SafeHandle
        $mcpInputWriteTimeoutMilliseconds = 15000
        $inputRelay = [MssMcpInputRelay]::new([Console]::OpenStandardInput(), $server.StandardInput.BaseStream,
            $mcpInputWriteTimeoutMilliseconds)
        $inputPump = $inputRelay.Completion
        $outputPump = $server.StandardOutput.BaseStream.CopyToAsync($stdoutSink)
        $errorPump = $server.StandardError.BaseStream.CopyToAsync([Console]::OpenStandardError())
        # Leave room for the retained process cleanup inside the router's separate 60-second wait.
        $mcpEofTimeoutMilliseconds = 15000
        $mcpEofClock = $null
        while ($true) {
            $waitMilliseconds = 100
            if ($null -ne $mcpEofClock) {
                $remaining = $mcpEofTimeoutMilliseconds - $mcpEofClock.ElapsedMilliseconds
                $waitMilliseconds = [int][Math]::Max(0, [Math]::Min(100, $remaining))
            }
            $clientExited = $server.WaitForExit($waitMilliseconds)
            if ($inputRelay.WriteTimedOut()) {
                throw 'MCP input write timed out; mutation outcome may be OUTCOME_UNKNOWN; no replay.'
            }
            if ($inputPump.IsFaulted -or $inputPump.IsCanceled) {
                throw 'MCP input transport lost; mutation outcome may be OUTCOME_UNKNOWN; no replay.'
            }
            if ($clientExited) {
                $inputRelay.StopForwarding()
                break
            }
            if ($outputPump.IsFaulted -or $outputPump.IsCanceled -or $errorPump.IsFaulted -or $errorPump.IsCanceled) {
                throw 'MCP output transport lost; mutation outcome may be OUTCOME_UNKNOWN; no replay.'
            }
            if ($waitMilliseconds -eq 0) {
                throw 'Owned MCP client did not exit after stdin EOF; mutation outcome may be OUTCOME_UNKNOWN; no replay.'
            }
            if ($null -eq $mcpEofClock -and $inputPump.IsCompleted) {
                [void]$inputPump.GetAwaiter().GetResult()
                $server.StandardInput.Close()
                $mcpEofClock = [Diagnostics.Stopwatch]::StartNew()
            }
            if ((Read-OwnedApp).Exited) {
                $receipt.status = 'FAIL_APP_EXIT'
                $server.Kill()
                if (-not $server.WaitForExit(5000)) { throw 'Owned MCP client exit is unavailable.' }
                throw 'App exited while MCP was active; no request is replayed.'
            }
        }
        foreach ($pump in @($outputPump,$errorPump)) {
            if (-not $pump.Wait(5000)) { throw 'MCP output transfer did not finish.' }
        }
        if ($inputRelay.HasUnconfirmedWrite() -or $inputPump.IsFaulted -or $inputPump.IsCanceled) {
            throw 'MCP input unconfirmed at client exit; mutation outcome may be OUTCOME_UNKNOWN; no replay.'
        }
        $receipt.mcp_exit_code = $server.ExitCode
        $receipt.mcp_exit_observed = $true
        $exitCode = $server.ExitCode
        $receipt.status = if ($exitCode -eq 0) { 'MCP_EXITED' } else { 'FAIL_MCP_EXIT' }
    }
} catch {
    Write-LauncherDiagnostic ('[MSS] ' + $_.Exception.Message)
    if (Get-Variable receipt -ErrorAction SilentlyContinue) { $receipt.status = 'FAIL'; $receipt.error = $_.Exception.Message }
    $exitCode = 1
} finally {
    $serverExitConfirmed = -not $mcpStartAttempted
    if ($server) {
        try {
            if (-not $server.HasExited) {
                $server.Kill()
                if (-not $server.WaitForExit(5000)) { throw 'Owned MCP client did not exit after termination.' }
                $exitCode = 1
            }
            if (-not $server.HasExited) { throw 'Owned MCP client exit is unavailable.' }
            $receipt.mcp_exit_code = $server.ExitCode
            $receipt.mcp_exit_observed = $true
            $serverExitConfirmed = $true
        } catch {
            Write-LauncherDiagnostic ('[MSS] MCP cleanup: ' + $_.Exception.Message)
            $exitCode = 1
        }
    }
    if ($app) {
        try {
            Close-OwnedApp
            $appExitConfirmed = $true
            if ($receipt.app_exit_code -ne 0) { $exitCode = 1 }
        } catch {
            Write-LauncherDiagnostic ('[MSS] Cleanup: ' + $_.Exception.Message)
            $receipt.cleanup = 'CLEANUP_PENDING'
            $exitCode = 1
        }
        $capture = Complete-GuestLogCapture $guestLogs
        $receipt.log_capture = $capture.status
        $receipt.guest_log_capture = $capture.streams
        if (-not $appExitConfirmed) {
            # Log drainage can outlast the first close observation. Query only the retained handle.
            try {
                Save-OwnedExitProof
                $receipt.cleanup = 'EXIT_OBSERVED_AFTER_LOG_DRAIN'
                $appExitConfirmed = $true
            } catch {
                Write-LauncherDiagnostic ('[MSS] Final owned app exit observation: ' + $_.Exception.Message)
            }
        }
    }
    $remoteHelperExitConfirmed = Confirm-OwnedRemoteHelperExit
    if ($remoteDirectory) {
        $receipt.remote_cleanup = 'CLEANUP_PENDING'
        if ($serverExitConfirmed -and $remoteHelperExitConfirmed -and -not $remoteHelperReleaseFailed -and
            ($appExitConfirmed -or -not $appStartAttempted)) {
            try {
                Clear-OwnedRemoteDirectory $remoteDirectory
                $receipt.remote_cleanup = 'REMOVED'
            } catch {
                Write-LauncherDiagnostic ('[MSS] Owned Remote temp cleanup failed; see the session receipt.')
                $exitCode = 1
            }
        }
    }
    if (Get-Variable receipt -ErrorAction SilentlyContinue) {
        # If Process.Start failed without a retained handle, exit remains unconfirmed.
        $receipt.app_start_attempted = $appStartAttempted
        $receipt.mcp_start_attempted = $mcpStartAttempted
        $receipt.remote_helper_exit_confirmed = $remoteHelperExitConfirmed
        $receipt.remote_helper_release_failed = $remoteHelperReleaseFailed
        $finalOutcome = Get-LauncherFinalOutcome $receipt $appExitConfirmed $serverExitConfirmed $exitCode
        $receipt.status = $finalOutcome.status
        $receipt.cleanup = $finalOutcome.cleanup
        $exitCode = $finalOutcome.exit_code
        $receipt.launcher_exit_code = $exitCode
        $receipt.completed_utc = [DateTime]::UtcNow.ToString('o')
        try { Write-Receipt }
        catch { Write-LauncherDiagnostic ('[MSS] Final receipt could not be written.'); $exitCode = 1 }
    }
    foreach ($resource in @($server,$app,$remoteHelper,$remoteHelperFilePin,$remotePin,$appPin,$stdoutSink,$launcherProcess)) {
        if ($null -ne $resource) { try { $resource.Dispose() } catch { $exitCode = 1 } }
    }
}
exit $exitCode
