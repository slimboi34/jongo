//! `render_html(node, hooks)`: exactly `jongo.vdom.render_to_string(node)`.
//!
//! A walk over a live VNode tree or the data `serialize()` made from one, mirroring
//! `vdom._render`, `_render_children` and `_render_attrs` line by line. It models exact
//! `str`, `VNode`, `dict` (and the `AttrDict` props of revived trees), `list`, `tuple`,
//! `None`/`bool` and plain `int`/`float`/`str` attribute values. Anything else is handed to
//! the Python renderer through `hooks`: a whole node (`render_py`) when the decision can be
//! made before any of the node's Python code runs, otherwise just the piece in question (one
//! attribute, the selected test of an `<option>`, the content of a `<textarea>`...). So the
//! same user-visible calls (`__str__`, `__bool__`, component functions) happen in the same
//! order as in Python, and nothing is ever computed twice.
//!
//! Errors are raised by the hooks (Python), never built here.

use jongo_speedups_core::{css, html};
use pyo3::exceptions::PySystemError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

use crate::text::{Out, utf8};

/// What a node put in the output (`vdom.NOTHING`, `TEXT`, `ELEMENT`).
const NOTHING: u8 = 0;
const TEXT: u8 = 1;
const ELEMENT: u8 = 2;

/// Deeper than this, a subtree is rendered by Python, which then meets CPython's own
/// recursion limit rather than this thread's stack.
const MAX_DEPTH: u32 = 64;
/// Nesting of class lists modelled here; deeper ones go to Python's `class_names`.
const MAX_CLASS_DEPTH: u32 = 16;

/// The strings the walk looks things up by, made once per call.
struct Keys<'py> {
    type_: Bound<'py, PyString>,
    props: Bound<'py, PyString>,
    children: Bound<'py, PyString>,
    component: Bound<'py, PyString>,
    tag: Bound<'py, PyString>,
    p: Bound<'py, PyString>,
    c: Bound<'py, PyString>,
    value: Bound<'py, PyString>,
    selected: Bound<'py, PyString>,
    inner_html: Bound<'py, PyString>,
}

impl<'py> Keys<'py> {
    fn new(py: Python<'py>) -> Self {
        Keys {
            type_: PyString::new(py, "type"),
            props: PyString::new(py, "props"),
            children: PyString::new(py, "children"),
            component: PyString::new(py, "C"),
            tag: PyString::new(py, "t"),
            p: PyString::new(py, "p"),
            c: PyString::new(py, "c"),
            value: PyString::new(py, "value"),
            selected: PyString::new(py, "selected"),
            inner_html: PyString::new(py, "inner_html"),
        }
    }
}

