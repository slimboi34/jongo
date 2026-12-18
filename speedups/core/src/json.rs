//! What `json.dumps(..., separators=(",", ":"))` writes for strings, ints and floats, and
//! the sentinel-key rule of `vdom._escape_key`.

use std::fmt::Write as _;

const HEX: &[u8; 16] = b"0123456789abcdef";

fn write_unit(unit: u32, out: &mut Vec<u8>) {
    out.extend_from_slice(b"\\u");
    for shift in [12u32, 8, 4, 0] {
        out.push(
            HEX.get(((unit >> shift) & 0xf) as usize)
                .copied()
                .unwrap_or(b'0'),
        );
    }
}

/// One code point as `encode_basestring_ascii` writes it (ensure_ascii=True).
fn write_char(c: u32, out: &mut Vec<u8>) {
    match c {
        0x22 => out.extend_from_slice(b"\\\""),
        0x5c => out.extend_from_slice(b"\\\\"),
        0x08 => out.extend_from_slice(b"\\b"),
        0x0c => out.extend_from_slice(b"\\f"),
        0x0a => out.extend_from_slice(b"\\n"),
        0x0d => out.extend_from_slice(b"\\r"),
        0x09 => out.extend_from_slice(b"\\t"),
        // ' ' to '~' as they are; DEL (0x7f) and everything else escaped.
        0x20..=0x7e => out.push(c as u8),
        0x10000.. => {
            let v = c - 0x10000;
            write_unit(0xd800 | (v >> 10), out);
            write_unit(0xdc00 | (v & 0x3ff), out);
        }
        _ => write_unit(c, out),
    }
}

/// A JSON string for `s`, quoted, ASCII only.
pub fn write_str(s: &str, out: &mut Vec<u8>) {
    out.push(b'"');
    write_str_body(s, out);
    out.push(b'"');
}

/// Bytes that can't be copied as they are: controls, `"`, `\`, DEL and every non-ASCII byte.
fn needs_escape(b: u8) -> bool {
    !(0x20..0x7f).contains(&b) || b == b'"' || b == b'\\'
}

/// The inside of [`write_str`]'s quotes.
pub fn write_str_body(s: &str, out: &mut Vec<u8>) {
    let bytes = s.as_bytes();
    let mut last = 0;
    while let Some(offset) = bytes
        .get(last..)
        .and_then(|rest| rest.iter().position(|b| needs_escape(*b)))
    {
        let at = last + offset;
        out.extend_from_slice(bytes.get(last..at).unwrap_or_default());
        let c = s.get(at..).and_then(|rest| rest.chars().next());
        write_char(c.map_or(0, u32::from), out);
        last = at + c.map_or(1, char::len_utf8);
    }
    out.extend_from_slice(bytes.get(last..).unwrap_or_default());
}

/// A JSON string from UTF-16 code units (`s.encode("utf-16-le", "surrogatepass")`), for a
/// string with lone surrogates: each unit is written as Python does, `\udXXX` included.
pub fn write_utf16(units: &[u16], out: &mut Vec<u8>) {
    out.push(b'"');
    write_utf16_body(units, out);
    out.push(b'"');
}

/// The inside of [`write_utf16`]'s quotes.
pub fn write_utf16_body(units: &[u16], out: &mut Vec<u8>) {
    for &unit in units {
        write_char(u32::from(unit), out);
    }
}

/// A small stack buffer for `write!`, so formatting a number allocates nothing.
struct Stack {
    buf: [u8; 48],
    len: usize,
}

impl Stack {
    fn new() -> Self {
        Stack {
            buf: [0; 48],
            len: 0,
        }
    }

    fn bytes(&self) -> &[u8] {
        self.buf.get(..self.len).unwrap_or_default()
    }
}

impl std::fmt::Write for Stack {
    fn write_str(&mut self, s: &str) -> std::fmt::Result {
        let end = self.len + s.len();
        let slot = self.buf.get_mut(self.len..end).ok_or(std::fmt::Error)?;
        slot.copy_from_slice(s.as_bytes());
        self.len = end;
        Ok(())
    }
}

/// `int.__repr__` of an i64.
pub fn write_int(n: i64, out: &mut Vec<u8>) {
    let mut text = Stack::new();
    let _ = write!(text, "{n}");
    out.extend_from_slice(text.bytes());
}

