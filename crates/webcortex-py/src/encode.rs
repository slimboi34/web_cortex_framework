//! The response encoder: `_core.encode_response` (which `_bridge._encode`
//! names) and `_core.deliver` (`_bridge._deliver`).
//!
//! The JSON is byte-identical to the 2.9.1 path,
//! `json.dumps(payload, default=_fallback, allow_nan=False).encode("utf-8")`,
//! and redone through `jsonable(payload)` on exactly the errors 2.9.1 redid it
//! on (text containing "Out of range float" or "keys must be"). The walk
//! mirrors CPython's C encoder: the same type tests in the same order (so a
//! `str`/`int`/`float`/`list`/`tuple`/`dict` subclass encodes as its base type
//! does and a dict subclass goes through `.items()`), the same cycle markers,
//! and a recursion level per container and per `default` result.
//!
//! What differs, deliberately:
//! * the depth limit is a fixed [`MAX_DEPTH`] levels (`RecursionError` past
//!   it), where the C encoder's depended on the interpreter and the stack;
//! * the walk keeps its own stack, so a deep payload cannot overflow a pool
//!   thread's (smaller, on some platforms) C stack;
//! * exact `date`/`datetime`/`time`/`Decimal`, and `UUID`, `Enum` members and
//!   dataclass instances that define none of `_fallback`'s hooks, are encoded
//!   without calling `_fallback`, by the rule `_fallback` would have applied.
//!
//! Anything else that is not a JSON builtin goes to `_bridge._fallback`, looked
//! up per call, and every error path (`HTTPError`, an unsendable value, a
//! response the runtime refuses) is the existing Python function.

use std::collections::HashSet;

use pyo3::exceptions::{PyException, PyRecursionError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBytes, PyDict, PyList, PyModule, PyString, PyTuple, PyType};
use pyo3::{ffi, intern};

use crate::pyjson;

/// The deepest nesting the encoder writes: a list nested this many levels
/// deep encodes, one more raises `RecursionError`.
pub(crate) const MAX_DEPTH: usize = 1000;

/// The Python objects the encoder consults, looked up once.
pub(crate) struct Refs {
    pub(crate) bridge: Py<PyModule>,
    pub(crate) response: Py<PyType>,
    pub(crate) http_error: Py<PyType>,
    pub(crate) abandoned: Py<PyAny>,
    fallback: Py<PyAny>,
    enum_type: Py<PyType>,
    module_type: Py<PyType>,
    date: Py<PyType>,
    datetime: Py<PyType>,
    time: Py<PyType>,
    decimal: Py<PyType>,
    uuid: Py<PyType>,
    dataclass_fields: Py<PyAny>,
    /// `type -> tuple of field names`, from `dataclasses.fields(type)`.
    field_names: Py<PyDict>,
}

static REFS: PyOnceLock<Refs> = PyOnceLock::new();

