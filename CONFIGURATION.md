# Configure the Windows preview

## 1. Choose the source or installed layout

| Layout | Program root | Default data root |
| --- | --- | --- |
| Source build in the default Cargo target tree | Workspace containing `MSS_MCP/tools/mss_universal.py` | Workspace |
| Installed MSI | Directory beside `mss-desktop.exe`, with `MSS_MCP/tools` beside it | `%LOCALAPPDATA%\Makepad SandStudio` for Desktop and standalone MCP |

Set `MSS_DATA_ROOT` to an absolute local data directory. The Windows launcher uses a separate per-launch directory for Makepad Remote discovery. Give Desktop and each AI Direct connection the same value to use the same catalog and share instances. With no data override, Desktop and standalone MCP use the selected program root when it contains the source checkout markers. A packaged runtime uses the per-user default. Windows data roots use a normal absolute drive path with ordinary directory components. If there is no supported default, set the explicit root. `MSS_RUNTIME_ROOT` is an optional absolute program-root override for Desktop. Keep data outside the installed program directory and out of Git. [Runtime paths](MSS_Desktop/src/runtime_paths.rs) · [Router startup](MSS_MCP/tools/mss_universal.py)

Each MCP connection reserves up to 32 stderr log pairs for additional Remote clients. Owned observation clients and participant clients share that allowance on the same connection. A reservation can leave a log without a completed sidecar if startup fails. After the allowance is exhausted, additional clients send stderr to Windows NUL and continue to use the regular MCP transport and lifecycle checks. The live `direct_peer_logs` object in `mss_server_info` reports the limit, reserved slots and attempts without stderr retention. The launcher and guest stream logs retain their existing limits. A new connection has a fresh allowance, and existing retained files remain available.

Set `MSS_MIN_FREE_BYTES` in the environment used to start Desktop or a standalone MSS stdio connection to enable a free-space floor on the local volume containing `MSS_DATA_ROOT`. Use 1–19 decimal digits in bytes. An unset value or `0` disables the floor. The started connection reports its value as `minimum_free_bytes` in `mss_server_info`. New launches, new attachments and retained `mss_grab` and `mss_resize` requests return `STORAGE_PRESSURE` below the floor or `STORAGE_UNVERIFIED` when measurement fails. New launches require the configured floor plus 6 MiB for retained stderr from the launcher and stdout and stderr from the guest. This allowance covers the three log payloads. Receipts, other launch writes and filesystem allocation can consume additional space. An early refusal returns `NOT_DISPATCHED` before creating an attachment membership, starting a launcher or client, or sending a GUI request. After reading window geometry, retained `mss_grab` and `mss_resize` check the free space on the volume of the admitted artifact directory again. A refused retained grab sends no capture and returns `NOT_DISPATCHED`. A refusal before a retained resize mutation or same-size capture finishes its FIFO ticket as `FAILED / NOT_APPLIED`. After dispatching a retained resize, MSS checks free space again before requesting the retained PNG. If it refuses there, no capture is sent, the unused capture attempt is released, and the resize remains `OUTCOME_UNKNOWN`. A compact resize that changes geometry checks the same floor after observing the current window and before dispatch. It returns `STORAGE_PRESSURE` or `STORAGE_UNVERIFIED` as a failed FIFO ticket with effect `NOT_APPLIED` and keeps the existing preview files. Desktop verifies the operation receipt and continues with passive frames for that requested size. The view displays the storage reason, preserves an active recording and withholds coordinate input until a verified mapped frame is available. A different viewport size can request a new resize. Passive compact capture, same-size compact resize, status and cleanup keep their regular rules. Set the floor from observed cleanup and evidence costs. Desktop Start and manual Screenshot check available bytes before requesting guest evidence. The check uses the recording root for Start and a standalone Screenshot. A Screenshot inside an active recording checks that recording's directory. Before saving a manual Screenshot, Desktop rechecks available bytes for the PNG and its journal entry or manifest. A refusal leaves the current recording and any retained Router capture intact. Each recorded action checks the logical size of its serialized journal line before appending. If that check refuses the line, Desktop counts the missing entry and attempts terminal finalization with the storage reason. The input result is reported separately and the action is never retried by recording. Before saving optional after PNG and tree files, Desktop checks the available bytes for those files and the terminal journal entry budget. A refusal records its reason in the terminal entry and leaves earlier evidence intact. Stop and cleanup can still write the terminal entry without optional files. Desktop Prepare checks the actual export volume before creating the package directory. It adds the logical bytes of the selected files and manifest to the requested headroom. Insufficient space returns `STORAGE_PRESSURE`, and a failed measurement returns `STORAGE_UNVERIFIED`. The source recording and earlier packages remain available. The checks sample available space at admission. Concurrent writers and filesystem allocation can consume the remaining headroom. Before creating the handoff attempt directory, Desktop checks its destination volume for the configured floor plus the exact logical bytes of the manifest, receipt schema and selected PNGs. A refusal returns `BLOCKED` with `STORAGE_PRESSURE` or `STORAGE_UNVERIFIED` before CLI dispatch. An existing attempt keeps `OUTCOME_UNKNOWN`. Recording writes and later CLI output have their own limits.

