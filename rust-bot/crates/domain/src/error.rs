//! Typed error model (docs/COMPLETE_BOT_REDESIGN_PLAN.md annex د.2):
//! domain errors are typed per area, then mapped at the edge to safe Arabic
//! user copy and an internal log entry. `UnknownOutcome` exists so an
//! ambiguous Discord result is never retried blindly (game room rule).

use thiserror::Error;

#[derive(Debug, Error)]
pub enum DomainError {
    #[error("validation failed: {0}")]
    Validation(String),

    #[error("permission denied: {0}")]
    PermissionDenied(String),

    #[error("conflict: {0}")]
    Conflict(String),

    #[error("retryable Discord interaction failure: {0}")]
    RetryableDiscord(String),

    #[error("storage failure: {0}")]
    Storage(String),

    #[error("outcome unknown — manual reconciliation required: {0}")]
    UnknownOutcome(String),
}
