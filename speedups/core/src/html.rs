//! The HTML rules of `jongo/vdom.py`, on bytes.
//!
//! Input is UTF-8, or the bytes of `str.encode("utf-8", "surrogatepass")` for a string with
//! lone surrogates; every rule here looks only at ASCII bytes, so both read the same.
//!
//! The Python regexes anchor with `^...$`, and `$` also matches before one trailing newline:
//! `"div\n"` is a valid tag and renders as `<div\n>`. That is mirrored here, not fixed.

use memchr::{memchr, memchr3_iter};

/// `html.escape(s, quote=False)`: `&`, `<` and `>`.
pub fn escape_text(s: &[u8], out: &mut Vec<u8>) {
    let mut last = 0;
    for i in memchr3_iter(b'&', b'<', b'>', s) {
        out.extend_from_slice(s.get(last..i).unwrap_or_default());
        out.extend_from_slice(match s.get(i) {
            Some(b'&') => b"&amp;",
            Some(b'<') => b"&lt;",
            _ => b"&gt;",
        });
        last = i + 1;
    }
    out.extend_from_slice(s.get(last..).unwrap_or_default());
}

/// `html.escape(s, quote=True)`: also `"` and `'` (as `&#x27;`).
pub fn escape_attr(s: &[u8], out: &mut Vec<u8>) {
    let mut last = 0;
    for (i, b) in s.iter().enumerate() {
        let entity: &[u8] = match b {
            b'&' => b"&amp;",
            b'<' => b"&lt;",
            b'>' => b"&gt;",
            b'"' => b"&quot;",
            b'\'' => b"&#x27;",
            _ => continue,
        };
        out.extend_from_slice(s.get(last..i).unwrap_or_default());
        out.extend_from_slice(entity);
        last = i + 1;
    }
    out.extend_from_slice(s.get(last..).unwrap_or_default());
}

/// `str(child).replace("</", "<\\/")` for the children of `<script>` and `<style>`.
pub fn raw_text(s: &[u8], out: &mut Vec<u8>) {
    let mut last = 0;
    for i in memchr::memmem::find_iter(s, b"</") {
        out.extend_from_slice(s.get(last..i).unwrap_or_default());
        out.extend_from_slice(b"<\\/");
        last = i + 2;
    }
    out.extend_from_slice(s.get(last..).unwrap_or_default());
}

/// What a `^...$` regex sees as the end: the string, less one trailing newline.
fn before_final_newline(s: &[u8]) -> &[u8] {
    s.strip_suffix(b"\n").unwrap_or(s)
}

/// `_VALID_TAG = ^[A-Za-z][A-Za-z0-9-]*$`
pub fn valid_tag(tag: &[u8]) -> bool {
    match before_final_newline(tag).split_first() {
        Some((first, rest)) => {
            first.is_ascii_alphabetic()
                && rest.iter().all(|b| b.is_ascii_alphanumeric() || *b == b'-')
        }
        None => false,
    }
}

/// `_VALID_ATTR = ^[A-Za-z_:][-A-Za-z0-9_:.]*$`
pub fn valid_attr(name: &[u8]) -> bool {
    match before_final_newline(name).split_first() {
        Some((first, rest)) => {
            (first.is_ascii_alphabetic() || matches!(first, b'_' | b':'))
                && rest
                    .iter()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b':' | b'.'))
        }
        None => false,
    }
}

/// Never written as an attribute: the value is ignored.
pub const DROP: u8 = 0;
/// Written as an attribute.
pub const SAFE: u8 = 1;
/// Written as an attribute once the value passes the URL check.
pub const URL: u8 = 2;

const URL_ATTRS: [&[u8]; 8] = [
    b"href",
    b"src",
    b"action",
    b"formaction",
    b"xlink:href",
    b"poster",
    b"cite",
    b"data",
];

/// `_attr_verdict(name)`: DROP, SAFE or URL.
pub fn attr_verdict(name: &[u8]) -> u8 {
    if name.starts_with(b"on:") || name == b"ref" || name == b"inner_html" {
        return DROP; // handled elsewhere, never emitted as an attribute
    }
    if !valid_attr(name) {
        return DROP; // names that would inject markup or handlers
    }
    // _EVENT_ATTR (^on, IGNORECASE); the name is ASCII by now, so ASCII case folding is exact.
    if name.get(..2).is_some_and(|p| p.eq_ignore_ascii_case(b"on")) {
        return DROP;
    }
    let lower = name.to_ascii_lowercase();
    if lower == b"srcdoc" {
        return DROP;
    }
    if URL_ATTRS.contains(&lower.as_slice()) {
        URL
    } else {
        SAFE
    }
}

/// The verdict of `_is_dangerous_url` on a string.
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub enum Url {
    Safe,
    Dangerous,
    /// The part that decides holds non-ASCII text, where Python's Unicode-aware `str.lower()`
    /// could differ from an ASCII one: the caller asks Python.
    AskPython,
}

const SAFE_DATA_IMAGES: [&[u8]; 9] = [
    b"image/png",
    b"image/jpeg",
    b"image/jpg",
    b"image/gif",
    b"image/webp",
    b"image/avif",
    b"image/bmp",
    b"image/x-icon",
    b"image/vnd.microsoft.icon",
];

/// `re.sub(r"[\x00-\x20]", "", s).lower()` for ASCII `s`.
fn squeezed_lower(s: &[u8]) -> Vec<u8> {
    s.iter()
        .filter(|b| **b > 0x20)
        .map(u8::to_ascii_lowercase)
        .collect()
}