pub(crate) fn refs(py: Python<'_>) -> PyResult<&'static Refs> {
    REFS.get_or_try_init(py, || {
        let bridge = py.import("webcortex._bridge")?;
        let ty = |module: &str, name: &str| -> PyResult<Py<PyType>> {
            Ok(py.import(module)?.getattr(name)?.cast_into::<PyType>()?.unbind())
        };
        Ok::<_, PyErr>(Refs {
            response: bridge.getattr("Response")?.cast_into::<PyType>()?.unbind(),
            http_error: bridge.getattr("HTTPError")?.cast_into::<PyType>()?.unbind(),
            abandoned: bridge.getattr("_ABANDONED")?.unbind(),
            fallback: bridge.getattr("_fallback")?.unbind(),
            enum_type: ty("enum", "Enum")?,
            module_type: ty("types", "ModuleType")?,
            date: ty("datetime", "date")?,
            datetime: ty("datetime", "datetime")?,
            time: ty("datetime", "time")?,
            decimal: ty("decimal", "Decimal")?,
            uuid: ty("uuid", "UUID")?,
            dataclass_fields: py.import("dataclasses")?.getattr("fields")?.unbind(),
            field_names: PyDict::new(py).unbind(),
            bridge: bridge.unbind(),
        })
    })
}

/// A `_bridge` function, looked up now (so a monkeypatched one is used).
pub(crate) fn bridge_fn<'py>(py: Python<'py>, name: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyAny>> {
    refs(py)?.bridge.bind(py).getattr(name)
}

/// Why a pass stopped.
enum Fail {
    Py(PyErr),
    /// NaN, an infinity or a key JSON cannot spell: the errors that send
    /// 2.9.1 to its `jsonable` pass.
    Again,
    /// Second pass only: let Python's own `json.dumps` raise.
    Defer,
}

impl From<PyErr> for Fail {
    fn from(e: PyErr) -> Self {
        Fail::Py(e)
    }
}

enum Frame<'py> {
    /// `marker` is the original object's address: a list or tuple subclass is
    /// written from `list(obj)`, as `PySequence_Fast` makes it.
    List { list: Bound<'py, PyList>, next: usize, marker: usize },
    Tuple { tuple: Bound<'py, PyTuple>, next: usize },
    Dict { dict: Bound<'py, PyAny>, items: Bound<'py, PyList>, next: usize },
    /// A `default` result being written; holds the object it replaced, whose
    /// cycle marker it carries.
    Default { obj: Bound<'py, PyAny> },
}

enum Step<'py> {
    Item(Bound<'py, PyAny>, bool),
    Entry(Bound<'py, PyAny>, Bound<'py, PyAny>, bool),
    Close(u8, usize),
}

impl<'py> Frame<'py> {
    fn advance(&mut self) -> Result<Step<'py>, Fail> {
        Ok(match self {
            Frame::List { list, next, marker } => {
                // The length is read each time, as the C encoder does, so a
                // list that changes while it is written is never over-read.
                if *next < list.len() {
                    let item = list.get_item(*next)?;
                    *next += 1;
                    Step::Item(item, *next == 1)
                } else {
                    Step::Close(b']', *marker)
                }
            }
            Frame::Tuple { tuple, next } => {
                if *next < tuple.len() {
                    let item = tuple.get_item(*next)?;
                    *next += 1;
                    Step::Item(item, *next == 1)
                } else {
                    Step::Close(b']', tuple.as_ptr() as usize)
                }
            }
            Frame::Dict { dict, items, next } => {
                if *next < items.len() {
                    let item = items.get_item(*next)?;
                    *next += 1;
                    let pair = match item.cast::<PyTuple>() {
                        Ok(t) if t.len() == 2 => t,
                        _ => return Err(PyValueError::new_err("items must return 2-tuples").into()),
                    };
                    Step::Entry(pair.get_item(0)?, pair.get_item(1)?, *next == 1)
                } else {
                    Step::Close(b'}', dict.as_ptr() as usize)
                }
            }
            Frame::Default { obj } => Step::Close(0, obj.as_ptr() as usize),
        })
    }
}

struct Encoder<'a, 'py> {
    py: Python<'py>,
    refs: &'a Refs,
    /// `_fallback` on the first pass; `None` on the second (no default).
    default: Option<Bound<'py, PyAny>>,
    shortcuts: bool,
    out: Vec<u8>,
    stack: Vec<Frame<'py>>,
    markers: HashSet<usize>,
}

impl<'a, 'py> Encoder<'a, 'py> {
    fn new(py: Python<'py>, refs: &'a Refs, default: Option<Bound<'py, PyAny>>, shortcuts: bool) -> Self {
        Self { py, refs, default, shortcuts, out: Vec::with_capacity(128), stack: Vec::new(), markers: HashSet::new() }
    }

    fn run(mut self, root: &Bound<'py, PyAny>) -> Result<Vec<u8>, Fail> {
        self.value(root.clone())?;
        loop {
            let step = match self.stack.last_mut() {
                None => break,
                Some(frame) => frame.advance()?,
            };
            match step {
                Step::Item(item, first) => {
                    if !first {
                        self.out.extend_from_slice(b", ");
                    }
                    self.value(item)?;
                }
                Step::Entry(key, value, first) => {
                    let mark = self.out.len();
                    if !first {
                        self.out.extend_from_slice(b", ");
                    }
                    if let Err(e) = self.key(&key) {
                        self.out.truncate(mark);
                        return Err(e);
                    }
                    self.out.extend_from_slice(b": ");
                    self.value(value)?;
                }
                Step::Close(byte, marker) => {
                    if byte != 0 {
                        self.out.push(byte);
                    }
                    self.markers.remove(&marker);
                    self.stack.pop();
                }
            }
        }
        Ok(self.out)
    }

    /// One recursion level more, as `Py_EnterRecursiveCall` in the C encoder.
    fn enter(&self) -> Result<(), Fail> {
        if self.stack.len() >= MAX_DEPTH {
            return Err(PyRecursionError::new_err("maximum recursion depth exceeded while encoding a JSON object").into());
        }
        Ok(())
    }

    fn mark(&mut self, ptr: *mut ffi::PyObject) -> Result<(), Fail> {
        if !self.markers.insert(ptr as usize) {
            return Err(PyValueError::new_err("Circular reference detected").into());
        }
        Ok(())
    }

    fn key(&mut self, key: &Bound<'py, PyAny>) -> Result<(), Fail> {
        let ptr = key.as_ptr();
        // SAFETY: type checks on a live object.
        unsafe {
            if ffi::PyUnicode_Check(ptr) != 0 {
                pyjson::write_str(&mut self.out, key.cast_unchecked::<PyString>());
            } else if ffi::PyFloat_Check(ptr) != 0 {
                let x = ffi::PyFloat_AS_DOUBLE(ptr);
                if !x.is_finite() {
                    return Err(Fail::Again);
                }
                self.out.push(b'"');
                pyjson::write_float(&mut self.out, x)?;
                self.out.push(b'"');
            } else if ptr == ffi::Py_True() {
                self.out.extend_from_slice(b"\"true\"");
            } else if ptr == ffi::Py_False() {
                self.out.extend_from_slice(b"\"false\"");
            } else if ptr == ffi::Py_None() {
                self.out.extend_from_slice(b"\"null\"");
            } else if ffi::PyLong_Check(ptr) != 0 {
                self.out.push(b'"');
                pyjson::write_int(&mut self.out, key)?;
                self.out.push(b'"');
            } else {
                return Err(Fail::Again);
            }
        }
        Ok(())
    }

    /// Write a scalar, or open a container frame; a non-JSON value is
    /// replaced by its `default` result (repeatedly, if that is one too).
    fn value(&mut self, mut obj: Bound<'py, PyAny>) -> Result<(), Fail> {
        loop {
            let ptr = obj.as_ptr();
            // SAFETY: type checks and field reads on a live object.
            unsafe {
                if ptr == ffi::Py_None() {
                    self.out.extend_from_slice(b"null");
                    return Ok(());
                }
                if ptr == ffi::Py_True() {
                    self.out.extend_from_slice(b"true");
                    return Ok(());
                }
                if ptr == ffi::Py_False() {
                    self.out.extend_from_slice(b"false");
                    return Ok(());
                }
                if ffi::PyUnicode_Check(ptr) != 0 {
                    pyjson::write_str(&mut self.out, obj.cast_unchecked::<PyString>());
                    return Ok(());
                }
                if ffi::PyLong_Check(ptr) != 0 {
                    return Ok(pyjson::write_int(&mut self.out, &obj)?);
                }
                if ffi::PyFloat_Check(ptr) != 0 {
                    let x = ffi::PyFloat_AS_DOUBLE(ptr);
                    if !x.is_finite() {
                        return Err(Fail::Again);
                    }
                    return Ok(pyjson::write_float(&mut self.out, x)?);
                }
                if ffi::PyList_CheckExact(ptr) != 0 || (ffi::PyTuple_CheckExact(ptr) == 0 && (ffi::PyList_Check(ptr) != 0 || ffi::PyTuple_Check(ptr) != 0)) {
                    self.enter()?;
                    // `PySequence_Fast`: an exact list as it is, a list or
                    // tuple subclass through its own `__iter__`.
                    let list = if ffi::PyList_CheckExact(ptr) != 0 {
                        obj.cast_into_unchecked::<PyList>()
                    } else {
                        Bound::from_owned_ptr_or_err(self.py, ffi::PySequence_List(ptr))?.cast_into_unchecked::<PyList>()
                    };
                    if list.len() == 0 {
                        self.out.extend_from_slice(b"[]");
                        return Ok(());
                    }
                    self.mark(ptr)?;
                    self.out.push(b'[');
                    self.stack.push(Frame::List { list, next: 0, marker: ptr as usize });
                    return Ok(());
                }
                if ffi::PyTuple_CheckExact(ptr) != 0 {
                    self.enter()?;
                    let tuple = obj.cast_into_unchecked::<PyTuple>();
                    if tuple.len() == 0 {
                        self.out.extend_from_slice(b"[]");
                        return Ok(());
                    }
                    self.mark(ptr)?;
                    self.out.push(b'[');
                    self.stack.push(Frame::Tuple { tuple, next: 0 });
                    return Ok(());
                }
                if ffi::PyDict_Check(ptr) != 0 {
                    self.enter()?;
                    // The dict's own size, not `len()`, as the C encoder reads it.
                    if ffi::PyDict_Size(ptr) == 0 {
                        self.out.extend_from_slice(b"{}");
                        return Ok(());
                    }
                    self.mark(ptr)?;
                    self.out.push(b'{');
                    // A snapshot of the items, as `PyMapping_Items` takes: an
                    // exact dict's own, a subclass's `.items()`.
                    let items = if ffi::PyDict_CheckExact(ptr) != 0 {
                        obj.cast_unchecked::<PyDict>().items()
                    } else {
                        let listed = obj.call_method0(intern!(self.py, "items"))?;
                        Bound::from_owned_ptr_or_err(self.py, ffi::PySequence_List(listed.as_ptr()))?.cast_into::<PyList>().map_err(PyErr::from)?
                    };
                    self.stack.push(Frame::Dict { dict: obj, items, next: 0 });
                    return Ok(());
                }
            }
            // Not JSON: the cycle check, the default, then a recursion level.
            self.mark(ptr)?;
            let replacement = self.default_of(&obj)?;
            self.enter()?;
            self.stack.push(Frame::Default { obj });
            obj = replacement;
        }
    }

    fn default_of(&self, obj: &Bound<'py, PyAny>) -> Result<Bound<'py, PyAny>, Fail> {
        let Some(default) = &self.default else { return Err(Fail::Defer) };
        if self.shortcuts
            && let Some(value) = self.shortcut(obj)?
        {
            return Ok(value);
        }
        Ok(default.call1((obj,))?)
    }

    /// `_fallback(obj)` without calling it, for the types where its answer is
    /// certain; `None` means "ask `_fallback`".
    fn shortcut(&self, obj: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
        let py = self.py;
        let r = self.refs;
        let ty = obj.get_type();
        // C types: no hook can be added to them, so the ISO 8601 and string
        // rules are the ones `_fallback` reaches.
        if ty.is(r.date.bind(py)) || ty.is(r.datetime.bind(py)) || ty.is(r.time.bind(py)) {
            return Ok(Some(obj.call_method0(intern!(py, "isoformat"))?));
        }
        if ty.is(r.decimal.bind(py)) {
            return Ok(Some(obj.str()?.into_any()));
        }
        let is_uuid = ty.is(r.uuid.bind(py));
        let is_enum = !is_uuid && obj.is_instance(r.enum_type.bind(py))?;
        let is_dataclass = !is_uuid && !is_enum && ty.hasattr(intern!(py, "__dataclass_fields__"))?;
        if !(is_uuid || is_enum || is_dataclass) {
            return Ok(None);
        }
        // `_fallback`'s first rules: its own hook; a class, a routine (a type
        // with `__get__` may be a method descriptor) or a module.
        if ty.hasattr(intern!(py, "__get__"))?
            || obj.is_instance_of::<PyType>()
            || obj.is_instance(r.module_type.bind(py))?
        {
            return Ok(None);
        }
        if let Some(hook) = obj.getattr_opt(intern!(py, "__webcortex_json__"))?
            && hook.is_callable()
        {
            return Ok(None);
        }
        if is_enum {
            return Ok(Some(obj.getattr(intern!(py, "value"))?));
        }
        for name in [intern!(py, "model_dump"), intern!(py, "dict"), intern!(py, "_asdict"), intern!(py, "tolist")] {
            if let Some(method) = obj.getattr_opt(name)?
                && method.is_callable()
            {
                return Ok(None);
            }
        }
        if is_uuid {
            return Ok(Some(obj.str()?.into_any()));
        }
        // A dataclass: its fields, by `dataclasses.fields` (which leaves out
        // `ClassVar` and `InitVar` pseudo-fields), cached per class.
        let cache = r.field_names.bind(py);
        let names = match cache.get_item(&ty)? {
            Some(names) => names.cast_into::<PyTuple>()?,
            None => {
                let fields = r.dataclass_fields.bind(py).call1((&ty,))?;
                let names: Vec<Bound<'py, PyAny>> =
                    fields.try_iter()?.map(|f| f?.getattr(intern!(py, "name"))).collect::<PyResult<_>>()?;
                let names = PyTuple::new(py, names)?;
                if cache.len() >= 4096 {
                    cache.clear();
                }
                cache.set_item(&ty, &names)?;
                names
            }
        };
        let out = PyDict::new(py);
        for name in names.iter() {
            out.set_item(&name, obj.getattr(name.cast::<PyString>()?)?)?;
        }
        Ok(Some(out.into_any()))
    }
}

fn redo_on(py: Python<'_>, err: &PyErr) -> bool {
    if !(err.is_instance_of::<PyValueError>(py) || err.is_instance_of::<PyTypeError>(py)) {
        return false;
    }
    match err.value(py).str() {
        Ok(text) => text.to_str().is_ok_and(|t| t.contains("Out of range float") || t.contains("keys must be")),
        Err(_) => false,
    }
}

/// The 2.9.1 `_dumps`: the strict encoder with `_fallback`, redone through
/// `jsonable` on a NaN, an infinity or an unspellable key.
pub(crate) fn dumps(py: Python<'_>, payload: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    let r = refs(py)?;
    let fallback = bridge_fn(py, intern!(py, "_fallback"))?;
    let shortcuts = fallback.is(r.fallback.bind(py));
    match Encoder::new(py, r, Some(fallback), shortcuts).run(payload) {
        Ok(out) => return Ok(out),
        Err(Fail::Py(e)) if !redo_on(py, &e) => return Err(e),
        Err(_) => {}
    }
    let plain = bridge_fn(py, intern!(py, "jsonable"))?.call1((payload,))?;
    match Encoder::new(py, r, None, false).run(&plain) {
        Ok(out) => Ok(out),
        Err(Fail::Py(e)) => Err(e),
        // Something `jsonable` left that JSON cannot spell: Python's encoder
        // raises what 2.9.1 raised.
        Err(Fail::Again | Fail::Defer) => {
            let kwargs = PyDict::new(py);
            kwargs.set_item("allow_nan", false)?;
            let text = py.import("json")?.getattr("dumps")?.call((plain,), Some(&kwargs))?;
            Ok(text.cast_into::<PyString>()?.to_str()?.as_bytes().to_vec())
        }
    }
}

/// An encoded response body: written here, or an object handed back as is.
pub(crate) enum Body<'py> {
    Owned(Vec<u8>),
    Object(Bound<'py, PyAny>),
}

/// `_encode`'s `(status, body, content_type, headers)`.
pub(crate) struct Encoded<'py> {
    pub(crate) status: u16,
    pub(crate) body: Body<'py>,
    pub(crate) content_type: Bound<'py, PyAny>,
    pub(crate) headers: Option<Bound<'py, PyList>>,
}

impl<'py> Encoded<'py> {
    pub(crate) fn into_tuple(self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        let body = match self.body {
            Body::Owned(bytes) => PyBytes::new(py, &bytes).into_any(),
            Body::Object(obj) => obj,
        };
        let headers = match self.headers {
            Some(h) => h,
            None => PyList::empty(py),
        };
        PyTuple::new(py, [self.status.into_pyobject(py)?.into_any(), body, self.content_type, headers.into_any()])
    }
}

/// Python's `str.strip()` set, restricted to ASCII.
fn py_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c | 0x1c..=0x1f)
}

