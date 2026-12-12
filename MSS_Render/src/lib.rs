//! MSS_Render: viewport coordinates and integration status.
//! Frame production and Toolkit parity remain separate.
#![forbid(unsafe_code)]

pub mod viewport;

/// Status of this crate's native integration.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ImplementationStatus {
    /// Runtime integration has not been implemented or verified.
    NotImplemented,
}

/// Returns the truthful integration status.
pub const fn status() -> ImplementationStatus {
    ImplementationStatus::NotImplemented
}
