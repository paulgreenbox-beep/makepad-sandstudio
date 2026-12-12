# Next Windows preview integration

This is the experimental continuation of the Windows preview, with the first published Windows release branch as the PR base. The implementation starts at the published Preview.2 tree b27262979d995160108325a4e0e9d1efd3e6f12a. This preserves the published history before bringing in the compatible development deltas.

## Provenance and scope

| Source | Contribution and disposition |
| --- | --- |
| 57fd1b178d7f8bdb6818dd339ae175cee669f7c9 | Remediation snapshot and established fixture regressions. |
| 947ab846f0d1d73e27741b60ff32bfb8d2f46d85 | Shared quota and Hidden Owned qualification at the earlier source. Included through the published line. |
| 5fa0ba5c70c3f928708c238e5bace7a95bc3def9 · 5f63418cfeb382634dd87c979bc2d232a08128b2 | Visible Owned and combined Hidden/Visible work. Hidden stays the default and Visible uses explicit profile admission. Historical native evidence applies to its recorded SHA. |
| 780de5ab1a15087e7edcfbb74c9fcdcbc33fbbc5 · 6473b75dcca9f21e2471b0bc4884a4242492a6bd | Separate Verified Operations snapshot, then the integrated line. Preview.2 preserves dispatch, identity, result and independent evidence. |
| 4103d87ea97db94aa1756615cf05e9f5d80a671c | Divergent bounded semantic sequence and optional recipe compiler. Code and focused tests ported while retaining Preview.2 operation bindings, pinned file drops and current observation authorization. |
| December worktree on 83ff50112fbbdc1cd2a43ccd2ac1650504394a67 | Ported catalog fingerprint, bounded waiting cadence, shared viewport and typed entity registry. Preserved Preview.2 transport, resize and capture contracts. The older transport/compact-capture patches already have counterparts in the chosen base. |
| Earlier private runtime with startup hash cf13e99c0d36c3857fd3c635e6007e6a5640a84a5017f11b6d3645edec8f7e49 | 35 tool names. A separate local runtime with no Git revision asserted by the server. Useful for compatibility comparison. |
| Experimental PRs on main | The older architecture, dispatcher and Linux lines have their own review and gates. The Windows integration incorporates no dispatcher or external application code. |

## Feature status

- **IMPLEMENTED**. App IDs, PID/birth and executable pins, build registry and rollback, SQLite FIFO and deadlines, retained cleanup, bounded logs/evidence and fail-closed uncertain dispatch. Hidden and opt-in Visible use the same Remote and per-app guards.
- **IMPLEMENTED**. AI Direct semantic inspection, find, input, native PNG, waiting, continuation on the same App ID and independent readback. Human View retains tab control, mapped input, preview/resize, recordings and reviewed Codex handoff.
- **IMPLEMENTED**. Verified operation receipts expose include_binding without changing the ordinary response shape. A trusted adapter can attach independent evidence while the original OUTCOME_UNKNOWN remains visible. A file digest and a subject verification are different facts.
- **IMPLEMENTED**. Admission for an external Explorer and existing file selection and document save paths. Exact guest image and launcher profile determine compatibility. Explorer v2 is **PLANNED**. Subject-specific document I/O remains in the apps.
- **IMPLEMENTED**. Private Writer rich fragment transfer with source and target ownership, bounded payload and deadline. The integrated catalog does not advertise Sheets/CAD table transfer. A CAD workflow or app-side TSV bridge is separate from an independently verified generic transfer in this tree.
- **PARTIAL**. Owner-only bounded sequences and a compiler for a limited semantic recipe subset. No transaction across steps. This does not establish a complete Script Runner, plug-in distribution, or Toolkit parity. New guest GUI acceptance, installer and runtime switch are **NOT_RUN**.

The previous running catalog exposes 35 names and the source preview 39. This branch exposes 40, retaining existing arguments and adding mss_run_sequence. The [complete tool receipt](mcp-catalog.json) records permissions, schema deltas and test references. Tests on an earlier revision apply only to that revision. See [verification](../TESTING.md) and the [debt register](debt-register.md).
