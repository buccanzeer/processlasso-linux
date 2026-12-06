//! Provides process and hardware sampling APIs plus typed scheduler and session APIs.
//!
//! Sampling APIs return detached records and preserve unavailable readings as optional values.
//! Session recovery separates private launch tokens and membership from public game status.
//! Manual policy claims are stored per owner, process lifetime, and independently controlled field.
//!
//! # Boundaries
//!
//! Sampler instances keep their own CPU baselines, and callers choose when to sample and publish
//! results. Scheduler reconciliation uses a typed backend, with Linux control discovery constrained
//! to the AMD X3D driver and kernel sysfs. Private state replacement uses same-directory writes;
//! callers validate payload bounds, and successful replacement syncs file contents and the directory.

pub mod affinity_state;
mod casefold;
pub mod cpu_list;
pub mod drm_fdinfo;
pub mod drm_transport;
pub mod hardware;
pub mod io_policy_state;
pub mod local_accounts;
pub mod manual_overrides;
pub mod nice_policy_state;
mod nvml;
mod private_state;
pub mod probalance;
pub mod process_nice;
pub mod process_policy;
pub mod process_sampler;
pub mod process_signal;
pub mod scheduler;
pub mod scheduler_helper;
pub mod scheduler_linux;
pub mod sessions;
mod thread_journal;
