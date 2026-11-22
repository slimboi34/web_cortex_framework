//! Request bodies parsed straight into Python objects, for `Request.json()`.
//!
//! The result equals `json.loads(body)`, type for type: `-0` is the int 0,
//! integers are exact at any size, floats are correctly rounded (`1e400` is
//! `inf`, as `float("1e400")` is), and a repeated key keeps its first position
//! and its last value (what `PyDict_SetItem` does for CPython's scanner too).
//!
//! It never invents an error message. Whatever is unusual is handed back as
//! [`Outcome::Defer`], and the caller parses the body with the 2.9.1 Python
//! path (`json.loads` and its exact errors): any syntax error, invalid UTF-8
//! (which also covers BOMs, UTF-16/32 and surrogates `surrogatepass` would
//! decode), `NaN`/`Infinity`, a lone-surrogate escape, a raw control character
//! in a string, and an integer Python refuses to convert (the digit limit).
//!
//! Depth: past [`MAX_DEPTH`] nested containers nothing more is built and the
//! rest is only checked. A body that is valid is [`Outcome::TooDeep`] (the
//! caller raises `InvalidJSON(... nested more than 512 levels deep)`, the same
//! answer on every interpreter); one that is not is deferred.
//!
//! The walk keeps its own stack, so 100,000 brackets cost memory, not C stack.

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFloat, PyList, PyString};
use pyo3::{ffi, IntoPyObjectExt};

/// The deepest nesting a request body may have (`[[1]]` is 2 levels);
/// `_bridge.MAX_JSON_DEPTH`.
pub(crate) const MAX_DEPTH: usize = 512;

pub(crate) enum Outcome<'py> {
    Value(Bound<'py, PyAny>),
    Defer,
    TooDeep,
}

enum Open<'py> {
    List(Vec<Bound<'py, PyAny>>),
    Dict(Bound<'py, PyDict>, Option<Bound<'py, PyString>>),
    /// Past the depth limit: checked, not built. `true` for an object.
    Skip(bool),
}

/// Signals that end a parse early without a Python error.
enum Stop {
    Defer,
}

type Step<T> = Result<T, Stop>;

struct Parser<'a, 'py> {
    py: Python<'py>,
    s: &'a [u8],
    pos: usize,
    stack: Vec<Open<'py>>,
    building: bool,
    scratch: String,
}

#[inline]
fn is_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r')
}

/// Parse `body` (non-empty bytes).
pub(crate) fn parse<'py>(py: Python<'py>, body: &[u8]) -> PyResult<Outcome<'py>> {
    if std::str::from_utf8(body).is_err() {
        return Ok(Outcome::Defer);
    }
    let mut p = Parser { py, s: body, pos: 0, stack: Vec::new(), building: true, scratch: String::new() };
    match p.run() {
        Ok(Ok(value)) => Ok(match value {
            Some(v) if p.building => Outcome::Value(v),
            _ => Outcome::TooDeep,
        }),
        Ok(Err(Stop::Defer)) => Ok(Outcome::Defer),
        Err(e) => Err(e),
    }
}

impl<'a, 'py> Parser<'a, 'py> {
    #[inline]
    fn peek(&self) -> Option<u8> {
        self.s.get(self.pos).copied()
    }

    #[inline]
    fn skip_ws(&mut self) {
        while let Some(&b) = self.s.get(self.pos) {
            if !is_ws(b) {
                break;
            }
            self.pos += 1;
        }
    }

    /// Opening one more container: past the limit, stop building.
    fn deeper(&mut self) {
        if self.building && self.stack.len() + 1 > MAX_DEPTH {
            self.building = false;
        }
    }