/// `_is_json_type(content_type)`.
fn is_json_type(py: Python<'_>, content_type: &Bound<'_, PyAny>) -> PyResult<bool> {
    if let Ok(text) = content_type.cast_exact::<PyString>()
        && let Ok(text) = text.to_str()
        && text.is_ascii()
    {
        let media = text.split(';').next().unwrap_or("").as_bytes();
        let start = media.iter().position(|b| !py_space(*b)).unwrap_or(media.len());
        let end = media.iter().rposition(|b| !py_space(*b)).map_or(start, |i| i + 1);
        let media = media[start..end].to_ascii_lowercase();
        return Ok(media == b"application/json" || media.ends_with(b"+json"));
    }
    bridge_fn(py, intern!(py, "_is_json_type"))?.call1((content_type,))?.is_truthy()
}

/// `_check_header_value("content-type", v)` passes (no control character).
fn plain_header_value(value: &Bound<'_, PyAny>) -> bool {
    value
        .cast_exact::<PyString>()
        .ok()
        .and_then(|s| s.to_str().ok())
        .is_some_and(|s| !s.chars().any(|c| ((c as u32) < 32 && c != '\t') || c as u32 == 127))
}

/// `_encode(value)`.
pub(crate) fn encode<'py>(py: Python<'py>, value: &Bound<'py, PyAny>) -> PyResult<Encoded<'py>> {
    let r = refs(py)?;
    if !value.is_instance(r.response.bind(py))? {
        let content_type = intern!(py, "application/json").clone().into_any();
        return finish(py, value.clone(), content_type, 200, None);
    }
    let payload = value.getattr(intern!(py, "body"))?;
    let mut content_type = value.getattr(intern!(py, "content_type"))?;
    let status = value.getattr(intern!(py, "status"))?;
    let raw_headers = value.getattr(intern!(py, "headers"))?;
    let mut headers = None;
    if raw_headers.is_truthy()? {
        headers = Some(bridge_fn(py, intern!(py, "_header_pairs"))?.call1((raw_headers,))?.cast_into::<PyList>()?);
    }
    let status = check_status(py, &status)?;
    if let Some(pairs) = &headers {
        // A content type passed as a header *is* the content type.
        let mut kept = Vec::with_capacity(pairs.len());
        let mut replaced = false;
        for pair in pairs.iter() {
            let tuple = pair.cast::<PyTuple>()?;
            let name = tuple.get_item(0)?;
            // Names passed the RFC 9110 token check: ASCII, so this is `.lower()`.
            if name.cast::<PyString>()?.to_str()?.eq_ignore_ascii_case("content-type") {
                content_type = tuple.get_item(1)?;
                replaced = true;
            } else {
                kept.push(pair);
            }
        }
        if replaced {
            headers = Some(PyList::new(py, kept)?);
        }
    }
    if !plain_header_value(&content_type) {
        if !content_type.is_instance_of::<PyString>() {
            // The 2.9.1 function raises the TypeError that names the type.
            let slow = bridge_fn(py, intern!(py, "_encode_py"))?.call1((value,))?;
            return from_tuple(py, &slow);
        }
        bridge_fn(py, intern!(py, "_check_header_value"))?.call1((intern!(py, "content-type"), &content_type))?;
    }
    finish(py, payload, content_type, status, headers)
}

