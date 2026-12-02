//! The vault and what's in it: credentials and their sealed rules, the
//! encrypted vault file, service presets, and scrubbing secrets from output.

pub mod expiry;
pub mod presets;
pub mod redact;
pub mod store;
pub mod vault;
