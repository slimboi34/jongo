//! `dumps(data, fallback)` and `encode_json(value, where, browser, hooks)`.
//!
//! `dumps` is exactly `json.dumps(data, separators=(",", ":"))`. It runs no Python code while
//! it walks, so whenever it meets something it doesn't model (a dict or list subclass, a
//! non-str key, an int past i64, nesting past the depth cap) it drops what it wrote and returns
//! `fallback(data)`: the standard library's answer for the whole value, errors included.
//!
//! `encode_json` is exactly `json.dumps(to_json_data(value, where, browser=browser),
//! separators=(",", ":"))`, fused into one walk. Python runs `to_json_data` to the end before
//! `json.dumps` starts, so a conversion error (J111, raised by Python through the hooks) always
//! wins, every `to_dict()` and `__str__` runs in the same order, and an encoding error (only an
//! int too long for `str()`, or nesting too deep) is held until the walk has finished, then
//! raised with the notes Python 3.14's encoder adds.

use jongo_speedups_core::json as core;
use pyo3::exceptions::PySystemError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

use crate::render::DictItems;

/// Deeper than this, a value is encoded by Python.
const MAX_DEPTH: u32 = 64;

/// The UTF-16 code units of a str with lone surrogates, which is how json escapes them.
fn utf16_units(s: &Bound<'_, PyString>) -> PyResult<Vec<u16>> {
    let encoded = s
        .py()
        .get_type::<PyString>()
        .call_method1("encode", (s, "utf-16-le", "surrogatepass"))?
        .cast_into::<PyBytes>()?;
    Ok(encoded
        .as_bytes()
        .chunks_exact(2)
        .map(|pair| {
            u16::from_le_bytes([
                pair.first().copied().unwrap_or(0),
                pair.get(1).copied().unwrap_or(0),
            ])
        })
        .collect())
}

/// A JSON string for any str (a subclass's own text, as json does), optionally with a "$"
/// in front inside the quotes (an escaped `$v`-family key).
fn write_key(
    s: &Bound<'_, PyString>,
    text: Option<&str>,
    dollar: bool,
    out: &mut Vec<u8>,
) -> PyResult<()> {
    out.push(b'"');
    if dollar {
        out.push(b'$');
    }
    match text {
        Some(text) => core::write_str_body(text, out),
        None => core::write_utf16_body(&utf16_units(s)?, out),
    }
    out.push(b'"');
    Ok(())
}

fn write_str(s: &Bound<'_, PyString>, out: &mut Vec<u8>) -> PyResult<()> {
    match s.to_str() {
        Ok(text) => {
            core::write_str(text, out);
            Ok(())
        }
        Err(_) => write_key(s, None, false, out),
    }
}

/// What json writes for a float (`float.__repr__` of any float, a subclass's included; NaN and
/// Infinity as json spells them).
fn write_float(f: &Bound<'_, PyFloat>, out: &mut Vec<u8>) -> PyResult<()> {
    let x = f.value();
    if x.is_finite() {
        if !core::write_float(x, out) {
            // 16-17 digits: float.__repr__ itself (unbound, so a subclass can't change it).
            let text = f
                .py()
                .get_type::<PyFloat>()
                .call_method1("__repr__", (f,))?
                .cast_into::<PyString>()?;
            out.extend_from_slice(text.to_str()?.as_bytes());
        }
    } else if x.is_nan() {
        out.extend_from_slice(b"NaN");
    } else if x > 0.0 {
        out.extend_from_slice(b"Infinity");
    } else {
        out.extend_from_slice(b"-Infinity");
    }
    Ok(())
}

// ------------------------------------------------------------------------------------ dumps --