fn from_tuple<'py>(_py: Python<'py>, t: &Bound<'py, PyAny>) -> PyResult<Encoded<'py>> {
    let t = t.cast::<PyTuple>()?;
    Ok(Encoded {
        status: t.get_item(0)?.extract()?,
        body: Body::Object(t.get_item(1)?),
        content_type: t.get_item(2)?,
        headers: Some(t.get_item(3)?.cast_into::<PyList>()?),
    })
}

fn check_status(py: Python<'_>, status: &Bound<'_, PyAny>) -> PyResult<u16> {
    // SAFETY: a type check on a live object.
    if unsafe { ffi::PyLong_CheckExact(status.as_ptr()) } != 0
        && let Ok(code) = status.extract::<u16>()
        && (100..=599).contains(&code)
    {
        return Ok(code);
    }
    // `bool`, `HTTPStatus`, out of range …: the 2.9.1 check raises or converts.
    bridge_fn(py, intern!(py, "_check_status"))?.call1((status,))?.extract()
}

fn finish<'py>(
    py: Python<'py>,
    payload: Bound<'py, PyAny>,
    content_type: Bound<'py, PyAny>,
    status: u16,
    headers: Option<Bound<'py, PyList>>,
) -> PyResult<Encoded<'py>> {
    let body = if payload.is_none() {
        let status = if status != 200 { status } else { 204 };
        return Ok(Encoded { status, body: Body::Owned(Vec::new()), content_type, headers });
    } else if payload.is_exact_instance_of::<PyBytes>() {
        Body::Object(payload)
    } else if payload.is_instance_of::<PyBytes>()
        || payload.is_instance_of::<pyo3::types::PyByteArray>()
        || payload.is_instance_of::<pyo3::types::PyMemoryView>()
    {
        Body::Object(py.get_type::<PyBytes>().call1((payload,))?)
    } else if payload.is_instance_of::<PyString>() && !is_json_type(py, &content_type)? {
        // Text for a non-JSON type (HTML, XML, CSV …) is sent as written.
        if let Ok(text) = payload.cast_exact::<PyString>() {
            // SAFETY: `text` is a live str; the result is a new reference or NULL.
            Body::Object(unsafe { Bound::from_owned_ptr_or_err(py, ffi::PyUnicode_AsUTF8String(text.as_ptr()))? })
        } else {
            Body::Object(payload.call_method1(intern!(py, "encode"), (intern!(py, "utf-8"),))?)
        }
    } else {
        Body::Owned(dumps(py, &payload)?)
    };
    Ok(Encoded { status, body, content_type, headers })
}

