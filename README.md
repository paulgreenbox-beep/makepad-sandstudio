# Makepad SandStudio (MSS)

Makepad SandStudio 0.1.0-preview.2 is a Windows developer preview for running and observing independent Makepad applications. Hidden Owned is the default. Visible Owned is available for explicitly admitted profiles. It uses the guest's own Makepad Remote and renderer.

- **Human View** is the native Desktop viewer. It shows app frames, supports viewport resize and addressed input on admitted windows, and lets the operator take screenshots and record a demonstration. The preview includes tested RudraOffice workflows and a read-only AI CAD view.
- **AI Direct** is the local `mss` stdio server. Agents select an owned or explicitly shared App ID and inspect or control the guest directly. The router checks the connection's permissions and profile policy.
- **Codex handoff** submits a reviewed Human View recording to an authenticated local Codex CLI after the operator approves the send. The bounded package analysis and live AI Direct are separate flows.

## What's new in Preview.2

- Hidden and Visible Owned share App IDs, permissions and the per-app queue. Visible launch requires a qualified profile.
- Operation receipts can bind completed observations to the app, process and session. A later independent observation preserves the original transport outcome. See [Verified Operations](doc/verified-operations.md).
- The router supports a cooperative shared storage quota and admission for an external MSS Explorer build. See [Configuration](CONFIGURATION.md).

## Get started

1. [Build from source or review the Windows MSI requirements](BUILDING.md). The full app-launch flow requires external Python 3.12+ and PowerShell 7.4+. Preview.2 is distributed as source. The Preview.1 MSI was checked on the development host. See [Windows packaging](packaging/windows/README.md) for the binary distribution scope.
2. [Configure a short local data root and admit a guest build](CONFIGURATION.md). The new catalog starts empty. Supply the guest EXE and the matching Makepad Remote with reviewed SHA-256 pins.
3. [Use the Desktop viewer](MSS_Desktop/README.md) or [connect an agent to `mss`](MSS_MCP/README.md). See [AGENTS.md](AGENTS.md) for ownership and verification rules.

## Project status

| Module | Preview status |
| --- | --- |
| [MSS_Desktop](MSS_Desktop/README.md) | IMPLEMENTED in the Rust binary. The library target is a scaffold. |
| [MSS_MCP](MSS_MCP/README.md) | IMPLEMENTED through Python and PowerShell. The Rust library is a scaffold. |
| [MSS_Core](MSS_Core/README.md), [MSS_API](MSS_API/README.md), [MSS_Remote](MSS_Remote/README.md) | SCAFFOLD Rust targets. Current runtime responsibilities are documented in each module. |
| [MSS_Render](MSS_Render/README.md), [MSS_SDK](MSS_SDK/README.md) | IMPLEMENTED viewport and typed identity primitives. Native production and app identity stay in their existing owners. |
| [MSS_Skills](MSS_Skills/README.md) | IMPLEMENTED. Two repository-scoped Codex skills cover app control and MSS development. |

[Architecture and process flow](doc/architecture.md) · [Maps](doc/maps.md) · [Tests](TESTING.md) · [Compatibility](doc/compatibility.md) · [Security](SECURITY.md) · [Known limitations](KNOWN_LIMITATIONS.md) · [License audit](LICENSE_AUDIT.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)

MSS source is distributed under the [MIT license](LICENSE). RudraOffice, AI CAD, the experimental DWG worker, guest Makepad Remote, Python, PowerShell and Codex are external components. The preview assumes a trusted local user and qualified guest builds. Full OS sandbox enforcement and unattended dispatcher qualification remain unverified.

## Next Windows preview

This integration branch carries the Windows Preview.2 source plus the bounded owner sequence, MCP catalog fingerprint, shared viewport coordinates, app-local entity identifiers and FIFO polling updates. The Windows runtime still lives in MSS MCP, the PowerShell launcher and official Makepad Remote. MSS coordinates actions, ownership and verification for admitted guests. Office, CAD, conversion and calculation remain in the guest applications.

[What's included and what remains open](doc/next-preview.md) · [40 MCP tools and their schemas](doc/mcp-catalog.json) · [Windows verification](TESTING.md)