With `MSS_MIN_FREE_BYTES` enabled, additional Remote clients check the volume of their log directory for the floor plus the 2 MiB stderr payload limit. Below that threshold or when the measurement is unavailable, the client starts with stderr discarded and uses the normal protocol and cleanup. `attempts_without_stderr_retention` includes those starts. They consume no retained slot and preserve older logs.

When the floor is enabled, `mss_activate_build` samples the registry volume before creating its temporary replacement and samples the evidence volume before writing the verification record. Each check includes the exact serialized bytes for that write in addition to the configured headroom. Insufficient or unmeasurable space finishes the activation as `FAILED / NOT_APPLIED` with `STORAGE_PRESSURE` or `STORAGE_UNVERIFIED`. The active build and prior evidence remain available. A refused activation needs fresh verification before another attempt.

Before staging a new registry entry, `mss_register_build` checks the configured floor plus the exact serialized size of the replacement registry on its destination volume. It returns `STORAGE_PRESSURE` or `STORAGE_UNVERIFIED` with `NOT_DISPATCHED` if admission fails. The active and previous selections stay available. A matching existing registration returns its record without staging a replacement. `mss_rollback_build` remains available for recovery and uses its existing replacement path.

Install an approved Python 3.12+ and PowerShell 7.4+. Use an absolute `MSS_DESKTOP_PYTHON` for a reproducible Desktop startup. Otherwise Desktop looks for Python on PATH and skips the Microsoft Store alias directory. The router rejects runtimes below CPython 3.12 before reading source helpers or local data. The router reads the operator catalog from the regular file opened at its admitted path. For guest launches the router selects PowerShell from the absolute `MSS_PWSH_EXE` override or catalog `pwsh_executable`. A legacy catalog without either setting looks for the bundled sibling layout. It verifies the selected EXE against `pwsh_sha256` and verifies `Start-MakepadMcp.ps1` against `launcher_sha256`. [PowerShell selection and admission](MSS_MCP/tools/mss_profiles.py)

After following [BUILDING.md](BUILDING.md) for a source build or installing an approved local MSI, run Desktop from PowerShell with the selected program and runtime paths:

```powershell
# Set these to the actual absolute paths for this installation or checkout.
$env:MSS_DATA_ROOT = 'C:\MSS\data'
$env:MSS_DESKTOP_PYTHON = 'C:\Runtimes\Python\python.exe'
$env:MSS_PWSH_EXE = 'C:\Runtimes\PowerShell\pwsh.exe'
$desktopExe = 'C:\MSS\program\mss-desktop.exe'
& $desktopExe
```

The MSI needs external runtimes and a separately admitted guest. See [what the installer contains and checks](packaging/windows/README.md) and [the path limitation](KNOWN_LIMITATIONS.md). The example paths above are placeholders. Use existing authorized directories and runtimes.