/// `_encode(value) -> (status, body, content_type, headers)`.
#[pyfunction]
pub(crate) fn encode_response<'py>(py: Python<'py>, value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyTuple>> {
    encode(py, value)?.into_tuple(py)
}

/// `_ABANDONED.set(check)`: the token to reset with.
pub(crate) fn abandoned_set<'py>(py: Python<'py>, check: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let var = refs(py)?.abandoned.bind(py);
    // SAFETY: `var` is a ContextVar; Set returns a new token reference or NULL.
    unsafe { Bound::from_owned_ptr_or_err(py, ffi::PyContextVar_Set(var.as_ptr(), check.as_ptr())) }
}

/// `_ABANDONED.reset(token)`.
pub(crate) fn abandoned_reset(py: Python<'_>, token: &Bound<'_, PyAny>) -> PyResult<()> {
    let var = refs(py)?.abandoned.bind(py);
    // SAFETY: the token came from this var, in this context.
    if unsafe { ffi::PyContextVar_Reset(var.as_ptr(), token.as_ptr()) } != 0 {
        return Err(PyErr::fetch(py));
    }
    Ok(())
}

/// Run `f` with `_ABANDONED` set to `check`, resetting it after.
pub(crate) fn with_abandoned<T>(py: Python<'_>, check: &Bound<'_, PyAny>, f: impl FnOnce() -> PyResult<T>) -> PyResult<T> {
    let var = refs(py)?.abandoned.bind(py);
    // SAFETY: `var` is a ContextVar; Set returns a new token reference or NULL.
    let token = unsafe { Bound::from_owned_ptr_or_err(py, ffi::PyContextVar_Set(var.as_ptr(), check.as_ptr()))? };
    let out = f();
    // SAFETY: the token came from this var, in this context.
    if unsafe { ffi::PyContextVar_Reset(var.as_ptr(), token.as_ptr()) } != 0 {
        return Err(PyErr::fetch(py));
    }
    out
}