/// Ok(false): something isn't modelled; the caller hands the whole value to Python.
fn plain(value: &Bound<'_, PyAny>, out: &mut Vec<u8>, depth: u32) -> PyResult<bool> {
    // Exact types first: a pointer comparison each, where a subclass check walks the MRO.
    if let Ok(s) = value.cast_exact::<PyString>() {
        write_str(s, out)?;
        return Ok(true);
    }
    if let Ok(dict) = value.cast_exact::<PyDict>() {
        if depth >= MAX_DEPTH {
            return Ok(false);
        }
        out.push(b'{');
        let mut items = DictItems::new(dict);
        let mut first = true;
        loop {
            let Ok(next) = items.next_raw() else {
                return Ok(false); // changed under the walk (another thread): json decides
            };
            let Some((key, item)) = next else {
                break;
            };
            let Ok(key) = key.cast::<PyString>() else {
                return Ok(false); // json converts int/float/bool/None keys: let it
            };
            if !first {
                out.push(b',');
            }
            first = false;
            write_str(key, out)?;
            out.push(b':');
            if !plain(&item, out, depth + 1)? {
                return Ok(false);
            }
        }
        out.push(b'}');
        return Ok(true);
    }
    if let Ok(list) = value.cast_exact::<PyList>() {
        if depth >= MAX_DEPTH {
            return Ok(false);
        }
        out.push(b'[');
        let mut index = 0;
        while index < list.len() {
            if index > 0 {
                out.push(b',');
            }
            if !plain(&list.get_item(index)?, out, depth + 1)? {
                return Ok(false);
            }
            index += 1;
        }
        out.push(b']');
        return Ok(true);
    }
    if value.is_none() {
        out.extend_from_slice(b"null");
        return Ok(true);
    }
    if let Ok(b) = value.cast_exact::<PyBool>() {
        out.extend_from_slice(if b.is_true() { b"true" } else { b"false" });
        return Ok(true);
    }
    if value.is_instance_of::<PyInt>() {
        return match value.extract::<i64>() {
            Ok(n) => {
                core::write_int(n, out);
                Ok(true)
            }
            Err(_) => Ok(false),
        };
    }
    if let Ok(f) = value.cast::<PyFloat>() {
        write_float(f, out)?;
        return Ok(true);
    }
    if let Ok(s) = value.cast::<PyString>() {
        write_str(s, out)?; // a str subclass: json writes its text
        return Ok(true);
    }
    if let Ok(tuple) = value.cast_exact::<PyTuple>() {
        if depth >= MAX_DEPTH {
            return Ok(false);
        }
        out.push(b'[');
        for (index, item) in tuple.iter().enumerate() {
            if index > 0 {
                out.push(b',');
            }
            if !plain(&item, out, depth + 1)? {
                return Ok(false);
            }
        }
        out.push(b']');
        return Ok(true);
    }
    Ok(false) // a dict, list or tuple subclass (json calls its methods), or no JSON type at all
}

/// `dumps(data, fallback, /)`: exactly `json.dumps(data, separators=(",", ":"))`.
#[pyfunction]
pub(crate) fn dumps<'py>(
    data: &Bound<'py, PyAny>,
    fallback: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyString>> {
    let py = data.py();
    let mut out = Vec::with_capacity(4096);
    // No Python code has run, so giving up part way and letting json do it all is safe.
    match plain(data, &mut out, 0) {
        Ok(true) => PyString::from_bytes(py, &out),
        Ok(false) | Err(_) => Ok(fallback.call1((data,))?.cast_into::<PyString>()?),
    }
}

// ------------------------------------------------------------------------------ encode_json --

/// One level of the walk: where it is in the input (for `to_json_data`'s `where` path) and in
/// the converted data (for json's error notes).
enum Frame<'py> {
    /// A dict entry: the original key, and the key it became when that isn't the key itself
    /// (an exact str key becomes itself, or "$" + itself in the `$v` family).
    Key {
        original: Bound<'py, PyAny>,
        converted: Option<Bound<'py, PyString>>,
    },
    /// A list or tuple item.
    Index(usize),
    /// A key inside data that Python already converted (never part of a `where` path).
    PlainKey(Bound<'py, PyString>),
}

struct Encoder<'py> {
    py: Python<'py>,
    hooks: Bound<'py, PyAny>,
    where_: Bound<'py, PyAny>,
    browser: bool,
    out: Vec<u8>,
    frames: Vec<Frame<'py>>,
    /// Where each key of the dicts being written sits in `out`, innermost dict last.
    keys: Vec<(usize, usize)>,
    pending: Option<PyErr>,
}

