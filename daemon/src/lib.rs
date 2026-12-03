//! Provides process and hardware sampling APIs plus typed scheduler and session cores.
//!
//! Sampling APIs return detached records and preserve unavailable readings as optional values.
//! Session recovery separates private launch tokens and membership from public game status.
//!
//! # Boundaries
//!
//! Sampler instances keep their own CPU baselines, and callers choose when to sample and publish
//! results. The scheduler core uses a typed caller-supplied backend; the daemon does not connect it
//! to a hardware scheduler backend in this slice.

pub mod hardware;
pub mod process_sampler;
pub mod scheduler;
pub mod sessions;