/// `getattr(completer, "abandoned", None)`.
pub(crate) fn abandoned_check<'py>(completer: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let py = completer.py();
    Ok(completer.getattr_opt(intern!(py, "abandoned"))?.unwrap_or_else(|| py.None().into_bound(py)))
}

/// Send `encoded` through `completer`: straight into the runtime for its own
/// completer, else `completer.complete(...)`. A refusal fails the request
/// with the reason (`_refused`), as 2.9.1 did.
pub(crate) fn complete(py: Python<'_>, encoded: Encoded<'_>, completer: &Bound<'_, PyAny>) -> PyResult<()> {
    let sent = match completer.cast::<crate::Completer>() {
        Ok(native) => match native_parts(&encoded) {
            Some((body, content_type, headers)) => native.get().send_response(encoded.status, body, content_type, headers),
            None => completer.call_method1(intern!(py, "complete"), encoded.into_tuple(py)?).map(drop),
        },
        Err(_) => completer.call_method1(intern!(py, "complete"), encoded.into_tuple(py)?).map(drop),
    };
    match sent {
        Ok(()) => Ok(()),
        Err(e) if e.is_instance_of::<PyException>(py) => {
            bridge_fn(py, intern!(py, "_refused"))?.call1((e.value(py), completer))?;
            Ok(())
        }
        Err(e) => Err(e),
    }
}

