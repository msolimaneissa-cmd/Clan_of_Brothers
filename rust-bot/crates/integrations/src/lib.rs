#![forbid(unsafe_code)]
//! External HTTP integrations with SSRF-safe fetch policy.
//!
//! Phase-1 PoC slice: the policy types mirroring the documented guards of
//! `safe_source_fetch.py` (docs §4.9): HTTPS only, host allowlist with
//! hostname-boundary matching (never substring), no redirects, private
//! address rejection, 512 KiB response cap, 15 s timeout.
//! The HTTP client itself arrives with the integrations port slice.

pub mod fetch_policy;

pub use fetch_policy::{FetchPolicy, FetchPolicyError, FETCH_TIMEOUT_SECS, MAX_RESPONSE_BYTES};
