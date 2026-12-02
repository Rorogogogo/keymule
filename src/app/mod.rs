//! keymule's own windows: the local page and the macOS menu bar app.

#[cfg(target_os = "macos")]
pub mod menubar;
pub mod ping;
pub mod stats;
pub mod ui;
pub mod update;
