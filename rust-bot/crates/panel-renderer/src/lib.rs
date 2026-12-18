#![forbid(unsafe_code)]
//! Arabic-aware panel image renderer (Phase 1 PoC of docs annex د.5).
//!
//! Proves on the Rust stack what `panel_image.py` + `arabic-reshaper` +
//! `python-bidi` do today: mixed Arabic/RTL + Latin text shaped correctly
//! with the project's own font, rasterized to PNG.

pub mod renderer;

pub use renderer::{render_text_png, RenderError, RenderSpec};
