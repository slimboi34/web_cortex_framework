//! Scalars written exactly as CPython's `json.dumps(..., ensure_ascii=True)`
//! writes them, byte for byte. The container walk lives in `encode.rs`.
//!
//! * Strings: `"`, `\` and the five short escapes; every other code point
//!   outside printable ASCII (including DEL, 0x7f) as a lowercase `\uXXXX`,
//!   astral ones as a surrogate pair, lone surrogates as themselves. Read from
//!   the string's own storage, so a `str` subclass is written as its data and
//!   a lone surrogate (which has no UTF-8 form) needs no special case.
//! * Floats: `float.__repr__`, i.e. `PyOS_double_to_string(x, 'r', 0,
//!   Py_DTSF_ADD_DOT_0)`.
//! * Ints: decimal digits when they fit an `i64`, else `int.__repr__` itself,
//!   which keeps the 4,300-digit `ValueError`.

use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::PyString;

const HEX: &[u8; 16] = b"0123456789abcdef";

#[inline]
fn push_u_escape(out: &mut Vec<u8>, unit: u32) {
    out.extend_from_slice(&[
        b'\\',
        b'u',
        HEX[((unit >> 12) & 0xf) as usize],
        HEX[((unit >> 8) & 0xf) as usize],
        HEX[((unit >> 4) & 0xf) as usize],
        HEX[(unit & 0xf) as usize],
    ]);
}

/// One code point, escaped as `ascii_escape_unichar` in `Modules/_json.c`.
#[inline]
fn push_escaped(out: &mut Vec<u8>, c: u32) {
    match c {
        0x22 => out.extend_from_slice(b"\\\""),
        0x5c => out.extend_from_slice(b"\\\\"),
        0x08 => out.extend_from_slice(b"\\b"),
        0x0c => out.extend_from_slice(b"\\f"),
        0x0a => out.extend_from_slice(b"\\n"),
        0x0d => out.extend_from_slice(b"\\r"),
        0x09 => out.extend_from_slice(b"\\t"),
        c if c >= 0x10000 => {
            let v = c - 0x10000;
            push_u_escape(out, 0xd800 | ((v >> 10) & 0x3ff));
            push_u_escape(out, 0xdc00 | (v & 0x3ff));
        }
        c => push_u_escape(out, c),
    }
}

/// `S_CHAR` in `Modules/_json.c`: written as is.
#[inline]
fn plain(c: u32) -> bool {
    (0x20..=0x7e).contains(&c) && c != 0x22 && c != 0x5c
}

/// Append `s` as a JSON string literal, quotes included.
pub(crate) fn write_str(out: &mut Vec<u8>, s: &Bound<'_, PyString>) {
    let ptr = s.as_ptr();
    // SAFETY: `ptr` is a live `str` (or subclass) for the borrow of `s`; its
    // storage is `len` units of the width `kind` reports, and strings are
    // immutable, so reading it without the GIL held by others is sound.
    unsafe {
        let len = ffi::PyUnicode_GET_LENGTH(ptr) as usize;
        let data = ffi::PyUnicode_DATA(ptr);
        out.reserve(len + 2);
        out.push(b'"');
        match ffi::PyUnicode_KIND(ptr) {
            1 => {
                let bytes = std::slice::from_raw_parts(data as *const u8, len);
                let mut start = 0;
                for (i, &b) in bytes.iter().enumerate() {
                    if !plain(b as u32) {
                        out.extend_from_slice(&bytes[start..i]);
                        push_escaped(out, b as u32);
                        start = i + 1;
                    }
                }
                out.extend_from_slice(&bytes[start..]);
            }
            2 => {
                for &unit in std::slice::from_raw_parts(data as *const u16, len) {
                    let c = unit as u32;
                    if plain(c) { out.push(c as u8) } else { push_escaped(out, c) }
                }
            }
            _ => {
                for &c in std::slice::from_raw_parts(data as *const u32, len) {
                    if plain(c) { out.push(c as u8) } else { push_escaped(out, c) }
                }
            }
        }
        out.push(b'"');
    }
}

