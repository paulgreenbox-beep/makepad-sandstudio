# MSS reliability hardening: verification report

## Scope

PARTIAL on `fix/mss-debt-remediation`. Release baseline `4ae01dd3a1a154d8a3060761179b4ee584509535`. See [the issue register](technical-debt-remediation.md) for the per-issue source, tests, evidence hashes and residuals. This report does not certify GUI, GPU, MSI, Codex handoff or a production Windows isolation boundary.

## Compatibility of verified changes

| Boundary | Change | Existing behavior preserved |
| --- | --- | --- |
| Makepad child stdio | One deadline covers acquiring ownership of the pipe exchange, writing and reading. Protocol loss, including a mismatched reply ID or malformed outcome envelope, retires the stream for requests. Close interrupts nonblocking pipe backpressure and performs EOF and bounded observation. A close error on an already-closed stdin permits that observation within its existing budget. A stream left open keeps cleanup pending. | The existing child, launch receipt, official Remote and request protocol are unchanged. No retry of a possibly sent message. |
| Archived cleanup input | Each bounded archive read verifies the admitted path on the opened file. A path mismatch returns OWNERSHIP_UNVERIFIED. | Existing review budgets and original evidence are preserved. The latest record may still be replaced by its existing publishing protocol. |
| Native tool error flags | A correlated Makepad tool reply may omit isError or send a Boolean value. Any other type retires the Peer. | Valid replies keep their old interpretation. A possibly applied mutation stays OUTCOME_UNKNOWN with its original operation ID. |
| Verified resize frame | The final status sample follows PNG verification. Layout, pixels and DPI must still match before publishing. Permission is checked before reading and before publication. | A resize is sent once. Existing refused and unknown outcomes are retained. Invalid captures and revoked reads trigger no further status query. |
| Verified resize and participant rights | Modern Router replies reflect the final rights sample. Desktop applies the explicit reduction, displays the verified image and discards input mapping when the participant becomes read-only. | Older Router replies can omit the fields. The resize outcome and independently verified image remain attributable to the same operation. An input-only reduction keeps verified geometry without automatically repeating the resize. |
| Router EOF receipt recovery | One SQLite integrity failure leaves its exact marker pending and allows independent receipts to be checked in the existing 250 ms budget. | Storage faults outside the integrity class retain the stop rule. Uncertain actions are not replayed. |
| Desktop QuitRequested | Once job admission closes, Desktop reads one immediately ready completion for the outstanding slot before generic invalidation. | An absent or mismatched result keeps the existing uncertainty. The close timer and unresolved neighbor diagnostics retain their behavior. |
| Indexed frame validation | Desktop checks reconstructed samples against the actual short palette before decoding. | Valid packed Adam7 and filtered frames retain their decoded pixels. Refused capture after resize keeps its uncertain outcome. |
| Compact capture metadata | Verified PNG fields and MSS-generated identity, geometry and digest determine the compact response and receipt. Native optional fields do not expand those forms. | Explicit legacy inline capture retains its native fields and image, and repeated preview reuses its existing path. |
| Launcher profile read | The bounded reader verifies the actual Windows file handle before consuming bytes or calculating a digest. | Exact profile bytes, optional direct validation pin and the 2 MiB limit retain their existing semantics. |
| Desktop recording creation | Exclusive creation now verifies the opened writer path and file type before evidence is written. | A colliding existing file still refuses overwrite. An unexpected created file remains empty. |
| Capture receipt publication | New and retained receipts create exclusively. An existing preview receipt is replaced after staging. The publisher refuses an observed late hard link before staging. | Capture digest, app binding and outcome classification remain attributable to the existing operation. |
| Outer MCP stdio | Bounded response write, reserved status/cancel slots and explicit overload response. Input framing or read failure is distinguishable from clean EOF in the exit code. After observed EOF, an unsent synchronous or asynchronous reply is discarded if its first write or lock wait has stalled. A started frame keeps its original write deadline. On Desktop stdio setup failure, bounded observation retains the Router handle and drains its private stdout. | Request IDs and JSON-RPC shapes are retained. `SERVER_BUSY` denotes admission refusal before dispatch. |
| Launcher readiness | The monotonic 30-second admission window limits the existing status helper budget to the lesser of its own limit and the remaining time. Late status cannot qualify READY. | A fully validated late discovery witness can still support owned teardown. Process start and cleanup retain their independent timing observations. |
| Launcher stdin | The active write has a monotonic 15-second budget before the EOF timer. The relay keeps expiry after late write completion and stops admitting new writes at observed client exit. | Empty upstream input can wait. Timely transfers preserve bytes and EOF. Expired, failed or unsettled writes prevent a clean transfer classification while retained exit observation remains available. |
| Launcher stderr | A single background diagnostic write may wait up to 50 ms on the launcher control path. Further warnings can be dropped while it is pending. | The fixture confirms that full stderr cannot block owned close and pending receipt publication through this diagnostic path. Final receipt, exit status and MCP stdout remain on their existing paths. |
| Router stderr | An eight-message buffer gives diagnostic output to a separate raw writer. Final delivery is best effort with a bounded wait after cleanup. | Stdout protocol, observed cleanup, failure classification and SQLite reports remain independent of diagnostic delivery. |
| JSON numeric boundaries | Nonfinite numbers in a request produce a JSON-RPC parse error. In a Remote frame they retire only that Peer. The existing application-level rules cover structured data embedded in text. | Finite values, exact integers, typed RPC errors and existing cleanup rules remain supported. |
| JSON text and response deadline | The two stdio boundaries reject unpaired surrogates in decoded text. A correlated response is checked after decoding. | Valid Unicode is preserved. A completed observation past its explicit deadline preserves synchronization. An uncertain mutation keeps its fence. |
| Snapshot Remote setup | Lazy initialization, notification and initial status share the snapshot FIFO deadline. A confirmed predispatch expiry settles as DEADLINE_EXPIRED / FAILED / NOT_APPLIED. | EOF cleanup retains its independent observation window. If exit is unconfirmed, the auxiliary client is retained for reconciliation. |
| Semantic and resize preflight | Semantic target and activity observations use the original queue deadline. The initial resize status uses it before its first byte. | Both an admitted same-size observation and post-resize proof can finish under the ordinary transport budgets. Loss of a semantic activity reply retains the controlled refusal. |
| Candidate re-observation | The original deadline covers lock admission, auxiliary startup and the predicate query. Shutdown interrupts the preflight lock wait. | Local transport failure, startup cleanup and the first-byte mutation fence use existing outcomes. |
| Snapshot and build activation during shutdown | Claimed operations settle while the read lock is still held. Activation also limits status, tree and predicate queries to the admission deadline. | Owner close retains authorization and its original wait limit. A possible registry replacement keeps the unknown-result rule. |
| Activation storage | The configured floor applies on each destination volume before staging the registry and before writing the verification record. The exact serialized bytes count toward admission. | Typed pre-replacement refusals preserve the active build and earlier evidence. The registry keeps its existing replacement and unknown-outcome rules. |
| Optional Remote stderr | A sample below the floor plus the log payload cap or an unavailable sample suppresses the additional log. The existing counter records that start. | The additional client keeps its normal handshake and owned cleanup. Previously retained files and the per-connection pair limit are preserved. |
| Participant roster | Requests of up to 128 grants keep the full legacy shape. Larger unpaged requests require a cursor-based page. | Every page rechecks the existing attachment authority. Owners remain first and all existing rows remain available through pages. |
| Retired owner history | Retirement and the exact readback select unsettled apps through a partial index. The older index remains available. | The active-ticket lookup still includes terminal apps. Earlier app and receipt history is retained. |
| Full discovery | Settled owned history bypasses full reconciliation after the same snapshot confirms no active ticket or legacy overflow. | The entire ordered history remains available. Active tickets and journals above the existing cap take the original path. |
| SQLite receipt | Storage failures are distinguished before and after dispatch. A matching committed receipt may be read back. Loss of an admission reply triggers one bounded exact reconciliation and can cancel a confirmed pending ticket. Without a confirmed receipt, the reply reports NOT_DISPATCHED and leaves the queue state NOT_VERIFIED. Completion, direct and batch cancellation, and active ticket recovery retain new receipts in the resulting 128-row terminal history per app. A lost explicit cancellation reply permits one read-only comparison against the exact expected receipt. Without a match the caller receives its operation ID with state NOT_VERIFIED. When persistence is unavailable, unresolved work retains its dispatch fence. Local close admission markers are released after a later committed same-app FIFO claim or an exact authorized terminal observation. | The FIFO and existing ownership checks remain. Ordinary `NOT_VERIFIED` effects stay distinct from an uncertain coordination failure. |
| SQLite connection retirement | The writer transaction requires an exact existing registration. EOF cancellation checks the current actor against its saved identity. Missing or changed rows leave shutdown unconfirmed. | Exact inactive retirement is repeatable. The uncertain constructor can still observe a missing row. SQLite commit uncertainty still uses read-only evidence. |
| Owner cleanup | Independent primary EOF when the auxiliary read connection fails. Shared terminal publication and the close operation receipt are distinguished. Unresolved results retain the owned entry for reconciliation. The same pending observation adds no second file, including after a write error when exact file identity and bytes can be verified. The operator-only archive recheck also reuses an equivalent published observation after a fresh probe. Successful evidence recording precedes terminal publication at first close and at recheck. Failed launch retains the recoverable App ID even when both diagnostic writes fail. An unavailable shutdown diagnostic stream does not replace the failed result or stop independent retirement work. | Terminal cleanup requires bound exit evidence for launched processes or an explicitly established refusal before launch. Cleanup reconciliation does not send another close. |
| Cleanup recheck with unavailable publication | The response carries the exact app identity and CLEANUP_PENDING / NOT_VERIFIED when shared terminal publication remains unconfirmed. The returned observation can be read by Desktop even when coordination failed. | Desktop keeps the original connection and the operator can check again. Proven local exit and the earlier operation receipt remain available. |
| Windows native executable path | `LAUNCH_PATH_UNSUPPORTED` before starting guest or Makepad Remote for resolved executable paths containing 260 UTF-16 units or more. The Python router checks native preparation and PowerShell checks both roles independently, including validation-only mode. | Supported paths use the original SHA-256 and retained-handle checks. Directory path limits, launcher hashes, build ownership and close states still follow their existing contracts. |
| External adapter admission | The exact opened and SHA-256-pinned bootstrap bytes may reach the compiler only at or below 2 MiB. | The operator pin, read-only access and independent fixture lifecycle evidence remain required. Report failures on unconfirmed teardown use the Router's nonblocking diagnostics queue. |
| Archived cleanup publication | A failed reconciliation write or replacement attempts removal of its exclusively created temporary copy. A secondary removal failure annotates the same error. | Prior copies, immutable reviews, the existing publication and original receipt inputs are preserved on a refused publication. |
| Launcher receipt | Complete same-directory replacement with `receipt_revision` and `close_request`. A single shutdown command is followed by observed exit. A returned stderr write error no longer prevents independent finalization. A pinned final pre-start refusal and observed launcher exit can settle FAILED_CLOSED with no guest PID. Readers verify the actual opened path of session.json and refuse more than 2 MiB before decoding. They close the handle after each read. Remote discovery preflights separately apply a 256 KiB limit. | Schema version and existing required fields are retained. New launcher bytes require explicit deployment admission and a new launcher pin. |
| Desktop ownership connection | Bounded pipe exchange, pending job timer and retained router exit observation. The retained stdout is drained after the exchange worker joins and late output is discarded. Delayed worker shutdown and child exit are observed independently within the same absolute deadline. Desktop terminal close replies must match the requested App ID and its known PID and process birth. A canceled mutation remains unknown when dispatch cannot be excluded. Shutdown drains the Router and finalizes active recordings independently on the normal thread-start path. Recording finalization failures remain distinct from the owned cleanup result, including a retained incomplete journal after a lost Stop response. The Desktop deadline identifies unconfirmed recording work by tab. A failed stderr write cannot replace the observed Router result on the covered retirement path. | One connection owns the existing sessions. Requests can wait behind the current tab job up to its budget. |
| Passive owner preview timing | The unmapped-frame timer applies the same automatic resize policy as the request planner. Confirmed same-size storage refusal or an unresolved outcome retains the passive preview cadence. | A new eligible size can resize after a storage refusal. An unresolved outcome preserves its read-only fence and an unmapped frame grants no coordinate input. |
| Desktop shutdown diagnostics | One bounded background writer receives diagnostic messages without waiting on stderr in the shutdown handlers. Delivery is best effort. | Observed exit codes, cleanup uncertainty, recording evidence and the existing deadline remain in force. |
| Desktop compact preview reply | The standard 1 MiB wire limit applies to the metadata reply. A larger line retires the transport. | Compact and legacy retained screenshot paths keep their explicit limits and exact file verification. |
| Desktop frame artifact reads | Frames and sidecars must match the full admitted handle path on Windows. | Existing App ID, process, window, size and digest checks still apply. |
| Retained frame storage floor | The optional floor is sampled again on the artifact directory after window preflight and before a retained PNG request. After resize dispatch, a refusal to save its frame preserves OUTCOME_UNKNOWN. | Existing early refusal, FIFO records, per-connection capture count, compact capture and cleanup keep their covered behavior. A filesystem sample does not reserve free space. |
| Desktop pointer binding | Negotiated FIFO sequence follows the drawn frame into pointer dispatch. | Peers without the capability keep their prior geometry and activity checks. |
| Desktop resize readback | A decoder-only failure on a verified, bound `RESIZED` reply enables one fresh read-only capture on explicit tab selection. Preview jobs require the existing connection. | The original `OUTCOME_UNKNOWN`, recording finalization, session/window checks and input/resize guards stay in force. A fresh frame carries no resize projection. |
| Desktop compact resize storage refusal | A correlated FAILED / NOT_APPLIED FIFO receipt keeps the recording and moves the refused size to passive refresh. A malformed correlated receipt leaves OUTCOME_UNKNOWN for the selected session. | Passive frames require the existing connection and carry no input projection. A different viewport can request new geometry and ownership checks remain in place. |
| Desktop lifecycle selection | Scans past invalid intents to select the first admissible close, detach or explicit recheck in the same pass. | A valid job keeps its App ID and existing serialized worker. |
| Router owner recheck | Ordinary graceful close retains up to eight recent same-connection records for exact recheck. The public terminal result includes an explicit publication confirmation. | Cached recent ordinary receipts do not change discovery or status behavior. Foreign connections are refused. Eviction leaves original closure evidence. |
| Desktop owner close | An exact terminal FAILED_CLOSED receipt releases the tab and retains the lifecycle failure in status and recording. An unresolved close offers Check cleanup using the original worker. The recheck releases a tab only on matching terminal proof and explicit publication verification. | Checks use the selected App ID and PID plus the saved birth string when available. An unconfirmed check leaves the tab bound. Neighboring tabs can still use a valid connection after an unusable correlated payload. Recording review keeps the original outcome. |
| Disabled build admission | The resolver checks catalog eligibility before allocating a run for an explicit selector. | The public BUILDS_DISABLED code, native build admission and later failure evidence retain their existing contracts. |
| Desktop worker rejection | Closed submission invokes connection invalidation immediately and updates the selected viewer. Busy is a local pre-dispatch refusal. | Existing session bindings, unresolved operation records and reviewed recording paths are kept. |
| Codex handoff metadata | The receipt token identifies the approved package in generated model input. On Windows, the handoff child drops inherited CODEX_ context keys across case variants while retaining CODEX_HOME. | Manifest, description, actions, explicitly selected evidence and receipt validation remain. |
| Preview verification index | B02 source and artifact SHA-256 link historical claims to their retained receipts. The pre-WiX verifier checks the staged EXE, manifest and font bytes against the exact component inventory. | Prior evidence keeps its original source, scope and status. |
| App discovery and cleanup | Current owners and ready same-session shares are discoverable. Revoked attachments cannot read instance metadata. Publication of a new attachment requires a final authorized READY snapshot. Failed attachment rollback attempts both release of the participant's client and membership. Explicit detach separately confirms membership release and both owned client exits. The two clients share a deadline and an unconfirmed client stays available for observation. Unresolved detach stays out of local app discovery. Unconfirmed new membership can be reconciled by detach and does not admit participant metadata or cancellation tools. Owners retain access to their closed-app journal. Explicitly retired connections lose their remaining participant grants in the retirement transaction. Historical receipts and retired connection identities remain available for their existing uses. New control attachments use the intersection of the owner launch policy and the receiving catalog. Current receiving code grants observations for entries lacking an owner policy. Public cleanup recheck is limited to the current owner's launch or cached receipt. During shutdown a waiting public recheck stops before reading receipts. Internal owned cleanup still observes the pending app. A failed Peer diagnostic preserves the exact observed result or the original timeout. | Explicit sharing and attachment remain. Archived evidence stays available for operator review through an exact trusted directory. |
| Desktop attachment recovery | Finish detach uses the exact App ID and original connection after a typed CLEANUP_PENDING response. Owned Remote clients can exit while the SQLite membership release is pending. Unverified receipts retain the ID and fence the affected tab. | The audited DETACHED response shape is accepted. Other tabs keep using a valid connection after an unverified tool receipt. |
| Participant observations | Current membership is checked at read admission, selected Remote calls and publication. Native client preparation checks before starting the pinned client and its first native status request. | Control downgraded to read still permits observations. Authorized closure keeps the CLOSED status with an empty window list. |
| Live Router access | A missing Store refuses ordinary live calls and Writer Transfer before Remote. Writer paste uses the existing FIFO. | Cached terminal lookup, ordinary access checks and receipt classifications are preserved. |
| Private Writer transfer | Both endpoints require the current connection's ownership before export or any target operation. Old queued participant transfers are canceled before dispatch. A matching app reply now uses DISPATCHED and NOT_VERIFIED in the response and journal. The old Writer success code was APPLIED. Consumers that branch on it must read the new classification. | Existing app models, owner FIFO and Writer transport remain. |
| Capture and display | The router checks PID, status window, matching bytes, PNG chunk bounds and checksums before publishing evidence. It holds the PNG handle used for hashing through receipt publication. Capture and promotion confirm the opened artifact's full path before hashing or readback. Desktop checks the scoped receipt and separately decodes pixels before displaying a new frame. Both capture modes recheck an attached participant's read grant before publication. Guest-frame readers refuse PNG EXIF to preserve guest coordinate orientation and refuse unsupported critical chunks before evidence publication, streaming acceptance or decode. | Existing MCP response shapes and screenshot/preview paths remain. A capture with no explicit window selects the first reported window and refuses it if its slot occurs in close history. |
| SQLite owner and operation outcomes | Owner loss and mutable operation outcome have distinct precedence and evidence. An already queued owner close may survive quarantine after earlier in-flight work resolves. | Per-app durable order is preserved. Admission and claim use monotonic time. For a live caller, explicit cancellation or deadline sweep records DEADLINE_EXPIRED on a still-queued expired ticket. Shutdown and detach may already have recorded a different cause. If the first receipt write fails, successful recovery preserves an already known deadline refusal before the side effect. The original ticket deadline limits each post-claim SQLite authorization wait. A proven expired and unstarted operation asks for zero initial receipt-write busy wait. Candidate checks retain the admitted deadline through lock wait and immediately before the mutating Remote call. Ordinary resize and input recheck the deadline after preflight. Ordinary input keeps the existing NOT_VERIFIED receipt for typed activity and access refusals. End-to-end executor fairness and first-byte deadlines are unverified. |
| Desktop selected window | Implicit selection requires a unique live window. Resize and input recheck current process/window. Desktop and Python refuse a selected numeric slot present in Makepad close history. Desktop validates every row in the received live windows and close history tables when present. Raw input requires exact, unique status identities. Desktop also matches observed layout, DPI and pixel dimensions before using a resize frame. | Existing addressed app connection remains. The public numeric window index cannot attest native window generation. |
| Installed data and Python | Packaged Desktop and standalone MCP default to the same per-user data root. The startup rejects unsupported CPython. Desktop uses explicit approved Python or PATH. | The selected source checkout supplies the default data root. Explicit data paths take precedence. Windows Desktop and Router require the same normal drive path shape. Codex cache is no longer an implicit runtime source. |
| Build promotion | An observed close history entry bars the same numeric slot from qualifying for promotion. The verified PNG and JSON handles stay open through registry replacement.  Exact same-window pre/post condition and new tree/PNG after one action. The predicate must still hold at activation. The activation deadline and connection-stop checks cover lock acquisition and staging. The same deadline applies at the final registry replacement check. A failure before registry replacement is classified separately from an uncertain replacement attempt. A lost replacement result remains OUTCOME_UNKNOWN. An authorized sharing write attempt invalidates prior candidate evidence, even if the transaction result is unknown. | Same tool arguments, private owner requirement, pinned EXE and registry compare-and-swap. Candidate with multiple live windows is refused. |
| Registry staging cleanup | An error before replacement may clean up the created stage and retains its original reason if removal fails. After replacement is attempted the stage name is preserved. | Confirmed and lost results keep their existing classifications. An unresolved stage can remain available for later review. |
| Build registry result | Registration and rollback return `OUTCOME_UNKNOWN` when the result is unavailable after entry to the registry replacement. Read back the profile catalog before deciding on any further change. | Existing inputs, success replies, pre-replacement refusals and the active-build check are retained. The change applies to future launches and has no per-app operation ID. |
| Build registry handles | The registry verifies the opened lock and state files and retains the SHA-256-checked executable through a register, activate or rollback write. | State format, compare-and-swap, evidence and post-replacement uncertainty retain their existing contracts. |
| Build registration storage | A fresh record must have free-space headroom for the full serialized registry on its destination volume when the floor is enabled. A refusal leaves the active and previous selections available. | Existing record lookup, rollback and replacement-uncertainty handling retain their contracts. |
| Readable profile and executable bytes | Attach and the auxiliary native client verify and parse one profile byte sequence. Executable preflight pins verify the final Windows path and hash on the same handle. | The pinned external adapter stages the same bytes at the canonical run profile path when needed. Existing staged output is preserved. Profile and deployment pins remain in force. Remaining file-launch identity checks are tracked separately. |
| Desktop recording lifecycle | Worker refusal clears the recording wait. A closed worker can report both an unsent command and unverified recording completion. A matching local write failure reports observed recorder activity. Close and Detach send their scoped lifecycle request before local recording finalization and record missing final observations. Explicit Stop retains PNG and tree requests. | Review paths and the prior prepared package or delivery receipt stay available until a confirmed replacement. Inactive alone does not establish export readiness. |
| Human View input and worker loss | A matching activity reply triggers a bounded raw window confirmation before dispatch. Raw input needs the dispatch code, NOT_VERIFIED effect, supported journal state and integer native acknowledgement. Invalid apparent success or a present non-Boolean MCP error flag fences the connection as OUTCOME_UNKNOWN after dispatch. Worker failure displays the origin tab's unresolved outcome and the other tabs' transport loss. | Current DISPATCHED and audited preview.1 APPLIED acknowledgement shapes remain usable. Both prove dispatch only. A separate readback is required for effect. |
| Snapshot and operation journal | Only the owner writes or compares named snapshots. Dispatched actions without confirmed effects receive DISPATCHED and NOT_VERIFIED. | Existing tool arguments and persisted rows remain readable. An uncertain mutation keeps its original uncertainty. Clients should read operation_state and effect together. |
| Desktop attachment discovery | Optional `shared_ready_only` applies the existing READY and share criteria in SQLite before the reply crosses the Desktop transport. An explicit legacy argument refusal permits one compatibility read. | The default MCP call returns the full existing discovery view. The existing ownership, liveness, same-session and reader byte limit still apply. |
| Catalog admission | Launch, attach and registry admission use a separate request slot. The request reader and ping stay responsive in the tested admission fixture. Activation uses ordinary request workers, including when the requested App ID is absent. Saturated slots return SERVER_BUSY. An initialized Store stays available to operation status and cancellation during attach. | Discovery and core protocol use the existing connection. App IDs become operational after launch readiness and publication. |
| Frame budget and refresh | Capture/resize/preview apply the same byte, pixel and axis budgets. Desktop checks the exact decompressed PNG scanline extent before new decodes. Both validators require four ASCII letters for each chunk type. Stable selected tabs request compact preview and confirm the geometry before reusing the previous mapping. Passive frames without resize mapping retain their refresh deadline across unrelated replies and same-tab selection. Resize observes matching layout, DPI and pixels before and after the frame. The router serializes the result before recording the frame and Desktop requires RESIZED or UNCHANGED with VERIFIED and APPLIED before loading it. Final readiness gates the resize and compact preview JSON writes. Compact preview also observes the exact reader that supplied the frame. For an attachment a final read-only snapshot also checks its grant, shared app state and owner liveness. Desktop viewport resize opts into a separate reusable PNG and receipt. Reselecting a tab after CAPTURE_UNVERIFIED can request one new read-only preview of the same session. | Default resize and explicit screenshots remain separately retained. An absent or changed authoritative window mapping fails closed. A failed local verification after a dispatched resize preserves OUTCOME_UNKNOWN for the affected tab. A passive refresh can present a verified frame without resize mapping while input remains fenced. |
| Launch inputs and logs | Windows sharing holds the pinned execution inputs. Explicit unknown builds can be refused before allocating a run after registry and launch-tool verification. The Peer passes the admitted PowerShell or Remote path as both the Windows application name and argv[0]. The launcher checks the final path of the discovery descriptor before reading it. It rechecks the executable path and the same retained volume and file ID before each Process.Start. A rejected close helper preserves NOT_SENT until an actual start attempt. The current launcher applies a 2 MiB profile limit, then verifies its materialized input against the expected hash before parsing. With the owner launch pin retained, revision-marked receipts must carry the same launcher source digest. Each newly launched guest stdout/stderr retains a bounded prefix and separately records drainage and exit. One-shot status and gq clients retain their own exit observation. Their stdout byte allowance is 24 MiB. An over-limit reply is unusable, and stderr is drained without retaining its content. Unconfirmed helper cleanup prevents removing the Remote directory and keeps the final state pending. | Existing pins require controlled redeployment. Older unmarked receipts remain readable. Shared attachment for a newly published owner identity uses the launcher's verified source hash from that identity. Existing published sessions without that field retain their prior behavior. Result and cleanup classifications distinguish incomplete logs and unconfirmed process exit. |
| Operator catalog | Startup accepts catalog JSON through 2 MiB and fails with CatalogTooLarge above it. | Existing catalog schema and absent-file fallback are preserved. |
| Close admission recovery | An authorized exact terminal status or cancellation releases matching local close recovery metadata. | SQLite receipts and tool response fields are preserved. |
| Started handoff outcome | After CLI start, unknown results stay OUTCOME_UNKNOWN regardless of diagnostic wording. Receipt admission requires the five fields and an exact typed file inventory. | Successful exit, a matching completed receipt, and both trace and analysis writes remain necessary for RECEIVED. The UI keeps its existing guard against reprepare after uncertain delivery. |
| Handoff on Desktop close | Pending approved deliveries have an independent result channel and cancellation state. A ready result wins at the close poll. Unknown results keep the original package and tab. | A pre-admission refusal sends nothing. After admitted start the worker controls only its retained local CLI. An interrupted delivery stays OUTCOME_UNKNOWN and is never replayed. The existing receipt predicate and duplicate-attempt fence still apply. |
| Handoff staging storage | Before CLI dispatch, the configured floor is checked against the exact manifest, schema and selected PNG bytes on the handoff destination volume. | A prior attempt remains OUTCOME_UNKNOWN. The reviewed package, existing evidence and model delivery contract remain available. |
| Recording export evidence | Selected frames and trees must match the length and SHA-256 recorded from the original successful write before Desktop prepares an export. | File names, export manifest and selected-evidence options keep their existing format. Failed writes remain charged to the recording budget. |