/// A node's children: absent (a serialised node with no `"c"`), a list or a tuple.
enum Children<'py> {
    Empty,
    List(Bound<'py, PyList>),
    Tuple(Bound<'py, PyTuple>),
}

/// One `(key, value)` pair of a dict.
pub(crate) type Item<'py> = (Bound<'py, PyAny>, Bound<'py, PyAny>);

/// Iterates a dict as Python's `dict.items()` iterator does, raising (through the hooks)
/// CPython's RuntimeError where it would, instead of PyO3's panic.
pub(crate) struct DictItems<'a, 'py> {
    dict: &'a Bound<'py, PyDict>,
    iter: pyo3::types::iter::BoundDictIterator<'py>,
    expected: usize,
    seen: usize,
}

impl<'a, 'py> DictItems<'a, 'py> {
    pub(crate) fn new(dict: &'a Bound<'py, PyDict>) -> Self {
        DictItems {
            dict,
            iter: dict.iter(),
            expected: dict.len(),
            seen: 0,
        }
    }

    /// The next item, or Err(what changed) where CPython's iterator would raise.
    pub(crate) fn next_raw(&mut self) -> Result<Option<Item<'py>>, &'static str> {
        // Checked before PyO3's iterator would see it (and panic).
        if self.dict.len() != self.expected {
            return Err("changed size");
        }
        match self.iter.next() {
            None => Ok(None),
            Some(item) => {
                if self.seen == self.expected {
                    return Err("keys changed");
                }
                self.seen += 1;
                Ok(Some(item))
            }
        }
    }

    /// The next item, raising CPython's RuntimeError (through the hooks) where it would.
    pub(crate) fn next_item(&mut self, hooks: &Bound<'py, PyAny>) -> PyResult<Option<Item<'py>>> {
        self.next_raw().map_err(|what| dict_changed(hooks, what))
    }
}

fn dict_changed(hooks: &Bound<'_, PyAny>, what: &str) -> PyErr {
    match hooks.getattr("dict_changed").and_then(|f| f.call1((what,))) {
        Err(err) => err,
        Ok(_) => PySystemError::new_err("hooks.dict_changed returned"),
    }
}

fn is_false(value: &Bound<'_, PyAny>) -> bool {
    value.cast_exact::<PyBool>().is_ok_and(|b| !b.is_true())
}

/// `None`, a bool, or an exact `int`, `float` or `str`: values whose `str()` and truth run no
/// Python code.
fn is_plain_scalar(value: &Bound<'_, PyAny>) -> bool {
    value.is_none()
        || value.is_exact_instance_of::<PyBool>()
        || value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyFloat>()
        || value.is_exact_instance_of::<PyString>()
}

fn is_number(value: &Bound<'_, PyAny>) -> bool {
    value.is_exact_instance_of::<PyInt>() || value.is_exact_instance_of::<PyFloat>()
}

/// `str(value)` of an exact int or float, as bytes.
fn number_text(value: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    if value.is_exact_instance_of::<PyInt>() {
        if let Ok(n) = value.extract::<i64>() {
            return Ok(n.to_string().into_bytes());
        }
    }
    // A float's repr, or an int too big for i64 (str() also enforces Python's digit limit).
    Ok(value.str()?.to_str()?.as_bytes().to_vec())
}

/// `str(value)` for values whose `str()` runs no Python code; None otherwise (and for a
/// string with lone surrogates).
fn plain_str(value: &Bound<'_, PyAny>) -> PyResult<Option<Vec<u8>>> {
    if value.is_none() {
        return Ok(Some(b"None".to_vec()));
    }
    if value.is_exact_instance_of::<PyBool>() {
        let text: &[u8] = if value.is_truthy()? {
            b"True"
        } else {
            b"False"
        };
        return Ok(Some(text.to_vec()));
    }
    if let Ok(s) = value.cast_exact::<PyString>() {
        return Ok(utf8(s).map(|text| text.as_bytes().to_vec()));
    }
    if is_number(value) {
        return Ok(Some(number_text(value)?));
    }
    Ok(None)
}

struct Renderer<'py> {
    py: Python<'py>,
    hooks: Bound<'py, PyAny>,
    vnode: Bound<'py, PyAny>,
    component: Bound<'py, PyAny>,
    attrdict: Bound<'py, PyAny>,
    keys: Keys<'py>,
    out: Out<'py>,
}

impl<'py> Renderer<'py> {
    fn new(hooks: &Bound<'py, PyAny>) -> PyResult<Self> {
        let py = hooks.py();
        Ok(Renderer {
            py,
            hooks: hooks.clone(),
            vnode: hooks.getattr("VNode")?,
            component: hooks.getattr("Component")?,
            attrdict: hooks.getattr("AttrDict")?,
            keys: Keys::new(py),
            out: Out::new(py, 4096),
        })
    }

    fn hook(&self, name: &str) -> PyResult<Bound<'py, PyAny>> {
        self.hooks.getattr(name)
    }

    /// Calls a hook that returns a string.
    fn hook_str<A>(&self, name: &str, args: A) -> PyResult<Bound<'py, PyString>>
    where
        A: pyo3::call::PyCallArgs<'py>,
    {
        Ok(self.hook(name)?.call1(args)?.cast_into::<PyString>()?)
    }

    /// A dict whose `items()`, `get()` and `in` are dict's own: an exact dict, or an AttrDict.
    fn as_dict<'a>(&self, value: &'a Bound<'py, PyAny>) -> Option<&'a Bound<'py, PyDict>> {
        if let Ok(d) = value.cast_exact::<PyDict>() {
            return Some(d);
        }
        if value.get_type().is(&self.attrdict) {
            return value.cast::<PyDict>().ok();
        }
        None
    }

    /// `_render(node, out, select_value)`.
    fn node(
        &mut self,
        node: &Bound<'py, PyAny>,
        select: Option<&Bound<'py, PyAny>>,
        depth: u32,
    ) -> PyResult<u8> {
        if let Ok(s) = node.cast_exact::<PyString>() {
            self.text(s)?;
            return Ok(TEXT);
        }
        if node.is_none() || node.is_exact_instance_of::<PyBool>() {
            return Ok(NOTHING);
        }
        if depth >= MAX_DEPTH {
            return self.python(node, select);
        }
        if node.get_type().is(&self.vnode) {
            let tag = node.getattr(&self.keys.type_)?;
            if tag.is_instance(&self.component)? {
                let props = node.getattr(&self.keys.props)?;
                let children = node.getattr(&self.keys.children)?;
                let result = self
                    .hook("render_component")?
                    .call1((tag, props, children))?;
                return self.node(&result, select, depth + 1);
            }
            let props = node.getattr(&self.keys.props)?;
            let children = node.getattr(&self.keys.children)?;
            return self.element(node, &tag, Some(&props), Some(&children), select, depth);
        }
        if let Ok(d) = node.cast_exact::<PyDict>() {
            if let Some(id) = d.get_item(&self.keys.component)? {
                if !id.is_none() {
                    let result = self.hook("component_from_data")?.call1((id, d))?;
                    return self.node(&result, select, depth + 1);
                }
            }
            let Some(tag) = d.get_item(&self.keys.tag)? else {
                return self.python(node, select); // Python raises the KeyError
            };
            // node.get("p") or {}: None is no props; any other non-dict goes to Python.
            let props = d.get_item(&self.keys.p)?.filter(|p| !p.is_none());
            let children = d.get_item(&self.keys.c)?;
            return self.element(node, &tag, props.as_ref(), children.as_ref(), select, depth);
        }
        if node.is_exact_instance_of::<PyList>() || node.is_exact_instance_of::<PyTuple>() {
            let flat = self
                .hook("flatten")?
                .call1((node,))?
                .cast_into::<PyList>()?;
            let wrote = self.children(&Children::List(flat), select, depth + 1)?;
            return Ok(if wrote { ELEMENT } else { NOTHING });
        }
        self.python(node, select)
    }

    /// A whole node by the Python renderer.
    fn python(
        &mut self,
        node: &Bound<'py, PyAny>,
        select: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<u8> {
        let none = self.py.None().into_bound(self.py);
        let result = self
            .hook("render_py")?
            .call1((node, select.unwrap_or(&none)))?;
        let (html, emitted): (Bound<'py, PyString>, u8) = result.extract()?;
        self.out.push_str(&html)?;
        Ok(emitted)
    }

    /// A text node: `_escape_text(text)`.
    fn text(&mut self, s: &Bound<'py, PyString>) -> PyResult<()> {
        match utf8(s) {
            Some(text) => {
                html::escape_text(text.as_bytes(), self.out.buffer());
                Ok(())
            }
            None => {
                let escaped = self.hook_str("escape_text", (s,))?;
                self.out.push_piece(escaped)
            }
        }
    }

    /// The element half of `_render`. `props`/`children` are None for a serialised node
    /// without them.
    fn element(
        &mut self,
        node: &Bound<'py, PyAny>,
        tag: &Bound<'py, PyAny>,
        props: Option<&Bound<'py, PyAny>>,
        children: Option<&Bound<'py, PyAny>>,
        select: Option<&Bound<'py, PyAny>>,
        depth: u32,
    ) -> PyResult<u8> {
        let Ok(tag) = tag.cast_exact::<PyString>() else {
            return self.python(node, select);
        };
        let mut props = match props {
            None => None,
            Some(p) => match self.as_dict(p) {
                Some(d) => Some(d.clone()),
                None => return self.python(node, select),
            },
        };
        let children = match children {
            None => Children::Empty,
            Some(c) => {
                if let Ok(list) = c.cast_exact::<PyList>() {
                    Children::List(list.clone())
                } else if let Ok(tuple) = c.cast_exact::<PyTuple>() {
                    Children::Tuple(tuple.clone())
                } else {
                    return self.python(node, select);
                }
            }
        };
        let tag_bytes = match utf8(tag) {
            Some(text) if html::valid_tag(text.as_bytes()) => text.as_bytes().to_vec(),
            _ => {
                self.hook("bad_tag")?.call1((tag,))?;
                return Err(PySystemError::new_err("hooks.bad_tag returned"));
            }
        };
        // Valid, so ASCII (and maybe one trailing "\n").
        let lower = tag_bytes.to_ascii_lowercase();

        if lower == b"option" {
            if let Some(select) = select {
                let has_selected = match &props {
                    Some(p) => p.contains(&self.keys.selected)?,
                    None => false,
                };
                if !has_selected {
                    // props = {**props, "selected": str(props.get("value")) == str(select_value)}
                    let value = match &props {
                        Some(p) => p.get_item(&self.keys.value)?,
                        None => None,
                    }
                    .unwrap_or_else(|| self.py.None().into_bound(self.py));
                    let selected = self.option_selected(&value, select)?;
                    let copy = match &props {
                        Some(p) => p.copy()?,
                        None => PyDict::new(self.py),
                    };
                    copy.set_item(&self.keys.selected, selected)?;
                    props = Some(copy);
                }
            }
        }

        self.out.push(b"<");
        self.out.push(&tag_bytes);
        if let Some(p) = &props {
            self.attrs(&lower, p)?;
        }
        self.out.push(b">");
        if html::is_void(&lower) {
            return Ok(ELEMENT);
        }
        let get = |key: &Bound<'py, PyString>| -> PyResult<Option<Bound<'py, PyAny>>> {
            match &props {
                Some(p) => p.get_item(key),
                None => Ok(None),
            }
        };
        if let Some(inner) = get(&self.keys.inner_html)? {
            self.inner_html(&inner)?;
            return self.close(&tag_bytes);
        }
        if lower == b"textarea" {
            if let Some(value) = get(&self.keys.value)?.filter(|v| !v.is_none()) {
                self.textarea(&value)?;
                return self.close(&tag_bytes);
            }
        }
        if html::is_raw_text(&lower) {
            self.raw_children(&children)?;
        } else if lower == b"select" {
            let value = get(&self.keys.value)?.filter(|v| !v.is_none());
            self.children(&children, value.as_ref(), depth + 1)?;
        } else {
            self.children(&children, select, depth + 1)?;
        }
        self.close(&tag_bytes)
    }

    fn close(&mut self, tag: &[u8]) -> PyResult<u8> {
        self.out.push(b"</");
        self.out.push(tag);
        self.out.push(b">");
        Ok(ELEMENT)
    }

    /// `_render_children`: an empty comment between adjacent text nodes, for hydration.
    /// Returns whether any child wrote something (a node writes iff it isn't NOTHING).
    fn children(
        &mut self,
        children: &Children<'py>,
        select: Option<&Bound<'py, PyAny>>,
        depth: u32,
    ) -> PyResult<bool> {
        let mut previous_text = false;
        let mut wrote = false;
        match children {
            Children::Empty => {}
            Children::List(list) => {
                // As Python's list iterator: by index, against the length as it is now.
                let mut index = 0;
                while index < list.len() {
                    let child = list.get_item(index)?;
                    wrote |= self.child(&child, &mut previous_text, select, depth)?;
                    index += 1;
                }
            }
            Children::Tuple(tuple) => {
                for child in tuple.iter() {
                    wrote |= self.child(&child, &mut previous_text, select, depth)?;
                }
            }
        }
        Ok(wrote)
    }

    fn child(
        &mut self,
        child: &Bound<'py, PyAny>,
        previous_text: &mut bool,
        select: Option<&Bound<'py, PyAny>>,
        depth: u32,
    ) -> PyResult<bool> {
        if *previous_text && child.is_instance_of::<PyString>() {
            self.out.push(b"<!---->");
        }
        let emitted = self.node(child, select, depth)?;
        if emitted != NOTHING {
            *previous_text = emitted == TEXT;
        }
        Ok(emitted != NOTHING)
    }

    /// The children of `<script>`/`<style>`: `str(child).replace("</", "<\\/")`, unescaped.
    fn raw_children(&mut self, children: &Children<'py>) -> PyResult<()> {
        match children {
            Children::Empty => {}
            Children::List(list) => {
                let mut index = 0;
                while index < list.len() {
                    let child = list.get_item(index)?;
                    self.raw_text(&child)?;
                    index += 1;
                }
            }
            Children::Tuple(tuple) => {
                for child in tuple.iter() {
                    self.raw_text(&child)?;
                }
            }
        }
        Ok(())
    }

    fn raw_text(&mut self, child: &Bound<'py, PyAny>) -> PyResult<()> {
        if let Some(text) = child.cast_exact::<PyString>().ok().and_then(|s| utf8(s)) {
            html::raw_text(text.as_bytes(), self.out.buffer());
            return Ok(());
        }
        let text = self.hook_str("raw_text", (child,))?;
        self.out.push_str(&text)
    }

    /// `str(props["inner_html"] or "")`, unescaped.
    fn inner_html(&mut self, value: &Bound<'py, PyAny>) -> PyResult<()> {
        if let Ok(s) = value.cast_exact::<PyString>() {
            return self.out.push_str(s);
        }
        if value.is_none() || is_false(value) {
            return Ok(());
        }
        if value.is_exact_instance_of::<PyBool>() {
            self.out.push(b"True");
            return Ok(());
        }
        if is_number(value) {
            if value.is_truthy()? {
                let text = number_text(value)?;
                self.out.push(&text);
            }
            return Ok(());
        }
        let text = self.hook_str("inner_html", (value,))?;
        self.out.push_str(&text)
    }

    /// `_escape_text(str(props["value"]))` for a `<textarea>`.
    fn textarea(&mut self, value: &Bound<'py, PyAny>) -> PyResult<()> {
        if let Ok(s) = value.cast_exact::<PyString>() {
            return self.text(s);
        }
        if value.is_exact_instance_of::<PyBool>() || is_number(value) {
            if let Some(text) = plain_str(value)? {
                self.out.push(&text); // digits, letters and signs: nothing to escape
                return Ok(());
            }
        }
        let text = self.hook_str("textarea_text", (value,))?;
        self.out.push_str(&text)
    }

    /// `str(value) == str(select_value)`, as the value of an `<option>`'s `selected`.
    fn option_selected(
        &self,
        value: &Bound<'py, PyAny>,
        select: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        if let (Some(a), Some(b)) = (plain_str(value)?, plain_str(select)?) {
            return Ok(PyBool::new(self.py, a == b).to_owned().into_any());
        }
        self.hook("option_selected")?.call1((value, select))
    }

    /// `_render_attrs(tag, props, out)`.
    fn attrs(&mut self, tag: &[u8], props: &Bound<'py, PyDict>) -> PyResult<()> {
        let value_is_content = tag == b"textarea" || tag == b"select";
        let mut items = DictItems::new(props);
        while let Some((name, value)) = items.next_item(&self.hooks)? {
            self.attr(tag, value_is_content, &name, &value)?;
        }
        Ok(())
    }

    /// One attribute by Python's `_render_attrs`.
    fn attr_python(
        &mut self,
        tag: &[u8],
        name: &Bound<'py, PyAny>,
        value: &Bound<'py, PyAny>,
    ) -> PyResult<()> {
        let tag = PyString::from_bytes(self.py, tag)?;
        let text = self.hook_str("render_attr", (tag, name, value))?;
        self.out.push_str(&text)
    }

    fn attr(
        &mut self,
        tag: &[u8],
        value_is_content: bool,
        name: &Bound<'py, PyAny>,
        value: &Bound<'py, PyAny>,
    ) -> PyResult<()> {
        let Ok(name_str) = name.cast_exact::<PyString>() else {
            return self.attr_python(tag, name, value);
        };
        let Some(name_text) = utf8(name_str) else {
            return Ok(()); // lone surrogates: not a valid name, so dropped, as in Python
        };
        let name_bytes = name_text.as_bytes();
        let verdict = html::attr_verdict(name_bytes);
        if verdict == html::DROP {
            return Ok(()); // on:* handlers, ref, inner_html, invalid names and srcdoc
        }
        // A valid name, so ASCII, from here on.
        if value.is_none() || is_false(value) {
            return Ok(());
        }
        if value_is_content && name_bytes == b"value" {
            return Ok(());
        }
        let text: Vec<u8> = if name_bytes == b"class" {
            match self.class_names(value, 0)? {
                Some(text) if text.is_empty() => return Ok(()),
                Some(text) => text,
                None => return self.attr_python(tag, name, value),
            }
        } else if name_bytes == b"style" {
            match self.style_text(value)? {
                Some(text) if text.is_empty() => return Ok(()),
                Some(text) => text,
                None => return self.attr_python(tag, name, value),
            }
        } else if let Ok(s) = value.cast_exact::<PyString>() {
            let Some(text) = utf8(s) else {
                return self.attr_python(tag, name, value); // lone surrogates
            };
            if verdict == html::URL {
                match html::url_check(text.as_bytes()) {
                    html::Url::Safe => {}
                    html::Url::Dangerous => return Ok(()), // javascript:, vbscript:, data:text/html...
                    html::Url::AskPython => return self.attr_python(tag, name, value),
                }
            }
            text.as_bytes().to_vec()
        } else if value.is_exact_instance_of::<PyBool>() {
            self.out.push(b" ");
            self.out.push(name_bytes);
            return Ok(()); // True (False was skipped above)
        } else if is_number(value) {
            number_text(value)? // no ":" in it, so never a dangerous URL
        } else {
            return self.attr_python(tag, name, value);
        };
        self.out.push(b" ");
        self.out.push(name_bytes);
        self.out.push(b"=\"");
        html::escape_attr(&text, self.out.buffer());
        self.out.push(b"\"");
        Ok(())
    }

    /// `class_names(value)` when every part is a plain value (no Python code would run);
    /// None to let Python compute it.
    fn class_names(&self, value: &Bound<'py, PyAny>, depth: u32) -> PyResult<Option<Vec<u8>>> {
        if depth > MAX_CLASS_DEPTH {
            return Ok(None);
        }
        if value.is_none() || value.is_exact_instance_of::<PyBool>() {
            return Ok(Some(Vec::new()));
        }
        if let Ok(s) = value.cast_exact::<PyString>() {
            return Ok(utf8(s).map(|text| text.as_bytes().to_vec()));
        }
        if is_number(value) {
            return Ok(Some(number_text(value)?));
        }
        let mut out = Vec::new();
        if let Some(d) = self.as_dict(value) {
            // " ".join(str(k) for k, v in value.items() if v)
            let mut first = true;
            let mut items = DictItems::new(d);
            while let Some((key, flag)) = items.next_item(&self.hooks)? {
                let Ok(key) = key.cast_exact::<PyString>() else {
                    return Ok(None);
                };
                if !is_plain_scalar(&flag) {
                    return Ok(None);
                }
                if flag.is_truthy()? {
                    let Some(text) = utf8(key) else {
                        return Ok(None);
                    };
                    if !first {
                        out.push(b' ');
                    }
                    first = false;
                    out.extend_from_slice(text.as_bytes());
                }
            }
            return Ok(Some(out));
        }
        // " ".join(s for s in (class_names(v) for v in value) if s)
        let mut add = |part: Option<Vec<u8>>| -> bool {
            match part {
                None => false,
                Some(text) => {
                    if !text.is_empty() {
                        if !out.is_empty() {
                            out.push(b' '); // every part added so far is non-empty
                        }
                        out.extend_from_slice(&text);
                    }
                    true
                }
            }
        };
        if let Ok(list) = value.cast_exact::<PyList>() {
            let mut index = 0;
            while index < list.len() {
                let item = list.get_item(index)?;
                if !add(self.class_names(&item, depth + 1)?) {
                    return Ok(None);
                }
                index += 1;
            }
        } else if let Ok(tuple) = value.cast_exact::<PyTuple>() {
            for item in tuple.iter() {
                if !add(self.class_names(&item, depth + 1)?) {
                    return Ok(None);
                }
            }
        } else {
            return Ok(None);
        }
        Ok(Some(out))
    }

    /// `style_text(value)` for a str, or a dict of ASCII names to plain values whose every
    /// declaration is accepted. None lets Python compute it: other values, non-ASCII names,
    /// and any declaration Python drops (it logs the drop once).
    fn style_text(&self, value: &Bound<'py, PyAny>) -> PyResult<Option<Vec<u8>>> {
        if let Ok(s) = value.cast_exact::<PyString>() {
            return Ok(utf8(s).map(|text| text.as_bytes().to_vec()));
        }
        let Some(d) = self.as_dict(value) else {
            return Ok(None);
        };
        let mut out = Vec::new();
        let mut items = DictItems::new(d);
        let mut first = true;
        while let Some((key, item)) = items.next_item(&self.hooks)? {
            if item.is_none() || is_false(&item) {
                continue;
            }
            let ascii_key = key
                .cast_exact::<PyString>()
                .ok()
                .and_then(|k| utf8(k))
                .filter(|k| k.is_ascii());
            let Some(key) = ascii_key else {
                return Ok(None); // Python's str.lower() and \s are Unicode-aware
            };
            let mut property = Vec::with_capacity(key.len() + 4);
            css::property(key.as_bytes(), &mut property);
            let text: Vec<u8> = if item.is_exact_instance_of::<PyBool>() {
                b"true".to_vec()
            } else if is_number(&item) {
                let mut number = number_text(&item)?;
                if !css::is_unitless(&property) && !property.starts_with(b"--") {
                    if item.is_truthy()? {
                        number.extend_from_slice(b"px");
                    } else {
                        number = b"0".to_vec();
                    }
                }
                number
            } else if let Some(text) = item.cast_exact::<PyString>().ok().and_then(|s| utf8(s)) {
                text.as_bytes().to_vec()
            } else {
                return Ok(None);
            };
            if !css::name_ok(&property) || !css::value_ok(&text) {
                return Ok(None);
            }
            if !first {
                out.extend_from_slice(b"; ");
            }
            first = false;
            out.extend_from_slice(&property);
            out.extend_from_slice(b": ");
            out.extend_from_slice(&text);
        }
        Ok(Some(out))
    }
}

/// `render_html(node, hooks, /)`: exactly `vdom.render_to_string(node)`.
#[pyfunction]
pub(crate) fn render_html<'py>(
    node: &Bound<'py, PyAny>,
    hooks: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyString>> {
    let mut renderer = Renderer::new(hooks)?;
    renderer.node(node, None, 0)?;
    renderer.out.finish()
}
