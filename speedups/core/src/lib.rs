//! The Python-free part of jongo-speedups.
//!
//! Each module mirrors a piece of Jongo's Python exactly, for the inputs it accepts; the
//! extension crate hands anything else back to Python. Nothing here allocates global state.
#![forbid(unsafe_code)]

pub mod css;
pub mod html;
pub mod json;
