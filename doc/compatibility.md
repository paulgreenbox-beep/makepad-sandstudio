# Makepad and runtime compatibility

## Windows preview pins

| Role | Revision or prerequisite | Scope |
| --- | --- | --- |
| MSS source preview | `release/0.1.0-preview.1`, baseline `04ea3c52d5777adcbd9e36f0bf18572836d1d120` | Windows developer preview. [Source baseline](https://github.com/paulgreenbox-beep/makepad-sandstudio/tree/04ea3c52d5777adcbd9e36f0bf18572836d1d120) |
| Desktop Makepad | `130be1d0318adcf69453d925342607466353152c` | Cargo pin for `makepad-widgets`; `2.0.0` is the crate version. [Manifest](../MSS_Desktop/Cargo.toml) · [Lockfile](../Cargo.lock) |
| Tested external RudraOffice guest and Remote | Makepad `work` revision `2271c0eb350cedd497c84373f17ad2b0b662cb72`, exact per-EXE SHA-256 in test evidence | External guest admission. Other builds, including AI CAD and optional workers, have separate profile/configuration contracts and coverage. [Native launcher](../MSS_MCP/tools/Start-MakepadMcp.ps1) · [Testing](testing.md) |
| Desktop build | Native Windows x64, MSVC, Windows SDK, tested Rust `1.97.1` | Build tooling. [Build instructions](../BUILDING.md) |
| Router and launcher | External CPython `3.12+`, PowerShell `7.4+` | Router uses the Python standard library. PowerShell and launcher are pinned in the profile catalog. The local MSI prerequisite candidate was exercised with standalone CPython `3.14.10` and PowerShell `7.6.10`. [Configuration](../CONFIGURATION.md) |
| Recording handoff | Operator-installed, authenticated Codex CLI | Optional. The dev delivery test used `0.167.0-alpha.4.1`; compatibility with other versions is unverified. [Handoff implementation](../MSS_Desktop/src/codex_handoff.rs) |

Desktop's Cargo pin and a guest's declared Makepad revision are separate. Match the native Remote executable to the guest that produced its discovery and protocol. A branch name, a crate version or a successful compile does not establish guest protocol or capability compatibility.

## Native guest transport

The active Windows launch starts the admitted guest with `--remote` and hidden mode. The guest provides per-session discovery with a loopback TCP address and token. MSS validates the receipt and discovery, calls the official `makepad-remote app <pid> status`, then uses the official client in `makepad-remote mcp <pid>` stdio mode. A directly attached participant uses the same native app and has a separate client. [Launcher](../MSS_MCP/tools/Start-MakepadMcp.ps1) · [Router](../MSS_MCP/tools/mss_universal.py) · [Pinned Makepad Remote source](https://github.com/makepad/makepad/blob/2271c0eb350cedd497c84373f17ad2b0b662cb72/libs/remote/src/carrier/unix.rs)

The optional if_user_seq input guard accepts exact JSON integers from 0 through 2^63-1. This matches the signed integer parser in the pinned 2271c0e Remote MCP client. The guest activity result may report an unsigned 64-bit counter in its native response text. MSS retains that value when reporting stale activity. Clients must preserve exact integer encoding when forwarding a guard. [Pinned MCP parser path](https://github.com/makepad/makepad/blob/2271c0eb350cedd497c84373f17ad2b0b662cb72/libs/remote/src/mcp.rs#L84-L93) · [Pinned integer parser](https://github.com/makepad/makepad/blob/2271c0eb350cedd497c84373f17ad2b0b662cb72/libs/strict_json/src/lib.rs#L376-L385)

Earlier Makepad HTTP research and any Desktop-side test inspection endpoint describe different surfaces. The old HTTP guest path is historical guidance. Native capture sends guest-rendered PNGs for decoding by Desktop. Hosted child surfaces and Linux GPU sharing remain separate research paths. [Historical source research](history/initial-architecture/compatibility.md)

## Scaled capture

A retained `mss_grab` with `scale != 1` verifies the selected app and window, the actual PNG dimensions, its bytes and the output budget. Independently matching the requested scale to the original native raster remains `NOT_VERIFIED`. A geometry-bearing preview for addressed coordinates uses the existing `scale=1` geometry contract. [Capture admission](../MSS_MCP/tools/mss_universal.py#L2214) · [Scaled and legacy fixture](../MSS_MCP/tests/test_mss_resize.py#L2082)

At Makepad `2271c0eb350cedd497c84373f17ad2b0b662cb72`, normal scaling rounds positive products from the actual source raster. Window status reports a separately rounded layout and DPI estimate. The raw encoder can halve the raster under the shared allocation budget and adjust the output scale. Its frame records carry the output dimensions and capture kind. Exact scale verification would require an observation bound to the same source raster and effective scaling decision. [Status](https://github.com/makepad/makepad/blob/2271c0eb350cedd497c84373f17ad2b0b662cb72/platform/src/remote_core.rs#L872-L905) · [Encoder fallback](https://github.com/makepad/makepad/blob/2271c0eb350cedd497c84373f17ad2b0b662cb72/platform/src/remote_core.rs#L245-L300) · [Normal scaling](https://github.com/makepad/makepad/blob/2271c0eb350cedd497c84373f17ad2b0b662cb72/platform/src/remote_core.rs#L1371-L1388) · [Frame header](https://github.com/makepad/makepad/blob/2271c0eb350cedd497c84373f17ad2b0b662cb72/platform/src/remote_core.rs#L1517-L1527)

## External read-only adapter

An operator can admit a separately supplied ONLYOFFICE adapter in the local
catalog with `kind: onlyoffice` and `access: read-only`. The existing
`mss_launch_app` route uses that profile through the same pinned launcher. MSS
reads at most 2 MiB plus one byte from the admitted bootstrap file and refuses
files over 2 MiB before compiling source or starting fixture setup. It verifies
the SHA-256 of the exact bytes passed to the compiler. The integration config
remains SHA-256 pinned and must identify the admitted launcher and PowerShell. This adapter
uses the existing fixture contract and has no dynamic build registry. The
distribution supplies no external adapter or admitted profile. If preparation is
refused before launch, MSS records the fixture exit independently. A missing
exit proof remains CLEANUP_PENDING. If only the report write fails, explicit
cleanup recheck can record the observed exit without running teardown again.
Desktop has no dedicated ONLYOFFICE launch tab. The synthetic regression
covers catalog admission, the staged profile and fixture teardown. Actual
ONLYOFFICE launch and UI behavior remain `NOT_VERIFIED`.
[Catalog integration](../MSS_MCP/tools/mss_profiles.py) · [Published catalog example](../MSS_MCP/profiles/apps.example.json) · [Desktop profile routing](../MSS_Desktop/src/main.rs) · [Synthetic verification](../MSS_MCP/tests/test_mss_onlyoffice_compatibility.py)

## Evidence and change policy

- Record source revision and app/Remote executable hashes when admitting a new guest. Verify discovery and identity, the advertised tool set, addressed input/resize where enabled, a real native frame and owned closure on that exact build.
- Record and independently test changes to pinned dependencies, declared features, supported operating systems, package assets or resource lookup. The original RC2 payload omits its font files; same-host runtime verification does not establish clean-machine portability. [Limitations](../KNOWN_LIMITATIONS.md)
- The earlier Toolkit, Script API and Scheduler research remains reference material. Current MSS verification uses its own regressions and applicable official Makepad UI tests. Full Toolkit parity remains unverified. [Current checks](testing.md) · [Historical test plan](history/initial-architecture/testing.md)

## Consolidated Windows line

The shipped Preview.2 commit is b27262979d995160108325a4e0e9d1efd3e6f12a. The integration keeps all 35 names and existing input fields from the earlier running server and all 39 from Preview.2. The 40th tool is the bounded owner sequence. The additional launch_mode and include_binding fields are optional. [Exact catalog and per-tool schema comparison](mcp-catalog.json)

The historical independent Rust and Linux lines have their own acceptance. The Windows Desktop pin and the native guest/Remote pin are unchanged. Explorer is an admitted external program. The source branch does not distribute an installer or a guest executable.