/// `float.__repr__` of a finite float, when it has at most 15 significant digits: the shortest
/// digits that round-trip, written as Python writes them (fixed notation for
/// 1e-4 <= |x| < 1e16, with ".0" if integral; otherwise `d.ddde+XX`). Returns false, writing
/// nothing, for a float that needs 16 or 17 digits: there two candidates of that length can be
/// equally near, and Python's dtoa breaks the tie to even where Rust's formatter rounds up
/// (1938285130908422.25 is "...422.2" in Python). Ties need both candidates within one ulp,
/// which is impossible at 15 digits or fewer, so below that the shortest digits are unique.
pub fn write_float(x: f64, out: &mut Vec<u8>) -> bool {
    // Rust's `{:e}` gives the shortest round-trip digits, as Python's repr does.
    let mut sci = Stack::new();
    let _ = write!(sci, "{x:e}");
    let sci = sci.bytes();
    let split = sci.iter().position(|b| *b == b'e').unwrap_or(sci.len());
    let (mantissa, exponent) = sci.split_at(split);
    let exponent: i32 = std::str::from_utf8(exponent.get(1..).unwrap_or_default())
        .ok()
        .and_then(|e| e.parse().ok())
        .unwrap_or(0);
    let (negative, mantissa) = match mantissa.strip_prefix(b"-") {
        Some(m) => (true, m),
        None => (false, mantissa),
    };
    let mut digits = [0u8; 24];
    let mut count = 0usize;
    for d in mantissa.iter().filter(|b| b.is_ascii_digit()) {
        if let Some(slot) = digits.get_mut(count) {
            *slot = *d;
            count += 1;
        }
    }
    let digits = digits.get(..count).unwrap_or_default();
    if count > 15 {
        return false;
    }
    if negative {
        out.push(b'-');
    }
    // The value is 0.d1d2... x 10^point.
    let point = exponent + 1;
    let count = count as i32;
    if digits == b"0" {
        out.extend_from_slice(b"0.0");
    } else if -4 < point && point <= 16 {
        if point <= 0 {
            out.extend_from_slice(b"0.");
            out.extend(std::iter::repeat_n(b'0', point.unsigned_abs() as usize));
            out.extend_from_slice(digits);
        } else if point >= count {
            out.extend_from_slice(digits);
            out.extend(std::iter::repeat_n(b'0', (point - count) as usize));
            out.extend_from_slice(b".0");
        } else {
            let (whole, fraction) = digits.split_at(point as usize);
            out.extend_from_slice(whole);
            out.push(b'.');
            out.extend_from_slice(fraction);
        }
    } else {
        let (first, rest) = digits.split_at(1.min(digits.len()));
        out.extend_from_slice(first);
        if !rest.is_empty() {
            out.push(b'.');
            out.extend_from_slice(rest);
        }
        let e = point - 1;
        let mut text = Stack::new();
        let _ = write!(
            text,
            "e{}{:02}",
            if e < 0 { '-' } else { '+' },
            e.unsigned_abs()
        );
        out.extend_from_slice(text.bytes());
    }
    true
}

/// `_SENTINEL_KEY = ^\$+v$` (with `$` accepting one trailing newline): keys in the `$v` family,
/// which `_escape_key` prefixes with one more `$`.
pub fn is_sentinel_key(key: &[u8]) -> bool {
    let core = key.strip_suffix(b"\n").unwrap_or(key);
    match core.split_last() {
        Some((b'v', dollars)) => !dollars.is_empty() && dollars.iter().all(|b| *b == b'$'),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(x: &str) -> String {
        let mut out = Vec::new();
        write_str(x, &mut out);
        String::from_utf8(out).unwrap_or_default()
    }

    fn f(x: f64) -> String {
        let mut out = Vec::new();
        if !write_float(x, &mut out) {
            return "python".to_string();
        }
        String::from_utf8(out).unwrap_or_default()
    }

    #[test]
    fn strings_match_encode_basestring_ascii() {
        assert_eq!(s("a\"b\\c"), r#""a\"b\\c""#);
        assert_eq!(s("\n\r\t\u{8}\u{c}\u{1}"), r#""\n\r\t\b\f\u0001""#);
        assert_eq!(
            s("\u{7f}\u{e9}\u{20ac}\u{1f600}"),
            r#""\u007f\u00e9\u20ac\ud83d\ude00""#
        );
        assert_eq!(s(""), r#""""#);
        let mut out = Vec::new();
        write_utf16(&[0xd800, 0x61, 0xdc00], &mut out);
        assert_eq!(out, br#""\ud800a\udc00""#);
    }

    #[test]
    fn floats_match_python_repr() {
        let cases = [
            (0.0, "0.0"),
            (-0.0, "-0.0"),
            (1.0, "1.0"),
            (1.5, "1.5"),
            (0.1, "0.1"),
            (1e16, "1e+16"),
            (1e15, "1000000000000000.0"),
            (123456789012345680.0, "python"), // 17 digits: Python's repr decides
            (1938285130908422.0 + 0.25, "python"), // a tie Rust would round up
            (123456789012345.0, "123456789012345.0"),
            (0.0001, "0.0001"),
            (0.00001, "1e-05"),
            (1.5e-7, "1.5e-07"),
            (-2.5e300, "-2.5e+300"),
            (5e-324, "5e-324"),
            (1.7976931348623157e308, "python"),
            (1.5e300, "1.5e+300"),
            (100.0, "100.0"),
            (12.34, "12.34"),
        ];
        for (x, want) in cases {
            assert_eq!(f(x), want, "{x}");
        }
    }

    #[test]
    fn ints() {
        let mut out = Vec::new();
        write_int(i64::MIN, &mut out);
        assert_eq!(out, b"-9223372036854775808");
    }

    #[test]
    fn sentinel_keys_follow_the_regex_including_the_trailing_newline() {
        assert!(is_sentinel_key(b"$v") && is_sentinel_key(b"$$$v") && is_sentinel_key(b"$v\n"));
        assert!(!is_sentinel_key(b"v") && !is_sentinel_key(b"$v\n\n") && !is_sentinel_key(b"$vv"));
        assert!(!is_sentinel_key(b"a$v") && !is_sentinel_key(b"$") && !is_sentinel_key(b""));
    }
}