/// The parts as the runtime's own completer takes them, when every one is a
/// plain `bytes`/`str` (anything else goes through its Python method, which
/// converts or refuses exactly as before).
/// `(body, content_type, headers)` as the runtime's completer takes them.
type NativeParts = (bytes::Bytes, String, Vec<(String, String)>);

fn native_parts(encoded: &Encoded<'_>) -> Option<NativeParts> {
    let body = match &encoded.body {
        Body::Owned(bytes) => bytes::Bytes::copy_from_slice(bytes),
        Body::Object(obj) => bytes::Bytes::copy_from_slice(obj.cast_exact::<PyBytes>().ok()?.as_bytes()),
    };
    let content_type = encoded.content_type.cast_exact::<PyString>().ok()?.to_str().ok()?.to_owned();
    let mut headers = Vec::new();
    if let Some(list) = &encoded.headers {
        for pair in list.iter() {
            let t = pair.cast_exact::<PyTuple>().ok()?;
            if t.len() != 2 {
                return None;
            }
            let name = t.get_item(0).ok()?;
            let value = t.get_item(1).ok()?;
            headers.push((
                name.cast_exact::<PyString>().ok()?.to_str().ok()?.to_owned(),
                value.cast_exact::<PyString>().ok()?.to_str().ok()?.to_owned(),
            ));
        }
    }
    Some((body, content_type, headers))
}