    /// The whole body: `Ok(Ok(Some(value)))`, or `Ok(Ok(None))` for a valid
    /// body that went past the depth limit.
    fn run(&mut self) -> PyResult<Step<Option<Bound<'py, PyAny>>>> {
        self.skip_ws();
        'value: loop {
            // A value starts here.
            let mut value: Option<Bound<'py, PyAny>> = match self.peek() {
                Some(b'{') => {
                    self.pos += 1;
                    self.deeper();
                    self.skip_ws();
                    if self.peek() == Some(b'}') {
                        self.pos += 1;
                        if self.building { Some(PyDict::new(self.py).into_any()) } else { None }
                    } else {
                        let key = match self.key()? {
                            Ok(k) => k,
                            Err(stop) => return Ok(Err(stop)),
                        };
                        let open = if self.building { Open::Dict(PyDict::new(self.py), key) } else { Open::Skip(true) };
                        self.stack.push(open);
                        continue 'value;
                    }
                }
                Some(b'[') => {
                    self.pos += 1;
                    self.deeper();
                    self.skip_ws();
                    if self.peek() == Some(b']') {
                        self.pos += 1;
                        if self.building { Some(PyList::empty(self.py).into_any()) } else { None }
                    } else {
                        let open = if self.building { Open::List(Vec::new()) } else { Open::Skip(false) };
                        self.stack.push(open);
                        continue 'value;
                    }
                }
                Some(b'"') => match self.string()? {
                    Ok(s) => s.map(Bound::into_any),
                    Err(stop) => return Ok(Err(stop)),
                },
                Some(b't') => match self.literal(b"true") {
                    Ok(()) => self.building.then(|| pyo3::types::PyBool::new(self.py, true).to_owned().into_any()),
                    Err(stop) => return Ok(Err(stop)),
                },
                Some(b'f') => match self.literal(b"false") {
                    Ok(()) => self.building.then(|| pyo3::types::PyBool::new(self.py, false).to_owned().into_any()),
                    Err(stop) => return Ok(Err(stop)),
                },
                Some(b'n') => match self.literal(b"null") {
                    Ok(()) => self.building.then(|| self.py.None().into_bound(self.py)),
                    Err(stop) => return Ok(Err(stop)),
                },
                Some(b'-' | b'0'..=b'9') => match self.number()? {
                    Ok(n) => n,
                    Err(stop) => return Ok(Err(stop)),
                },
                // NaN, Infinity, anything else: Python's answer.
                _ => return Ok(Err(Stop::Defer)),
            };
            // A value is complete: hand it to its container, closing
            // containers for as long as the input does.
            loop {
                let Some(top) = self.stack.last_mut() else {
                    self.skip_ws();
                    if self.pos != self.s.len() {
                        return Ok(Err(Stop::Defer));
                    }
                    return Ok(Ok(value));
                };
                match top {
                    Open::List(items) => {
                        if let Some(v) = value.take() {
                            items.push(v);
                        }
                    }
                    Open::Dict(dict, key) => {
                        if let (Some(k), Some(v)) = (key.take(), value.take()) {
                            dict.set_item(k, v)?;
                        }
                    }
                    Open::Skip(_) => {}
                }
                let is_object = matches!(top, Open::Dict(..) | Open::Skip(true));
                self.skip_ws();
                match self.peek() {
                    Some(b',') => {
                        self.pos += 1;
                        self.skip_ws();
                        if is_object {
                            let key = match self.key()? {
                                Ok(k) => k,
                                Err(stop) => return Ok(Err(stop)),
                            };
                            if let Some(Open::Dict(_, pending)) = self.stack.last_mut() {
                                *pending = key;
                            }
                        }
                        continue 'value;
                    }
                    Some(b']') if !is_object => {
                        self.pos += 1;
                        value = match self.stack.pop() {
                            Some(Open::List(items)) => Some(PyList::new(self.py, items)?.into_any()),
                            _ => None,
                        };
                    }
                    Some(b'}') if is_object => {
                        self.pos += 1;
                        value = match self.stack.pop() {
                            Some(Open::Dict(dict, _)) => Some(dict.into_any()),
                            _ => None,
                        };
                    }
                    _ => return Ok(Err(Stop::Defer)),
                }
                // A container closed past the limit is not built, but the
                // ones outside it are still being built only if building.
                if !self.building {
                    value = None;
                }
            }
        }
    }

    /// `"key"` then `:`, leaving the position at the value.
    fn key(&mut self) -> PyResult<Step<Option<Bound<'py, PyString>>>> {
        if self.peek() != Some(b'"') {
            return Ok(Err(Stop::Defer));
        }
        let key = match self.string()? {
            Ok(k) => k,
            Err(stop) => return Ok(Err(stop)),
        };
        self.skip_ws();
        if self.peek() != Some(b':') {
            return Ok(Err(Stop::Defer));
        }
        self.pos += 1;
        self.skip_ws();
        Ok(Ok(key))
    }

    fn literal(&mut self, word: &[u8]) -> Step<()> {
        if self.s[self.pos..].starts_with(word) {
            self.pos += word.len();
            Ok(())
        } else {
            Err(Stop::Defer)
        }
    }

    fn hex4(&self, at: usize) -> Option<u32> {
        let digits = self.s.get(at..at + 4)?;
        let mut v = 0u32;
        for &d in digits {
            v = v * 16 + (d as char).to_digit(16)?;
        }
        Some(v)
    }

    /// A string literal (position at the opening quote).
    fn string(&mut self) -> PyResult<Step<Option<Bound<'py, PyString>>>> {
        let start = self.pos + 1;
        let mut i = start;
        // Fast path: no escapes.
        while let Some(&b) = self.s.get(i) {
            match b {
                b'"' => {
                    self.pos = i + 1;
                    if !self.building {
                        return Ok(Ok(None));
                    }
                    // SAFETY: the whole body is valid UTF-8 and quotes and
                    // backslashes are ASCII, so this slice is too.
                    let text = unsafe { std::str::from_utf8_unchecked(&self.s[start..i]) };
                    return Ok(Ok(Some(PyString::new(self.py, text))));
                }
                b'\\' => break,
                0x00..=0x1f => return Ok(Err(Stop::Defer)),
                _ => i += 1,
            }
        }
        // With escapes.
        self.scratch.clear();
        // SAFETY: as above.
        self.scratch.push_str(unsafe { std::str::from_utf8_unchecked(&self.s[start..i]) });
        loop {
            let Some(&b) = self.s.get(i) else { return Ok(Err(Stop::Defer)) };
            match b {
                b'"' => {
                    self.pos = i + 1;
                    return Ok(Ok(self.building.then(|| PyString::new(self.py, &self.scratch))));
                }
                b'\\' => {
                    let Some(&e) = self.s.get(i + 1) else { return Ok(Err(Stop::Defer)) };
                    let c = match e {
                        b'"' => '"',
                        b'\\' => '\\',
                        b'/' => '/',
                        b'b' => '\u{8}',
                        b'f' => '\u{c}',
                        b'n' => '\n',
                        b'r' => '\r',
                        b't' => '\t',
                        b'u' => {
                            let Some(hi) = self.hex4(i + 2) else { return Ok(Err(Stop::Defer)) };
                            i += 6;
                            let c = if (0xd800..0xdc00).contains(&hi) {
                                // A pair, or a lone surrogate: Python's answer.
                                let lo = match (self.s.get(i..i + 2), self.hex4(i + 2)) {
                                    (Some(b"\\u"), Some(lo)) if (0xdc00..0xe000).contains(&lo) => lo,
                                    _ => return Ok(Err(Stop::Defer)),
                                };
                                i += 6;
                                0x10000 + ((hi - 0xd800) << 10) + (lo - 0xdc00)
                            } else if (0xdc00..0xe000).contains(&hi) {
                                return Ok(Err(Stop::Defer));
                            } else {
                                hi
                            };
                            match char::from_u32(c) {
                                Some(ch) => self.scratch.push(ch),
                                None => return Ok(Err(Stop::Defer)),
                            }
                            continue;
                        }
                        _ => return Ok(Err(Stop::Defer)),
                    };
                    self.scratch.push(c);
                    i += 2;
                }
                0x00..=0x1f => return Ok(Err(Stop::Defer)),
                _ => {
                    // Copy the run up to the next quote, backslash or control.
                    let run_start = i;
                    while let Some(&b) = self.s.get(i) {
                        if b == b'"' || b == b'\\' || b < 0x20 {
                            break;
                        }
                        i += 1;
                    }
                    // SAFETY: a run between ASCII delimiters of valid UTF-8.
                    self.scratch.push_str(unsafe { std::str::from_utf8_unchecked(&self.s[run_start..i]) });
                }
            }
        }
    }

    /// A number, as CPython's `_match_number_unicode` scans it; anything it
    /// would not accept is deferred (the caller's Python parse fails exactly).
    fn number(&mut self) -> PyResult<Step<Option<Bound<'py, PyAny>>>> {
        let s = self.s;
        let start = self.pos;
        let mut i = start;
        if s.get(i) == Some(&b'-') {
            i += 1;
        }
        let digits_start = i;
        match s.get(i) {
            Some(b'0') => i += 1,
            Some(b'1'..=b'9') => {
                while s.get(i).is_some_and(u8::is_ascii_digit) {
                    i += 1;
                }
            }
            _ => return Ok(Err(Stop::Defer)),
        }
        let int_digits = i - digits_start;
        let mut is_float = false;
        if s.get(i) == Some(&b'.') && s.get(i + 1).is_some_and(u8::is_ascii_digit) {
            is_float = true;
            i += 2;
            while s.get(i).is_some_and(u8::is_ascii_digit) {
                i += 1;
            }
        }
        if matches!(s.get(i), Some(b'e' | b'E')) {
            let mut j = i + 1;
            if matches!(s.get(j), Some(b'+' | b'-')) {
                j += 1;
            }
            let exp_digits = j;
            while s.get(j).is_some_and(u8::is_ascii_digit) {
                j += 1;
            }
            if j > exp_digits {
                is_float = true;
                i = j;
            }
        }
        self.pos = i;
        // SAFETY: ASCII digits, signs, '.', 'e'.
        let text = unsafe { std::str::from_utf8_unchecked(&s[start..i]) };
        if is_float {
            if !self.building {
                return Ok(Ok(None));
            }
            let Ok(x) = text.parse::<f64>() else { return Ok(Err(Stop::Defer)) };
            return Ok(Ok(Some(PyFloat::new(self.py, x).into_any())));
        }
        if int_digits <= 18 {
            if !self.building {
                return Ok(Ok(None));
            }
            let Ok(n) = text.parse::<i64>() else { return Ok(Err(Stop::Defer)) };
            return Ok(Ok(Some(n.into_bound_py_any(self.py)?)));
        }
        if !self.building {
            // Not converted, so the digit limit is unchecked: Python decides.
            return Ok(Err(Stop::Defer));
        }
        let mut digits = Vec::with_capacity(text.len() + 1);
        digits.extend_from_slice(text.as_bytes());
        digits.push(0);
        // SAFETY: a NUL-terminated ASCII decimal literal; a new reference or
        // NULL with an exception set.
        let n = unsafe { ffi::PyLong_FromString(digits.as_ptr().cast(), std::ptr::null_mut(), 10) };
        if n.is_null() {
            // The int digit limit (or another refusal): Python's own message.
            drop(PyErr::take(self.py));
            return Ok(Err(Stop::Defer));
        }
        // SAFETY: a new, non-null reference.
        Ok(Ok(Some(unsafe { Bound::from_owned_ptr(self.py, n) })))
    }
}
