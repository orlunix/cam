//! Pure screen policy is separate from terminal I/O and monitor lifecycle.
mod driver;
pub mod model;
pub use driver::{guarded_update, identities, run, spawn, stop, tool_evidence, ToolEvidence};