/// What `_deliver` does with an exception from encoding: an `HTTPError` (a
/// generator past the caps, or one whose caller left) becomes its error
/// response; any other `Exception` fails the request (`_unsendable`); a
/// `BaseException` propagates.
pub(crate) fn deliver_failure(py: Python<'_>, err: PyErr, completer: &Bound<'_, PyAny>) -> PyResult<()> {
    let r = refs(py)?;
    if err.is_instance(py, r.http_error.bind(py)) {
        bridge_fn(py, intern!(py, "_deliver_exception"))?.call1((err.value(py), completer))?;
        return Ok(());
    }
    if err.is_instance_of::<PyException>(py) {
        bridge_fn(py, intern!(py, "_unsendable"))?.call1((err.value(py), completer))?;
        return Ok(());
    }
    Err(err)
}

/// `_deliver(value, completer)`: encode under the completer's caller check,
/// then complete.
#[pyfunction]
pub(crate) fn deliver(py: Python<'_>, value: &Bound<'_, PyAny>, completer: &Bound<'_, PyAny>) -> PyResult<()> {
    let check = abandoned_check(completer)?;
    match with_abandoned(py, &check, || encode(py, value)) {
        Ok(encoded) => complete(py, encoded, completer),
        Err(err) => deliver_failure(py, err, completer),
    }
}
