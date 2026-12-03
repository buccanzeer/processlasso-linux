//! Provides read-only Linux process and hardware sampling APIs for the system daemon.
//!
//! The sampling APIs return detached records and preserve unavailable readings as optional values.
//!
//! # Boundaries
//!
//! Sampler instances keep their own CPU baselines; callers choose when to sample and how to publish
//! results. This library exposes sampling data and does not perform process-policy writes.

pub mod hardware;
pub mod process_sampler;
