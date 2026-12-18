//! Reading Python strings and building the output string.
//!
//! A Python `str` may hold lone surrogates (`"\ud800"`), which UTF-8 can't carry, and the
//! round trip through `surrogatepass` isn't exact either: decoding joins a high and a low
//! surrogate that happen to be adjacent into one character, where Python's `"".join` keeps
//! two. So text is read as UTF-8 when it can be, and a string that can't is never turned
//! into bytes: its piece of the output is made by Python (escaped there when it needs
//! escaping) and kept as a Python string, and the pieces are joined with `str.join`.

use pyo3::prelude::*;
use pyo3::types::{PyList, PyString};

/// The UTF-8 text of `s`, or None when it holds lone surrogates.
pub(crate) fn utf8<'a>(s: &'a Bound<'_, PyString>) -> Option<&'a str> {
    s.to_str().ok()
}

/// The output being built: UTF-8 bytes, plus any finished pieces made in Python.
pub(crate) struct Out<'py> {
    py: Python<'py>,
    buf: Vec<u8>,
    pieces: Vec<Bound<'py, PyString>>,
}

impl<'py> Out<'py> {
    pub(crate) fn new(py: Python<'py>, capacity: usize) -> Self {
        Out {
            py,
            buf: Vec::with_capacity(capacity),
            pieces: Vec::new(),
        }
    }

    pub(crate) fn push(&mut self, bytes: &[u8]) {
        self.buf.extend_from_slice(bytes);
    }

    pub(crate) fn buffer(&mut self) -> &mut Vec<u8> {
        &mut self.buf
    }

    fn flush(&mut self) -> PyResult<()> {
        if !self.buf.is_empty() {
            let piece = PyString::from_bytes(self.py, &self.buf)?;
            self.buf.clear();
            self.pieces.push(piece);
        }
        Ok(())
    }

    /// A string as it is: copied when it is UTF-8, kept as a piece otherwise.
    pub(crate) fn push_str(&mut self, s: &Bound<'py, PyString>) -> PyResult<()> {
        match utf8(s) {
            Some(text) => {
                self.buf.extend_from_slice(text.as_bytes());
                Ok(())
            }
            None => self.push_piece(s.clone()),
        }
    }

    /// A finished piece that may hold lone surrogates.
    pub(crate) fn push_piece(&mut self, piece: Bound<'py, PyString>) -> PyResult<()> {
        self.flush()?;
        self.pieces.push(piece);
        Ok(())
    }

    pub(crate) fn finish(mut self) -> PyResult<Bound<'py, PyString>> {
        if self.pieces.is_empty() {
            // Every byte came from a str's UTF-8: CPython decodes it (and would refuse
            // anything else with UnicodeDecodeError rather than misread it).
            return PyString::from_bytes(self.py, &self.buf);
        }
        self.flush()?;
        let pieces = PyList::new(self.py, &self.pieces)?;
        PyString::new(self.py, "")
            .call_method1("join", (pieces,))?
            .cast_into::<PyString>()
            .map_err(Into::into)
    }
}