### Shared log and artifact quota

Place a UTF-8 file named `mss-storage-quota.json` directly in `MSS_DATA_ROOT` to opt in. For example, `{"max_bytes":536870912}` sets a 512 MiB logical limit. Use one integer from 1 through 9223372036854775807. Start compatible MSS writers against the root after placing the file. Change the limit only after stopping the writers and settling their reservations. A root with a quota ledger and a missing or invalid policy refuses new managed writes. Existing files stay in place.

The same limit accounts for existing logical file sizes under `proof/mss-universal/connections`, `proof/human-action-recording` and `proof/codex-demonstration-handoff`. Outstanding reservations also count, including after a process exits without confirming completion. The SQLite ledger is `MSS_MCP/profiles/local.shared/storage-quota.sqlite3`. The coordinator checks the files and reserves the proposed bytes in one writer transaction, before the producer opens its output. Concurrent operations may temporarily be charged both for a reservation and for bytes they already wrote. The file inventory is bounded. If it cannot be verified, admission fails closed.

MSS reserves the known launcher and guest log allowances before a launch. If an additional Remote client cannot reserve its optional stderr log, it can still observe the app without retaining stderr. Retained and compact captures reserve the accepted PNG budget and a receipt allowance. Desktop reserves recording, screenshot, export and handoff output through the same coordinator. A rejected managed write reports `STORAGE_QUOTA_EXHAUSTED` or `STORAGE_QUOTA_UNVERIFIED`. Settlement releases the reservation after the producer finishes. Retained files continue to count. An unresolved producer keeps its reservation, so restore independently verified headroom through an operator review of the affected root before trying again.

The quota is cooperative. Mandatory lifecycle and terminal recording receipts can still be written when the limit is reached, and their files count at the next sample. Guest or external writes, older MSS processes, and native output larger than MSS accepts can exceed the planned allowance. The quota does not reserve physical free space or limit unrelated directories. Keep the existing `MSS_MIN_FREE_BYTES` setting for the volume free-space floor.

## 2. Admit the guest and its Makepad Remote

Start with [the example catalog](MSS_MCP/profiles/apps.example.json). Copy it to `MSS_MCP/profiles/local.apps.json` under the selected data root. The example is empty. An empty or absent catalog yields no profiles. Each connection accepts up to 2 MiB of catalog JSON. A larger catalog aborts startup with `CatalogTooLarge` before parsing. Keep the program root separate from the data root for an installed instance.

1. Select the built guest EXE and the compatible official Makepad Remote EXE. Qualify native hidden startup, Remote support and required capabilities for the exact guest build. Makepad rev `2271c0eb350cedd497c84373f17ad2b0b662cb72` is the tested guest baseline. Supply the actual revision for your guest.
2. Use `Get-FileHash -LiteralPath <path> -Algorithm SHA256` for the guest, Remote, approved PowerShell and the installed or source launcher. Record the actual values. Pins are local operator admission decisions.
3. Write a UTF-8 JSON profile template under the data root. For a native profile use the fields below. Set `remote_supported` and `hidden_native_supported` only after checking them. The launcher controls Remote and hidden mode and passes `app_arguments` as literal strings. Keep Remote and stdin-loop switches out of that array.

| Native template field | Value |
| --- | --- |
| `schema_version`, `id`, `admission` | `1`, a launcher ID such as `rudra-office-work`, and `"TRUSTED_DEVELOPMENT"` |
| `makepad_revision` | Exact 40-character revision for the guest and its compatibility check |
| `app_executable`, `app_sha256` | Approved absolute local guest EXE path and SHA-256 |
| `remote_executable`, `remote_sha256` | Approved absolute local Makepad Remote EXE path and SHA-256 |
| `remote_supported`, `hidden_native_supported` | `true` for a qualified native profile |
| `visible_native_supported` | Optional. Set to the JSON boolean `true` only for an operator-qualified native profile. Its absence keeps Visible disabled. |
| `app_arguments` | Literal argument array. Use `[]` if the guest needs none. |
| `working_directory`, `session_root` | Absolute local directories when validating the template directly. The router materializes its own directories for each launch. |

