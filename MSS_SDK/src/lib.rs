//! MSS_SDK: process-local typed entity identifiers.
#![forbid(unsafe_code)]

pub mod entity;

/// Current implementation status.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ImplementationStatus {
    /// Native integration has not been implemented.
    NotImplemented,
}

/// Reports the real current implementation state.
pub const fn status() -> ImplementationStatus {
    ImplementationStatus::NotImplemented
}
