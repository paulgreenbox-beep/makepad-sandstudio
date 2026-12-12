# Technical debt for the next Windows preview

The item IDs and original findings remain in the [remediation ledger](technical-debt-remediation.md). [Historical qualifications](technical-debt-final-report.md) remain tied to their original revisions. Status below describes the kind of available evidence. Test output for the final integration commit belongs in its Draft PR, with exact commands and the checked SHA.

| ID | Area | Disposition and remaining verification |
| --- | --- | --- |
| MSS-01 | Stdio deadlines and backpressure | PARTIAL. Bounded Windows pipe and worker tests. Stalled OS transport under native load remains open. |
| MSS-02 | SQLite dispatch and lost replies | Implemented. Test unknown outcome and exact receipt recovery. Native fault acceptance remains open. |
| MSS-03 | Cleanup failure isolation | Implemented. Test secondary-channel failure and pending recovery. Native resource teardown remains open. |
| MSS-04 | Owner and participant authority | Implemented. Negative policy tests. Same-user OS isolation is unverified. |
| MSS-05 | Scoped Writer transfer | Implemented. Source and target ownership with target deadline. Other formats need a separate mandate and contract. |
| MSS-06 | Frame provenance | Implemented for app/window and bounded PNG. Native GPU and producer continuity remain open. |
| MSS-07 | Desktop shutdown | PARTIAL. Bounded fixture shutdown and stale replies. Native guest teardown under faults remains open. |
| MSS-08 | Build promotion and rollback | Implemented. Scoped evidence and registry replace guards. Native outcome and installer acceptance remain separate. |
| MSS-09 | Terminal receipt publication | Implemented. Replacement and lock fixtures. Power-loss durability remains open. |
| MSS-10 | Owned helper and guest exit | Implemented. PowerShell helper and lifecycle fixtures. Unconfirmed native cleanup stays pending. |
| MSS-11 | Geometry and stale input | PARTIAL. App/window, frame, DPI and user-sequence fencing. Window recreation and human intervention on this SHA remain unverified. |
| MSS-12 | Image validation and memory | PARTIAL. Format and size limits and bounded decoding. Full conformance and long native RSS/GPU measurements remain open. |
| MSS-13 | Resize and frame refresh | PARTIAL. Checked resize plus shared viewport transform. Native resize and presentation timing remain open. |
| MSS-14 | FIFO, cancel and deadlines | Implemented. Deadline recheck at dispatch, authorization, cancel before start, bounded polling. Production queue timing remains open. |
| MSS-15 | Path and opened-file identity | PARTIAL. Exact pins, path guards and Windows handle checks. Full ACL and concurrent reparse qualification remain open. |
| MSS-16 | Named snapshots and diff | Implemented. Ownership, storage cap and separate dispatch status. Same-user hostile access remains out of scope. |
| MSS-17 | Resource quotas | PARTIAL. Cooperative aggregate limits within one data root and real refusal before admitted writes. Physical exhaustion and sustained workload remain open. |
| MSS-18 | Cross-version policy | PARTIAL. Old lifecycle records and trusted local adapters have regression coverage. Mixed native versions require acceptance. |
| MSS-19 | Runtime and install configuration | Implemented configuration and prerequisites. Clean Windows installation of this source line remains unverified. |
| MSS-20 | Evidence and private paths | Implemented receipt and source publication controls. Artifact or model delivery privacy requires separate verification. |
| MSS-21 | Reproducible qualification | Historical exact-source receipts retained. A new native run or installer requires a new source and artifact manifest. |

**WinError 145 remains open.** Prior full suites reproduced Directory not empty during TemporaryDirectory cleanup. Keep every teardown assertion and retain the raw exit status. Determine which remaining file or handle survives if the error recurs. This change adds no cleanup retry or exception filter.