4. Hash the template file after saving it. Set catalog `pwsh_executable`, `pwsh_sha256` and `launcher_sha256`. Add a `profiles` entry with `profile`, `title`, `kind: "native"`, `access: "semantic"` or `"read-only"`, `profile_file` relative to the data root and `profile_sha256` for the template bytes. Use `rudraoffice` or `ai-cad` to bind the corresponding Desktop tabs. Local profiles and documents stay outside Git.
5. Start a new router connection and call `mss_list_apps`. The catalog is loaded per connection. Keep the owning connection open while its guest is in use.

To validate a native template directly on Windows, supply its existing directories and absolute local paths. Use the resolved spelling of the executable paths. Keep the resolved guest EXE and Makepad Remote EXE paths below 260 UTF-16 units. MSS refuses longer paths with `LAUNCH_PATH_UNSUPPORTED` before it starts either process. The PowerShell launcher uses .NET `Process.Start`, which supplies the executable through the Windows command line. The limit applies to these two executable paths. The launcher checks the declared fields and verifies the normalized Windows paths and SHA-256 on the retained executable handles. The launcher returns `VALIDATED` before guest execution. Use the MSS launch checks below for runtime proof. A current router supplies the materialized profile digest to the current launcher, which checks its input before JSON parsing. Direct validation also supports an omitted digest. An older admitted launcher may only attest the digest in its receipt. Deploying changed launcher bytes requires updating their catalog pin through operator admission.

```powershell
$launcher = 'C:\MSS\program\MSS_MCP\tools\Start-MakepadMcp.ps1'
$profileFile = 'C:\MSS\data\MSS_MCP\profiles\my-guest.json'
& $env:MSS_PWSH_EXE -NoLogo -NoProfile -NonInteractive -File $launcher -Profile $profileFile -ValidateOnly
```

[Catalog and materialization](MSS_MCP/tools/mss_profiles.py) · [Profile validation](MSS_MCP/tools/Start-MakepadMcp.ps1)

### Admit MSS Explorer for a native guest

Add an optional `document_picker` object to a native semantic entry in the operator's local catalog. Its fields are `app_sha256` for the exact guest build and `exe_path` and `exe_sha256` for the reviewed local MSS Explorer EXE. The router verifies the Explorer image and holds its pin for the owned launch. An unregistered guest digest receives no Picker environment. Each admitted launch owns a fresh `file-dialogs` directory. The guest uses the prescribed file selection protocol and starts the pinned Explorer with an argument array. No MCP request supplies the executable or the dialog directory.

To authorize Writer output, separately specify the same Writer digest under `document_save_sha256`. The existing launch plan supplies its own `MSS_DOCUMENT_OUTPUT_DIR`. This directory remains separate from the folders browsed for opening files. Guest writes still follow the cooperative quota boundary described above.

## 3. Register and choose a build

A native catalog entry can use its pinned template baseline directly. To enable candidate registration, set a nonempty `build_roots` list of authorized local directories. Where `configured_builds` is present, admission also matches the exact `exe_path` and `sha256` to a separately pinned `launch_config_file` and `launch_config_sha256`. An empty `configured_builds` array admits the baseline only. A launch descriptor binds schema version, profile, guest Makepad revision, literal arguments, file pins and profile-allowlisted environment references. Use the [descriptor parser](MSS_MCP/tools/mss_profiles.py) for the supported fields and use the AI CAD worker settings only with separately admitted exact binaries.

