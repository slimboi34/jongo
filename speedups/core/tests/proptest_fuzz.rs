//! Arbitrary bytes never panic any of the core functions (a panic in the extension would be a
//! PanicException, a BaseException that escapes the app's error handling).

use jongo_speedups_core::{css, html, json};
use proptest::prelude::*;

proptest! {
    #![proptest_config(ProptestConfig::with_cases(2000))]

    #[test]
    fn html_and_css_never_panic(s in prop::collection::vec(any::<u8>(), 0..256)) {
        let mut out = Vec::new();
        html::escape_text(&s, &mut out);
        html::escape_attr(&s, &mut out);
        html::raw_text(&s, &mut out);
        let _ = (html::valid_tag(&s), html::attr_verdict(&s), html::url_check(&s));
        css::property(&s, &mut out);
        let _ = (css::name_ok(&s), css::value_ok(&s), json::is_sentinel_key(&s));
    }

    #[test]
    fn json_never_panics(s in ".*", x in any::<f64>(), n in any::<i64>(), units in prop::collection::vec(any::<u16>(), 0..64)) {
        let mut out = Vec::new();
        json::write_str(&s, &mut out);
        json::write_utf16(&units, &mut out);
        json::write_int(n, &mut out);
        if x.is_finite() {
            let _ = json::write_float(x, &mut out);
        }
        prop_assert!(out.is_ascii());
    }
}