/// Append `float.__repr__(x)`.
pub(crate) fn write_float(out: &mut Vec<u8>, x: f64) -> PyResult<()> {
    // SAFETY: PyOS_double_to_string returns a NUL-terminated buffer from
    // PyMem_Malloc (or NULL with an exception set), freed here after copying.
    unsafe {
        let text = ffi::PyOS_double_to_string(x, b'r' as std::ffi::c_char, 0, ffi::Py_DTSF_ADD_DOT_0, std::ptr::null_mut());
        if text.is_null() {
            return Err(PyErr::fetch(Python::assume_attached()));
        }
        out.extend_from_slice(std::ffi::CStr::from_ptr(text).to_bytes());
        ffi::PyMem_Free(text.cast());
    }
    Ok(())
}

/// Append `int.__repr__(n)` for an `int` or subclass (never the subclass's
/// own `__repr__`: an `IntEnum` member is written as its number).
pub(crate) fn write_int(out: &mut Vec<u8>, n: &Bound<'_, PyAny>) -> PyResult<()> {
    let mut overflow = 0;
    // SAFETY: `n` passes PyLong_Check (callers check), so this reads its value
    // without calling `__index__`; -1 with no overflow may be an error only
    // for non-ints.
    let value = unsafe { ffi::PyLong_AsLongLongAndOverflow(n.as_ptr(), &mut overflow) };
    if overflow == 0 && !(value == -1 && PyErr::occurred(n.py())) {
        let mut buf = itoa_buf();
        out.extend_from_slice(format_i64(value, &mut buf));
        return Ok(());
    }
    // Past 64 bits: the exact `int.__repr__`, whose digit limit raises.
    // SAFETY: PyLong_Type's tp_repr is set for the life of the interpreter.
    let text = unsafe {
        let repr = (*std::ptr::addr_of!(ffi::PyLong_Type)).tp_repr.expect("int has a repr");
        Bound::from_owned_ptr_or_err(n.py(), repr(n.as_ptr()))?
    };
    out.extend_from_slice(text.cast_into::<PyString>()?.to_str()?.as_bytes());
    Ok(())
}

fn itoa_buf() -> [u8; 20] {
    [0; 20]
}

/// Decimal digits of `v` (no allocation).
fn format_i64(v: i64, buf: &mut [u8; 20]) -> &[u8] {
    let negative = v < 0;
    let mut n = v.unsigned_abs();
    let mut i = buf.len();
    loop {
        i -= 1;
        buf[i] = b'0' + (n % 10) as u8;
        n /= 10;
        if n == 0 {
            break;
        }
    }
    if negative {
        // i64::MIN has 19 digits, so there is always room for the sign.
        i -= 1;
        buf[i] = b'-';
    }
    &buf[i..]
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn i64_formatting_matches_display() {
        for v in [0i64, 1, -1, 9, 10, -10, 12345, i64::MAX, i64::MIN, 1 << 53, -(1 << 53)] {
            let mut buf = itoa_buf();
            assert_eq!(std::str::from_utf8(format_i64(v, &mut buf)).unwrap(), v.to_string());
        }
    }

    #[test]
    fn escapes_match_the_c_encoder() {
        let mut out = Vec::new();
        for c in [0x22, 0x5c, 0x08, 0x0c, 0x0a, 0x0d, 0x09, 0x00, 0x1f, 0x7f, 0xe9, 0xd800, 0xffff, 0x1f600] {
            push_escaped(&mut out, c);
        }
        assert_eq!(
            String::from_utf8(out).unwrap(),
            r#"\"\\\b\f\n\r\t\u0000\u001f\u007f\u00e9\ud800\uffff\ud83d\ude00"#
        );
        assert!(plain(0x20) && plain(0x7e) && !plain(0x7f) && !plain(0x1f) && !plain(0x22) && !plain(0x5c));
    }
}