| Step | MCP tool and required arguments |
| --- | --- |
| Inspect the baseline and active build | `mss_list_builds(profile)` |
| Register a candidate from an admitted directory | `mss_register_build(profile, exe_path, sha256)`. Optional `git_sha` is provenance. |
| Launch the selected build | `mss_launch_app(profile, build_id, launch_mode)`. Omitting `build_id` selects the active build or pinned profile baseline. `launch_mode` defaults to `hidden`. A native profile that explicitly admits Visible can use `visible`. |
| Promote a private candidate after live verification | `mss_activate_build(profile, build_id, expected_active, app_id, verification)`. Observe the intended query with explicit window and JSON via mss_ui_find. Perform one semantic action in that window. Verify its count or gone transition via `mss_ui_wait`. Collect a new semantic tree and PNG from that window after the wait. Keep the candidate private with one live window. A later mutation invalidates the evidence, and activation rechecks the postcondition. |
| Roll back future launches | `mss_rollback_build(profile, expected_active)`. Inspect current state before deciding after a conflict. |

Registration leaves the active build unchanged. Activate and rollback affect future launches. If registration or rollback returns `OUTCOME_UNKNOWN`, read the profile with `mss_list_builds` before deciding on any further change. For registration, compare the EXE path and SHA-256. For rollback, compare the active build ID. Close test-owned processes through MSS and retain their receipts. [Build registry](MSS_MCP/tools/mss_builds.py) · [Tool catalog](MSS_MCP/tools/mss_universal.py)

## 4. Use AI Direct and Human View on the same instance

1. Configure a standard MCP client to run the approved Python with `-I -B <absolute program root>/MSS_MCP/tools/mss_universal.py` over stdio. Pass the absolute `MSS_DATA_ROOT` and the catalog-pinned `MSS_PWSH_EXE` in its environment. The router takes no app or profile command-line argument. [Agent rules](AGENTS.md) · [MCP module](MSS_MCP/README.md)
2. On the owning MCP connection call `mss_list_apps`, then `mss_launch_app` with the profile and optional candidate ID. Keep the returned App ID. Call `mss_status` for the selected process and window, and use the same App ID for `mss_ui_tree`, `mss_ui_find`, `mss_grab` and further actions. Use the selected numeric window index for `mss_grab` and require `capture_kind: "pixels"` for a native pixel capture. Verify results by fresh observations.
3. For a Human View of that same instance, the owner calls `mss_share_app` with the App ID and `mode: "read"` or `"control"`. In Desktop, use **Shared app**, **Find shared apps** and **Attach App ID**. Confirm the App ID and PID. The owner and participant must share the data root and Windows session. A read attachment can view the frame. Human View resize, mouse and keyboard are available for the admitted RudraOffice owner or control attachment. AI CAD is view-only in Desktop. Keep the owner connected. **Detach view** leaves the guest running. Closing the app belongs to the owner.
4. For a Desktop-owned launch, select **RudraOffice A**, **RudraOffice B** or **AI CAD**, then **Launch selected app**. These tabs select the configured active build. Use the AI-owned launch and explicit sharing flow above when you need both interfaces on one instance. [Human View](MSS_Desktop/README.md)

## 5. Record and review a demonstration

On a controlled RudraOffice view, start a recording, perform the demonstration, then stop. Choose the permitted data categories and describe the expected result. Select **Prepare for Codex**, review the files, then select **Send to Codex** if you authorize the handoff. **Screenshot** separately saves the guest PNG. For delivery, use an approved authenticated Codex CLI, or set `MSS_CODEX_EXE` to its absolute path. The bounded analysis uses the reviewed package. Treat delivery as received only after the matching model receipt and do not retry an unknown delivery automatically. [Handoff implementation](MSS_Desktop/src/codex_handoff.rs) · [Verification scope](TESTING.md)

## Inspect the connected version

Read mss_server_info and tools/list on the intended connection. The new tool_catalog is a count and SHA-256 of the JSON catalog with sorted keys, compact separators and ASCII escapes. A source version or Git commit alone cannot identify the bytes loaded by another process. The development checkout requires a separate data root for local validation. Opt-in Visible, authorized sharing, build activation and profile admission use the existing settings and procedures.
