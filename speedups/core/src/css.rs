//! The style rules of `jongo/vdom.py` (`css_property`, `css_declaration_ok`), for ASCII
//! property names. A non-ASCII name goes to Python: `str.lower()` and the regex's `\s` are
//! Unicode-aware there.

/// `css_property(name)` for an ASCII name: `marginTop` -> `margin-top`, `--x` unchanged.
pub fn property(name: &[u8], out: &mut Vec<u8>) {
    if name.starts_with(b"--") {
        out.extend_from_slice(name);
        return;
    }
    // _CAMEL.sub(r"-\1", name): a dash before each A-Z that follows a-z or 0-9 (in the
    // original text), then "_" -> "-", then lower-case.
    let mut previous: Option<u8> = None;
    for &b in name {
        if b.is_ascii_uppercase()
            && previous.is_some_and(|p| p.is_ascii_lowercase() || p.is_ascii_digit())
        {
            out.push(b'-');
        }
        out.push(if b == b'_' {
            b'-'
        } else {
            b.to_ascii_lowercase()
        });
        previous = Some(b);
    }
}

/// Unitless properties: a number is written bare, not with `px`.
pub fn is_unitless(property: &[u8]) -> bool {
    matches!(
        property,
        b"opacity"
            | b"z-index"
            | b"flex"
            | b"flex-grow"
            | b"flex-shrink"
            | b"font-weight"
            | b"line-height"
            | b"order"
            | b"zoom"
            | b"scale"
            | b"grid-row"
            | b"grid-column"
            | b"aspect-ratio"
    )
}

/// Python's `\s` on ASCII.
fn is_space(b: u8) -> bool {
    matches!(b, b'\t' | b'\n' | 0x0b | 0x0c | b'\r' | 0x1c..=0x1f | b' ')
}

/// `_CSS_NAME = ^(?:--[^\s;:{}()<>\\'"!,/]+|-?[A-Za-z][A-Za-z0-9-]*)$` for an ASCII name
/// (`$` accepts one trailing newline, as in Python).
pub fn name_ok(property: &[u8]) -> bool {
    let core = property.strip_suffix(b"\n").unwrap_or(property);
    if let Some(custom) = core.strip_prefix(b"--") {
        if !custom.is_empty()
            && custom
                .iter()
                .all(|b| !is_space(*b) && !b";:{}()<>\\'\"!,/".contains(b))
        {
            return true;
        }
    }
    let plain = core.strip_prefix(b"-").unwrap_or(core);
    match plain.split_first() {
        Some((first, rest)) => {
            first.is_ascii_alphabetic()
                && rest.iter().all(|b| b.is_ascii_alphanumeric() || *b == b'-')
        }
        None => false,
    }
}

/// The value half of `css_declaration_ok`: no `; { } < \`, balanced quotes and parentheses.
pub fn value_ok(text: &[u8]) -> bool {
    let (mut double, mut single, mut open, mut close) = (0usize, 0usize, 0usize, 0usize);
    for &b in text {
        match b {
            b';' | b'{' | b'}' | b'<' | b'\\' => return false,
            b'"' => double += 1,
            b'\'' => single += 1,
            b'(' => open += 1,
            b')' => close += 1,
            _ => {}
        }
    }
    double % 2 == 0 && single % 2 == 0 && open == close
}

#[cfg(test)]
mod tests {
    use super::*;

    fn prop(s: &str) -> String {
        let mut out = Vec::new();
        property(s.as_bytes(), &mut out);
        String::from_utf8(out).unwrap_or_default()
    }

    #[test]
    fn property_names() {
        assert_eq!(prop("marginTop"), "margin-top");
        assert_eq!(prop("ABC"), "abc");
        assert_eq!(prop("aBC"), "a-bc");
        assert_eq!(prop("a1B"), "a1-b");
        assert_eq!(prop("a_B"), "a-b");
        assert_eq!(prop("font_size"), "font-size");
        assert_eq!(prop("--Brand_Color"), "--Brand_Color");
        assert_eq!(prop("-webkitX"), "-webkit-x");
    }

    #[test]
    fn names_and_values() {
        assert!(
            name_ok(b"color")
                && name_ok(b"-webkit-x")
                && name_ok(b"--my-var")
                && name_ok(b"color\n")
        );
        assert!(name_ok(b"--x\n"));
        assert!(!name_ok(b"--") && !name_ok(b"--\n") && !name_ok(b"--a b") && !name_ok(b"col or"));
        assert!(
            !name_ok(b"color\n\n") && !name_ok(b"1a") && !name_ok(b"--a\x1cb") && !name_ok(b"")
        );
        assert!(value_ok(b"red") && value_ok(b"url(\"a\")") && value_ok("'é'".as_bytes()));
        assert!(!value_ok(b"red; x") && !value_ok(b"a(") && !value_ok(b"\"") && !value_ok(b"a<b"));
    }
}
