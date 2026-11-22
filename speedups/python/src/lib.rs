//! `jongo_speedups`: the optional Rust accelerator for Jongo.
//!
//! jongo uses it only when `__version__` equals jongo's own and `ABI` equals
//! `jongo._accel.ABI`, and only for the features in `FEATURES`; see jongo/_accel.py.
//! Every function holds the GIL throughout (they walk Python objects), and nothing here
//! keeps global mutable state.
#![forbid(unsafe_code)]

mod json;
mod render;
mod text;

use pyo3::prelude::*;

/// The calling convention with jongo: bumped on any change to a signature or a hook.
const ABI: u32 = 1;

#[pymodule(gil_used = true)]
mod jongo_speedups {
    use pyo3::prelude::*;
    use pyo3::types::PyFrozenSet;

    #[pymodule_export]
    use super::json::{dumps, encode_json};
    #[pymodule_export]
    use super::render::render_html;

    #[pymodule_init]
    fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
        let py = m.py();
        m.add("__version__", env!("CARGO_PKG_VERSION"))?;
        m.add("ABI", super::ABI)?;
        m.add("FEATURES", PyFrozenSet::new(py, ["render", "json"])?)?;
        m.add(
            "BUILD_PROFILE",
            if cfg!(debug_assertions) {
                "debug"
            } else {
                "release"
            },
        )?;
        Ok(())
    }
}