/// `_is_dangerous_url(s)`: `javascript:`, `vbscript:` and every `data:` URL except raster images.
pub fn url_check(s: &[u8]) -> Url {
    let Some(colon) = memchr(b':', s) else {
        return Url::Safe;
    };
    let scheme = s.get(..colon).unwrap_or_default();
    if !scheme.is_ascii() {
        return Url::AskPython;
    }
    let scheme = squeezed_lower(scheme);
    if scheme == b"javascript" || scheme == b"vbscript" {
        return Url::Dangerous;
    }
    if scheme == b"data" {
        let rest = s.get(colon + 1..).unwrap_or_default();
        let media = rest.split(|b| *b == b',').next().unwrap_or_default();
        if !media.is_ascii() {
            return Url::AskPython;
        }
        let media = squeezed_lower(media);
        let safe = SAFE_DATA_IMAGES
            .iter()
            .any(|prefix| media.starts_with(prefix));
        return if safe { Url::Safe } else { Url::Dangerous };
    }
    Url::Safe
}

/// Elements with no content and no closing tag.
pub fn is_void(tag_lower: &[u8]) -> bool {
    matches!(
        tag_lower,
        b"area"
            | b"base"
            | b"br"
            | b"col"
            | b"embed"
            | b"hr"
            | b"img"
            | b"input"
            | b"link"
            | b"meta"
            | b"source"
            | b"track"
            | b"wbr"
    )
}

/// `<script>` and `<style>`: children are written raw (with `</` broken up).
pub fn is_raw_text(tag_lower: &[u8]) -> bool {
    tag_lower == b"script" || tag_lower == b"style"
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text(s: &str) -> String {
        let mut out = Vec::new();
        escape_text(s.as_bytes(), &mut out);
        String::from_utf8(out).unwrap_or_default()
    }

    fn attr(s: &str) -> String {
        let mut out = Vec::new();
        escape_attr(s.as_bytes(), &mut out);
        String::from_utf8(out).unwrap_or_default()
    }

    #[test]
    fn escaping_matches_html_escape() {
        assert_eq!(text("a<b>&c\"'"), "a&lt;b&gt;&amp;c\"'");
        assert_eq!(attr("a<b>&c\"'"), "a&lt;b&gt;&amp;c&quot;&#x27;");
        assert_eq!(text("é€"), "é€");
        assert_eq!(text(""), "");
    }

    #[test]
    fn raw_text_breaks_closing_tags() {
        let mut out = Vec::new();
        raw_text(b"a</script></b", &mut out);
        assert_eq!(out, b"a<\\/script><\\/b");
    }

    #[test]
    fn names_follow_the_python_regexes_including_the_trailing_newline() {
        assert!(valid_tag(b"div") && valid_tag(b"my-el2") && valid_tag(b"div\n"));
        assert!(
            !valid_tag(b"div\n\n") && !valid_tag(b"") && !valid_tag(b"\n") && !valid_tag(b"1a")
        );
        assert!(!valid_tag(b"a b") && !valid_tag("dív".as_bytes()));
        assert!(
            valid_attr(b"data-x") && valid_attr(b"_a") && valid_attr(b":a.b") && valid_attr(b"t\n")
        );
        assert!(
            !valid_attr(b"-a") && !valid_attr(b"a b") && !valid_attr(b"a\n\n") && !valid_attr(b"")
        );
    }

    #[test]
    fn verdicts() {
        assert_eq!(attr_verdict(b"title"), SAFE);
        assert_eq!(attr_verdict(b"HREF"), URL);
        assert_eq!(attr_verdict(b"xlink:href"), URL);
        assert_eq!(attr_verdict(b"onclick"), DROP);
        assert_eq!(attr_verdict(b"ONLOAD"), DROP);
        assert_eq!(attr_verdict(b"on:click"), DROP);
        assert_eq!(attr_verdict(b"srcDoc"), DROP);
        assert_eq!(attr_verdict(b"srcdoc\n"), SAFE); // the trailing-newline trap
        assert_eq!(attr_verdict(b"href\n"), SAFE);
        assert_eq!(attr_verdict(b"ref"), DROP);
        assert_eq!(attr_verdict(b"inner_html"), DROP);
        assert_eq!(attr_verdict(b"a\"b"), DROP);
    }

    #[test]
    fn urls() {
        assert_eq!(url_check(b"/x?a=1"), Url::Safe);
        assert_eq!(url_check(b"https://x"), Url::Safe);
        assert_eq!(url_check(b" Java\tScript:alert(1)"), Url::Dangerous);
        assert_eq!(url_check(b"vbscript:x"), Url::Dangerous);
        assert_eq!(url_check(b"data:text/html,<b>"), Url::Dangerous);
        assert_eq!(url_check(b"data: Image/PNG;base64,AAAA"), Url::Safe);
        assert_eq!(url_check(b"data:image/pngx,"), Url::Safe); // a prefix match, as re.match
        assert_eq!(url_check(b"data:"), Url::Dangerous);
        assert_eq!(url_check("jav\u{212a}:x".as_bytes()), Url::AskPython);
        assert_eq!(url_check("data:imagé/png,".as_bytes()), Url::AskPython);
        assert_eq!(url_check("x:é".as_bytes()), Url::Safe);
    }
}