## Verification and limitations

- Model-free Windows baseline: 197 Python tests passed on the exact release source.
- Phase A Python: 211 passed, including real Windows pipe fixtures and SQLite fault injection, after preserving intermediate failures. PowerShell: 13 launcher lifecycle tests and 8 retained-handle checks passed.
- Focused Windows Desktop checks exited 0 (fmt, all-target check, 19 tests and strict Clippy). Static reconciliation of the B02 index matched the retained local package, five indexed receipts and their recorded source.
- Integrated Python authorization/capture checks: 226 PASS. Final scoped Desktop: 24 PASS, including five targeted frame/receipt checks and all six phase A stdio regressions. Exact commands and hashes are in the issue register.
- Integrated Windows code at ea0e79c: 250 model-free Python checks and 28 Rust tests passed. All workspace metadata, fmt, check, test and strict Clippy commands returned exit 0. The tested source tree and its remaining limitations are recorded per issue.
- Current Windows follow-up: 263 Python, 34 Rust and 42 PowerShell fixture checks PASS. See the exact source revisions and hashes in the issue register.
- Follow-up at 1a24dd1: 270 Python and 36 Rust PASS, metadata, fmt, check and strict Clippy exit 0.
- Windows source 5ce0bc4 passed 328 MCP Python tests and 42 Rust tests. Source 8700f90 passed nine checks for the unchanged packaging tooling. The earlier source run at fed5f87 recorded WinError 145 in temporary SQLite fixture teardown. Its single repeat passed on the same source without a test change. Metadata, fmt, check, strict Clippy and baseline diff check exited 0. The standalone PowerShell suites passed 42 checks at c3bd143. The PowerShell sources are identical in these two revisions. The retained offline Desktop release build at 202b462 still matches its EXE hash. That EXE declared the expected nine Makepad fonts and failed the private-path scan. The separate neutral-root EXE built from e0a7d63 declared the same nine fonts and had zero hits for the tested private path patterns. A 24-file local staging draft for 5ce0bc4 passed exact asset verification. The EXE originates from e0a7d63. WiX, MSI and installed execution are NOT_RUN. See the register for exact source, commands, evidence and SHA-256.
- Exact Windows source 932025b9d9bf1e8a7cc076590ad5fbd801c380fc passed 333 Python and 42 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff all exited 0. The issue register records the baseline failures and log hashes.
- Exact Windows source 7fc40480e396a49de5b2e7204da1c422875c4339 passed 339 Python and 42 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff all exited 0. The issue register includes the admission, owner-loss and late-expiry failure logs and verification hashes.
- Exact Windows source 27f511b1c47b3d478a663cedd85eea13e3ae8d25 passed 340 Python and 42 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. The eight terminal-write subcases inspect SQLite before any read action triggers a sweep.
- Exact Windows source 54681a3e27935cadf3f949c8267c40e09786abe6 passed 343 Python and 42 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. Attachment regressions cover revoke during setup, owner loss, and an unresolved owned client close with membership release.
- Exact Windows source 296fa1e1996927ecf9a2643dd2ffd7a19bf8d033 passed 347 Python and 42 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. The detach regressions used temporary SQLite and stub clients.
- Exact Windows source 50a2f92b1b5fd06129cb3f850d14bed3836dcc1e passed 350 Python and 42 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. The shutdown regression exercised both sides of the dispatch boundary using a temporary SQLite writer.
- Exact Windows source 1e1478602c7717a22cb344f5f082a03f06f776c0 passed 355 Python and 42 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. Membership regressions used temporary SQLite and controlled client observations.
- Exact Windows source 17e6e2e2ddc9ee82c77b232cf06fe586da368c54 passed 355 Python and 44 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. The new tests exercise one selected read-only recovery and typed refusals over owned test stdio.
- Exact Windows source 6fd7a38b11b69ca4e537ba720faa1b6f6f13cb63 passed 360 Python and 44 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. Candidate deadline regressions cover the Remote call boundary and uncertain post-call outcomes.
- Exact Windows source d12f09b0887b0fc8a06099cd61e71fcfd8fb299a passed 364 Python and 44 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. Tests used temporary registry files and covered failure before replacement, shutdown at the boundary and a lost result after replacement.
- Exact Windows source 0c918ebee5d2caa9144877405941026320e884ce passed 367 Python and 44 Rust tests. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0. The synthetic adapter cases cover absent proof, exit that raises after setting its flag, double failure before launcher start and explicit evidence recovery.
- Exact Windows source 86379f17c45fc07b375dc3fcb6eec22309fbc2b8 passed 372 Python and 44 Rust tests. The Python cases used real temporary SQLite and synthetic launch receipts. They cover failures before and after READY and CLOSED commits, exact ownership and identity checks, and preservation of the original close evidence. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 5203f5cd8fd1c066e18dc175eb4ece4bdaa9070b passed 375 Python and 44 Rust tests. Two owned CPython children verified independent EOF and stdout drainage on a shared deadline. An occupied auxiliary lock and unexpected close failure preserved CLEANUP_PENDING. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 0ead71fd72cb76358328f519ecccc12bc474dd7b passed 378 Python and 44 Rust tests. Ordinary resize refuses expired geometry changes before the native call. The same-size case retains its PNG and a lost mutating reply retains OUTCOME_UNKNOWN without replay. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 8d4a876117de83bb5de78af6f3eb02d6843af1ec passed 380 Python and 44 Rust tests. All five ordinary queued input routes refuse expiry before the native mutation call. Existing activity refusals and unknown late outcomes retain their journal labels. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source b7a501735a694d7d1f6bec8f0590b4734711e9cd passed 383 Python and 44 Rust tests. Injected channel-state write failures preserve snapshot OUTCOME_UNKNOWN, observation TRANSPORT_LOST and the queued input receipt. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 6fd69d5a76ebd0a787283101470c15cdb6f158f1 passed 388 Python and 44 Rust tests. Writer paste checks its deadline after receiver readiness. The close guard rejects a second EOF before dispatch and avoids false quarantine on a SQLite journal fault. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 4e5b76763633ea2f706d6e1464f35be56f540c72 passed 390 Python and 44 Rust tests. Shutdown preserves committed operation receipts, persists OUTCOME_UNKNOWN for a proven attempt with no committed result, and leaves the original RUNNING fence if reconciliation fails. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 93540dbd9623d8a3a9acfbb37978b39eae535d02 passed 393 Python and 44 Rust tests. Shutdown reconciles an exact unconfirmed close admission in the existing budget. Mismatched and RUNNING records stay intact. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 2e5289e22ecd8dc70324958f9f975c5ec1bfaf94 passed 395 Python and 44 Rust tests. Two pipe configuration faults preserve a bounded owned wait and skip unsafe reads. Launcher cleanup retains its observation handle and can reconcile without another EOF. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 728653ee811fa189071f261aa1ff552e94231b5c passed 398 Python and 44 Rust tests. Failed auxiliary clients remain observable after a single close attempt. Failed attachments separate process exit from membership release and can reattach after both are confirmed. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 9f00b504e3d403994835b1603ed5fbe007c0544a passed 400 Python and 44 Rust tests. Operation status observes QUEUED and RUNNING receipts without issuing cancellation. The read participant can observe the owner receipt and cannot cancel it. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 3e2b70cea6db1def1fef14895d456f8893f21168 passed 401 Python and 44 Rust tests. Repeated lost completion responses left one current recovery record for the tested app after each subsequent FIFO claim. Existing receipts and the neighbor recovery record stayed intact. Locked offline metadata, fmt, check, all-target test, strict Clippy and baseline diff exited 0.
- Exact Windows source 36ff555122444711886caa025c057ecdb923dc5b passed 402 Python tests. A peer remains available for cleanup if the stderr worker cannot start. The four fault-injection subcases verify exit and timeout with real Windows pipes and inert children. Applicable Rust source and manifests are unchanged.
- Exact Windows source 31e4ab9929bdfc56b469ed4c250576d57054ff91 passed 403 Python tests. Cancellation fault injection confirms durable readback, no replay and preserved uncertainty when the expected receipt is unavailable or different. Applicable Rust source and manifests are unchanged.
- Exact Windows source 522376ff467e9e4314c1a4cfd7f9d39271b2e34d passed 405 Python tests. Both resize regressions observe a simulated late exit. The operation remains OUTCOME_UNKNOWN, no new capture receipt attests the frame, and previous receipts are preserved. Applicable Rust source and manifests are unchanged.
- Exact Windows source 8dbddc5b3b600b80bd4adcc956cb0f691b25bd76 passed 406 Python tests and 55 PowerShell checks across four suites. The new launcher tests use inert Windows processes to exercise helper exit after a setup failure and timeout. Receipt and close-request checks preserve uncertainty and refuse repeat dispatch.
- Exact Windows source 6e14843238defed929c2dab8dd0391c82961f752 passed 410 Python tests and 60 PowerShell checks. The pre-start refusal uses the retained launcher exit and exact receipt bindings. Contradictory or unmarked evidence stays pending.
- Exact Windows source f2c429d74011a5829238b65327362fe18e02096a passed 410 Python tests and 64 PowerShell checks. One-shot Remote output tests cover independent stderr drainage, exact stdout budget, overflow rejection and confirmed owned exit.
- Exact Windows source 3587ff38b503de15184c2f45629296c579946d2f passed 411 Python tests and 71 PowerShell checks. The main MCP attempted-start marker and finalizer tests preserve the Remote directory when client exit cannot be established.
- Exact Windows source 3475a7ca8c4a161287640ed04c4f80c277d6c1f4 passed 412 Python tests. MSS-14 is FIXED for the audited owner-state, admitted FIFO and deadline contract. When another connection has already settled the in-flight operation as unknown, the response carries the stored receipt identity and cause without replay.
- Exact Windows source b2fdc9fc9cc147684a250f33cb68220be636e1de passed 415 Python tests. Compact preview refuses late app or read-client exit before publication and preserves diagnostic reads under OUTCOME_UNKNOWN. Independent native freshness remains unqualified.
- Exact Windows source cda79c28122c4366660c3fe91ed7bbfdb9cc42a9 passed 417 Python tests. Attached compact preview refuses publication after an observed revocation, owner loss or close during capture. Control-to-read downgrade and diagnostic reads remain available.
- Exact Windows source f88eebcef4a9ea49626a20aff5b1333b8fdb33ba passed 419 Python tests. Connection retirement removes current participant grants atomically. The test with a failed detach still reports shutdown failure and checks grant release only after successful retirement.
- Exact Windows source b7470b7b64c02e3287e5074e9a99071c0e678e31 passed 421 Python tests. The per-App retained capture count limits explicit grab and resize before dispatch. A failed attempt retains its reservation and prior evidence.
- Exact Windows source ccc521e9ea459fec1f03c73781fd1a4d6871c953 passed 427 Python tests, including six focused tests for optional data-volume headroom admission.
- Exact Windows source 3bafeec3304e55d0af34bf2eb76b747025f110de passed 429 Python tests. The participant clients share one detach deadline. A mistyped launcher receipt digest preserves recoverable cleanup and reports IDENTITY_UNVERIFIED in the recheck reply.
- Exact Windows source e9bcec8c2d954e60868956fcd474fe20930194d2 passed 430 Python tests. Pending detach can wait on a regular worker while the same stdio connection answers ping and lists profiles.
- Exact Windows source eeb8287f40e18b44e0acfd1811675809df4f9f91 passed 431 Python tests. The acknowledgement fixture checks exact integer format, durable unknown classification and a single dispatch.
- Exact Windows source 70bff1d84bc174683d878999d46aa437b234bd36 passed 433 Python tests. Participant detach preserved owner and neighbor work while two owned Windows pipes independently reached EOF and drained stdout. An injected read transport failure preserved the existing unknown mutation and exact operation receipt.
- Exact Windows source 16bb5477cd7ed1bb8979120bb22ff545f2cfc5ce passed 435 Python tests. Both participant capture modes require a final grant and client health check. The full run also passed private candidate promotion and the replacement fixture that had a standalone temporary-directory deletion error.
- Exact Windows source 8a4a9b56a02274c33bbd369450d37ca82a64be9b passed 436 Python tests. On a controlled submission failure the router fences dispatch and cancels the queued ticket before waiting for the existing worker. The fixture then confirms one cleanup and a nonzero process exit.
- Exact Windows source f95e730eac5a438d13deacf669422aa468ba721e passed 439 Python tests. Named snapshot writes now use the owner FIFO and preserve a queryable outcome while retaining native reply content and the existing candidate GUI revision.
- Exact Windows source 71d8da77be55fa2b5f8966d33d554b317f60b503 passed 442 Python tests. The inert external adapter retains proven resource exit when pre-launch preparation is refused. The empty and native catalog tests assert no adapter call.
- Exact Windows source 02efdbb61c5223373b9c7c275a7df3ef34ac396a passed 444 Python tests. The same-size preview fixture publishes changed synthetic pixels after a separate owner action without a resize. A confirmed terminal status releases only the exactly matched local recovery entry.
- Exact Windows source b0e225abd7d1d6a576ffcccd8f2a547e156509d3 passed 445 Python tests. Both active FIFO SELECTs use the new partial index on the test database. Query VM steps stay bounded in the 128-terminal-receipt fixture.
- Exact Windows source ed030d2780dbf22f20d1491961d074538b643225 passed 446 Python tests. Terminal pruning retains the exact protected receipts within the existing cap and uses fewer SQLite VM instructions at the measured limit. The first full run recorded one temporary-directory cleanup error and remains in the evidence.
- Exact Windows source 0138c178a41851a68a5be118086a74bb2eac7136 passed 447 Python tests. Participant detach handles failed close submission independently for each channel, retains uncertain exits and observes later exit without replay.
- Exact Windows source 50b6537cfc913bd4c5e697014ee70cf940961826 passed 449 Python tests. The app list and exact lookup return a single confirmed terminal entry across an interleaved owner cleanup recheck.
- Windows source d6e23247d3ebedfdb8ac44607a2b1acddbe2f93a passed 50 Rust tests, strict lint and release compilation. The first full Python run had a temporary-directory teardown error. The repeat passed 458 at test-only follow-up 3ccc4344b975466db6a18faf4d5dde8d1da4b02e. The four PowerShell suites remain historical evidence with 71 PASS at 3587ff38b503de15184c2f45629296c579946d2f. [Commands and hashes](technical-debt-remediation.md#human-view-downgrade-on-the-existing-verified-preview)
- Windows source 6b94142338ccfdb31bc721cd59e3cc2195fe147a passed 51 Rust tests, strict lint, release compilation and one targeted router test. The Desktop regression covers a control downgrade arriving as a definitive resize refusal. It preserves the last frame and continues read-only preview without replay. [Baseline failure, commands and hashes](technical-debt-remediation.md#passive-view-after-a-confirmed-resize-refusal)
- Full workload benchmarks, native Makepad, GPU, MSI and real model dispatch have status `NOT_RUN` in this hardening work. Power-loss durability and full Windows runtime acceptance remain `NOT_VERIFIED`.

- Exact Windows source cba857c9e2ff4429de8d6f7732806f25e2e42495 passed 450 Python tests on repeat. The first full run on that commit had one shutdown assertion failure and one temporary directory cleanup error. Both passed separately. The corresponding failures and all SHA-256 hashes are retained in the [register](technical-debt-remediation.md#operation-controls-during-unrelated-attachment).

- Exact Windows source fd5fcb601662ab20ae323830457d7bac0af88830 passed 451 Python tests. Public operation controls release their worker after SQLite busy handling, and the test confirms both durable rows before and after the lock. [Measurements and scope](technical-debt-remediation.md#sqlite-contention-in-public-operation-controls)

- Exact Windows source 14f4c2e8045205b4259848d257df7734f3004dbf passed 453 Python tests. The capture regression checks both limits before native dispatch and preserves the separate PNG refusal. [Commands and hashes](technical-debt-remediation.md#early-limit-for-unscaled-grab-and-plain-preview)

- Exact Windows source 1b378a31dd1330b52f24f3cfd848ff3e529af20c passed 455 Python tests. Invalid PNG IHDR values are refused even with valid checksums. RGBA8 stays accepted and a dispatched resize with a refused frame stays unknown. [Commands and hashes](technical-debt-remediation.md#png-ihdr-validation-before-evidence-publication)

- Exact Windows source acb0199f33a5dceca0aa47c2e4b90615bb3f4087 passed 456 Python tests. Attachment checks the owner, launcher and file digests before connecting. [Tests and hashes](technical-debt-remediation.md#owner-published-app-digest-during-attachment)

- Exact Windows source 1c0f3f8130b574de14e6bf6e336dfded89074e93 passed 462 Python tests and one model-free Rust MCP stdio test. MSS-17 applies the terminal receipt limit during legacy clock migration. MSS-12 checks completion and filtered output size of the PNG image-data stream before publishing a capture receipt. Corrupt grab fails verification, and dispatched resize stays unknown. [Migration](technical-debt-remediation.md#retained-cancellations-during-monotonic-clock-migration) · [PNG](technical-debt-remediation.md#bounded-png-image-data-check-before-publishing-evidence) · [Commands and hashes](technical-debt-remediation.md#combined-python-and-mcp-stdio-verification)

- Exact Windows source dcf91f0ca9260232d1118b5bde24b02048b2884c passed 465 Python tests and one Rust stdio test. Both launch and attachment use the eight-context budget per MCP connection, including uncertain cleanup. The bounded PNG verifier checks each row filter selector before writing a receipt. [Admission](technical-debt-remediation.md#shared-per-connection-budget-for-launch-and-attachment) · [PNG](technical-debt-remediation.md#png-row-filter-validation-in-the-bounded-idat-stream) · [Commands and hashes](technical-debt-remediation.md#combined-app-capacity-and-png-filter-verification)

- Exact Windows source 0e88441d7238ea98ab3f98afc574afb2471b8c6c passed 467 Python tests and one Rust stdio test. The router continues the other owned channel after an uncertain close submission and now refuses public reads that were still waiting for the app read lock when shutdown began. The separate Desktop monitor regression write was declined by automatic approval review. [Owned channel cleanup](technical-debt-remediation.md#independent-owned-peer-cleanup-after-uncertain-submission) · [Waiting observations](technical-debt-remediation.md#waiting-observations-during-mcp-shutdown) · [Desktop](technical-debt-remediation.md#earlier-blocked-desktop-regression-write) · [Commands and hashes](technical-debt-remediation.md#combined-router-shutdown-verification)

- Exact Windows source df8e9b9555890117cef8f621867006ac9abce135 passed 470 Python tests and one Rust stdio test. PNG publication now checks palette and transparency metadata. Retained grab verifies its output directory before invoking capture. [PNG](technical-debt-remediation.md#png-palette-and-transparency-before-publication) · [Capture directory](technical-debt-remediation.md#retained-grab-verifies-its-directory-before-requesting-capture) · [Commands and hashes](technical-debt-remediation.md#combined-capture-verification)

- Exact Windows source 20e2ca6567888736c3bf4aa38b9ac93f6a3342d0 passed 473 Python tests and one Rust stdio test. Claimed candidate and snapshot requests recheck shutdown before starting fresh Remote work. MSS accepts exact if_user_seq guards through the pinned client's signed 64-bit limit. The first full run failed in an existing 40 ms FIFO fixture. The test-only follow-up uses controlled time and keeps both recovery and expiry assertions. [Shutdown](technical-debt-remediation.md#claimed-candidate-actions-and-named-snapshots-during-shutdown) · [Activity guard](technical-debt-remediation.md#exact-remote-mcp-activity-guard-integers) · [Fixture and results](technical-debt-remediation.md#deterministic-deadline-in-the-shutdown-recovery-fixture)

- Exact Windows source 112048baa9b5ca824bc22ccedac9ec43bdd5f8de passed 475 Python tests and one Rust stdio test. The pinned late drop refusal preserves READY, while contradictory and malformed replies keep OUTCOME_UNKNOWN. A failed peer drops unusable reply bytes before its retained process exit is confirmed. [Drop](technical-debt-remediation.md#known-pre-effect-drop-refusal-at-the-pinned-remote-revision) · [Peer buffer](technical-debt-remediation.md#release-of-unconsumable-reply-bytes-on-transport-failure) · [Commands and hashes](technical-debt-remediation.md#combined-drop-and-peer-buffer-verification)

- Exact Windows source 896c8e5a2ac5c72f8296c14ee78b5d712b7d7d9a passed 477 Python tests and one Rust stdio test. Settled discovery no longer attempts a write unless a receipt needs pruning. Retirement skips closed owned apps without active tickets and still reconciles active work. The lifetime cache and exact public cleanup records retain their existing policy. [Discovery](technical-debt-remediation.md#read-only-discovery-of-settled-history-under-sqlite-contention) · [Retirement](technical-debt-remediation.md#connection-retirement-skips-settled-owned-history) · [Commands and hashes](technical-debt-remediation.md#combined-verification-of-settled-history-processing)

- Exact Windows source f404db1d9186995a2a5872f7437ef0cb362ed89d passed 482 Python tests and one Rust stdio test. Pinned preview geometry requires both axes to agree with one feasible DPI. Shutdown after launch preparation is observed before new launcher creation and retains the existing failed-closed contract. [Geometry](technical-debt-remediation.md#shared-dpi-feasibility-for-pinned-capture-geometry) · [Launch](technical-debt-remediation.md#shutdown-after-profile-preparation-and-before-launcher-creation) · [Commands and hashes](technical-debt-remediation.md#combined-pinned-geometry-and-launch-stop-verification)


- Exact Windows source b36436a5c2ee96559f4a940e16d2f94225238d2d passed 484 Python tests and one Rust stdio test. An attachment stopped before publication rolls back its membership and client using the existing ownership rules. The pinned executable check was exercised with an inert file. Live attachment and total shutdown timing remain unverified. [Attachment checkpoints](technical-debt-remediation.md#shutdown-during-shared-app-attachment) · [Commands and hashes](technical-debt-remediation.md#combined-attachment-stop-verification)

- Exact Windows source cc396443231ffba32f4e6b9816a7f0bb00e1b9cd passed 487 Python tests and one Rust stdio test. A waiting non-close ticket cancels after a failed EOF write once SQLite is available. The test preserves the other connection's RUNNING and QUEUED tickets and owner-close expiry. Remaining shutdown timing includes the existing bulk write budget and already stalled calls. [Queue and fault evidence](technical-debt-remediation.md#cancellation-of-queued-work-after-a-failed-shutdown-write) · [Commands and hashes](technical-debt-remediation.md#combined-queue-stop-verification)

- Exact Windows source a646d7c84beb63263d233d52e8d3584451e64fb0 passed 53 Rust workspace tests, 487 Python tests, fmt, check and Clippy. Desktop continues observing its own child and stdio worker after either fails, retaining the existing deadline and CLEANUP_PENDING when applicable. [Observed Windows pipe cases](technical-debt-remediation.md#observe-the-desktop-child-and-stdio-worker-after-shutdown-errors) · [Commands and hashes](technical-debt-remediation.md#combined-desktop-shutdown-monitor-verification)

- Exact Windows source 59e38409d0ba228d31429869e6f2875f06552730 passed 491 Python tests, one Rust MCP stdio test and 15 PowerShell checks. The router bounds session.json at 2 MiB across owned lifecycle, attachment and archive reads. [Receipt scope and fault cases](technical-debt-remediation.md#bound-launcher-session-receipt-reads-before-parsing) · [Commands and hashes](technical-debt-remediation.md#combined-launcher-receipt-limit-verification)

- Exact Windows source f2a64001a07c8ceafa4deb09d8694cbddb419d0a passed 55 Rust workspace tests, 493 Python tests, fmt, check and Clippy. Guest-frame verification refuses EXIF before capture publication, Desktop decode and unchanged-frame reuse. The asymmetric fixture demonstrates a same-size mirror that formerly passed all dimension checks. [Orientation counterexamples](technical-debt-remediation.md#reject-exif-transforms-on-guest-frames) · [Commands and hashes](technical-debt-remediation.md#combined-guest-frame-orientation-verification)

- Exact Windows source 824c7f0fdf7b0108a1df2ae3d0ace9c2b50f5691 passed 57 Rust workspace tests, 495 Python tests, fmt, check and Clippy. Both validators now reject unknown critical chunks. Desktop also refuses a repeated IHDR on its streaming and decode paths. Unknown ancillary fixtures preserve the accepted pixel data and digest. [Counterexamples](technical-debt-remediation.md#agree-on-critical-png-chunks-before-verification) · [Commands and hashes](technical-debt-remediation.md#combined-critical-png-chunk-verification)

- Exact Windows source 888f08f92693d3fffc4354d854851ef0d4a9b1bb passed 498 Python tests, one Rust MCP stdio test and 77 PowerShell fixture checks. The launcher and Python router reject Remote discovery above 256 KiB before parsing or requesting status through a new client. The official client's follow-up read has its own implementation. [Admission and counterexamples](technical-debt-remediation.md#bound-makepad-remote-discovery-reads-before-parsing) · [Commands and hashes](technical-debt-remediation.md#combined-remote-discovery-preflight-verification)

- Exact Windows source 89621e862f2a1654af437254abc42af3d973844f passed 59 Rust workspace tests, 498 Python tests, fmt, check and Clippy. Desktop shutdown now reports a recording finalization failure and retains the separate router/stdio diagnostic when present. Both tests include a second recording that finishes successfully. [Counterexamples](technical-debt-remediation.md#report-recording-finalization-failures-during-desktop-shutdown) · [Commands and hashes](technical-debt-remediation.md#combined-recording-shutdown-verification)

- Exact Windows source dd110bf7a210f7a181f8b17108b90c40452a2297 passed 500 Python tests, one Rust MCP stdio test and 21 PowerShell fixture checks. Launch profile preparation and admission now apply a 2 MiB limit before profile disk publication or full-file hash and decode. [Counterexamples and scope](technical-debt-remediation.md#bound-launch-profile-bytes-during-preparation-and-admission) · [Commands and hashes](technical-debt-remediation.md#combined-bounded-profile-verification)

- Exact Windows source 73c2a710952614b89e08aef8e2696ff31417a5ca passed 60 Rust workspace tests, 501 Python tests, fmt, check and Clippy. Resize serialization now precedes frame receipt publication. Desktop requires the existing verified outcome tuple before loading the frame. [Counterexamples](technical-debt-remediation.md#verify-resize-reply-before-recording-or-displaying-its-frame) · [Commands and hashes](technical-debt-remediation.md#combined-resize-completion-verification)

- Exact Windows source ea73bb0805c6c5f68e865b6339d92d338f0f7842 passed 504 Python tests and one Rust MCP stdio test. Catalogs through 2 MiB retain the existing JSON and BOM handling. A larger catalog exits with CatalogTooLarge before parsing or publishing runtime data. [Limits, commands and hashes](technical-debt-remediation.md#bound-operator-catalog-reads-before-parsing)

- Exact Windows source 8542177b1fea67d8f198ef868546c71267b39ffc passed 505 Python tests and one Rust MCP stdio test. A confirmed terminal close receipt releases only its matching local recovery entry while preserving the journal and dispatch fence. [Fault injection](technical-debt-remediation.md#release-close-admission-recovery-after-exact-terminal-observation) · [Commands and hashes](technical-debt-remediation.md#combined-catalog-and-close-observation-verification)

- Exact Windows source 713e1f1037817542ff12b6f3f8dddb8098a832ac passed 63 Rust workspace tests, 505 Python tests, fmt, check and Clippy. Desktop keeps its earlier tab-specific uncertainty after a later transport failure. Human View requires the existing dispatch acknowledgement tuple and fences unusable replies without replay. [Tab counterexample](technical-debt-remediation.md#keep-unresolved-desktop-outcomes-attributable-after-worker-loss) · [Input counterexample](technical-debt-remediation.md#require-a-positive-human-view-input-dispatch-receipt) · [Commands and hashes](technical-debt-remediation.md#combined-desktop-transport-status-and-input-verification)

- Exact Windows source 8c572076408e64e041ed504a09b9d5636c9d850c passed 69 Rust workspace tests, 505 Python tests, fmt, check and Clippy. Desktop settles rejected recording jobs, carries the observed recorder state after a write fault and retains the prior prepared package until replacement. [Worker refusal](technical-debt-remediation.md#settle-rejected-desktop-recording-requests) · [File fault](technical-debt-remediation.md#carry-the-observed-recorder-state-after-a-command-failure) · [Commands and hashes](technical-debt-remediation.md#combined-desktop-recording-lifecycle-verification)

- Exact Windows source 981906d44a174c18d0d2f9e0677b8a6e126b20da passed 513 Python tests and one Rust MCP stdio test. Participant authority is renewed after waiting, before Remote observation and before returning data. Authorized closed status retains its existing shape. [Read-race regressions](technical-debt-remediation.md#recheck-participant-authority-before-sending-or-returning-observations) · [Commands and hashes](technical-debt-remediation.md#combined-participant-observation-authorization-verification)

- Exact Windows source fe332f2cec5a9e8fef3240ac04dce985d2334220 passed 78 Rust workspace tests, 513 Python tests, fmt, check and Clippy. Desktop can recover a typed pending participant attachment without a Session and keeps unverified results local. [State and wire counterexamples](technical-debt-remediation.md#recover-a-pending-desktop-attachment-on-its-original-connection) · [Commands and hashes](technical-debt-remediation.md#combined-desktop-attachment-recovery-verification)

## Open work and readiness

Thirteen issues are FIXED at the verified contract level and eight are PARTIAL. The working branch remains in review preparation.

- Transport and cleanup. MSS-01 isolates slow catalog and admission from the reader and interrupts peer write backpressure on close. Status and cancellation use the initialized Store while an unrelated attachment holds apps_lock. The fixture verifies owner permission, refusal before attachment publication and exact queue state. Public operation status, list and cancellation now use a 250 ms SQLite busy timeout. A held writer returns COORDINATION_UNAVAILABLE and leaves both tested receipts unchanged. First initialization and the total request duration still have separate wait behavior. OS-stalled request and shutdown behavior still need qualification. MSS-07 independently closes and drains the owned launcher and auxiliary peer using one 60-second observation budget per app. Desktop still serializes tabs on one connection. Receipt and filesystem operations, stalled OS calls and overall multi-app shutdown have separate timing limits. On launcher pipe setup failure, the router keeps its owned process handle and attempts nonblocking stdout setup once for cleanup under the existing deadline. If setup fails, it observes exit without reading unconfigured stdout. A failed auxiliary client stays observable until its exact process exits. Real auxiliary client exit, guest cleanup and recovery after router loss still need qualification.
- Desktop uses a 35-second preview RPC budget, a 90-second close/detach RPC budget and a separate 95-second window shutdown observation. One queued tab close behind a preview therefore contributes up to 125 seconds of RPC budgets before host and local work. More pending lifecycle jobs add their own budgets. The overall duration is not a Windows exit deadline. Loss of the owner transport retires the connection and may leave CLEANUP_PENDING.
- Window identity, memory and freshness. MSS-11 binds coordinate gestures to the locally drawn frame and projection. The model-free regression checks same-size replacement, pending input and unchanged draws. Native presentation and concurrent guest activity remain open. The pinned native Remote exposes a numeric slot without a generation token. MSS-12 now limits encoded bytes and decoded frame dimensions, validates IHDR parameters, chunk bounds and CRCs before publication and preserves unverified resize outcomes. A standalone probe observed 5 MiB retained by the Makepad CPU texture pool after dropping four live handles following replacement cycles. Reuse released the old buffers. Sustained native RSS and GPU memory remain unmeasured. Unscaled retained grab and plain preview refuse window geometry already over the pixel budget before Remote capture. Scaled and legacy replies still require verification of the actual PNG. Desktop extracts owned reply fields without copying the Base64 PNG. MSS-13 passes model-free scheduler and geometry checks. Desktop now verifies the requested layout with the existing DPI rounding tolerance before loading the frame. A typed CAPTURE_UNVERIFIED can now be recovered by explicitly selecting the affected tab. Native recovery and same-size refresh remain unverified.
- SQLite, local path safety and retention. MSS-14 enforces one deadline from MCP worker admission across preflight, SQLite and pre-dispatch authorization. Candidate mutations, ordinary resize and the five ordinary queued input routes check it after their preflight at invocation. SQLite recovers a known undispatched input refusal without quarantining the app if its first journal write fails. Writer paste checks the same admitted deadline after receiver readiness. Writer source export consumes that budget before the target paste ticket is admitted. Repeat close is refused before marking dispatch when the owner has already started cleanup. Executor fairness and invocation-to-wire latency remain open. Completion, caller loss and selected expiry keep their exact receipts within the existing count limit on the verified paths. A busy recovery may leave an unconfirmed admission queued until its deadline. On orderly shutdown, the router can now reconcile the original worker's evidence of an undispatched ticket before submitting owner close. The same shutdown step reconciles a known attempt to its existing terminal receipt or persists OUTCOME_UNKNOWN before owner-only close. Failed reconciliation and tickets without exact evidence keep the existing fence. An unconfirmed owner close insert is checked in the same budget. Only a matching QUEUED close can be cancelled on this path. Router loss, executor-arrival fairness and live app duration remain open. MSS-15 uses the admitted PowerShell path for the launch command, retains the primary pinned launch inputs through use and holds the auxiliary official Remote leaf through creation. Static NTFS junction refusal passed. Concurrent ancestor replacement and Windows ACL qualification remain open. MSS-17 caps new guest streams and peer stderr independently. Indexed discovery bounds work across the measured unrelated-history fixture at the cost of additional database pages. A partial index limits cancellation and retiring-connection operation lookup to unfinished work in the measured SQLite fixture. Affected terminal writes keep the cap at commit while retaining the exact newly produced receipts. A reusable viewport-resize pair bounds accumulation from that path. Identical consecutive cleanup observations in one connection share one evidence record while changes are preserved. Both synthetic runs retained 2,000 closed identities and 2,600 receipts in SQLite files of about 5 MiB each. Total storage with actual guest output remains unmeasured. A new committed FIFO claim releases lower-sequence recovery metadata for the same app and connection. Unresolved active work and unconfirmed close admissions retain their existing safeguards. An aggregate SQLite/artifact budget remains open. MSS-18 enforces both launch and attachment profile restrictions on current receiving code. Mixed-version receiving routers remain unverified. Attachment now checks the owner-published app digest against the launcher receipt and on-disk binary before opening Remote. Refusal releases the provisional membership in the tested cases. Records missing only launch_policy remain usable for observations if the digest agrees. The pinned ONLYOFFICE fixture remains read-only. The owner can record a trusted adapter exit after a failed report write through explicit cleanup recheck. Unconfirmed exit stays pending. Live adapter listeners, actual port release and restart recovery remain NOT_VERIFIED.
- Visible Owned requires exact native window and input binding, the shared frame budget, a fresh-frame policy and positive native qualification for both modes. Current status NOT_VERIFIED.
- Codex Plugin requires an independently checked standard registration on the exact packaged data/runtime layout plus model-free integration and authorized live verification. Current status NOT_VERIFIED.
- Toolkit Scenario Runner requires an operation-by-operation adapter, independent postconditions, cancellation evidence, cleanup, and parity tests. Preserve DISPATCHED, OUTCOME_UNKNOWN and NOT_VERIFIED as distinct outcomes. Current status NOT_VERIFIED.

## Qualification order

1. Finish the shared ownership, outcome and frame checks needed by Visible Owned. Use one pinned guest build in two separately owned windows and verify addressed input, resize/DPI, focus, captures, stale-frame refusal and exit. Measure live RSS and D3D memory and determine retention using the renderer evidence.
2. Qualify the Codex plugin against a clean, independently provisioned installation and the exact launcher, router and profile pins. Keep tool discovery and model-free permission/lifecycle checks separate from an explicitly authorized model canary.
3. Admit a bounded subset of Toolkit scenario operations against the qualified runtime. Each admitted operation needs its own schema, compatibility result, independent postcondition and fault/cleanup evidence. Expand only as exact verification becomes available.

## Storage accounting before live qualification

For an operator-controlled verification run, record logical lengths of the approved SQLite and proof directories under the exact MSS_DATA_ROOT, and measure free space on the volume separately. Include only the approved run's guest directories, recordings and exports. Treat reparse paths and unrelated writers as separate observations. Reserve headroom for cleanup and evidence writes before starting new launches, explicit captures, recordings or exports. Set the headroom from actual closure measurements and expected parallelism. If optional work reaches the operator's threshold, stop requesting new launches and retained captures. Keep ownership, status, close, reconciliation and their evidence available. Preserve existing App IDs, receipts and archives. Set the optional MSS_MIN_FREE_BYTES floor as described in [Configuration](../CONFIGURATION.md) to enforce admission checks for new launches, new attachments and retained frames. Continue measuring cleanup, other writers and recording/exports separately. Concurrent writes can consume space after admission. A runtime-wide enforced byte quota remains unverified.

A fixed-path grab and fixed-path resize each retain one transient PNG/receipt pair per owned app or attachment. Each successful explicit grab or resize has its own retained pair. Each connection allows 32 retained capture attempts per App ID shared by these two tools. Reattaching within the same connection keeps the count and any pending reservations. Other App IDs and connections have separate budgets. Native Remote can write before MSS validates the returned PNG size. The number of attachments, completed sessions, explicit captures, recordings and exports over time has no aggregate byte cap. An additional large synthetic artifact measurement was declined by automatic approval review under the earlier read-only audit restriction. No files from that experiment were created. Keep measured SQLite growth and the earlier bounded resize test distinct from storage projections.

| MSS-17 acceptance scope | Existing evidence | Remaining verification |
| --- | --- | --- |
| Local app contexts | One stdio connection admits up to eight owned or attached contexts. Cleanup and uncertain membership consume their existing slot until confirmed release. | Total retained artifacts across multiple connections and over time remain open. |
| Active SQLite work and exact operation receipts | FIFO limits queued work to the configured per-app count and dispatch to one running operation. Terminal retention keeps selected receipts in the 128-row budget on tested paths, including cancellations during clock migration. Indexed retirement preserves active work on owned CLOSED apps, skips settled history and removes the retiring grants. In the fixture, 2,048 same-owner settled apps and 512 unrelated active tickets add two SQLite VM instructions in total. Settled discovery stays read-only when there is no overflow. | Abrupt retirement, initial upgrade cost on a native workload, retained app/connection tombstones and the data-root total remain separate. |
| Stored lifecycle growth | Current model-free Store blob retained 2,000 closed items and 2,600 receipts in 5,341,184 and 5,365,760 logical bytes. A separate fixture kept 128 terminal entries over 161 completions. [Measurements](technical-debt-remediation.md#measure-retained-sqlite-identity-and-receipt-history-on-the-current-store) | Native multi-session workload and total SQLite, PNG and log storage remain NOT_VERIFIED. |
| Data-root use and cleanup headroom | Stream log caps, two reusable preview pairs per local App, the retained-frame attempt limit and the configurable admission threshold have focused fixture evidence. Desktop Start and manual Screenshot check the destination volume before requesting evidence. Desktop Prepare checks the same floor on its actual output volume with the total logical package size. Desktop also measures the handoff destination for its pre-dispatch copies. Compact resize checks an enabled floor before changing geometry. Stop checks optional after-file writes and preserves the terminal journal on a fixture pressure refusal. Action journal refusal preserves prior bytes and permits the terminal-only write in the fixture. | Agree on duration, parallelism, retention, disk/RSS and latency thresholds. Measure admitted guest logs, PNGs, Desktop recordings/exports and temporary outputs separately. Verify owned exit and preserved evidence at the configured headroom. |

### Remaining acceptance gates by audit item

| Audit item | Verified boundary | Evidence still required |
| --- | --- | --- |
| MSS-01 and MSS-07 | Bounded Windows pipe exchanges, pending cleanup responsiveness and participant detach. Pending-only attachment reconciliation can wait independently of an owned close. Public observation and share waiters can refuse shutdown while the app lock remains held. The share transaction checks shutdown again before changing grants. Lazy coordination checks shutdown before directory creation and registration. Orderly close can also reconcile an exact registration whose constructor result was lost. Tested candidate-action and snapshot preflights also refuse before starting fresh Remote work. A launch checks shutdown after profile preparation. Attach checks shutdown before membership, client creation and publication. An uncertain close submission still allows the other owned channel to close. Desktop fixtures preserve tab-attributed uncertainty and refuse incomplete raw input acknowledgement without replay. | Desktop observes both owned shutdown resources after either fails in the Windows pipe fixtures and reports recording write failure independently. Recording admission and review-state transitions now have targeted Windows regressions. Total bounded shutdown under stalled external calls and native guest/launcher/Remote cleanup remain open. A failed SQLite bulk cancellation no longer keeps the tested pending non-close worker waiting for the FIFO deadline after SQLite recovers. |
| MSS-11 | Numeric window, PID, geometry and close history checks. Locally drawn frame and projection gate coordinate gestures. Confirmed stale projection refuses both pointer and keyboard until a verified mapped frame. Public activity guards preserve exact integers through the signed 64-bit Remote MCP input limit. An exact late drop geometry refusal on the pinned version preserves READY. Ordinary capture confirms the selected live window before receipt publication. Desktop binds capture sidecars to the known launch timestamp. | Native presentation and chosen-window continuity across resize, window recreation and a second authorized connection. The pinned transport has no native window-generation field. |
| MSS-12 | PNG limits, valid IHDR parameters, chunk checksums, bounded IDAT inflation, filtered byte count, row selector, palette, reconstructed indexed samples and transparency validation, refusal of asymmetric 16-bit transparency keys, gAMA length checks, EXIF rejection, a critical-chunk check, decode guards and reusable preview paths. Known oversized unscaled windows are refused before capture. Desktop moves parsed capture fields without a second Base64 allocation and checks chunk CRCs even when receipt and digest match. Router and Desktop admit at most 4096 total chunks per guest PNG and validate uncompressed iTXt field boundaries. Desktop independently checks IHDR, palette, transparency and IDAT structure. A single complete reply reuses its wire buffer. Verified repeats keep the static tab texture. | Broader independent Desktop validation for older routers, full PNG conformance and native sustained RSS/GPU measurements remain open. |
| MSS-13 | Same-size synthetic pixels change without resize. Both attachment capture modes recheck authority for publication. Desktop checks both requested axes and accepts valid DPI rounding. The router requires one geometrically feasible DPI for both pixel axes on the pinned preview revision. Resize publication and display check result serialization and confirmed completion respectively. A verified obsolete preview no longer blocks the latest viewport. A stable view gives one overdue read-only preview a turn during repeated hover input. Explicit selection recovers a passive frame after a bound decode failure without resolving the resize outcome. One overdue passive preview can run ahead of same-target keyboard input. A stable mapped view keeps its armed timer across unrelated completions. Router confirms the selected geometry after PNG verification. | Native resize, same-size refresh and Desktop paint timing after an independent admitted mutation. |
| MSS-15 | Pinned launcher, EXE, profile and runtime identity on tested boundaries. Launch profile preparation and reads use a 2 MiB byte limit. Profile reads verify the actual Windows handle path before returning the sampled bytes. Retained grab now applies local directory admission before sending a capture path. Desktop recording and export verify the full path of the opened Windows handle before reading. Python-held launch input pins verify the opened path before hashing. The native launcher explicitly refuses unsupported executable path length before process creation. Catalog startup binds the opened regular file to its admitted path and allows replacement after the read. | Windows ACL/reparse qualification across the entire retained path. Exact launch and receiving-attachment pins across supported revisions. |
| MSS-17 | Bounded active and recent terminal SQL writes in the tested paths. Active query cost stays bounded in the 128-receipt fixture. Separate Discovery fixtures measure growth from 1,024 remote-session shares and 512 idle same-session registrations. A retired peer releases its rejected reply buffer while its process exit remains observable. Additional Remote clients use at most 32 stderr log pairs per connection and report later unretained attempts. Launcher receipt decoding and the router catalog each use a 2 MiB input limit. PowerShell and Python discovery preflights use a 256 KiB limit. An exact authorized terminal status or cancellation releases matching close recovery metadata. Guest-identity and session refusals create no attachment directories in the tested preflight. Recording reserves the intended bytes after successful file creation, including files retained after failed writes. Export shares that budget across selected frames and trees and checks each package file against its declared length. The recorded action line is admitted against the configured floor using its logical byte count. | Combined storage, memory and latency with an agreed lifetime/retention policy and actual native workload. |
| MSS-18 | Owner-only snapshot FIFO, verified app and launch profile identity at attach, and router capability flags for Human View. Verified participant preview propagates capability loss with an unchanged frame. Publication and bootstrap check a current participant grant on the tested boundaries. Desktop exercises exact-ID recovery from CLEANUP_PENDING on the original worker and preserves neighboring requests after a correlated wrong receipt. A share write with uncertain outcome requires new candidate evidence before activation. Bounded legacy/adapter contracts on source and fixture evidence. | Explicit legacy and adapter maintenance policy, real resource teardown and mixed-version qualification remain open. |

The native workload, production dispatcher, live model and installation gates in this table remain NOT_RUN or NOT_VERIFIED. Historic approval-review denials and result scope remain recorded in the issue register.

Exact Windows source `834563dba52d6f8f75fc4bc97a037aac9c27b01e` passed 81 Desktop tests, one Rust MCP stdio test and 513 Python tests. Formatting, all-target check, strict Clippy and diff checks exited 0. The new fixtures distinguish confirmed failed closure from incomplete cleanup and demonstrate that a neighboring status call survives a malformed correlated reply. MSS-07 and MSS-18 remain PARTIAL pending native verification. [Commands and hashes](technical-debt-remediation.md#distinguish-failed-owner-closure-from-unconfirmed-cleanup-in-desktop)

Exact Windows source `066cbed1eaa87852705d6255cf93e9ddbbd8b857` passed 517 Python tests and one Rust MCP stdio test. Four new cases cover graceful owner recheck, neighboring connection refusal, the active-to-terminal lookup race and bounded retention with original proof preserved. Existing concurrent discovery tests passed after scoping the new publication field to the recheck tool. This revision established the Router contract used by the subsequent Desktop action. [Commands and hashes](technical-debt-remediation.md#retain-owner-bound-graceful-close-proof-for-recheck)

Exact Windows source `4481fbabe63ec0158360abc4589f093144ef00f2` passed 86 Desktop tests, one Rust MCP stdio test and 517 Python tests. Formatting, all-target check, strict Clippy and diff checks exited 0. Desktop now consumes the terminal proof on its original connection after an explicit action, preserves independent unknown outcomes and maintains the close fence after a failed check. Native Desktop guest close and recovery remain NOT_RUN. [Commands and hashes](technical-debt-remediation.md#recheck-uncertain-owner-closure-from-desktop)

Exact Windows source `cf2dccab5be05227e35ebfbae1a660cd51226033` passed 87 Desktop tests, one Rust MCP stdio test and 518 Python tests. The paired regressions remove six avoidable records in a three-refusal fixture and verify that a stopped worker retires the old cached frame even when no completion will follow. Native repaint and multi-session runtime retention remain NOT_RUN. [Disabled build proof](technical-debt-remediation.md#refuse-disabled-build-selection-before-materializing-a-launch) · [Worker and exact checks](technical-debt-remediation.md#invalidate-live-frames-when-desktop-detects-a-closed-worker)

Exact Windows source `65117ea1ace833c1116e8246290e853f7e47ed45` passed 520 Python tests on the repeated full run plus one Rust MCP stdio test and the diff check. One existing Router shutdown test failed in the first full run. It passed 12 isolated repetitions on each Store implementation. The cause of the original occurrence remains unverified. Retirement now visits owned unresolved apps, owned apps with active tickets and apps with the retiring submitter's active work. Local history and independent running operations were preserved in the fixture. [Commands, failure and measurements](technical-debt-remediation.md#index-active-owned-apps-for-sqlite-retirement)

Exact Windows source `288c75623dc2108f9fe931246d4ab15479fda6fa` passed 88 Desktop tests, one Rust MCP stdio test, 522 Python tests and the formatting, all-target, strict Clippy and diff checks. The gAMA refusal now occurs before publishing a capture receipt or decoding its pixels. A separate two-sample probe on that revision observed acceptance of an indexed sample outside its two-entry palette. [Gamma results and initial indexed-sample evidence](technical-debt-remediation.md#reject-malformed-png-gamma-chunks-before-frame-acceptance)

Exact Windows source `3b1601deb5a1147ae7ee0c4f7dcb735f86117bd2` passed 528 Python tests and one Rust MCP stdio test. Router now verifies reconstructed samples against the actual short palette before publishing a capture. The regression retains OUTCOME_UNKNOWN for a dispatched resize with an invalid sample. Short-palette synthetic validation used approximately 1.7–3.0 seconds in three tested 4,096 × 4,096 Paeth runs. MSS-12 remains PARTIAL pending runtime qualification. [Exact commands and synthetic evidence](technical-debt-remediation.md#verify-reconstructed-png-indexes-against-short-palettes)

### Participant authority and detach

Suppressed resize dispatch after control downgrades in the native preflight. After a dispatched resize, the Router requires read authority for each verification stage and retains `OUTCOME_UNKNOWN` when evidence can no longer be obtained. A late Remote error now preserves the local `DETACHING` fence and records the operation outcome independently. These changes leave the public MCP schemas intact.

| Contract | New behavior on the verified paths |
| --- | --- |
| Participant `mss_resize`, control lost before dispatch | `CONTROL_REQUIRED`, journal `FAILED/NOT_APPLIED` and no native resize. |
| Participant `mss_resize`, read grant lost after dispatch | `OUTCOME_UNKNOWN`, no new verified frame receipt and no replay. A surviving `read` grant permits verification. |
| Participant input, control lost during preflight | `CONTROL_REQUIRED` and no native input. Existing `FAILED/NOT_VERIFIED` receipt label retained. |
| Detach races a dispatched resize | `OUTCOME_UNKNOWN` for the operation and local `DETACHING` until cleanup can finish. |

Windows exact source `cab73210fd8f95f18d6ee41560b96e6a667fe640` passed 535 Python tests and one Rust MCP stdio test, exit 0. The focused sharing suite passed 35 tests. Both reproduced regressions and their original failures are retained. The native detach and resize gates remain `NOT_RUN`. Totals stay at 13 FIXED and 8 PARTIAL. [Authorization regression and exact checks](technical-debt-remediation.md#recheck-participant-authority-at-dispatch-and-resize-capture) · [Detach regression and exact checks](technical-debt-remediation.md#keep-the-detach-fence-on-late-remote-failures)

### Semantic window binding and participant roster reads

| Contract | Verified behavior |
| --- | --- |
| Human View semantic evidence | Recording compares focused nodes only after matching their full `SESSION:INDEX`. Different full keys and malformed or ambiguous observations do not produce a claimed change. Numeric capture and input routes retain their existing window selectors. |
| `mss_app_participants` | Authorized owner and attached participant receive the same roster while another connection reserves the SQLite writer. An unpublished attachment cannot use an existing grant. A new request after owner revocation is refused. |

Windows source `8c7439a2d14d17ee589f9076aa493f245b1f4a03` passed 90 Desktop tests and one MCP stdio test, fmt, check, strict Clippy and the diff check. Source `7ced3f5a6d5103bf07c8247590ec7da07e9bafd1` passed 536 Python tests and one Rust MCP stdio test. Both original failures are preserved. Native window generation and live contention timing remain unverified. Totals stay at 13 FIXED and 8 PARTIAL. [Semantic window tests and evidence](technical-debt-remediation.md#bind-recording-observations-to-the-full-semantic-window-key) · [SQLite tests and evidence](technical-debt-remediation.md#read-the-participant-roster-without-reserving-the-sqlite-writer)

### Geometry and digest checks for ordinary captures

| Contract | Verified behavior |
| --- | --- |
| Retained and compact `mss_grab` | At scale 1, an available valid pixel size from the selected window must match the actual PNG. A contradiction refuses the image without updating the capture receipt. Byte and pixel cap refusals retain `CAPTURE_LIMIT`. Scaled and legacy replies retain exact PNG byte and ownership checks. |
| Desktop retained screenshot and recording | A present MCP SHA-256 must agree with the scoped receipt and exact PNG. The legacy omitted field uses the exact receipt and byte checks. When the session has a known process birth, the local PNG receipt must match it before opening the PNG. |

Exact Windows source `094a525ff27f3c99f32393a386ff7e101c78799c` passed 91 Desktop tests, one Rust MCP stdio test and 537 Python tests plus fmt, check, strict Clippy and the diff check. Both prior failures are retained. Live renderer freshness and sustained native resource use remain `NOT_RUN`. Totals stay at 13 FIXED and 8 PARTIAL. [PNG and window geometry](technical-debt-remediation.md#bind-ordinary-unscaled-captures-to-verified-window-pixels) · [Screenshot hash and exact checks](technical-debt-remediation.md#match-retained-screenshot-reply-receipt-and-png)

### Exact Remote process and window status

| Contract | Verified behavior |
| --- | --- |
| `mss_status` | Native reply requires the bound exact integer PID and well-typed window rows. Empty live windows remain readable. Invalid reply types produce correlated refusals. |
| Startup and attach | Both require exact process identity and at least one typed, unique window row. Failed attach releases only its own peer and membership. Owner readiness refusal keeps the original cleanup path. |
| Windows launcher | Invalid discovery identity never reaches the model status probe. Matching discovery and typed status are both required for `READY`. |

Exact Windows source `8afdff32963e654cc79edf2ca3fa2cef4921ca10` passed 541 Python tests, one Rust MCP stdio test and 75 PowerShell fixture checks. This is synthetic Remote and owned Windows fixture evidence. Live guest admission and native window-generation qualification remain open. Totals stay at 13 FIXED and 8 PARTIAL. [Router checks](technical-debt-remediation.md#require-exact-status-identity-at-router-inspection-and-bootstrap) · [Launcher checks](technical-debt-remediation.md#verify-typed-discovery-and-readiness-in-the-windows-launcher)

### Retained screenshot liveness

Owner and candidate build grabs now recheck the launcher and exact Remote reader before publishing verified pixels. A producer exit observed during verification returns `APP_UNAVAILABLE` with no capture receipt or candidate PNG evidence. Exact Windows source `739f87c6314fd8252a53c1b8c7b54927234ff2d8` passed 542 Python tests and one Rust MCP stdio test. This proof covers synthetic exit during capture. Native exit timing and same-size rendering freshness remain `NOT_RUN`. Totals stay at 13 FIXED and 8 PARTIAL. [Regression and exact checks](technical-debt-remediation.md#confirm-retained-capture-producer-health-before-publication)

### Bounded launcher waiting after MCP EOF

The launcher waits up to 15 seconds after forwarding stdin EOF before entering its existing cleanup on a quiet live client. The finalizer preserves cleanup uncertainty until exit is independently observed, and earlier mutation outcomes remain `OUTCOME_UNKNOWN`. Input still being transferred has no EOF deadline. The production test branch also suppresses incidental .NET task completion output.

Exact Windows source `2c90e473c675c677a218e969260f6b975f239b27` passed 542 Python tests, one Rust MCP stdio test and 83 PowerShell fixture checks. The model-free fixtures cover the EOF wait, transport fault, retained-client termination and terminal or pending receipt paths. The extracted production wait expired at 15,018 ms against an owned quiet PowerShell child. Native guest close and total shutdown duration remain NOT_RUN or NOT_VERIFIED. Totals stay at 13 FIXED and 8 PARTIAL. [Regression and exact checks](technical-debt-remediation.md#bound-the-launcher-wait-after-forwarding-mcp-eof)

### Discovery identity across auxiliary bootstrap

The Router checks the discovery file before startup and on both sides of the first native status. It refuses observed replacement, rewrite or removal without blocking the owner's file removal during bootstrap. An attach refusal releases only the new client and its provisional membership. The executable still uses the existing pin at creation. The check verifies three snapshots and leaves continuous pathname binding and native Makepad compatibility open.

Exact Windows source `934b6856b1b899977982ebd568d1b78391bec2b8` passed 544 Python tests and one Rust MCP stdio test. Totals stay at 13 FIXED and 8 PARTIAL. [Proof and limits](technical-debt-remediation.md#recheck-the-remote-discovery-file-around-the-first-native-status)

### Discovery handoff and cleanup after readiness refusal

The launcher checks Remote discovery and retained process liveness before READY. The primary client validates the optional receipt digest before Makepad resolves the target and checks its file observations again before publishing ownership. An observed launcher-side discovery change prevents the finalizer from dispatching `gq`. It preserves `CLEANUP_PENDING` for a live guest and permits terminal evidence when retained process identity confirms exit. Older receipts use the earlier readiness contract.

Exact Windows source `2f575a169279c308fa9b1c157b3b7d985df7cc33` passed 106 PowerShell fixture checks and one Rust MCP stdio test. The first full Python run hit WinError 145 during fixture teardown. A single unchanged-source repeat passed 545 tests, and both results are retained. Real Makepad launch and shutdown remain NOT_RUN. Continuous pathname identity, later independent close resolution and mixed-version deployment remain NOT_VERIFIED. Totals stay at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bind-launcher-and-primary-remote-readiness-to-checked-discovery)

### One-shot close uses the verified discovery file

The launcher now addresses its one-shot helpers by the literal Remote discovery path. It verifies the file identity and SHA-256 against READY before issuing `gq` and holds the file read-only through bounded helper execution. Replace, rewrite or removal of the file leaves a live guest in `CLEANUP_PENDING` with `NOT_SENT`. An independently observed exit still records `ALREADY_EXITED`. Full-file equality may defer cleanup after a legitimate metadata rewrite.

Exact Windows source `d54d6bf8c24028752e76bd31bfcdc61242eb8141` passed 545 Python tests, 114 PowerShell fixture checks and one Rust MCP stdio test. The Windows fixture observed concurrent read, denied write and rename, and handle release. The actual Makepad helper and live app shutdown remain NOT_RUN. Directory race and long-lived MCP endpoint qualification remain NOT_VERIFIED. Totals remain 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#use-the-ready-discovery-file-for-the-one-shot-remote-close)

### MCP bootstrap refuses a second native discovery candidate

The Router now checks for other valid discovery filenames in the owned session directory at the existing bootstrap observation points. A second candidate yields `IDENTITY_UNVERIFIED`. Unrelated files and separate session directories remain admissible. Native PID selection still caches the resolved endpoint, and the launcher handshake guard for the owner still requires the READY digest when present.

Exact Windows source `9aaa459488b8e61b7c80d8d0b9ffc5197f66ebee` passed 546 Python tests and one Rust MCP stdio test. The model-free proof covers the observed file set and attachment or startup refusal. Transient changes between observations and endpoint identity on live reconnect remain NOT_VERIFIED. Live Makepad and ONLYOFFICE qualification remain NOT_RUN. Totals remain 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#refuse-an-ambiguous-discovery-directory-during-mcp-bootstrap)

### Closing the router fences new launch and Writer work

The owner bootstrap rechecks the connection before each new native exchange and before local and shared publication. Observed shutdown uses the existing owned cleanup path. The controlled fixture confirms one close, one resource release, no shared READY write and an unaffected neighboring app. Writer export observes the same fence after both readiness checks. The tested refusal creates no target operation ticket.

Exact Windows source `5c0c8af049411e7569fc6a851685b3b55498e166` passed 548 Python tests and one Rust MCP stdio test. Ongoing calls keep their existing timeouts. The fixtures leave native guest shutdown timing and a whole-process deadline NOT_VERIFIED. Totals remain 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#stop-new-launch-and-writer-export-work-during-router-shutdown)

### Input completion refreshes stable Desktop geometry through preview

An acknowledged action no longer requests Resize by itself. The next stable-frame read uses the verified preview with its previous digest and geometry. Genuine viewport changes and independent resyncs still request resize when permitted. Refresh leaves mutation fenced while the current input diagnostic reports `OUTCOME_UNKNOWN`.

Exact Windows source `8d2d2e41a791478c1e4c9b9839983f988ee5ba55` passed 92 Desktop tests, fmt, all-targets check, strict Clippy and diff check. Live latency and GPU resource behavior remain NOT_RUN. Totals remain 13 FIXED and 8 PARTIAL. [Fault reproduction, commands and hashes](technical-debt-remediation.md#read-a-fresh-desktop-frame-after-input-at-stable-geometry)

### Resize returns an unused capture reservation

A retained resize reserves capacity before a possible mutation. An exit before any attempted grab now returns the reservation. After the first grab attempt the slot stays charged so potentially unverified files remain accounted for. The earlier resize can still be `OUTCOME_UNKNOWN` regardless of capture accounting.

Exact Windows source `ad6b2b7fbd6386ca1cc57e6b3c79dcea2d6b27f7` passed 548 Python tests including 90 resize tests, plus one Rust MCP stdio test and diff check. This covers capture-slot accounting in the existing Router and leaves aggregate storage and native output behavior outside the fixture evidence. Totals remain 13 FIXED and 8 PARTIAL. [Fault reproduction, commands and hashes](technical-debt-remediation.md#release-a-resize-capture-reservation-before-the-first-grab)

### Guest PNG text metadata has a shared budget

Router and Desktop accept at most 64 combined `tEXt` and `iTXt` chunks with at most 64 KiB of raw payload per frame. This preserves ordinary comments and bounds the additional text records the pinned decoder can allocate. The same ceiling applies to the streamed unchanged frame, a new frame and a retained Desktop screenshot. The synthetic boundary tests use both types and retain their earlier digest and pixel assertions.

Exact Windows source `dbb6c5ae591942a3029bf6f27847c3ab91f8be2a` passed 549 Python tests, 93 Desktop tests, one Rust MCP stdio test, fmt, all-targets check, strict Clippy and diff check. Sustained native frame memory and GPU profiling remain NOT_RUN. Totals remain 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bound-png-text-metadata-in-router-and-desktop)

### One queue budget starts at MCP worker admission

Starting the clock at worker admission makes authorization, SQLite admission and GUI preflight consume one deadline. Writer source export also spends that time. A late export cannot cause a target paste. An expired request before SQLite admission reports `DEADLINE_EXPIRED / NOT_DISPATCHED` without a ticket. FIFO continues to order admitted tickets by their committed sequence.

Exact Windows source `1d3cd8278cb10ccfe06c412225c51408f2c4d107` passed 552 Python tests, one Rust MCP stdio test and the diff check. The three new tests cover slow authorization, worker delay and late Writer export. The retained first-run failures identify test setup affected by the earlier deadline origin and the new worker argument. Native preflight timing, actual first-byte dispatch timing and native guest behavior remain NOT_RUN. Totals remain 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#start-the-queue-deadline-at-mcp-worker-admission)

### Writer paste rechecks the deadline under the Remote channel lock

A concurrent read can hold the target channel. The target paste now waits within the original queue deadline and rechecks it under the same lock before marking dispatch. If that deadline passes, the operation returns `FAILED / DEADLINE_EXPIRED / NOT_APPLIED`. A later explicit request can still use the channel.

Exact Windows source `b2bf990af3d51e4f729b7fcdc730e732f76988b7` passed 553 Python tests, one Rust MCP stdio test and the diff check. The lock fixture also verifies that the shorter transport deadline produces `REMOTE_BUSY` before any send. The scope is Writer's target lock wait. The first-byte pipe boundary and other mutating routes still need qualification. Live Writer remains NOT_RUN. Audit totals are 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#keep-the-writer-paste-deadline-through-remote-channel-lock-wait)

### Writer preserves the original deadline until the first pipe write

Zero-byte backpressure can now expire before dispatch. The Windows helper confirms refusal while its pipe is full and successful reuse of the same request ID after the reader resumes. Writer records a known unavailable channel as `REMOTE_UNAVAILABLE / NOT_APPLIED`. After the first positive or uncertain write, transport loss remains `OUTCOME_UNKNOWN` without replay. Ordinary RPCs retain their earlier sequence assignment on interrupted writes.

Exact Windows source `cc1bbcbd91a3e0732f7fea7a239880b6233cda45` passed 559 Python tests, one Rust MCP stdio test and the diff check. The checks cover local Windows pipes and a synthetic Writer, with live Writer and Makepad at NOT_RUN. Other mutating routes still need the same wire-boundary review. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#keep-the-writer-paste-deadline-through-zero-byte-pipe-writes)

### Queued Makepad mutations share the first-write deadline

Ordinary and candidate actions, resize, named snapshot saves and Writer paste apply the original deadline through channel acquisition and repeated zero-byte writes. A participant must still have control at each new write attempt before progress. The first positive or uncertain write retains the existing unknown-outcome fence on loss. Owner close and build activation keep their separate dispatch boundaries.

Router source `006489f15698f376aa6b6a57417b488f5fc6edb7` passed 565 Python tests and one Rust MCP stdio test. Desktop source `f2db2189c5fcd5f5097993042c9e91a7584d0b4f` adds recording finalization for `REMOTE_UNAVAILABLE` without retiring the router connection. Exact-source Desktop checks passed 94 tests, formatting, all-targets check, strict Clippy and diff check. Live Makepad and Human View remain NOT_RUN. Totals remain 13 FIXED and 8 PARTIAL. [Failures, commands and hashes](technical-debt-remediation.md#apply-the-first-write-deadline-to-queued-makepad-mutations)

### Independent Router cleanup after request workers finish

The Router now starts cleanup per registered App ID concurrently within the existing app limit. A waiting launcher or an earlier participant ticket keeps its own cleanup unresolved without delaying the independent neighbor's close. An unconfirmed submission remains unresolved while other app work continues. Retirement waits for the cleanup workers to join. The claim transaction reuses and verifies the successful admission receipt, keeping the exact queue deadline through transient SQLite lock contention.

Runtime source `8675d9d9698c4a97ea392e88b81254fe1b05de13` passed 24 repetitions with two owned Windows pipe helpers and 32 SQLite batches of eight App IDs. Exact source `0c75b4a22628551d20272327dea6e734d28cdf41` adds the clock correction in the existing recovery fixture and passed 570 Python tests, one Rust MCP stdio test and diff check. Guest Makepad cleanup remains NOT_RUN. The scope begins after the request workers join. Audit totals remain 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#close-independent-app-ids-concurrently-during-router-shutdown)

### Owned Remote exchange waits can stop before worker join

Router signals its own exchange and bootstrap waits before it joins request workers. Nonblocking pipe read and write loops and the channel lock observe that signal. After an input was sent, the journal keeps the unknown result. A request stopped with confirmed zero bytes written keeps the closing refusal. Existing cleanup sends EOF and proves exit for the owned client.

Exact Windows source `a999fc25b65d017b76e6aacf50b0235c4dd6bc83` passed 576 Python tests, one Rust MCP stdio test and diff check. Owned Python pipe fixtures verify the ordering with an active input, a contended lock, a backpressured write and an unpublished launcher. Actual guest shutdown and a whole-process watchdog remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#interrupt-owned-remote-waits-before-router-worker-join)

### Settled close admissions release local recovery markers

A committed same-app FIFO claim releases earlier close admission markers. An authorized operation list can also clear an exact terminal marker. The SQLite receipt and the public pre-dispatch classification stay intact. A matching sequence after rollback still requires exact reconciliation. Shutdown leaves neighboring work alone until its own reconciliation.

Windows source `b6a4966822a9fd989afe44c474ca81e3e53a5d08` passed 579 Python tests, one Rust MCP stdio test and diff check. MSS-17 stays PARTIAL because repeated unavailable readbacks without a later confirmed claim and aggregate storage limits require further proof. Native Makepad remains NOT_RUN. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#release-settled-close-admission-recovery-markers)

### Pending archive evidence only grows on a changed observation

A fresh equivalent pending archive observation reuses the published review and its original timestamp. Changed source bytes or process evidence create a separate review. If publishing the latest record fails, subsequent checks continue from the last confirmed publication and retain the failed attempt evidence.

Windows source `c5ef5947f668114c49ba2b53de4e5ad9fdee9528` passed 582 Python tests, one Rust MCP stdio test and diff check. The regression reduces 66 JSON files to two over 33 identical observations and separately verifies changed inputs and an injected replacement failure. Concurrent publication, total storage growth and live Makepad were outside this check. The register stays 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#reuse-the-published-pending-archive-observation)

### Unregistered build refusals avoid creating app history

The Router can return `UNKNOWN_BUILD` before allocating a run when the validated registry confirms absence and the launch tools pass their pin checks. An unavailable registry probe uses ordinary preparation, with a single immediate lock attempt in the optional check. Candidate and tool pin checks still run before launch.

Windows source `192e897b1eb12ee1c7350888ba9e6c46267e1240` passed 586 Python tests, one Rust MCP stdio test and diff check. Four identical requests created four directories at baseline and zero at this source. The tests also preserve diagnostics for a bad runtime pin and a changed registered EXE. Live launch and aggregate retention remain outside this result. The register stays 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#refuse-unregistered-build-ids-before-allocating-app-history)

### Desktop attach discovery skips retained closed history

Desktop now asks Router for ready read/control shares using an optional `mss_list_instances` field. The Windows pipe fixture reproduced a lost transport on the old oversized reply. The SQLite fixture with 2,400 closed entries measured 1,571,629 bytes for the full reply and 1,415 bytes for the scoped reply. The scoped reply retains the eligible owned and same-session peer rows.

At `20bef2000476511c5c7f2c4246933af45254e359` Windows passed 587 Python tests, 96 Desktop tests, one Rust MCP stdio test, fmt, all-targets check, strict Clippy and diff check. Old routers can still return oversized history via the compatibility read after explicitly rejecting the new field. Large ready listings and native interaction remain outside this proof. Totals stay at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#scope-desktop-discovery-before-reading-retained-history)

### Closed-window evidence and invalid tab requests are refused

Promotion rejects an otherwise live numeric slot present in the native close history. The Windows fixture preserves the active registry, saved PNG and READY state. It rejects the promotion before writing build verification evidence. Desktop now finds the first valid lifecycle job across tabs, so an obsolete Detach after an attachment refusal leaves a neighbor's explicit close eligible in the same scheduling pass.

Windows source `3857097dacbd3019673f7b19d536350d44ebdd00` passed 590 Python tests, 97 Desktop tests, one Rust MCP stdio test, fmt, all-targets check, strict Clippy and diff check. The checks use a synthetic Remote and model-free tab state. Native window generations, active job interruptions and live guest teardown remain outside this proof. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#refuse-closed-window-promotion-evidence-and-skip-invalid-tab-lifecycle-requests)

### Guarded raw input confirms the original window after activity

Router now checks the target window again after a matching activity reply and keeps the native sequence guard on the outgoing mutation. The new observation reuses the queue deadline. The Windows tests show that the previous code still sent input after an observable closure, changed geometry or appearance of a second live window. They also check revocation and late or missing status replies.

At `838382076d9736fe0891594c28271f1d6e885d63` Windows passed 594 Python tests, one Rust MCP stdio test and diff check. This proves the refusal on observed changes before send. Native slot generation, unobserved changes after the last sample and live input timing remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#confirm-the-raw-input-window-after-a-matching-activity-read)

### Capture holds its verified PNG through receipt publication

Grab, preview and resize now keep the Windows read handle used for the digest until their receipt is written. Real Windows sharing tests on fixture files blocked write-open and replacement during publication. After success or failure the file can be opened again. Receipt write failures preserve the dispatched or undispatched resize classification.

Windows source `73e661d9baa2fa09740be2d829aaf179daa4d0d7` passed 596 Python tests, one Rust MCP stdio test and diff check. Ancestor paths, post-publication changes and live Makepad capture remain outside this proof. MSS-15 stays PARTIAL. The register is 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#hold-verified-png-bytes-through-capture-receipt-publication)

### Build activation retains its verified PNG and JSON during registry replacement

The Router bounds PNG hashing to the capture policy and checks the saved verification JSON against the intended bytes. Both Windows file handles stay open through the registry replacement. Invalid evidence leaves the prior selection and the tested READY state in place. Windows fixture checks confirm release after the operation.

At `b15c1e98cc1f10908361b4df24db5f9650a53a0c` Windows passed 599 Python tests, one Rust MCP stdio test and diff check. This verifies the activation boundary with inert EXEs and a real temporary build registry. Native Makepad and evidence permanence after activation remain unverified. Totals stay at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#retain-both-verified-promotion-artifacts-through-registry-replacement)

### Capture and activation check the opened Windows path

Both routes now compare the actual path returned for the retained file handle to the intended full path before reading it. The four negative Windows subcases cover a different PNG name, a different PNG directory, and byte-identical replacements for each activation artifact. The positive fixture verifies a Unicode filename on the admitted path.

At `0facad31c48115e4496db822f11d2660160e7745` Windows passed 602 Python tests, one Rust MCP stdio test and diff check. This proof checks the opened leaf location in addition to the existing digest and byte checks. Whole ancestry confinement and native Makepad capture remain open. Totals stay at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#check-opened-evidence-paths-on-retained-windows-handles)

### Desktop retires an obsolete preview after a viewport change

After checking the application, window, receipt and PNG, Desktop can retire the old preview and let the regular scheduler use a newer viewport. Recording state survives a verified mapping change. A stale mapping at the current size still stops display and input. Existing unknown outcomes and close priority remain in effect.

Windows source `07c046d4edf0d2035a43778e36ff0a5e84cca1e2` passed all 101 Desktop tests, fmt, all-targets check, strict Clippy and diff checking. The regression failed on the baseline with exit 101. Actual display and capture timing and uninterrupted recording with a live Makepad guest remain `NOT_RUN`. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#retire-a-verified-obsolete-preview-after-a-desktop-viewport-change)

### Desktop checks each PNG chunk before use

A matching PNG receipt with a corrupted chunk is refused by the bounded streaming preview, new-frame decode and screenshot paths. The exact Windows source `abb3a6fdea9e88ea2b7bc65f6b44f859759c470a` passed 102 Desktop tests, fmt, all-targets check, strict Clippy and diff checking. This verifies the checksum contract on local fixtures. Sustained native memory use and broader format compatibility remain unverified. [Reproduction, commands and hashes](technical-debt-remediation.md#verify-png-checksums-at-desktop-ingestion)

### Attachment refusal can precede the creation of local history

Requests from the wrong Windows session and requests with an unverifiable guest identity release the temporary membership without creating attachment directories or starting Remote. The bootstrap callback rechecks identity after allocation and before Remote startup. At `d7a561a8a67c436a95c555b2d86a42b5d8e58ac9` Windows passed 604 Python tests, one Rust MCP stdio test and diff checking. Failures after local preflight may still retain evidence. Aggregate retention and native workload checks remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#refuse-an-unverifiable-attachment-before-creating-local-history)

### Waiting observations and share requests refuse shutdown before starting work

The application lock can stay held while waiting public reads and a share request return `CONNECTION_CLOSING`. A share already waiting on a real SQLite writer rechecks shutdown once its transaction begins. The regression verifies the existing grant, participant, queued operation and candidate evidence survive that refusal.

Exact Windows source `1dfb4d36ecb0c6481dace02ba1bcbabf01d3a45b` passed 605 Python tests, one Rust MCP stdio test and diff checking. Whole-process shutdown under stalled OS calls and native guest cleanup remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#refuse-pending-observations-and-share-updates-during-connection-shutdown)

### Recording charges files that remain after a write failure

The 64 MiB lifetime allowance for evidence in one recording is reserved as soon as exclusive file creation succeeds. Failed partial files remain available for review. A definite create refusal preserves the remaining budget. The test confirms that a subsequent ordinary screenshot cannot consume the same allowance and that the terminal journal remains available.

Exact Windows source `4e08f9a0f1a59b808ffd687f78ef39d0a5f4bcbb` passed 104 Desktop tests, fmt, all-targets check, strict Clippy and diff checking. Native storage measurements and a quota across recordings and exports remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#keep-the-recording-budget-charged-after-a-failed-evidence-write)

### Export enforces the recorded allowance before writing a package

Frames and trees share one evidence allowance during export. A file that grows beyond it is refused before a package directory is created. The verifier of a finished package bounds each file by its manifest size before checking the payload digest. The regressions preserve explicit privacy selection and acceptance at the exact recorded allowance.

Exact Windows source `a600a6597509ddaf1249647d5fb20a30b79dd908` passed 106 Desktop tests, fmt, all-targets check, strict Clippy and diff checking. An overall quota across packages and native workload measurements remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bound-export-reads-by-recorded-and-declared-sizes)

### First SQLite coordination registration observes shutdown

The first listing and attachment now refuse while the coordination lock is held if the connection begins closing. A Store waiting for a SQLite writer rechecks admission before its connection row is inserted. If registration has already committed and the Store is returned, close retires that exact connection and preserves the neighboring row.

The first full run at `800e38c` retained one failure in the existing wall-clock close deadline test. With controlled time and an explicit assertion for the original remaining budget, the exact source `f252db8fcf667260a1bec6a9f5e56dc832391e89` passed 608 Python tests, one MCP stdio test and diff checking. Whole-process native shutdown and recovery from a lost Store constructor outcome remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#fence-lazy-coordination-registration-during-router-shutdown)

### Shutdown reconciles a registration after its constructor result is lost

Once connection registration has been attempted, an uncertain result fences new Store construction and new launches for that connection. Shutdown opens the existing SQLite database and verifies the recorded identity again in the write transaction before deactivating a matching active row. Rollback, a missing database, a foreign identity and a change between the two reads are covered by the fixtures.

Exact Windows source `64f47e89b3243c83688401a94eaec8d702061bfc` passed 611 Python tests, one MCP stdio test and diff checking. Cleanup remains unconfirmed where the database cannot establish ownership or retirement. Native process-wide shutdown remains unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#reconcile-uncertain-first-coordination-registration-without-replay)

### Desktop reads recording evidence from a verified Windows handle

The recording reader checks the exact opened full path and metadata before consuming bytes. Windows fixtures reject real descriptors at a different name or directory despite byte-identical content. The existing frame and ready-package validation suites also pass.

Exact Windows source `53438b6161b6435ce891de6fb6e4e9c498c3c45c` passed 107 Desktop tests, fmt, all-targets check, strict Clippy and diff checking. This verifies the opened path at the handle query. Whole-path ACL qualification and same-path object replacement remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bind-desktop-recording-reads-to-the-opened-windows-file)

### Promotion requires new evidence after an uncertain sharing attempt

A committed revoke with a lost reply previously let evidence captured during sharing activate a private candidate. The Router now invalidates that evidence as soon as the authorized share write is attempted. An uncertain reply leaves the result below the confirmation threshold and fresh verification is required. A failure before the write attempt preserves the existing evidence.

Exact Windows source `b09bf1f5e17b4aa331ed5592e03823128bcbc9a1` passed 614 Python tests, one MCP stdio test and diff checking. The regression uses a real local SQLite transaction and temporary build registry with a synthetic Remote. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#invalidate-candidate-evidence-when-a-sharing-change-may-have-applied)

### Ordinary capture verifies its selected window before publishing evidence

Retained grab and compact preview now recheck the original window ID on the capture producer before returning a frame or issuing its receipt. Closed and absent windows and a grant revoked during that final check refuse publication. Scaled capture and older status replies without geometry continue to work on the verified fixtures.

Exact Windows source `83a9002b964606e74b74bd19bd21cd2a3d5e20dc` passed 617 Python tests, one MCP stdio test and diff checking. The tests use two observed statuses with a synthetic Remote. Native window generation and timing between observations remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#verify-the-selected-window-before-publishing-ordinary-captures)

### Auxiliary Remote verifies the endpoint observed at launch

New launches retain a hash of the endpoint verified by the launcher. Auxiliary connections check it before starting a client. The fixtures reject address, token and start-time changes, duplicate routing keys and receipt digest removal. A capability-only update and historical owner records remain supported on the tested paths.

Exact Windows source `d3430ca7d13d13a322334f05d8d0230d93a193c0` passed 619 Python tests, one MCP stdio test and diff checking. This is Windows file and SQLite evidence with a synthetic Remote. Native Makepad and external profiles remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bind-auxiliary-remote-to-the-launcher-verified-endpoint)

### Registration and rollback check for shutdown at registry replacement

Both tools check the connection after staging the registry and before replacing it. Injected shutdown at that boundary produces `CONNECTION_CLOSING`. Registry bytes and the existing app record match the before-state, and the staged file is removed.

Exact Windows source `f360532ef39715ca3852cbb18df5374ef011b1ee` passed 620 Python tests, one MCP stdio test and diff checking. Fixtures use temporary Windows files and SQLite. Process-wide shutdown timing and live guest cleanup remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#stop-catalog-changes-before-replacing-the-registry-at-shutdown)

### Orderly EOF discards an unsent MCP reply

After the Router observes EOF, the output worker can discard an unsent reply and proceed to teardown. Once the writer has sent part of a frame, the original deadline still bounds completion. An incomplete frame at that deadline retains exit 1.

Exact Windows source `6639252d7865bfca5895895e041ef35e65a32ef6` passed 621 Python tests, one MCP stdio test and diff checking. The new regression uses Windows pipes with injected backpressure. Live guest cleanup and a process-wide shutdown deadline remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#stop-unsent-mcp-responses-after-input-eof)

### Router and Desktop limit total guest PNG chunks

Both paths admit 4096 chunks including the first and last. The boundary fixture preserves decoded pixels, digest and screenshot bytes. The extra chunk refuses publication and an already dispatched resize retains its unknown outcome. The pinned Windows HAL encoder has headroom under the existing 16 MiB limit. External PNGs with finer fragmentation can hit the new limit.

Exact Windows source `242b1e15970bb1be0105092c6b77beee238eafb7` passed 108 Desktop tests, 623 Python tests, one MCP stdio test, fmt, check, Clippy and diff checking. Live GPU capture and sustained native memory measurements remain `NOT_RUN`. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bound-total-chunk-traversal-for-guest-pngs)

### Reattachment retains the connection's capture quota for the app

A participant that detaches and returns to the same App ID retains the count of attempted grabs and current resize reservations. The temporary SQLite and frame fixtures verify early quota refusal, preservation of old evidence, independent other connections and a single refund when an old resize is refused before dispatch.

Exact Windows source `07b5b3b87b27c088b5d04748d8b8e3ab41528241` passed 625 Python tests, one MCP stdio test and diff checking. Aggregate data-root use across connections remains open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#preserve-retained-capture-quota-across-reattachment)

### Desktop Prepare honors the optional free-space floor

Desktop checks the available space on the actual export volume before creating a package. The estimate includes the selected payloads and manifest. Refusal preserves the stopped recording and any previous package. The Windows fixture exercises the real volume query and deterministic tests cover the exact threshold and failed measurement.

Exact Windows source `64e5bd84685b9e8cd264127de163a1df7b33bd28` passed 111 Desktop tests, two Router setting tests, fmt, check, Clippy and diff checking. Physical allocation, competing writers and aggregate data-root retention remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#check-desktop-export-headroom-before-creating-its-directory)

### Launcher preserves late owned exit proof

When the close attempt leaves exit unconfirmed, launcher samples the retained process handle after draining guest logs. The observed PID, kernel birth and exit code can settle the guest resource for a `FAILED_CLOSED` result. The original close request outcome stays intact. The live and mismatched-birth cases remain pending.

Exact Windows source `0b5be7c02e4955485ed2e0ca30fd501da1c588c7` passed 128 PowerShell checks and cases, 625 Python tests, one MCP stdio test and diff checking. Four temporary owned PowerShell children exercise the real retained handle. Native Makepad shutdown remains `NOT_RUN`. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#retain-guest-exit-observed-during-launcher-log-drainage)

### Stable preview gets a turn during repeated recorded hover

When a stable selected tab has only one recorded hover queued, an overdue preview gets a read-only turn. Its cadence uses the last confirmed frame or unchanged reply. The Desktop fixture verifies the exact deadline, session, geometry and prior digest. Explicit input, lifecycle and resize work keep their existing ordering.

Exact Windows source `c5c67b439367d64f0aa948abff1beab8e5724e45` passed 112 Desktop tests, fmt, check, Clippy and diff checking. Native update latency and live recording remain `NOT_RUN`. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#keep-stable-preview-refresh-responsive-during-recorded-hover)

### Archived cleanup bounds review input and publication

The internal router review caps archived inputs and its published record at 2 MiB per file. It refuses publication if the previous review differs when reread before publication and preserves the exact prior bytes when making a backup. A writer can still change the file between the final comparison and replacement.

Exact Windows source `7ddddcdc6faf25260418a8989d7f3f1947f43301` passed 629 Python tests including 75 cleanup tests, one MCP stdio test and diff checking. Tests used temporary archive fixtures. The actual archived instance and concurrent writers were `NOT_RUN`. Aggregate retention remains open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bound-archived-cleanup-evidence-reads-and-review-publication)

### Build registry preserves uncertain registration and rollback

Registration and rollback now return `OUTCOME_UNKNOWN` if an exception makes the result unavailable after the replacement boundary. The fixture verifies one attempt, the resulting catalog in a separate read and the same shutdown refusal before replacement. Client readback uses `mss_list_builds`.

Exact Windows source `ed86f71d4cb29a448777e48d921aa5a5f8c31b88` passed 630 Python tests, one Rust MCP stdio test and diff checking. Live build switching and mixed-version behavior remain `NOT_RUN`. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#preserve-uncertain-results-for-build-registration-and-rollback)

### Stalled synchronous MCP output yields after confirmed input EOF

A synchronous reply stuck before its first byte and an output-lock waiter now recognize stdin EOF directly from the reader. The main loop still checks buffered input and its trailing frame. A response that already wrote bytes keeps the same deadline. The owned Windows pipe fixture verifies the actual JSONL output, the exit code and Router cleanup under injected backpressure.

Source `f138af4bd6c654bdf7752389bdc46e203e35487f` passed 29 pipe tests and one Rust MCP test. Its full Python run reported one WinError 145 during test fixture cleanup. Source `80bca93361ba6eff4f03d31ebcb01b890f6e38db` applies the existing bounded temporary directory cleanup in that fixture. The repeat passed 630 Python tests and one Rust MCP test. Full process shutdown and live guest cleanup remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#release-synchronous-mcp-output-after-observed-input-eof)

### Frame admission checks international PNG text boundaries

Router and Desktop require the keyword and both separators inside the declared `iTXt` payload. Desktop keeps bounded streaming scratch. Valid test frames retain the same SHA-256 and decoded pixels. An invalid frame produces no verified receipt, and a resize already dispatched retains `OUTCOME_UNKNOWN`.

Exact Windows source `801d490cded92834586af970d91d880a84a21885` passed 632 Python tests, 113 Desktop tests, one Rust MCP test, package formatting, all-target checks, Clippy and diff checking. The tests establish structure and capture outcome on fixtures. Full PNG conformance and sustained native memory measurement remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#validate-international-png-text-field-boundaries)

### Windows retained launch pins verify the opened path

Python compares the normalized path of the retained Windows handle before hashing and using the file. The same-byte fixture verifies refusal and release before launch preparation. The synthetic ONLYOFFICE adapter keeps its actual filename spelling when the canonical lookup resolves to the same staged file.

Exact Windows source `d20d10f2ca498fdb778948df72c887f24b9f63fc` passed 634 Python tests, including 59 targeted admission and discovery tests, one Rust MCP stdio test and diff checking. Whole-path ACLs, concurrent ancestor replacement and real external launch remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bind-retained-launch-inputs-to-their-opened-windows-paths)

### Desktop checks the optional floor before Start and manual Screenshot

The three explicit artifact commands sample the checked recording or capture directory before the worker requests guest evidence. Refusal preserves the active recording and its journal. The Windows fixture verifies that Stop still writes its terminal entry. Prepare retains its payload estimate.

Exact Windows source `09622435112d2e5edc58a6e767d1921451a72f00` passed 115 Desktop tests, one Rust MCP test, six Router storage tests, package formatting, all-target checks, Clippy and diff checking. The admission sample leaves aggregate retention, later writes and live disk exhaustion open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#check-recording-headroom-before-requesting-desktop-evidence)

### Manual screenshot accounts for PNG and metadata

A second volume sample covers the local PNG and its exact journal row or manifest. It leaves an active recording, capture ordinal and previous artifacts intact on refusal. An earlier retained Router capture remains as evidence.

Exact Windows source `dc4f53ca9867c0337ae79fa87ef609bb39cf8b83` passed 117 Desktop tests, one Rust MCP test, formatting, all-target checks, Clippy and diff checking. The model-free tests verify the logical write budget. Aggregate retention and live disk exhaustion remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#check-exact-screenshot-bytes-before-writing-desktop-evidence)

### Desktop observes its Router after a stdio setup failure

A reported worker startup error closes stdin and preserves a private stdout reader while Desktop observes the child by its retained handle. The Windows fixtures distinguish a zero exit behind 256 KiB of output from an unresolved exit. Setup remains a failure in either case. A deadline without exit evidence retains `CLEANUP_PENDING`.

Exact Windows source `d91dd581f91f73939693c69b2fcdd2eab0181368` passed 119 Desktop tests, one Rust MCP test, formatting, all-target checks, Clippy and diff checking. Actual OS thread exhaustion and live shutdown remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#observe-router-exit-after-desktop-stdio-startup-failure)

### Router closes owned apps beside provisional membership checks

A pending-only attachment cleanup uses one task in the existing shutdown pool. Its ordered readback and release no longer precede every owned close. Connection retirement still waits for both paths. The Windows fixture confirms EOF and owned exit while the unrelated membership read is held, and preserves a failed release result without affecting other connections' grants.

Exact Windows source `66533b9e356ece1dfc3ec9aca6762e14082a7e0f` passed 635 Python tests, one Rust MCP test and diff checking. Shared SQLite write contention and live guest shutdown remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#close-owned-applications-while-pending-attachments-reconcile)

### Legacy launcher cleanup with incomplete MCP exit evidence

Exact Windows source `ca75dae0cc5ed639372b2810a449164b4a4d231a` passed 637 Python tests, including 77 cleanup tests, one Rust MCP stdio test and diff checking. A retained real receipt has guest exit 0, launcher exit 1 and an empty MCP exit code. The current classifier returns `CLEANUP_PENDING` with `OWNED_MCP_EXIT_UNCONFIRMED`. The previous report and receipt were preserved byte for byte. Native process liveness and one-shot helper exit remain NOT_VERIFIED. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#require-legacy-mcp-exit-evidence-before-terminal-cleanup)

### Build activation responsiveness and attachment storage admission

With a held catalog read, Windows pipes delivered a ping reply and independently showed EOF shutdown beginning before the worker was released. Stale App IDs still fail with `UNKNOWN_APP` when the connection stays open. New attachments honor the configured data-volume floor before writing membership or allocating local history. A blocked reattach leaves prior evidence and the owning app intact. Detach remains available.

Exact Windows source `b33f0316bb0e9c727c4c83196f35419260dce784` passed 639 Python tests, one Rust MCP stdio test and diff checking. The executor still waits for running jobs. Live guest shutdown, concurrent disk allocation and aggregate retention remain open. The register stays at 13 FIXED and 8 PARTIAL. [Activation and pipe fixture](technical-debt-remediation.md#keep-unbound-build-activation-off-the-mcp-input-loop) · [Storage and verification](technical-debt-remediation.md#check-the-data-volume-before-admitting-an-attachment)

### Ongoing Remote identity and shutdown cancellation under SQLite contention

Subsequent Remote status must match the admitted EXE basename as well as the PID. A mismatch refuses input before dispatch and prevents a new verified capture receipt. If the mismatch occurs after resize dispatch, its effect remains unverified. The initial shutdown cancellation now uses a 250 ms SQLite busy timeout. A failed write stays visible while owned cleanup and retirement proceed through their existing paths.

Exact Windows source `5c6087abf1c8a9c8dd5cc4dff4d9de21c386401b` passed 642 Python tests, one Rust MCP stdio test and diff checking. Native window generation, real guest acceptance, whole-process shutdown and filesystem stalls remain open. The register stays at 13 FIXED and 8 PARTIAL. [Remote identity](technical-debt-remediation.md#bind-ongoing-remote-status-to-the-admitted-application) · [Shutdown and evidence](technical-debt-remediation.md#bound-the-sqlite-writer-wait-during-shutdown-cancellation)

### Discovery retains only the public fields of each decoded row

The historical discovery fixture shows one connection-liveness check instead of 33 for 32 closed apps, with traced peak Python allocation of 826,626 bytes instead of 8,739,216. Active receipts are still reconciled. New shared records use the existing route inventory and keep only native tool names that current MSS uses. The supported attachment flags and historical data were preserved on the tested paths.

Exact Windows source `8a830088681f1eb6a126e2539c0fc32c67626846` passed 645 Python tests, one Rust MCP stdio test and diff checking. The audited release and this revision use the same native route and Writer names. Runtime mixed-version qualification, representative long-running memory and aggregate disk limits remain open. The register stays at 13 FIXED and 8 PARTIAL. [Reproduction, commands and hashes](technical-debt-remediation.md#bound-discovery-overhead-and-new-capability-records)

### Stable preview presentation and launcher profile shape

An unchanged verified frame advances freshness and keeps the refresh timer and waiting cleanup active. The Desktop fixture registers zero redraw requests when the matching frame is already displayed and still repaints for a permission downgrade or mismatched reply. PowerShell ValidateOnly now rejects a hash-pinned singleton-array profile and continues to validate the object form.

Exact Windows source `154ff67c08fcd682e0f833b7cc5c290f4a1b82bd` passed 120 Desktop tests, 645 Python tests including seven launcher-pin tests, one Rust MCP stdio test, Desktop formatting, check, strict Clippy and diff checking. Live rendering, full launcher startup and native cleanup remain open. The register stays at 13 FIXED and 8 PARTIAL. [Preview regression](technical-debt-remediation.md#skip-repaint-for-an-unchanged-displayed-preview) · [Launcher regression and commands](technical-debt-remediation.md#preserve-the-json-root-during-launcher-profile-admission)

### Input-fault shutdown and launcher executable path binding

A hard stdin read fault stops the Router before attempting diagnostics. Closed stderr still yields exit 1 and one cleanup invocation in the Windows fixture. The launcher validates the normalized Windows path and file type of both retained executable handles before calculating SHA-256. A different ordinary file with identical bytes is refused in the injected-open case. Native ValidateOnly exercises this check without starting the executables.

Exact Windows source `15bf57b475385f8ec1cab9ca1ef30e59b0f63576` passed 646 Python tests, one Rust MCP stdio test, 54 PowerShell lifecycle checks, 22 retained-process checks and diff checking. Whole-process shutdown under arbitrary stalls, native guest exit and pathname continuity through the later Process.Start remain open. The register stays at 13 FIXED and 8 PARTIAL. [Router fault regression](technical-debt-remediation.md#begin-owned-shutdown-before-reporting-an-input-read-fault) · [Launcher pin and evidence](technical-debt-remediation.md#bind-launcher-executable-hashes-to-the-retained-windows-paths)

### Deferred preview recovery and external adapter diagnostics

A late mapping-change reply invalidates the old frame of its own tab. A new known viewport for the same session restores normal job planning. Pending close and mismatched sessions still refuse recovery. A retained uncertain outcome keeps later refresh read-only even after a passive frame arrives. When an external adapter's exit and lifecycle report remain unconfirmed, a closed or missing diagnostic stream preserves `RESOURCE_RELEASE_UNCONFIRMED` and produces no protocol stdout.

Exact Windows source `d64b15057c026e2ec6eec1483371b475a3a91a8c` passed 122 Desktop tests, 647 Python tests including 12 external adapter fixtures, one Rust MCP stdio test, Desktop formatting, check, strict Clippy and diff checking. Live guest frames, actual adapter listener release, restart recovery and mixed-version behavior remain open. The register stays at 13 FIXED and 8 PARTIAL. [Desktop recovery](technical-debt-remediation.md#recover-deferred-preview-mapping-only-at-a-known-new-viewport) · [Adapter and verification](technical-debt-remediation.md#preserve-external-adapter-cleanup-uncertainty-across-diagnostic-failure)

### Owned Peer stdout drainage after a pipe setup failure

On a temporary configuration failure the cleanup path can enable nonblocking reads on its own stdout. The Windows fixtures confirm empty stdin, completion of the child's final output and exit 0 for both initial failure points. Permanent mode refusal preserves no-read exit observation and `CLEANUP_PENDING` when the child stays live.

Exact Windows source `9400ee3b138312d17b4f3c424759e69e5e5cb90f` passed 648 Python tests including 32 transport tests, one Rust MCP stdio test and diff checking. Native guest cleanup and a whole-process deadline across stalled system calls remain open. The register stays at 13 FIXED and 8 PARTIAL. [Commands, measurements and hashes](technical-debt-remediation.md#drain-owned-stdout-during-cleanup-after-transient-pipe-setup-failure)

### Compact responses for retained Desktop captures

Desktop chooses a metadata-only `mss_grab` reply when the Router advertises the capability. It still verifies and decodes the retained PNG using the existing local receipt. The compatibility path sends the original request to an older Router. A failed compact reply does not issue another capture.

Exact Windows source `a14039b87f36335908b946d7e8e9c540d795b574` passed 123 Desktop tests, 650 Python tests, one Rust MCP stdio test, Desktop formatting, check and strict Clippy. For a 1,442,758-byte synthetic PNG the Router reply dropped from 1,924,320 to 670 bytes. Native memory use, GPU allocation and real mixed-version deployment remain NOT_RUN. The register stays at 13 FIXED and 8 PARTIAL. [Commands, measurements and hashes](technical-debt-remediation.md#omit-inline-png-from-verified-retained-desktop-captures)

### Desktop response validation and Router shutdown diagnostics

Exact Windows source `d20c90d04a20bed336375d8a18c1557f9faa7ebd` passed 124 Desktop tests, 651 Python tests, one Rust MCP stdio test, Desktop formatting, check and strict Clippy. The baseline fixtures reproduced three failures before the fixes. The tested shutdown still reports the failed detach after visiting the independent attachment and retiring the connection. Native window generations, workspace process cleanup and total shutdown duration remain open. The register stays at 13 FIXED and 8 PARTIAL. [Commands, results and hashes](technical-debt-remediation.md#validate-desktop-control-replies-and-preserve-router-shutdown-on-diagnostic-failure)

### Cleanup receipt recovery and original recording evidence

Exact Windows source `4c99c4bf80f4646eb7392590996db66fdb21a74a` passed 126 Desktop tests, 655 Python tests including 81 cleanup tests, one Rust MCP stdio test, Desktop formatting, check and strict Clippy. In the tested lost-response case repeated identical cleanup observations retain one verified file. Export of a truncated original PNG or modified same-size original tree fails before creating a package. Combined retention, native runtime behavior and storage durability remain open. The register stays at 13 FIXED and 8 PARTIAL. [Commands, results and hashes](technical-debt-remediation.md#verify-retained-cleanup-evidence-and-original-recording-bytes)

### Verified receipt reads and scoped resize uncertainty

Windows source `b9644eab9a1e2f98d5641465eb7b8769e68ce843` passed 127 Desktop tests, one Rust MCP stdio test, formatting, check and strict Clippy. The first PowerShell invocation failed on a relative evidence path. Its repeat at the same source with the correct path passed 54 launcher checks. The first Python run found two overbroad file-open fixture assertions. After scoping them, exact test-only revision `7452c598435a485a79ee7f742c5735c657b0586a` passed all 659 Python tests. The register stays at 13 FIXED and 8 PARTIAL. [Commands, failures, results and hashes](technical-debt-remediation.md#bind-receipt-reads-and-preserve-shutdown-and-resize-outcomes)

### Verified Peer exit and passive Desktop refresh

Exact Windows source `44f7481aa256d52d3a13a13b7b7a2c7c88dc26fe` passed 661 Python tests and one Rust MCP stdio test. The first Desktop run found a stable-viewport regression. Desktop follow-up `83aa0fbd973da47eb413b8d02b1de46b1f5fbe72` passed 129 Desktop tests, formatting, check and strict Clippy. The isolated stderr fixtures distinguish an observed exact exit code, an original wait timeout and unfinished log drainage. The Desktop fixtures verify a passive read of the same pixels under changed viewport, frame presentation state and the continued input fence. Live guest cleanup and GPU paint timing remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Commands, failures, results and hashes](technical-debt-remediation.md#preserve-observed-exits-and-passive-frames-after-unresolved-input)

### Windows Peer executable and discovery path binding

Exact Windows source `ed8c9b074918cedfc4bcb3f4bcc9a872e1b680aa` passed 662 Python tests, one Rust MCP stdio test and 131 checks across four PowerShell fixtures. The owned Python child confirms separate application name and argv at CreateProcess. The launcher refuses a same-byte file at a different discovery path before a status call. End-to-end long paths, native guest startup and parent-directory continuity at process creation remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Commands, failures, results and hashes](technical-debt-remediation.md#bind-the-peer-executable-selector-and-the-launchers-discovery-handle)

### Launcher file identity before process start

Exact Windows source `37f0c2c9678d62af1504de369719384388e60720` passed 662 Python tests, one Rust MCP stdio test and 137 checks in four PowerShell fixtures. The launcher compares the proposed executable to its retained Windows file identity before each start. A refused close helper leaves NOT_SENT. An attempted start without a retained helper still leaves OUTCOME_UNKNOWN and pending cleanup. Native guest execution, long paths and continuous ancestor-path protection remain unverified. The register stays at 13 FIXED and 8 PARTIAL. [Commands, original failure and evidence hashes](technical-debt-remediation.md#recheck-pinned-launcher-executable-identity-immediately-before-process-creation)

### Native executable path length probe

Source `2ee7762a1da57725343fb70614b91fd8a05d8284` was tested with the same inert Windows EXE at 79 and 321 UTF-16 units. Python passed both starts and retained identity checks. PowerShell passed at 79 units and failed at executable pinning at 321 units with Win32 error 3. The long-path PowerShell child was never started. Actual Makepad guest startup and Remote READY remain NOT_RUN. MSS-15 remains PARTIAL. [Methods, exact exit results and evidence hashes](technical-debt-remediation.md#qualify-native-fixture-launches-at-ordinary-short-and-long-executable-paths)

### Pre-start executable path boundary

Source `930a539ac373b8f21c2c9c4b4fae6c6625c4ccad` passed 663 Python tests, 137 PowerShell fixture checks and one Rust MCP stdio test on Windows. The two diagnostic runs reached `Process.Start` on a 321-unit EXE path after both pin checks, then returned Win32 error 2 with the ordinary path and 206 with the extended path. The current code refuses guest and Makepad Remote paths of 260 UTF-16 units or more with `LAUNCH_PATH_UNSUPPORTED` before process creation. A 259-unit path passed preparation and validation. Actual Makepad startup, Remote READY and full ancestor-path continuity remain open. MSS-15 remains PARTIAL. [Commands, source links and hashes](technical-debt-remediation.md#refuse-unsupported-powershell-executable-paths-before-start)

### Adapter bootstrap and archive staging limits

Exact Windows source `058801829fed4b78d038e23b537ad08269bdfb06` passed 668 Python tests and one Rust MCP stdio test. The pinned external bootstrap now has a 2 MiB input limit, validates the opened file path and compiles the SHA-256-verified bytes. Exact boundary and failure tests run with a synthetic adapter. Archived cleanup removes only its newly created staging copy after a publication failure. Earlier evidence stays available, and a removal failure preserves the original error. Aggregate storage and real external adapter lifecycle remain open. MSS-17 and MSS-18 stay PARTIAL. [Commands, baseline failures and hashes](technical-debt-remediation.md#bound-adapter-bootstrap-reads-and-release-unpublished-archive-stages)

### Read-only recovery after resize readback

Exact source `1f51418e3bca27984af48734549a06a7ef886c21` passed 133 Desktop tests and the package format and all-targets compile checks. Desktop can now read one fresh unprojected frame after explicit tab selection when decoding alone fails on a bound resize result. The original connection, session and window remain mandatory. The resize outcome stays `OUTCOME_UNKNOWN`, and the recovered frame only restores passive display. The isolated wire test observes a single resize and confirms the adjacent session stays ready. Native resize, paint timing, input and live recording remain open. MSS-13 stays PARTIAL. [Commands, baseline and evidence](technical-debt-remediation.md#recover-read-only-preview-after-a-bound-resize-decoder-failure)

### Independent PNG reader checks

Exact Windows source `2ceb2fb78f5967e2d583692533bf05443ea8976a` passed 669 Python tests, 134 Desktop tests and one Rust MCP stdio test. Desktop checks legal IHDR parameters, palette and transparency placement and lengths, and consecutive IDAT before frame reuse and decode. Both readers reject compressed international text. A refused capture after resize preserves the channel fence, one recorded mutation and no verified capture receipt. The first full run retained one test expectation failure and the corrected exact rerun passed. Native frame production and sustained GPU/RSS measurements remain open. MSS-12 stays PARTIAL. [Commands, baseline failures and hashes](technical-debt-remediation.md#align-independent-desktop-png-admission-with-the-router-chunk-policy)

### Desktop process-birth receipt binding

Exact Windows source `251864af373ade1880c1540b9a605db51cc66119` passed 136 Desktop tests, one Rust MCP stdio test, format, compile and strict Clippy. PNG sidecars and terminal owner close responses now match the session's exact launch birth when it is known. Launch rollback carries the same original birth. The fixtures verify no duplicate close after a mismatched or missing birth and retain the original success and legacy checks. Native exit and window-generation verification remain open. MSS-07 and MSS-11 stay PARTIAL. [Commands, baseline failures and hashes](technical-debt-remediation.md#require-known-process-birth-in-desktop-frame-and-close-receipts)

### Handoff staging storage admission

Exact Windows source `9d248150b4936c8204e76eb6808f89654e984521` passed 138 Desktop tests, one Rust MCP stdio test, format, compile and strict Clippy. Before reserving a handoff, the configured floor now includes the precise logical byte cost of the manifest, receipt schema and selected images. Low space or an unavailable measurement refuses the new attempt before CLI dispatch. A preceding or competing attempt retains OUTCOME_UNKNOWN. Output files written after CLI dispatch and aggregate storage remain open. MSS-17 stays PARTIAL. [Commands, initial failures and hashes](technical-debt-remediation.md#apply-the-configured-storage-floor-before-staging-a-handoff)

### Started handoff result and receipt validation

Exact Windows source `095ff818a77f35448ef17d1ccda59d0856fed40e` passed 141 Desktop tests, one Rust MCP stdio test, format, compile and strict Clippy. An incomplete result after confirmed CLI start remains OUTCOME_UNKNOWN, even if output contains authentication or rate-limit language. RECEIVED requires exit code 0, a complete exact receipt and retained trace and analysis. The original two fixture failures are preserved. Live model delivery is NOT_RUN. [Commands, baseline failures and hashes](technical-debt-remediation.md#preserve-uncertainty-after-cli-start-and-verify-the-handoff-receipt-shape)

### Desktop cleanup on diagnostic write failure

Exact Windows source `ec62e969241512206b980ade795a6eedef4530e5` passed 142 Desktop tests, one Rust MCP stdio test, format, all-target check and strict Clippy. An owned process fixture reproduced actual stderr BrokenPipe (Win32 232) and retained Router exit code 5 after the fix. The initial Clippy failure in the fixture and the exact recheck are both retained. Desktop closes or schedules its quit before reporting diagnostics on the affected paths. Fully blocked stderr and real Makepad exit remain open. [Commands, original failures and hashes](technical-debt-remediation.md#preserve-retained-desktop-router-cleanup-when-stderr-fails)

### Peer process result after a stdout close error

Windows source `5abdca8b259a5a9801826967cd487152ea98d18d` passed all 670 Python tests, including 36 transport tests. Two owned child scenarios reproduced the prior loss of exit 23 or of the original wait timeout. The Peer now keeps the process result and separately reports the close error on stderr. A still-live launcher remains `CLEANUP_PENDING`. Protocol stdout stays clean, with no retry or process termination added. The test injects the close error after real fixture stream closure. Actual native handle recovery and live Makepad cleanup remain open. [Commands, baseline and hashes](technical-debt-remediation.md#preserve-the-peer-process-result-when-stdout-close-fails)

### Desktop worker start refusal

Exact Windows source `89ec43402bf832d59cdd941a6a97a1cf8215bc2b` passed 145 Desktop tests, one MCP stdio test, format, compile and strict Clippy. A thread creation refusal before dispatch now records `NOT_DISPATCHED`. It creates neither a pending job nor a timeout. The recording path keeps the earlier reviewed package and handoff result. An existing cleanup check still requires the original connection. The two baseline panics are preserved. The tests inject the start error in the queue and leave actual Windows resource exhaustion and live GUI qualification `NOT_RUN`. [Commands, baseline and hashes](technical-debt-remediation.md#report-desktop-worker-creation-failure-before-dispatch)

### Live Router authorization requires SQLite coordination

Exact Windows source `24d5d2b1f4abaa08f6e178b4949aeeb58f7cd9ed` passed 673 Python tests and one MCP stdio test. Ordinary live requests and Writer transfer now return `COORDINATION_UNAVAILABLE` before calling Remote when the Store is absent. Writer fixtures use real SQLite and retain the target's exact FIFO result. The cached terminal and local lookup controls passed. Live Makepad and the external adapter remain `NOT_RUN`. [Baseline, source and hashes](technical-debt-remediation.md#require-coordination-before-router-live-requests)

### Owned cleanup during a coordination fault

Exact Windows source `325b0580212960a08b34f4479b86d274b2eb5994` passed 676 Python tests, 145 Desktop tests, one MCP stdio test, format, check and strict Clippy. A confirmed local exit remains available while the missing Store, missing expected row or interrupted shared write is unresolved. Desktop accepts the identity-bound pending reply and the Router retains the original owner context for an explicit recheck. Failure to open the Store before a first app-row write permits local unpublished cleanup. Baseline and first focused failures are retained. Production GUI shutdown remains `NOT_RUN`. [Commands, baseline and hashes](technical-debt-remediation.md#keep-local-exit-evidence-during-unconfirmed-coordination)

### Build registry and FIFO outcomes survive diagnostic errors

Exact Windows source `ff07d591611ffa9d22a2e5719e4bdf4718145413` passed 677 Python tests and one MCP stdio test. A diagnostic error no longer prevents the FIFO receipt from being committed or replaces the returned outcome in the verified registry routes. A lost result after replacement remains `OUTCOME_UNKNOWN`. Before replacement, the existing definite refusal and prior registry bytes are preserved. The baseline stdout leak and lost responses are retained in the logs. Unbounded stderr stalls and live Makepad remain outside the verified scope. [Commands and hashes](technical-debt-remediation.md#preserve-build-registry-and-fifo-results-when-stderr-fails)

### Capture recovery after Desktop viewport changes

Exact Windows source `1f82d578255ee55f6719e09da0f869a8ac9ac3fd` passed 146 Desktop tests, 106 Python resize/capture tests, one MCP stdio test, format, check and strict Clippy. Explicit tab selection after a verified capture refusal can request a passive frame when the old viewport mapping is obsolete. The selected session and window remain bound. The fixture changes the viewport again during the capture, confirms the frame is presented without input mapping and checks the next resize targets the latest viewport. Live renderer and input qualification remain `NOT_RUN`. [Commands, reproduction and hashes](technical-debt-remediation.md#recover-a-read-only-capture-after-viewport-changes)

### Same-size Desktop preview texture reuse

Exact Windows source `e3fe28f69b051b69a25502874177b602a56aee2b` passed 148 Desktop tests, one MCP stdio test, format, check and strict Clippy. In the 128×96 two-tab fixture the retained CPU pixel allocation after one changed frame decreased from 147,456 to 98,304 bytes. Both tested update paths kept the original selected texture handle, wrote the new pixels and left the other tab intact. Incompatible and Full updates retain the original allocation behavior. The measurement covers Cx texture buffers, and live GUI, D3D11 allocation and process RSS remain `NOT_RUN`. [Commands and hashes](technical-debt-remediation.md#reuse-same-size-desktop-preview-texture-storage)

### Router replies during a diagnostic write failure

Exact Windows source `0abee324cbe48acbcb5286bdddf75d25b2c24dd4` passed 679 Python tests and one MCP stdio test. Unwritable launch and channel evidence retains the original response, including the App ID for cleanup and Writer's uncertain FIFO receipt. The shared channel-state writer preserves the prior classification. The tests verify that a failed stderr write and absent stderr leave the protocol reply intact, with no repeated native write or close. Live guest and blocked stderr qualification remain `NOT_RUN`. [Commands, baseline and hashes](technical-debt-remediation.md#preserve-router-results-when-evidence-and-stderr-writes-fail)

### Headroom check before starting a Desktop recording

Exact Windows source `9ad59e20a42541a2183352d453dafd4ad4278f62` passed 151 Desktop tests, one MCP stdio test, format, check and strict Clippy. Starting a recording measures available space after collecting evidence and before allocating a directory. The new check includes eligible PNG and tree bytes and the journal-entry budget. The fixture refused a second recording without altering the first, then completed Stop. This extends the existing configured floor and leaves aggregate quota, concurrent disk consumption and live qualification open. [Commands, boundary proof and hashes](technical-debt-remediation.md#check-the-recording-payload-before-allocating-its-directory)

### Opt-in Router guard for pointer input from a compact preview

Windows source `2b3eb8a152562b11ba70431027c6c51e34d04729` passed all 685 Python tests and one MCP stdio test. A geometry preview can return the shared FIFO sequence with its pixels. The Router cancels the guarded pointer ticket with `STALE_FRAME` before Remote when subsequent work on the same app has started. Fixtures cover two authorized connections, receipt pruning, separate App IDs and a new explicit capture. This adds a Router contract. Desktop propagation, native window generation and live GUI qualification remain open. [Protocol, limits and evidence](technical-debt-remediation.md#bind-compact-previews-to-the-shared-fifo-sequence)

### Desktop pointer input carries the drawn frame sequence

Windows source `50eb83ab69cc2c92d53c6af854b7b1e4c3a2d026` passed 152 Desktop tests, one MCP stdio test, format, check and strict Clippy. Under the negotiated Router capability, the number follows the actual Desktop draw projection into the pointer request. A change in the number invalidates earlier gestures even when the PNG repeats. A verified refusal leaves the old gesture cancelled. A contradictory acknowledgement keeps the uncertain-outcome classification. Existing peer compatibility, original target checks and downstream native qualification are described in the ledger. [Commands, initial failures and evidence](technical-debt-remediation.md#carry-the-shared-sequence-through-the-drawn-desktop-frame)

### Exact opened path for frame artifacts

Windows source `5eba56d1e0399f03ea01e3b8fa699782ac07bf91` passed 153 Desktop tests, one MCP stdio test, format, check and strict Clippy. The frame reader checks the full opened path for both PNG and its sidecar. It refuses a sibling with identical bytes before consuming the handle, and accepts the original artifacts in the fixture. General Windows filesystem isolation and live Makepad remain open. [Commands, limits and evidence](technical-debt-remediation.md#verify-the-full-opened-path-of-desktop-frame-artifacts)

### Peer observation after a stdin close error

Windows source `19b339ff44b63d79d362ab3cebfa6bc550f8f871` passed 686 Python tests and one MCP stdio test. The retained peer can still drain stdout and observe the process when stdin marks itself closed after a close error. The fixture observes exit 23 in the successful case and preserves pending cleanup for a still-live child or an input stream left open. Live app teardown remains NOT_RUN. [Commands, baseline and hashes](technical-debt-remediation.md#continue-peer-exit-observation-after-an-error-closing-stdin)

### Independent Desktop Router and recording shutdown

Windows source `fa0cb0d3c75582b621fda2bbd4b1ef0a6879c62a` passed 154 Desktop tests, one MCP stdio test, format, check and strict Clippy. A real Windows pipe fixture confirms the owned child can flush 256 KiB after EOF while local recording finalization is held. Finalization and observed process exit both complete in the fixture. The old order failed the same regression. Live Makepad shutdown and indefinitely blocked filesystem calls remain open. [Commands, baseline and hashes](technical-debt-remediation.md#observe-the-desktop-router-alongside-recording-finalization)

### Preserve recording failure and uncertainty at the Desktop deadline

Windows source `217472b756ffe38d7a5cbe3b4c3fc461d9a371e8` passed 156 Desktop tests, one MCP stdio test, format, check and strict Clippy. A discarded Stop response no longer masks an incomplete local journal when the Router exits cleanly. The Desktop deadline names unconfirmed finalization or completion per affected tab and retains the worker cleanup diagnostic. The joined path does not repeat an earlier Stop. Live shutdown remains NOT_RUN. [Commands, baseline and hashes](technical-debt-remediation.md#preserve-recording-outcomes-when-desktop-shuts-down)

### Launcher cleanup survives a returned stderr error

Windows source `6ff233c54f1099f6bfb6273751f28379a9d8a4d3` passed 686 Python tests, one MCP stdio test and the PowerShell log, lifecycle and helper checks. Fixture-only follow-up `3671c08b697b18b068b64c90677c28e2d97dc440` completes the retained-process gate with 22 passing checks against the same launcher hash. The injected stderr error no longer prevents owned cleanup or publication of the pending receipt in the fixture. Live Makepad teardown and blocked native diagnostic writes remain outside this result. [Commands, original failures and hashes](technical-debt-remediation.md#keep-launcher-cleanup-independent-of-diagnostic-write-failures)

### Storage admission for compact resize and recording Stop

Exact Windows source `f1dd1153d71cf890f716b080c699bb87b9accd7f` passed 687 Python tests, 158 Desktop tests, one MCP stdio test, format, check and strict Clippy. At an insufficient floor the Router refuses the tested compact geometry change before sending resize. Desktop skips optional after files and preserves the terminal journal and prior evidence. The tests cover failed measurement and an exact fully admitted boundary. A native storage-pressure run and an aggregate data-root quota remain open. [Commands, baseline and hashes](technical-debt-remediation.md#check-headroom-before-compact-resize-and-optional-stop-evidence)

### Preview buffers and keyboard scheduling

Exact Windows source `9f49b6946e451e05ea4ccc64c3a519a4b1272df7` passed 688 Python tests, 160 Desktop tests, one MCP stdio test, format, check and strict Clippy. The three baseline regressions cover a duplicate JSON-RPC buffer, an extra CPU texture after a repeat capture and a delayed preview during stable typing. The fixed headless Cx test preserves the selected texture and the adjacent tab while updating geometry. Native paint cadence, process RSS and GPU memory remain open. [Commands and evidence](technical-debt-remediation.md#reuse-verified-frame-buffers-and-give-preview-a-turn-during-typing)

### Confirmed stale-frame refusal after a lost SQLite reply

Exact Windows source `bf30ea2834cea028934cfc237dcc7461bc8cd7a5` passed 689 Python tests and one MCP stdio test. The Router recovers `STALE_FRAME / CANCELLED / NOT_DISPATCHED` only from the exact committed refusal. The fixture preserves the generic unverified reply when readback fails. Neither case sends input or retries it. [Commands and evidence](technical-debt-remediation.md#restore-the-stale-frame-receipt-after-sqlite-loses-its-reply)

### Catalog handle identity and action journal headroom

Exact Windows source `176f0d4de9d825bea142c076d0c7beba127f8e31` passed 690 Python tests, 161 Desktop tests, format, check, strict Clippy and one MCP stdio test. Exact follow-up `b33fb66eac521a7e418e3034061b7e4dcefbd365` passed 691 Python tests and one MCP stdio test. It retains the Desktop source from the first commit. The catalog check refuses a differently named opened file before decode and the reader releases its verified handle before parsing. Replacement between reads passes, including the 363-unit temporary path. Action journal admission preserves existing recording bytes and permits the terminal entry after a refusal, with the Remote result kept separate. Native ACL, live space pressure and aggregate retention remain open. [Commands, earlier failures and hashes](technical-debt-remediation.md#verify-the-operator-catalog-handle-and-reserve-room-for-recorded-action-lines)

### Failed stdin and a queued reply at the Desktop timer

Exact Windows source `4d3658b0232deb37d98d18997b7f36b8f8e80b73` passed 691 Python tests. The locked offline Rust workspace passed 163 tests, including 162 Desktop and one MCP stdio test. Metadata, formatting, all-target check and strict Clippy exited 0. Closed and absent stdin now lead to one owned Router cleanup and an error exit. Desktop uses an already queued reply for the matching pending tab before declaring timeout. The fixture preserves the neighboring session and retains an unknown outcome when the reply is absent or belongs to a different tab. Native GUI scheduling and whole-process shutdown stay open. [Commands, failures and GitHub snapshot](technical-debt-remediation.md#settle-failed-stdio-readers-and-ready-desktop-replies-before-timeout-invalidation)

### Launcher wait after stdout failure and passive capture after permission loss

Exact Windows source `1ce57a5ae5f0ef2ff04a87b8b5e31557673dd4e5` passed 692 Python tests and 164 Rust workspace tests. Metadata, format, all-target check and strict Clippy exited 0. The retained process fixture observes exit 23 after a stdout drain error and preserves a timed-out live process as `CLEANUP_PENDING`. The Desktop fixture retains an authorized read-only frame across a simultaneous DPI and permission change, with the old input projection removed. Native teardown and live GUI checks remain open. [Commands, original failures and hashes](technical-debt-remediation.md#observe-launcher-exit-after-a-stdout-drain-fault-and-retain-passive-previews)

### Retirement readback and explicit recovery of a stale mapped preview

Exact Windows source `344a124b8046f8080c6078cc8b7e6625aa678792` passed 165 Rust workspace tests and 693 Python tests in the serial recheck. The first full Python run had one shutdown fixture failure, then the exact fixture passed in isolation. The cause of the first failure was not established. Metadata, format, all-target check and strict Clippy exited 0. Router observes the exact stored retirement after a lost SQLite reply. A missing readback, wrong identity or earlier failed cleanup preserves the unresolved result. Desktop exposes a typed `STALE_GEOMETRY` refusal from mapped read-only Preview, and explicit selection can request one passive frame while keeping the recording active. The tests use temporary SQLite, owned stdio and headless state. Native guest exit and live GUI presentation remain open. [Commands, baseline failures and hashes](technical-debt-remediation.md#confirm-committed-connection-retirement-and-recover-stale-mapped-preview)

### Remote discovery file identity and first raw input reads

Exact Windows source `3ff1be826273b32f223d97c0ce0ba6109d64d0b3` passed 696 Python tests and one MCP stdio integration test. The actual Windows file-open guard refuses the other pathname even with matching fixture bytes, in both discovery layouts. The raw input preflight uses the original queue deadline. A received late reply and a lost reply keep separate result classifications, and the fixture proves zero native input calls. Native handshake races, live window identity and end-to-end input timing remain open. [Commands, baseline and fixture failures, hashes](technical-debt-remediation.md#bind-remote-discovery-handles-and-raw-input-observations)

### Recording journal provenance and screenshot admission

Exact Windows source `ebf4abc80fe2c56c3670a1ef1015543189d210da` passed 167 Rust workspace tests, including 166 Desktop and one MCP stdio test. Metadata, format, all-target check and strict Clippy exited 0. The recording fixture refuses a screenshot before it can create an unreferenced PNG, preserves the terminal reserve and prepares the valid package. Export verifies the bytes and SHA-256 of the synced action journal before applying export privacy settings. The existing manifest and privacy tests passed. Native recording behavior and combined data-root retention stay open. [Commands, baseline failures and hashes](technical-debt-remediation.md#bind-desktop-exports-to-the-recorded-action-journal)

### Verification publication at the build registry switch

Exact Windows source `2cb3bebc9b739ae6a47b835907a084b170779b99` passed 698 Python tests and one MCP stdio integration test. The Router prepares candidate evidence before the registry lock. It writes and checks the JSON after locked selection, candidate pin verification and state staging. A conflict or staging fault leaves the existing evidence intact and creates no new verification file. The existing registry verification schema carries the retained file reference when a replacement succeeds but its reply is lost. Native promotion and cumulative storage remain open. [Commands, original failures and hashes](technical-debt-remediation.md#publish-build-verification-evidence-only-after-the-locked-selection-check)

### Reject nonfinite JSON on the originating channel

Exact Windows source `01153987978f061a61856542308585501cca12b7` passed 700 Python tests and one MCP stdio integration test. The Router rejects nonfinite MCP requests with a parse error and processes a subsequent valid request on the same stream. It retires the single Remote Peer that returns a nonfinite outer frame. The Windows fixture confirms successful EOF cleanup and continued responses from a second Peer. The first full run caught a resize classification regression. The final change keeps the application-level text parser and verifies the existing resize refusal and outcome rules. Native lifecycle and OS-stalled calls remain open. [Commands, original failures and hashes](technical-debt-remediation.md#reject-nonfinite-numbers-before-forwarding-json)

### Recheck the configured floor at retained frame admission

Exact Windows source `65f1a2b353f01f77f71c7e024dfacf5d1584750b` passed 704 Python tests and one MCP stdio integration test. The ordinary, attached and build-candidate fixtures refuse retained capture after a failed second sample and keep the refusal distinct from an uncertain resized window. A drop after dispatch leaves one resize attempt, zero capture requests and a bound unknown receipt. The first failure, exit codes, commands, exact source and hashes are retained. Live guest captures and aggregate storage remain open. [Commands and evidence](technical-debt-remediation.md#recheck-storage-before-dispatching-retained-frame-work)

### Passive Desktop view after a verified storage refusal

Exact Windows source `c6b26287470a56fb1da8477e4b228faae31a94ba` passed 170 Desktop tests, one Rust MCP stdio test and the targeted Python Router receipt test. Formatting, workspace all-target check, strict Clippy and the diff check passed. The Desktop uses a journaled pre-dispatch storage refusal to keep the recording active and obtain updated passive frames for the same viewport size. The frame has no input mapping. A malformed correlated receipt keeps the selected outcome uncertain while the neighboring status request succeeds. Native presentation and renderer behavior remain unverified. [Commands, failure and hashes](technical-debt-remediation.md#keep-desktop-preview-after-a-confirmed-resize-storage-refusal)

### Bind orderly retirement to the saved connection identity

Exact Windows source `e6ec3881411bb2c581b91212c937ead22a6e46b2` passed 706 Python tests and one MCP stdio integration test. Ordinary retirement verifies the same saved registration used for retirement readback. Missing and conflicting records leave shutdown unconfirmed. The temporary database, rollback, exact readback and neighboring authorization fixtures check the journal and grants. Real lifecycle and native cleanup remain unverified. [Commands, original failures and hashes](technical-debt-remediation.md#check-exact-registration-before-retiring-a-connection)

### Desktop cleanup returns independently of stderr

Exact Windows source `03ede3e66f4ea81c790c13c0e8a8c3827bb57580` passed 172 Desktop tests and one MCP stdio integration test. Workspace formatting, all-target check, strict Clippy and the diff check passed. The held-lock fixture retains the observed owned exit result and returns from both Desktop close branches. The open diagnostic pipe receives the two cleanup messages. At process exit, the diagnostic writer is best effort. Native Desktop/guest exit remains unverified. [Commands, original failure and hashes](technical-debt-remediation.md#keep-desktop-shutdown-independent-of-diagnostic-output)

### Validate transport text and retain the reply deadline

Exact Windows source `0631b09cf8e5c1e0983d208eaa72893275dfff80` passed 710 Python tests and one MCP stdio integration test. Invalid Unicode is refused on its originating channel. A completed observation can miss its explicit deadline and leave a reusable Peer. Deadline expiry or shutdown during decode after mutation dispatch leaves one durable unknown receipt and no replay. Native process and OS-stalled shutdown remain unverified. [Commands, original failures and hashes](technical-debt-remediation.md#validate-unicode-and-recheck-the-deadline-after-json-decoding)

### Router cleanup returns when stderr is full

Exact Windows source `d194503a8204065d67e085b15914865b56f64036` passed 711 Python tests and one MCP stdio integration test. The full-pipe fixture returns exit 1, records the first membership failure, releases the second membership and retires the viewer. The owner and both READY app records stay intact. The writable-pipe control receives diagnostics. The entry point gives the background writer a bounded opportunity to finish after cleanup, with best-effort delivery. Native app shutdown remains unverified. [Commands, original failure and hashes](technical-debt-remediation.md#keep-router-cleanup-independent-of-a-stalled-diagnostic-pipe)

### Verify the opened build state and executable through selection writes

Exact Windows source `b28f1c7d71f8441876482399a9761475ecf364fd` passed 713 Python tests and one MCP stdio test. The registry refuses a substituted same-byte state file before parsing. Windows enforces the selected executable pin while register, activate and rollback replace state. The fixtures confirm normal reuse and preserved error classifications. Live activation and broad path/ACL qualification remain open. [Commands, original failures and hashes](technical-debt-remediation.md#bind-build-registry-reads-and-replacements-to-verified-handles)

### Bind participant attachment to the admitted launch profile

Exact Windows source `a3e51485ba666e136c36fdedadbd0e91a32aea00` passed 715 Python tests and one Rust MCP stdio integration test. The current owner contributes an independent launch profile digest. The tested participant refuses inconsistent revisions or executable hashes before Remote startup and releases its provisional membership. Older launch receipts retain the receipt-pinned profile path and its existing access rules. Live mixed-version interoperability remains unverified. [Commands, original failures and hashes](technical-debt-remediation.md#bind-participant-attachment-to-the-admitted-launch-profile)

### Verify the opened file before reading launch profiles

Exact Windows source `30572d50e139f8d8390efe93c15cd60e0644a8e6` passed 716 Python tests and one Rust MCP stdio test. The Router refuses a profile opened at a different path even when its SHA-256 matches, releases the provisional membership and allows a new verified attach. The same reader covers templates, build configuration, adapter staging and auxiliary Remote setup. Live launch and whole-lifecycle path provenance remain unverified. [Commands, baseline failures and hashes](technical-debt-remediation.md#verify-the-opened-file-before-reading-launch-profiles)

### Start participant client shutdown before waiting for membership

Exact Windows source `cea92a60501dd2474bd023241af2a72e48c68284` passed the full rerun of 716 Python tests and one MCP stdio test. In the fixture, the two owned client processes exit while the membership call is held. Receipt confirmation still waits for the exact membership release, and the owner and neighbor retain their queued work. The first full run recorded a `WinError 145` in Discovery fixture cleanup. The isolated test and full rerun passed on the same source. The cause remains unverified. Live teardown remains `NOT_RUN`. [Commands, original failures and hashes](technical-debt-remediation.md#start-participant-client-shutdown-before-waiting-for-membership)

### Refuse ambiguous transparency in 16-bit PNG frames

Exact Windows source `7db9d55330ac6971f637029cf4f31628fb65a314` passed 717 Python tests, 173 Desktop tests and one MCP stdio test. Formatting, workspace all-target check, strict Clippy and the diff check passed. The baseline grayscale fixture produced inverted alpha. Router and Desktop now refuse 16-bit grayscale and RGB transparency keys whose sample bytes differ. Supported controls preserve frame hashes and the expected decoded alpha. A dispatched resize with this unsupported frame remains OUTCOME_UNKNOWN. Live presentation and sustained GUI/GPU resource use remain NOT_RUN. [Commands, original failures and hashes](technical-debt-remediation.md#refuse-ambiguous-transparency-in-16-bit-png-frames)

### Bound cross-session discovery and idle registration lookups

Exact Windows source `a50c8c91229226b58d70456236f2f4f32b531516` passed 719 Python tests, one MCP stdio test and the mixed-source temporary SQLite fixture. Adding 1,024 foreign READY shares changed default and scoped query work from [477, 373] to [479, 375] VM instructions. With 512 same-session registrations without READY shares, the fallback keeps the two counts at [581, 478]. The view and retained rows match both fixture contracts. Aggregate native workload and retention qualification remain open. [Commands, source revisions, baseline failures and hashes](technical-debt-remediation.md#bound-cross-session-discovery-and-idle-registration-lookups)

### Require a fresh input projection after confirmed stale geometry

Exact source `8d6da94b47483f5ac9e6f93966b59fe85edb9c68` passed 719 Python tests, 174 Desktop tests and one MCP stdio test on Windows. Formatting, workspace all-target check, strict Clippy and diff checking passed. A confirmed before-send geometry refusal fences keyboard and pointer mapping for that tab. Recovery requires a new verified mapped frame, while a malformed Router refusal keeps the affected input outcome unknown. Live window-generation and presentation tests remain NOT_RUN. [Commands, original failures and hashes](technical-debt-remediation.md#require-a-fresh-input-projection-after-confirmed-stale-geometry)

### Bound retained stderr for additional Remote clients

Exact Windows source `f5f77fdd14b2a93c8201423a678ba98f1eb3819f` passed 721 Python tests and one MCP stdio integration test. Additional Remote clients share 32 stderr log reservations per connection. In the fixture with a two-pair limit, four starts kept four files and left the earlier pairs byte-identical. The final client initialized and completed EOF cleanup after saturation. An unrelated connection still had its own allowance. Retention across separate connections and aggregate native use remain open. [Commands, failures and evidence hashes](technical-debt-remediation.md#bound-retained-stderr-for-additional-remote-clients)

### Preserve the stable preview deadline and confirm the frame geometry at publication

Exact Windows source `8b00caf0d837a233b5044836e9c7c1846dafc1b9` passed 722 Python tests, 175 Desktop tests and one MCP stdio test. Formatting, workspace all-target check, strict Clippy and diff checking passed. The stable mapped view keeps the next poll across unrelated completions and rearms from the last verified observation if the one-shot was consumed during work. Router checks the exact window and geometry after PNG verification. The fixture refuses a closed or moved mapping without another capture or resize. Native presentation latency remains NOT_RUN. [Commands, baseline failures and hashes](technical-debt-remediation.md#preserve-the-stable-preview-deadline-and-confirm-the-frame-geometry-at-publication)

### Bound first snapshot Remote setup by the queue deadline

Exact Windows source `6ef1924bcc92e9410e4b883b321a84eca35296ad` passed 725 Python tests and one Rust MCP stdio test. After the snapshot deadline, the two owned fixtures exit through EOF while the tool and durable receipt report `DEADLINE_EXPIRED / FAILED / NOT_APPLIED`. The tests confirm no snapshot reaches the client. An unconfirmed exit still retains the auxiliary client. Native Remote latency and total response time under blocked OS calls remain open. [Commands, original failures and hashes](technical-debt-remediation.md#bound-first-snapshot-remote-setup-by-the-queue-deadline)

### Bound semantic preflight and the initial resize status write

Exact Windows source `5b80e58d4c56959fefd39e9baecb9503719edaa3` passed 729 Python tests and one Rust MCP stdio test. Late semantic confirmation prevents the action and keeps the SQLite receipt at `FAILED / DEADLINE_EXPIRED / NOT_APPLIED`. An unsent resize status consumes no capture quota. An admitted status can finish late and still prove the existing size. A dispatched size change keeps its independent proof budgets. Native timing and stalled system calls remain unverified. [Commands, original failures and hashes](technical-debt-remediation.md#bound-semantic-preflight-and-the-initial-resize-status-write)

### Bound candidate re-observation and stop its lock wait on shutdown

Exact Windows source `1c64787331281d270b95070424552f1adee3e36c` passed 731 Python tests and one Rust MCP stdio test. A candidate action now uses the original deadline for its evidence query and auxiliary startup. Shutdown settles the tested claimed ticket without waiting for the read lock to be released. The fixtures preserve the distinction between late confirmation, loss of a read reply and an unresolved mutation. Real Makepad timing and total native shutdown remain open. [Commands, original failures and hashes](technical-debt-remediation.md#bound-candidate-re-observation-and-stop-its-lock-wait-on-shutdown)

### Stop queued snapshot and activation and bound activation observations

Exact Windows source `7ad187f40c195e78f5742b94c62609faa07573f8` passed 734 Python tests and one Rust MCP stdio test. The snapshot and activation tickets settle as refused while the read lock is still held. The owner can still close the owned app once. An expired activation response stops further observations and leaves registry bytes intact. Real Makepad timing and whole-process native shutdown remain unverified. [Commands, original failures and hashes](technical-debt-remediation.md#stop-queued-snapshot-and-activation-and-bound-activation-observations)

### Check free space before staging build activation and writing its evidence

Exact Windows source `043cae50e58a7a1def753e0b380c106463ae5ef6` passed 737 Python tests and one Rust MCP stdio test. The registry and evidence writes each check the configured floor and their exact logical payload. Low or unmeasurable space leaves the active selection and earlier files intact. The fixtures inject the free-space readings and check the actual writes. Physical allocation and aggregate retention remain unverified. [Commands, original failures and hashes](technical-debt-remediation.md#check-free-space-before-staging-build-activation-and-writing-its-evidence)

### Keep additional Remote clients available when stderr retention is refused

Exact Windows source `f6b0a5e7c72d7ed7e9ea041003d64e68376a2934` passed 739 Python tests and one Rust MCP stdio test. The additional Remote client fixture starts, completes status and exits by EOF with optional logs suppressed under pressure or unavailable measurement. Recovered space admits another log pair. The earlier pair stays byte-identical. Real volume exhaustion and aggregate storage remain unverified. [Commands, original failures and hashes](technical-debt-remediation.md#keep-additional-remote-clients-available-when-stderr-retention-is-refused)

### Bound participant roster reads with indexed pages

Exact Windows source `cc3dd45702490d53727eab5ed00c1e5c926dc53b` passed 741 Python tests and one Rust MCP stdio test. The two measured pages keep their SQLite work at 305 and 318 instructions as 2,000 same-app grants are added. Each page performs four fixture liveness calls. Oversized full requests return a page-required code and the grants remain intact. Live process-probe latency and aggregate retention remain open. [Commands, original failures and hashes](technical-debt-remediation.md#bound-participant-roster-reads-with-indexed-pages)

### Skip settled owner-lost history during retirement and readback

Exact Windows source `29166f3b3f7d9e1b6e57a763c69e68ae5e712575` passed 743 Python tests and one Rust MCP stdio test. Adding 2,048 settled OWNER_LOST rows leaves first retirement, repeat retirement and readback at 1,135, 290 and 275 SQLite instructions in the measured fixtures. Active receipts on terminal apps are still examined, and the archive fields are preserved. One-time migration work and actual process shutdown remain separate. [Commands, original failures and hashes](technical-debt-remediation.md#skip-settled-owner-lost-history-during-retirement-and-readback)

### Skip redundant discovery sweeps for settled app history

Exact Windows source `e6000c907943a0ec2a1d46a35651ca9af688183a` passed 744 Python tests and one Rust MCP stdio test. In the fixture with 2,400 closed apps, SQLite instructions fall from 199,784 to 147,013 with the same 2,403-row response size. The active receipt and legacy overflow checks preserve their prior outcomes. Native latency and cumulative retention remain open. [Commands, original failures and hashes](technical-debt-remediation.md#skip-redundant-discovery-sweeps-for-settled-app-history)

### Keep pending participant detach on the original Desktop tab

Exact Windows source `cd0be49c1263c3310f77f18dd91512c5112e6d36` passed 177 Desktop tests, one Rust MCP stdio test and 43 Router tests, along with formatting, workspace check and strict Clippy. Both new regressions failed on the baseline. A pending participant detach keeps the original App ID and recording receipt. An explicit **Finish detach** uses the existing cleanup path. An exact terminal receipt frees only that tab. The public MCP contract is unchanged. Native teardown remains `NOT_RUN` and MSS-18 remains PARTIAL. [Commands, failures and evidence hashes](technical-debt-remediation.md#keep-pending-participant-detach-on-the-original-desktop-tab)

### Align Desktop data root and Windows handoff environment

Windows source `2736bd7826223a27dbbc1a6b70e8a713670b52a2` passed 180 Desktop tests, one Rust MCP stdio test, 27 Router catalog tests, formatting, workspace check and strict Clippy. Desktop uses the selected program root for source defaults and refuses data path shapes rejected by Router. The Windows Codex handoff child removes mixed-case `CODEX_` context variables and retains the authentication-root exception. Three regression failures were reproduced and preserved before the fixes. Installer, plugin and actual model delivery remain `NOT_RUN`. Audit totals remain 13 FIXED and 8 PARTIAL. [Commands and evidence hashes](technical-debt-remediation.md#align-desktop-data-root-and-windows-handoff-environment)

### Preserve passive preview timing and unconfirmed adapter cleanup

Exact Windows source `b51e34dc535916d656510833bbf616a87afd9d90` passed 181 Desktop tests, one MCP stdio test and 745 Python tests. Formatting, workspace check and strict Clippy passed. The passive timer fixture reproduces starvation from neighboring replies and same-tab selection. The adapter fixture reproduces an actual full private stderr pipe blocking the original cleanup report path. The revised path reports the typed failure before the pipe is released and keeps cleanup pending. Native paint timing and real adapter teardown remain `NOT_RUN`. MSS-13 and MSS-18 stay PARTIAL. [Commands, failures and evidence hashes](technical-debt-remediation.md#preserve-passive-preview-timing-and-unconfirmed-adapter-cleanup)

### Stop build activation at registry lock and staging boundaries

Windows source `60cadf01640a52056fd1a14e4eb030451a0d814d` passed 748 Python tests and one Rust MCP stdio test. Two original regressions reproduce a lock retry and temporary registry staging after connection stop. All three boundary checks now pass and match the stored `FAILED / CONNECTION_CLOSING / NOT_APPLIED` receipt. Existing uncertain replacement tests pass. Native shutdown and the duration of already-started system calls remain unverified. MSS-01 and MSS-07 remain PARTIAL. [Commands, raw failures and evidence hashes](technical-debt-remediation.md#stop-build-activation-at-registry-lock-and-staging-boundaries)

### Require exact inflated extent before Desktop PNG decoding

Exact Windows source `fbbaab47bba9394003d5db22eee20b136edd9aa2` passed 183 Desktop tests, one MCP stdio test and seven Python Router tests, plus formatting, workspace check and strict Clippy. A separate probe confirmed matching decisions for three identical PNG byte sequences. The original Desktop acceptance of surplus decompressed bytes was reproduced on preview, retained screenshot and resize. The new check rejects the image and preserves the unknown resize outcome. New decodes use a bounded preflight inflate through an already locked Makepad dependency. Native performance and resource qualification remain `NOT_RUN`. MSS-12 stays PARTIAL. [Checks, baseline failure and evidence hashes](technical-debt-remediation.md#require-exact-inflated-extent-before-desktop-png-decoding)

### Check PNG chunk names and document scaled capture evidence

Exact Windows source `2cfb1ddc7e7bcdde7a6fe031babe1d7882290d29` passed 184 Desktop tests, 750 Python tests and one MCP stdio test, plus formatting, workspace check and strict Clippy. Both validators require alphabetic PNG chunk types. The Router retains `OUTCOME_UNKNOWN / NOT_VERIFIED` after a dispatched resize returns a malformed PNG. Scaled capture keeps its tested compatibility path and independently matching the requested scale to the native source raster remains `NOT_VERIFIED`. MSS-12 stays PARTIAL. [Exact checks and proof](technical-debt-remediation.md#check-png-chunk-names-and-document-scaled-capture-evidence) · [Scaled capture contract](compatibility.md#scaled-capture)

### Bind guest and Remote EXE pins to the opened Windows path

Exact Windows source `e65f0a0e167e1088e6c1802b722fdd0e80c9e0d0` passed 752 Python tests and one MCP stdio test. The two regressions verify `IDENTITY_UNVERIFIED` for a second same-byte guest or Remote file, without publishing the participant or starting its client. The owner stays READY and exact-file attachment succeeds. The temporary-file sharing probe observed a permitted reader, refusal with WinError 32 for a writer and successful reopening after the pin. Loaded process image verification and wider path races remain `NOT_VERIFIED`. MSS-15 stays PARTIAL. [Exact checks and evidence](technical-debt-remediation.md#bind-guest-and-remote-exe-pins-to-the-opened-windows-path)

### Verify the registry lock and admit the full registration write

Exact Windows source `c159347673f8958838d2c272537d63408765367e` passed 757 Python tests and one Rust MCP stdio test. The registry confirms the final path and metadata of the handle used for its byte lock. The Windows fixtures reject a different lock and a new hard link, confirm real contention and keep the original compare-and-swap tests. A new registration samples the configured disk floor plus the full staged JSON size before creating the temporary replacement. The fixtures cover low space, failed measurement, exact headroom and unchanged repeat registration. Live build switching, concurrent changes to path ancestors and aggregate native disk pressure remain open. MSS-15 and MSS-17 stay PARTIAL. [Lock regression](technical-debt-remediation.md#bind-the-build-registry-lock-to-the-opened-windows-file) · [Registration commands and evidence](technical-debt-remediation.md#check-space-before-staging-a-new-build-registration)

### Bound launcher diagnostics under real Windows pipe backpressure

Exact Windows source `8487ab82c57fb4cb5e1b5f24d9b950f18b8fb2d9` passed 758 Python tests, one MCP stdio test and 139 PowerShell checks and cases. A full private stderr pipe blocked the baseline finalizer. The new launcher waits at most 50 ms for a single in-flight diagnostic. Under the same backpressure the extracted finalizer reaches owned cleanup, retains the unresolved client status and publishes one pending receipt, then its test process exits. The writable control confirms the expected warning. Native guest teardown and the overall Desktop close deadline remain unverified. [Original failure, exact commands and hashes](technical-debt-remediation.md#keep-launcher-finalization-independent-of-a-stalled-diagnostic-pipe)

### Settle pending approved handoffs within Desktop close

Exact Windows source `7ce730855691fe8609f87b45ee05d034745b7ba8` passed metadata, format, workspace check, strict Clippy, 191 Desktop tests and one MCP stdio test. Desktop close observes each pending handoff independently of the Router and preserves a ready receipt or attributes uncertainty to the original reviewed package. The retained inert child exited after cancellation following stdin EOF. Zero spawn calls on pre-admission cancellation establish `NOT_DISPATCHED`. After an interrupted start, `OUTCOME_UNKNOWN` still applies, including when local exit is observed. Installed CLI, live Desktop/guest shutdown, forced termination and remote delivery remain open. [Baseline, exact commands and hashes](technical-debt-remediation.md#settle-approved-handoffs-during-desktop-shutdown)

### Keep final recording observations out of the Close and Detach path

Exact Windows source `a505dc7f9532d2371c6529ca6120715d9b88f077` passed 194 Desktop tests, one MCP stdio test and the metadata, format, workspace check and strict Clippy gates. Both baseline regressions saw an optional screenshot request time out before any lifecycle request. The fixed Desktop sends the selected lifecycle request first. It writes its confirmed or unverified result to the recording and marks the absent final PNG and tree. The recorded Close with a lost reply remains `OUTCOME_UNKNOWN` without replay. Explicit Stop still requests final observations. Real guest cleanup remains outside this fixture result. [Commands, Windows stdio fixture and evidence hashes](technical-debt-remediation.md#dispatch-close-and-detach-before-optional-recording-observations)

### Bound launcher stdin writes before the EOF timer

Exact Windows source `d4c56bc266d7453bd6632b54e9a8f9fbde10b5a5` passed 758 Python tests, one Rust stdio test and 145 PowerShell checks and cases. The baseline launcher missed backpressure and waited for the test client to exit. An active write now has a monotonic 15-second budget. Empty upstream input keeps its ordinary wait. A late or unsettled write remains `OUTCOME_UNKNOWN` even with a confirmed client exit. The native private-pipe fixture observed the test timeout before its own child exited and preserved exact bytes under a timely reader. Real Makepad teardown remains unverified. [Baseline, commands and hashes](technical-debt-remediation.md#bound-launcher-stdin-backpressure-and-retain-unconfirmed-writes-at-exit)

### Enforce readiness admission and keep the passive owner preview cadence

Exact Windows source `cb9a58d8ecab1838c8362f997a4208896a1ccf20` passed 195 Desktop tests, one MCP stdio test, 758 Python tests, 148 PowerShell checks and cases, format, workspace check and strict Clippy. Launcher caps a status probe by its remaining monotonic readiness budget and refuses a late reply before `READY`. An exact late witness can still support cleanup. Desktop preserves the passive timer when resize is fenced by the measured storage refusal or by an unresolved result. The source checks retain the no-replay and input mapping boundaries. Live readiness, native teardown and presentation timing remain open. [Original failures, exact commands and hashes](technical-debt-remediation.md#bound-launcher-readiness-admission-and-preserve-passive-owner-preview-timing)

### Preserve registry staging ownership and enforce the compact preview limit

Exact Windows source `e6ba23069e19a28e1eb6ca788270afa8b404cf20` passed 196 Desktop tests, one MCP stdio test, 760 Python tests, metadata, format, workspace check and strict Clippy. Registry staging cleanup preserves an original pre-replacement refusal. The registry leaves the stage name alone after an attempted replacement, including after a lost result. Compact preview accepts up to 1 MiB on the wire and rejects the next byte. The legacy screenshot path retains its explicit larger allowance and passes its existing checks. Live registry behavior under disk pressure and sustained native resource use remain open. [Failures, commands and hashes](technical-debt-remediation.md#preserve-registry-staging-ownership-and-bound-compact-preview-replies)

### Windows teardown investigation disposition

The operator closed the standalone WinError 145 investigation and directed the
remediation to continue. The reproduced teardown result remains FAIL and the
underlying Windows cause remains NOT_VERIFIED. The separately successful
761-test invocation at `57fd1b178d7f8bdb6818dd339ae175cee669f7c9` retains
its observed PASS. The [source and evidence table](technical-debt-remediation.md#windows-head-qualification-after-the-intermittent-teardown-failure)
records both outcomes. MSS-01 and MSS-07 stay PARTIAL.

### Evidence from the separate follow-on branches

- Visible Owned source `5fa0ba5c70c3f928708c238e5bace7a95bc3def9`
  has a scoped native Todo acceptance for stale user activity (13/13 PASS)
  and an interactive three-series PASS on one owned Visible App ID. Local
  reports `proof/visible-owned-todo/stale-operator-734d8f19/REPORT.md`
  (SHA-256 `6139f5f372c709d963687ff8b6194bd7f3d7b98571c0963e8292a36bbb6a0982`)
  and `proof/iterative-ai-execution/interactive-559c8afd/REPORT.md`
  (SHA-256 `7fd6acb6055ddde0334170ee1ea753507e7804e513c365f0c2b163cc2dd79935`)
  identify the tested source. Broader native frame, window and shutdown
  qualification remains NOT_VERIFIED.
- The same Visible Owned source contains a Codex plugin package. Its five
  configuration and launcher fixture tests passed. See
  `local/mss-visible-owned-evidence/exact-5fa0ba5-windows/codex-plugin.log`
  (SHA-256 `fb56e5c79d6fa2bf4bdd1ae982a61355c0e1cf645f86813c1cd088e27b291079`).
  Installed Codex discovery and live model checks remain NOT_RUN.
- Scripted Mode source `a28d3280c4db806e714f7f6fbd7c489b8c221c74` has
  native Todo evidence for the bounded `set_value` and exact
  `wait_for_value` adapter. Its initial native wait-classification FAIL
  remains open. Full Toolkit parity remains NOT_VERIFIED. The local report
  `proof/iterative-ai-execution/scripted-6c40a427/REPORT.md` has SHA-256
  `c2e528e386328b8237ce727e9ab1c019322ec14980f5983bfd43484ba0eb33f0`.
  The separate branch records these results in
  `doc/iterative-ai-execution-acceptance.md` at `4103d87`.

The follow-on branches remain separate from this remediation branch. Their
results apply only to the listed source revisions and scenarios.

### Writer source export deadline

Exact Windows source `bfee0fa72baf9626ded15639e82d739d83130659` passed
38 Writer tests, the full 763-test Python suite, a Rust MCP stdio test
and diff check. Before the fix, a transfer with a 100 ms budget entered
the source Peer with its independent 28 s budget. Source export now uses
the admitted deadline for waiting for the channel, sending and reading.
A predispatch expiry leaves both apps ready. A lost response to an
already-sent source read retains `TRANSPORT_LOST`. Neither case reaches
the target paste queue. MSS-01 stays PARTIAL for the broader native and
OS-stalled-operation gates. [Reproduction, results and hashes](technical-debt-remediation.md#apply-the-transfer-deadline-to-writer-source-reads)

### Local plugin package and source Router over stdio

At follow-on source `4103d87ea97db94aa1756615cf05e9f5d80a671c`, tree
`932ffe2e8de88a9fa942137b6485b9b2d588c10e`, a test client launched the
package-declared `mss` command with an isolated empty profile root.
The real Router negotiated protocol `2025-06-18`. It returned 36 unique
tools including `mss_run_sequence`, matched all five startup module
SHA-256 values to the exact checkout and returned an empty profile
list. The client closed stdin, observed stdout EOF and recorded
launcher exit 0. The aggregate startup digest is
`7f4fccc9f88c6cb904ebe0f93f160f5e193a88287de892fbe5c8999994e4228d`.
The receipt includes the launcher command, package hashes, runtime
environment paths and raw request/response hashes. Local evidence
`local/mss-debt-remediation-evidence/plugin-stdio-local-04934b00/results.json`,
SHA-256 `ac5b5235669d3f824fbb13997ca9e7f43dfce46c2f8be8a92444fa729b50cafe`.

The local package-to-Router entry point is PASS. Discovery by installed
Codex, production installation, the live model and GUI remain NOT_RUN.

### Opened archive evidence, native error flags and final resize geometry

The exact Windows qualification used `f0d4c576aadd80e6eb7cc10db0fedc1d33f2d919`.
All six gates exited 0. The full Python suite ran 767 tests and the Rust
MCP stdio suite ran one. The three focused files ran 89 cleanup, 50 peer
and 118 resize tests.

Archive review rejects an unexpected opened file before any process query
or receipt write. The native transport retires a correlated tool reply with
a non-Boolean `isError` and preserves the already-sent action as unknown
without replay. Resize confirms the selected window's current mapping
after reading the PNG. The tested same-size DPI change leaves one
`OUTCOME_UNKNOWN / NOT_VERIFIED` mutation and no verified image receipt.

These results cover modeled geometry and app behavior plus real local
Windows I/O and SQLite fixtures. Native window-generation, ACL stability,
mixed Makepad revisions and presentation timing remain NOT_VERIFIED.
MSS-11, MSS-13, MSS-15 and MSS-18 stay PARTIAL. [Source, commands and hashes](technical-debt-remediation.md#confirm-archive-file-identity-native-tool-flags-and-final-resize-geometry)

### Verified participant resize and current SQLite storage evidence

Windows source `4e5067a6ecf426c561d5558835cb98ca2702809b` passed 768 Python
tests, 198 Desktop tests and one Rust MCP stdio test. Cargo fmt, check,
strict Clippy and diff check exited 0. The verified resize reply uses
the current participant grant. A read-only transition can keep its
verified image and removes its input mapping. An input-only downgrade
does not schedule another resize for the already verified viewport.
The independent neighboring session and the original operation receipt
are covered by local fixtures. Native presentation after a change of
authority stays NOT_VERIFIED. [Exact tests and evidence](technical-debt-remediation.md#preserve-current-human-view-rights-in-verified-resize-replies)

The exact current Store completed two isolated 2000-lifecycle storage
scenarios. The databases held 5,341,184 and 5,365,760 logical bytes,
2000 closed identities and 2600 receipts each. A separate 161-completion
run retained its verified close within the latest 128 terminal entries.
Native workload and total artifact storage stay NOT_VERIFIED.
[Measurements and exact source](technical-debt-remediation.md#measure-retained-sqlite-identity-and-receipt-history-on-the-current-store)

### Preserve independent shutdown evidence

Exact Windows source `0b96e2ff3175fcebf21b1e46739842062467bad5` passed
769 Python tests, 199 Desktop tests and the Rust MCP stdio test. Workspace
format, check, strict Clippy and diff check exited 0. In a Windows pipe
fixture, one SQLite operation recovery failed on an exact ID while the
neighbor's independently settled receipt permitted one close and observed
EOF and exit 0. The failed recovery stays unresolved. Desktop accepts
one already queued result at QuitRequested after closing admissions.
A verified finalization removes only its own recording from the close
timeout diagnostic. Live GUI exit and the overall shutdown limit under
OS stalls remain NOT_VERIFIED. [Commands, raw regressions and evidence](technical-debt-remediation.md#isolate-eof-receipt-faults-and-preserve-queued-desktop-close-evidence)

### Indexed PNG and compact capture qualification

Exact Windows source `7be2dc6aa03f7036138dd8f65739451406bfeb7e` passed
770 Python tests, 200 Desktop tests and the MCP stdio test. Cargo fmt,
check, strict Clippy and diff check exited 0. The existing bounded
inflated buffer now rejects used indices beyond a short palette
before Desktop decoding. The same four PNGs matched the Router verdict.
A confirmed capture sidecar and compact reply carry verified fields
and the existing MSS fields. A fixture's repeated compact response fell
from 2,097,966 to 788 bytes when Remote included 1 MiB of optional text.
The explicit inline response preserved its native data. Native memory
and aggregate retention remain NOT_VERIFIED. [Commands, counterexamples and hashes](technical-debt-remediation.md#validate-indexed-desktop-samples-and-bound-compact-capture-metadata)

### Opened-file admission before profile reads and evidence writes

Windows source `b6694e127baeb37351ac2b319faa66c3aec8586a` passed
123 capture tests, 201 Desktop tests, the Rust MCP stdio test,
four PowerShell suites, fmt, workspace check, strict Clippy and
diff check. The full Python run is FAIL. It ran 773 tests with
one WinError 145 while deleting the temporary fixture of a
launcher receipt test. The earlier integrated run retains three
WinError 145 cleanup errors. Both are recorded separately from the
successful focused checks.

Launcher profile reads verify the opened Windows file before using its
bytes. Desktop recording verifies the newly created writer before
sending evidence. New capture sidecars create exclusively. A repeated
preview replaces the directory entry after staging the verified record.
Both tested link timings preserved the separate fixture file. Native
process startup and full Windows ACL and namespace behavior remain
NOT_VERIFIED. MSS-15 stays PARTIAL. [Commands, retained failures and hashes](technical-debt-remediation.md#bind-profile-reads-recording-writers-and-capture-receipt-publication)

### Launch admission and Desktop cleanup recovery

Source `4933977bd1e6f1318f26d1c3e9dcdd86ed30fcde` passed all 775 Python
tests, 204 Desktop tests, the MCP stdio test, four PowerShell checks,
Cargo fmt, check, strict Clippy and the diff check on Windows. Earlier
WinError 145 errors retain FAIL and the standalone investigation
remains closed. The exact OS cause remains NOT_VERIFIED.

| Contract | Current behavior | Remaining qualification |
| --- | --- | --- |
| Prestart launcher failure | A confirmed pre-Popen refusal settles as FAILED_CLOSED. A Popen attempt with an unknown result stays CLEANUP_PENDING. | A lost or stalled native process start still needs real-host evidence. |
| READY publication | A shutdown observed after SQLite writer admission and before INSERT refuses the initial READY publication. | Actual process and registry recovery after Router loss remain NOT_VERIFIED. |
| Failed launch in Desktop | The affected slot keeps its App ID, rejects new launch or attach, and releases only after an exact original-connection recheck verifies terminal cleanup. The neighboring request is covered by a private pipe fixture. | Reconciliation after the original connection is lost and native Visible and Hidden teardown remain NOT_VERIFIED. |

MSS-01 and MSS-07 remain PARTIAL. The register has 13 FIXED and 8
PARTIAL. Native GUI in this qualification is NOT_RUN.
[Commands, regressions and evidence](technical-debt-remediation.md#keep-failed-launch-cleanup-tied-to-the-original-connection)

### Owner loss in Desktop and archive review

Windows source `4959a5e1ce8e906d22a7c1d1c302d1d8b2f4d338` passed 778 Python
tests, 206 Desktop tests, one MCP stdio test and four PowerShell
checks. Workspace fmt, check, strict Clippy and diff check passed.

| Contract | Verified result | Remaining qualification |
| --- | --- | --- |
| Launch receipt after transport loss | Desktop keeps the exact confirmed App ID, profile, PID and birth from READY. The unverified slot retains OUTCOME_UNKNOWN and cannot dispatch through a replacement worker. The fixture verifies a single rollback attempt when only the close response is lost. | Real Makepad lifecycle after loss of the worker process remains NOT_VERIFIED. |
| Archive of incomplete cleanup | Matching Router files preserve independent auxiliary and resource blockers. Conflicting records fail before querying a PID. The operator review has no process control authority. | Independent evidence of release is still required for an outstanding resource. |
| SQLite after real owner process exit | A Windows Python owner exits without retirement. Authorization rejects takeover, a previously running ticket stays OUTCOME_UNKNOWN, and queued work cancels before dispatch. | The published app is a fixture. Native Hidden and Visible cleanup remains NOT_RUN on this source. |

MSS-07 and MSS-17 remain PARTIAL. The register has 13 FIXED and
8 PARTIAL. Previous WinError 145 failures retain their status.
[Commands, counterexamples and evidence](technical-debt-remediation.md#preserve-launch-identity-and-incomplete-cleanup-after-losing-the-owner)

### Lifecycle receipt admission, input fence and preview staging

Windows source `390d648bcd16b65bba48940314df4b9adaa61caa` passed three new
Python file regressions, 208 Desktop tests, one MCP stdio test and four
PowerShell checks. Cargo fmt, check, strict Clippy and diff check passed.
The full Python run is FAIL. It ran 781 tests and recorded one
WinError 145 while deleting the temporary directory of the launcher
receipt reading fixture. The standalone investigation remains closed.

| Contract | Verified behavior | Remaining qualification |
| --- | --- | --- |
| Ownership, closure and launch-failure receipts | Exclusive creation refuses an existing hard-linked file and preserves its bytes. Independent cleanup recheck can record the eventual terminal result while the previous operation remains OUTCOME_UNKNOWN. | Full Windows ACL and concurrent ancestor replacement remain NOT_VERIFIED. |
| Desktop preview and addressed operations | A matching status with explicit OUTCOME_UNKNOWN prevents a new Desktop input or resize request and preserves same-app and neighboring reads in the wire fixture. | Native Human View behavior remains NOT_RUN on this revision. |
| Preview receipt staging | Three separate replacement attempts with a Windows handle held returned WinError 5. The original receipt stayed intact and three distinct temporary stages remained after fresh publication succeeded. | Bounded staging and aggregate retention remain PARTIAL. |

The register stays at 13 FIXED and 8 PARTIAL.
[Commands, regressions and file hashes](technical-debt-remediation.md#protect-lifecycle-receipts-and-respect-known-uncertainty-before-desktop-dispatch)

### Bounded preview staging and passive Desktop recovery

Windows source `f392b2c84777472bc1d54f86067fbf248c2057fd` passed 786 Python
tests, 209 Desktop tests, one MCP stdio test and four PowerShell
checks. Cargo fmt, check, strict Clippy and diff check passed. The
earlier isolated 128-test resize invocation stays FAIL with two
WinError 145 fixture teardown errors.

| Contract | Verified behavior | Remaining qualification |
| --- | --- | --- |
| Preview receipt staging | A single exclusive temporary slot belongs to each receipt. The retained Windows handle binds publication and removal of the uncommitted stage. The first publication preserves a target created concurrently. Lost rename results preserve the published receipt and return the original error. | An unverified stage occupies the slot until review. Aggregate retention, cross-filesystem behavior and power-loss durability remain NOT_VERIFIED. |
| Windows process exits before preview publication | The owned Python fixture exited 23 after writing the stage. Two later requests returned WinError 80 and preserved exactly one stage and the original published bytes. | The fixture covers file behavior on Windows. Native application runtime and shutdown remain NOT_RUN for this package. |
| Desktop reselects an unresolved tab | The original connection issued a single passive capture on explicit selection. The old mapped frame and its input eligibility were dropped. The new verified frame stayed unmapped and OUTCOME_UNKNOWN remained visible. | Native renderer and GPU behavior remain NOT_RUN on this source. |

MSS-13 and MSS-17 stay PARTIAL. The register has 13 FIXED and
8 PARTIAL.
[Commands, regressions and file hashes](technical-debt-remediation.md#bound-preview-receipt-staging-and-preserve-passive-readback-after-uncertainty)

### Opened artifact identity and confirmed participant control loss

Windows source `ab014e73f9a97bac3cfad6d46601937667f53329` passed the targeted
PNG and drop checks, 211 Desktop tests, one MCP stdio test, four
PowerShell checks, Cargo fmt, workspace check, strict Clippy and diff
check. The focused Python suites passed 184 tests. The full Python
invocation ran 789 tests and remains FAIL with one WinError 145
temporary-directory cleanup error in the metadata-budget fixture.

| Contract | Verified behavior | Remaining qualification |
| --- | --- | --- |
| Addressed file drop | The router binds the selected path to one open Windows file until the scoped request concludes. The second-process fixture reads the same bytes, receives write-open and rename refusals during the request scope, and can perform both after release. An ambiguous request stays OUTCOME_UNKNOWN. | Deferred app reads and receiver-specific synchronous Move behavior remain NOT_VERIFIED. |
| PNG artifact at capture publication | A late hard link with matching dimensions and contents is refused before a receipt is published. A regular single-link output still qualifies. Both compact and retained paths are exercised. | Concurrent ancestor changes and the native Makepad output path remain NOT_VERIFIED. |
| Confirmed participant raw control loss | Desktop keeps the cached image visible and removes local input and resize authority on that tab. The next available refresh is passive. The private-pipe fixture confirms no replay and preserves the neighboring tab's identity. | Native Human View remains NOT_RUN on this source. |

MSS-11, MSS-12, MSS-13 and MSS-15 remain PARTIAL. The register stays at
13 FIXED and 8 PARTIAL.
[Commands, original failures and hashes](technical-debt-remediation.md#bind-gui-artifacts-and-retire-a-confirmed-lost-desktop-grant)

### Resize acknowledgements and lifecycle evidence

Windows source `690c6ccc68afe4dd24f36d4938c41dbc88257c2a` passed 10 targeted Python tests, 213 Desktop tests, one MCP stdio test, four PowerShell checks, and the Cargo metadata, fmt, check, strict Clippy and diff gates. Full Python: 795 tests PASS, exit 0.

| Contract | Bounded verification |
| --- | --- |
| Remote outcome | The JSON-RPC envelope and the nested Makepad reply both reject duplicate decoded fields. An invalid acknowledgement after dispatch stays OUTCOME_UNKNOWN / NOT_VERIFIED and blocks replay. |
| Process identity evidence | Conflicting launcher and Router record fields block participant attach and archive qualification before process work begins. |
| Resize | The Router requires numeric dimensions. Desktop rejects an explicit acknowledgement that contradicts the resize result and preserves the neighbouring app. Existing passive-capture failure classification is preserved. |

The intermediate compatibility failure remains recorded. Earlier WinError 145 failures remain FAIL, and the standalone investigation remains closed. Live Makepad GUI, native GPU and Windows ACL qualification remain NOT_VERIFIED on this source. The register stays at 13 FIXED and 8 PARTIAL.

[Commands, original failures and hashes](technical-debt-remediation.md#reject-ambiguous-resize-replies-and-lifecycle-evidence)

### Launch log headroom

Windows source `b17a8476379b2471b136147fd04e75373c1121a1` adds 6 MiB of logical log allowance to the configured free-space floor before an owned launch. The storage fixture refuses one byte below the threshold before allocation or start, permits the exact threshold and confirms that an owned close still works under pressure.

Focused Python 3 PASS, Rust 214 PASS, four PowerShell checks and Cargo metadata, fmt, check, strict Clippy and diff PASS. Full Python: 796 tests ran. Exit 1, FAIL. WinError 145 occurred during temporary-directory teardown in test_bound_preview_requires_control_for_sequence_and_geometry_for_input. The OS cause remains NOT_VERIFIED.

MSS-17 remains PARTIAL. Aggregate retention, concurrent writers, real disk exhaustion and native guest behavior are outside this gate. The register stays at 13 FIXED and 8 PARTIAL.

[Commands, baseline failure and hashes](technical-debt-remediation.md#account-for-retained-logs-before-launching-an-owned-app)

### Aggregate quota and storage refusal audit

On Windows source `1414c6a8cfe9eb32f40a6288c124684a5bfe9f66`, separate test
connections retained both a log pair and a verified frame pair in one
data root. Including earlier data, they accounted for 8,896 bytes against
an 8,192-byte reference ceiling. MSS supports a free-space floor and
local limits. Shared log and artifact quota enforcement is NOT_IMPLEMENTED.

The actual free-space measurement triggered STORAGE_PRESSURE before
launch or retained grab. Under the same floor an additional Remote
fixture exited normally with stderr retention disabled. An injected
ENOSPC refused capture verification, preserved OUTCOME_UNKNOWN after
resize without replay, and marked the stderr receipt INCOMPLETE.
Pre-fault file hashes matched after the checks.

The isolated audit, six Python regressions, 30 Desktop tests and diff
check passed. Physical volume exhaustion was NOT_RUN. MSS-17 remains
PARTIAL. The register stays at 13 FIXED and 8 PARTIAL.
[Measurements, commands and hashes](technical-debt-remediation.md#check-aggregate-retention-and-disk-refusal-on-an-isolated-data-root)

### Shared logical quota on one MSS data root

Windows source `de51fc7b3796beb958cd0135bb80103138387eb0` enforces an
opt-in shared quota for managed launcher logs, Remote stderr, captures,
Desktop recordings and handoff evidence. Existing logical bytes and
durable pending reservations share one limit. The concurrent
two-process fixture admitted one request and refused the other before
it could open its output. The mixed Router fixture kept one of the two
payloads. The cross-language Desktop fixture shared the same ledger.

The exact Windows run passed 25 selected Python tests, 215 Rust tests,
2 PowerShell checks and all applicable Cargo and diff gates. A prior
failure in the stdio test fixture is retained. User data was left in
place. MSS-17 stays PARTIAL for non-cooperating writers, physical
exhaustion and live guest qualification. The register stays at
13 FIXED and 8 PARTIAL.
[Commands, evidence and remaining scope](technical-debt-remediation.md#admit-log-and-artifact-writes-under-one-data-root-quota)