impl<'py> Encoder<'py> {
    fn hook(&self, name: &str) -> PyResult<Bound<'py, PyAny>> {
        self.hooks.getattr(name)
    }

    /// `_escape_key(k)` for an exact str key `k`, as a Python str.
    fn escaped(&self, key: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let sentinel = key
            .cast::<PyString>()
            .ok()
            .and_then(|s| s.to_str().ok())
            .is_some_and(|text| core::is_sentinel_key(text.as_bytes()));
        if sentinel {
            PyString::new(self.py, "$").add(key)
        } else {
            Ok(key.clone())
        }
    }

    /// `to_json_data`'s path to here: linked `(parent, key)` pairs of the original keys.
    fn path(&self) -> PyResult<Bound<'py, PyAny>> {
        let mut path = self.py.None().into_bound(self.py);
        for frame in &self.frames {
            let key = match frame {
                Frame::Key { original, .. } => original.clone(),
                Frame::Index(index) => index.into_pyobject(self.py)?.into_any(),
                Frame::PlainKey(_) => continue,
            };
            path = PyTuple::new(self.py, [path, key])?.into_any();
        }
        Ok(path)
    }

    /// Holds an encoding error until the walk ends (Python would finish converting first).
    fn fail(&mut self, err: PyErr) -> PyResult<()> {
        if self.pending.is_some() {
            return Ok(());
        }
        let mut steps = Vec::with_capacity(self.frames.len());
        for frame in self.frames.iter().rev() {
            let step = match frame {
                Frame::Key {
                    converted: Some(key),
                    ..
                } => ("dict", key.clone().into_any()),
                Frame::Key { original, .. } => ("dict", self.escaped(original)?),
                Frame::PlainKey(key) => ("dict", key.clone().into_any()),
                Frame::Index(index) => ("list", index.into_pyobject(self.py)?.into_any()),
            };
            steps.push(step);
        }
        let value = err.value(self.py).clone();
        self.hook("json_notes")?.call1((value, steps))?;
        self.pending = Some(err);
        Ok(())
    }

    /// `int.__repr__` of an int past i64 (json's own call; it raises past the digit limit).
    fn big_int(&mut self, value: &Bound<'py, PyAny>) -> PyResult<()> {
        match self
            .py
            .get_type::<PyInt>()
            .call_method1("__repr__", (value,))
        {
            Ok(text) => {
                let text = text.cast_into::<PyString>()?;
                self.out.extend_from_slice(text.to_str()?.as_bytes());
                Ok(())
            }
            Err(err) => self.fail(err),
        }
    }

    /// One value of the input: `to_json_data` and json together.
    fn value(&mut self, value: &Bound<'py, PyAny>, depth: u32) -> PyResult<()> {
        if let Ok(s) = value.cast_exact::<PyString>() {
            return write_str(s, &mut self.out);
        }
        if value.is_exact_instance_of::<PyInt>() {
            return match value.extract::<i64>() {
                Ok(n) => {
                    core::write_int(n, &mut self.out);
                    Ok(())
                }
                Err(_) => self.big_int(value),
            };
        }
        if let Ok(f) = value.cast_exact::<PyFloat>() {
            let x = f.value();
            if x.is_finite() {
                write_float(f, &mut self.out)?;
            } else if !self.browser {
                self.out.extend_from_slice(b"null"); // _non_finite: plain JSON gets null
            } else {
                // ... and data for the browser runtime the {"$v": {"num": ...}} wrapper.
                self.out.extend_from_slice(b"{\"$v\":{\"num\":\"");
                self.out.extend_from_slice(if x.is_nan() {
                    b"nan"
                } else if x > 0.0 {
                    b"inf"
                } else {
                    b"-inf"
                });
                self.out.extend_from_slice(b"\"}}");
            }
            return Ok(());
        }
        if value.is_none() {
            self.out.extend_from_slice(b"null");
            return Ok(());
        }
        if let Ok(b) = value.cast_exact::<PyBool>() {
            self.out
                .extend_from_slice(if b.is_true() { b"true" } else { b"false" });
            return Ok(());
        }
        if depth >= MAX_DEPTH {
            return self.delegate(value, depth);
        }
        if let Ok(dict) = value.cast_exact::<PyDict>() {
            return self.dict(dict, depth);
        }
        if let Ok(list) = value.cast_exact::<PyList>() {
            self.out.push(b'[');
            let mut index = 0;
            while index < list.len() {
                if index > 0 {
                    self.out.push(b',');
                }
                let item = list.get_item(index)?;
                self.frames.push(Frame::Index(index));
                self.value(&item, depth + 1)?;
                self.frames.pop();
                index += 1;
            }
            self.out.push(b']');
            return Ok(());
        }
        if let Ok(tuple) = value.cast_exact::<PyTuple>() {
            self.out.push(b'[');
            for (index, item) in tuple.iter().enumerate() {
                if index > 0 {
                    self.out.push(b',');
                }
                self.frames.push(Frame::Index(index));
                self.value(&item, depth + 1)?;
                self.frames.pop();
            }
            self.out.push(b']');
            return Ok(());
        }
        self.delegate(value, depth)
    }

    /// `to_json_data`'s dict branch: `key = _escape_key(str(k))`, refusing keys that collide.
    fn dict(&mut self, dict: &Bound<'py, PyDict>, depth: u32) -> PyResult<()> {
        self.out.push(b'{');
        let mut items = DictItems::new(dict);
        let mut first = true;
        // Distinct str keys can't collide once escaped (every $v-family key gains one "$"), so
        // keys are compared only once a non-str key has appeared: by their written JSON form,
        // which is the same exactly when the strings are.
        let base = self.keys.len();
        let mut mixed = false;
        while let Some((key, item)) = items.next_item(&self.hooks)? {
            if !first {
                self.out.push(b',');
            }
            first = false;
            let start = self.out.len();
            let converted = if let Ok(s) = key.cast_exact::<PyString>() {
                let text = s.to_str().ok();
                let dollar = text.is_some_and(|t| core::is_sentinel_key(t.as_bytes()));
                write_key(s, text, dollar, &mut self.out)?;
                None
            } else {
                mixed = true;
                let converted = self.key_text(&key)?;
                write_str(&converted, &mut self.out)?;
                Some(converted)
            };
            let end = self.out.len();
            if mixed {
                let this = self.out.get(start..end).unwrap_or_default();
                let earlier = self.keys.get(base..).unwrap_or_default();
                let collides = earlier
                    .iter()
                    .any(|(a, b)| self.out.get(*a..*b).is_some_and(|key| key == this));
                if collides {
                    let shown = match &converted {
                        Some(c) => c.clone().into_any(),
                        None => self.escaped(&key)?,
                    };
                    self.hook("key_collision")?
                        .call1((&self.where_, self.path()?, shown))?;
                    return Err(PySystemError::new_err("hooks.key_collision returned"));
                }
            }
            self.keys.push((start, end));
            self.out.push(b':');
            self.frames.push(Frame::Key {
                original: key,
                converted,
            });
            self.value(&item, depth + 1)?;
            self.frames.pop();
        }
        self.keys.truncate(base);
        self.out.push(b'}');
        Ok(())
    }

    /// `_escape_key(str(k))` for a key that isn't an exact str.
    fn key_text(&self, key: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyString>> {
        let mut text = Vec::new();
        if key.is_none() {
            text.extend_from_slice(b"None");
        } else if let Ok(b) = key.cast_exact::<PyBool>() {
            text.extend_from_slice(if b.is_true() { b"True" } else { b"False" });
        } else if key.is_exact_instance_of::<PyInt>() {
            match key.extract::<i64>() {
                Ok(n) => core::write_int(n, &mut text),
                Err(_) => return key.str(), // str() raises past the digit limit, as in Python
            }
        } else if let Ok(f) = key.cast_exact::<PyFloat>() {
            if !f.value().is_finite() || !core::write_float(f.value(), &mut text) {
                return key.str(); // "nan", "inf", "-inf", or a 16-17 digit repr
            }
        } else {
            return Ok(self
                .hook("key_text")?
                .call1((key,))?
                .cast_into::<PyString>()?);
        }
        PyString::from_bytes(self.py, &text)
    }

    /// A value `to_json_data` converts in Python (anything not an exact JSON type, or one past
    /// the depth cap); its plain result is then encoded as json would.
    fn delegate(&mut self, value: &Bound<'py, PyAny>, depth: u32) -> PyResult<()> {
        let path = self.path()?;
        let converted =
            self.hook("to_json_at")?
                .call1((value, &self.where_, path, self.browser))?;
        self.emit(&converted, depth)
    }

    /// Data Python already converted, encoded exactly as json does it.
    fn emit(&mut self, value: &Bound<'py, PyAny>, depth: u32) -> PyResult<()> {
        if let Ok(s) = value.cast_exact::<PyString>() {
            return write_str(s, &mut self.out);
        }
        if depth < MAX_DEPTH {
            if let Ok(dict) = value.cast_exact::<PyDict>() {
                let all_str = dict.keys().iter().all(|k| k.is_instance_of::<PyString>());
                if all_str {
                    self.out.push(b'{');
                    let mut items = DictItems::new(dict);
                    let mut first = true;
                    while let Some((key, item)) = items.next_item(&self.hooks)? {
                        let key = key.cast_into::<PyString>()?;
                        if !first {
                            self.out.push(b',');
                        }
                        first = false;
                        write_str(&key, &mut self.out)?;
                        self.out.push(b':');
                        self.frames.push(Frame::PlainKey(key));
                        self.emit(&item, depth + 1)?;
                        self.frames.pop();
                    }
                    self.out.push(b'}');
                    return Ok(());
                }
            }
            if let Ok(list) = value.cast_exact::<PyList>() {
                self.out.push(b'[');
                let mut index = 0;
                while index < list.len() {
                    if index > 0 {
                        self.out.push(b',');
                    }
                    let item = list.get_item(index)?;
                    self.frames.push(Frame::Index(index));
                    self.emit(&item, depth + 1)?;
                    self.frames.pop();
                    index += 1;
                }
                self.out.push(b']');
                return Ok(());
            }
        }
        if value.is_none() {
            self.out.extend_from_slice(b"null");
            return Ok(());
        }
        if let Ok(b) = value.cast_exact::<PyBool>() {
            self.out
                .extend_from_slice(if b.is_true() { b"true" } else { b"false" });
            return Ok(());
        }
        if value.is_instance_of::<PyInt>() {
            return match value.extract::<i64>() {
                Ok(n) => {
                    core::write_int(n, &mut self.out);
                    Ok(())
                }
                Err(_) => self.big_int(value),
            };
        }
        if let Ok(f) = value.cast::<PyFloat>() {
            return write_float(f, &mut self.out);
        }
        if let Ok(s) = value.cast::<PyString>() {
            return write_str(s, &mut self.out); // a str subclass: json writes its text
        }
        // Anything else (too deep, a type to_json_data never returns): json itself.
        match self.hook("dumps_fallback")?.call1((value,)) {
            Ok(text) => {
                let text = text.cast_into::<PyString>()?;
                self.out.extend_from_slice(text.to_str()?.as_bytes());
                Ok(())
            }
            Err(err) => self.fail(err),
        }
    }
}

/// `encode_json(value, where, browser, hooks, /)`: exactly
/// `json.dumps(to_json_data(value, where, browser=browser), separators=(",", ":"))`.
#[pyfunction]
#[pyo3(signature = (value, r#where, browser, hooks, /))]
pub(crate) fn encode_json<'py>(
    value: &Bound<'py, PyAny>,
    r#where: &Bound<'py, PyAny>,
    browser: bool,
    hooks: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyString>> {
    let py = value.py();
    let mut encoder = Encoder {
        py,
        hooks: hooks.clone(),
        where_: r#where.clone(),
        browser,
        out: Vec::with_capacity(4096),
        frames: Vec::new(),
        keys: Vec::new(),
        pending: None,
    };
    encoder.value(value, 0)?;
    if let Some(err) = encoder.pending {
        return Err(err);
    }
    PyString::from_bytes(py, &encoder.out)
}
