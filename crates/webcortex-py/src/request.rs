//! `webcortex.Request`, native since 2.10.0 (`_core.Request`).
//!
//! Two modes:
//!
//! * **Native**: built by the runtime from the request it received. `params`,
//!   `query`, `headers`, `user`, `scopes` and `body` are made into Python
//!   objects on first access and kept, so a handler sees the same object each
//!   time and its changes stay, as with the dict-backed 2.9.1 class. A typed
//!   handler that never asks for them costs no dicts at all.
//! * **Raw**: `Request(raw_dict)` behaves exactly as the 2.9.1 Python class:
//!   every property reads `raw[...]` (a missing key is a `KeyError`), `user`
//!   defaults to an anonymous caller, `query_list` falls back to `query` when
//!   `query_all` is absent, and the body may be `str`.
//!
//! `json()` parses with `jsonparse` and defers anything unusual to the 2.9.1
//! Python parse (`_bridge._parse_json_body`); the result is cached, including
//! `None` for an empty body.

use std::collections::BTreeMap;

use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBytes, PyDict, PyList, PyString, PyTuple};
use pyo3::{ffi, intern};

use crate::encode::bridge_fn;
use crate::jsonparse::{self, Outcome};

/// What a native `Request` keeps of the runtime's request.
pub(crate) struct Parts {
    pub(crate) method: String,
    pub(crate) path: String,
    pub(crate) path_params: BTreeMap<String, String>,
    pub(crate) query: BTreeMap<String, String>,
    /// Every query pair in order, repeats included.
    pub(crate) query_pairs: Vec<(String, String)>,
    pub(crate) headers: BTreeMap<String, String>,
    pub(crate) body: bytes::Bytes,
    pub(crate) user_id: String,
    pub(crate) authenticated: bool,
    pub(crate) scopes: Vec<String>,
}

impl Parts {
    pub(crate) fn from_request(req: webcortex_core::WebCortexRequest) -> Self {
        let query_pairs = req.query_pairs().into_iter().map(|(k, v)| (k.to_owned(), v.to_owned())).collect();
        Parts {
            authenticated: !req.principal.is_anonymous(),
            user_id: req.principal.id,
            scopes: req.principal.scopes,
            method: req.method,
            path: req.path,
            path_params: req.path_params,
            query: req.query,
            query_pairs,
            headers: req.headers,
            body: req.body,
        }
    }
}

struct Native {
    parts: Parts,
    method: PyOnceLock<Py<PyString>>,
    path: PyOnceLock<Py<PyString>>,
    params: PyOnceLock<Py<PyDict>>,
    query: PyOnceLock<Py<PyDict>>,
    headers: PyOnceLock<Py<PyDict>>,
    body: PyOnceLock<Py<PyBytes>>,
    user: PyOnceLock<Py<PyDict>>,
    scopes: PyOnceLock<Py<PyList>>,
    raw: PyOnceLock<Py<PyDict>>,
}

fn map_dict<'py>(py: Python<'py>, map: &BTreeMap<String, String>) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    for (k, v) in map {
        d.set_item(k, v)?;
    }
    Ok(d)
}

impl Native {
    fn method<'py>(&self, py: Python<'py>) -> Bound<'py, PyAny> {
        self.method.get_or_init(py, || PyString::new(py, &self.parts.method).unbind()).bind(py).clone().into_any()
    }
    fn path<'py>(&self, py: Python<'py>) -> Bound<'py, PyAny> {
        self.path.get_or_init(py, || PyString::new(py, &self.parts.path).unbind()).bind(py).clone().into_any()
    }
    fn params<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        Ok(self.params.get_or_try_init(py, || map_dict(py, &self.parts.path_params).map(Bound::unbind))?.bind(py).clone())
    }
    fn query<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        Ok(self.query.get_or_try_init(py, || map_dict(py, &self.parts.query).map(Bound::unbind))?.bind(py).clone())
    }
    fn headers<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        Ok(self.headers.get_or_try_init(py, || map_dict(py, &self.parts.headers).map(Bound::unbind))?.bind(py).clone())
    }
    fn body<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        self.body.get_or_init(py, || PyBytes::new(py, &self.parts.body).unbind()).bind(py).clone()
    }
    fn scopes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        Ok(self.scopes.get_or_try_init(py, || PyList::new(py, &self.parts.scopes).map(Bound::unbind))?.bind(py).clone())
    }
    fn user<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        Ok(self
            .user
            .get_or_try_init(py, || -> PyResult<_> {
                let user = PyDict::new(py);
                user.set_item("id", &self.parts.user_id)?;
                user.set_item("authenticated", self.parts.authenticated)?;
                user.set_item("scopes", PyList::new(py, &self.parts.scopes)?)?;
                Ok(user.unbind())
            })?
            .bind(py)
            .clone())
    }
    fn query_all<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let pairs: Vec<Bound<'py, PyTuple>> = self
            .parts
            .query_pairs
            .iter()
            .map(|(k, v)| PyTuple::new(py, [k, v]))
            .collect::<PyResult<_>>()?;
        PyList::new(py, pairs)
    }
    /// The 2.9.1 raw dict, from the same objects the properties return.
    fn raw<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        Ok(self
            .raw
            .get_or_try_init(py, || -> PyResult<_> {
                let d = PyDict::new(py);
                d.set_item("method", self.method(py))?;
                d.set_item("path", self.path(py))?;
                d.set_item("path_params", self.params(py)?)?;
                d.set_item("query", self.query(py)?)?;
                d.set_item("query_all", self.query_all(py)?)?;
                d.set_item("headers", self.headers(py)?)?;
                d.set_item("body", self.body(py))?;
                d.set_item("user", self.user(py)?)?;
                d.set_item("scopes", self.scopes(py)?)?;
                Ok(d.unbind())
            })?
            .bind(py)
            .clone())
    }
}

enum Source {
    Native(Box<Native>),
    /// The raw dict: set by `__new__` from its first argument and again by
    /// `__init__`, so a subclass's own `__init__` that calls
    /// `super().__init__(raw)` works as it did with the Python class.
    Raw(std::sync::RwLock<Py<PyAny>>),
}

/// The raw dict, as a new reference (the lock is held only to copy it).
fn raw_of<'py>(py: Python<'py>, lock: &std::sync::RwLock<Py<PyAny>>) -> Bound<'py, PyAny> {
    lock.read().unwrap_or_else(|p| p.into_inner()).bind(py).clone()
}

/// What a handler receives.
///
/// Intentionally small. Anything that can be declared instead of computed
/// belongs in the manifest, where Rust can act on it without waking Python.
#[pyclass(frozen, subclass, name = "Request", module = "webcortex")]
pub(crate) struct Request {
    source: Source,
    json: PyOnceLock<Py<PyAny>>,
}

impl Request {
    pub(crate) fn native(parts: Parts) -> Self {
        Request {
            source: Source::Native(Box::new(Native {
                parts,
                method: PyOnceLock::new(),
                path: PyOnceLock::new(),
                params: PyOnceLock::new(),
                query: PyOnceLock::new(),
                headers: PyOnceLock::new(),
                body: PyOnceLock::new(),
                user: PyOnceLock::new(),
                scopes: PyOnceLock::new(),
                raw: PyOnceLock::new(),
            })),
            json: PyOnceLock::new(),
        }
    }

    /// The runtime's own parts, for a native request.
    pub(crate) fn parts(&self) -> Option<&Parts> {
        match &self.source {
            Source::Native(n) => Some(&n.parts),
            Source::Raw(_) => None,
        }
    }

    /// The path-params dict, when a native request has already made it (a
    /// handler may have changed it since).
    pub(crate) fn params_made<'py>(&self, py: Python<'py>) -> Option<&Bound<'py, PyDict>> {
        match &self.source {
            Source::Native(n) => n.params.get(py).map(|d| d.bind(py)),
            Source::Raw(_) => None,
        }
    }

    /// The query dict, when a native request has already made it.
    pub(crate) fn query_made<'py>(&self, py: Python<'py>) -> Option<&Bound<'py, PyDict>> {
        match &self.source {
            Source::Native(n) => n.query.get(py).map(|d| d.bind(py)),
            Source::Raw(_) => None,
        }
    }

    fn raw_item<'py>(&self, py: Python<'py>, key: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Raw(raw) => raw_of(py, raw).get_item(key),
            Source::Native(_) => unreachable!("raw_item on a native request"),
        }
    }

    /// `Request.json()`.
    pub(crate) fn parsed_json<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let value = self.json.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
            match &self.source {
                Source::Native(n) => parse_body(py, &n.parts.body, || Ok(n.body(py).into_any())),
                Source::Raw(raw) => {
                    let body = raw_of(py, raw).get_item(intern!(py, "body"))?;
                    match body.cast_exact::<PyBytes>() {
                        Ok(bytes) => parse_body(py, bytes.as_bytes(), || Ok(body.clone())),
                        // `str`, `bytearray` …: the 2.9.1 parse.
                        Err(_) => Ok(bridge_fn(py, intern!(py, "_parse_json_body"))?.call1((&body,))?.unbind()),
                    }
                }
            }
        })?;
        Ok(value.bind(py).clone())
    }
}

pub(crate) fn parse_body<'py>(
    py: Python<'py>,
    bytes: &[u8],
    body: impl FnOnce() -> PyResult<Bound<'py, PyAny>>,
) -> PyResult<Py<PyAny>> {
    if bytes.is_empty() {
        return Ok(py.None());
    }
    match jsonparse::parse(py, bytes)? {
        Outcome::Value(v) => Ok(v.unbind()),
        Outcome::Defer => Ok(bridge_fn(py, intern!(py, "_parse_json_body"))?.call1((body()?,))?.unbind()),
        Outcome::TooDeep => {
            let bridge = crate::encode::refs(py)?.bridge.bind(py);
            let depth = bridge.getattr(intern!(py, "MAX_JSON_DEPTH"))?;
            let message = format!("request body is not valid JSON: it is nested more than {depth} levels deep");
            Err(PyErr::from_value(bridge.getattr(intern!(py, "InvalidJSON"))?.call1((message,))?))
        }
    }
}

/// `format(value, "")`, which is what an f-string does with a value.
fn format_value(value: &Bound<'_, PyAny>) -> PyResult<String> {
    let py = value.py();
    // SAFETY: both arguments are live objects; a new reference or NULL.
    let text = unsafe {
        Bound::from_owned_ptr_or_err(py, ffi::PyObject_Format(value.as_ptr(), intern!(py, "").as_ptr()))?
    };
    Ok(text.cast_into::<PyString>()?.to_string_lossy().into_owned())
}

#[pymethods]
impl Request {
    /// `Request(raw)`. Extra arguments are a subclass's to use in its own
    /// `__init__`.
    #[new]
    #[pyo3(signature = (*args, **_kwargs))]
    fn new(py: Python<'_>, args: &Bound<'_, PyTuple>, _kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Self> {
        let raw = if args.is_empty() { py.None() } else { args.get_item(0)?.unbind() };
        Ok(Request { source: Source::Raw(std::sync::RwLock::new(raw)), json: PyOnceLock::new() })
    }

    #[pyo3(signature = (raw, *_args, **_kwargs))]
    fn __init__(&self, raw: Py<PyAny>, _args: &Bound<'_, PyTuple>, _kwargs: Option<&Bound<'_, PyDict>>) {
        if let Source::Raw(lock) = &self.source {
            *lock.write().unwrap_or_else(|p| p.into_inner()) = raw;
        }
    }

    #[getter]
    fn method<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.method(py)),
            Source::Raw(_) => self.raw_item(py, intern!(py, "method")),
        }
    }

    #[getter]
    fn path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.path(py)),
            Source::Raw(_) => self.raw_item(py, intern!(py, "path")),
        }
    }

    #[getter]
    fn params<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.params(py)?.into_any()),
            Source::Raw(_) => self.raw_item(py, intern!(py, "path_params")),
        }
    }

    /// One value per key; a key given twice keeps its last value.
    #[getter]
    fn query<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.query(py)?.into_any()),
            Source::Raw(_) => self.raw_item(py, intern!(py, "query")),
        }
    }

    /// Every value given for a query key, in order: ``?tag=a&tag=b`` is
    /// ``["a", "b"]``. Empty when the key is absent.
    fn query_list<'py>(&self, py: Python<'py>, name: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => match name.cast_exact::<PyString>() {
                Ok(key) => {
                    let key = key.to_str()?;
                    let values: Vec<&str> =
                        n.parts.query_pairs.iter().filter(|(k, _)| k == key).map(|(_, v)| v.as_str()).collect();
                    Ok(PyList::new(py, values)?.into_any())
                }
                Err(_) => bridge_fn(py, intern!(py, "_query_list"))?.call1((n.raw(py)?, name)),
            },
            Source::Raw(raw) => bridge_fn(py, intern!(py, "_query_list"))?.call1((raw_of(py, raw), name)),
        }
    }

    #[getter]
    fn headers<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.headers(py)?.into_any()),
            Source::Raw(_) => self.raw_item(py, intern!(py, "headers")),
        }
    }

    #[getter]
    fn body<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.body(py).into_any()),
            Source::Raw(_) => self.raw_item(py, intern!(py, "body")),
        }
    }

    #[getter]
    fn scopes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.scopes(py)?.into_any()),
            Source::Raw(_) => self.raw_item(py, intern!(py, "scopes")),
        }
    }

    /// The authenticated caller: ``{id, authenticated, scopes}``.
    #[getter]
    fn user<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.user(py)?.into_any()),
            Source::Raw(raw) => {
                let default = PyDict::new(py);
                default.set_item("id", "anonymous")?;
                default.set_item("authenticated", false)?;
                default.set_item("scopes", PyList::empty(py))?;
                raw_of(py, raw).call_method1(intern!(py, "get"), (intern!(py, "user"), default))
            }
        }
    }

    /// The 2.9.1 raw request dict (built on first use for a native request).
    #[getter]
    fn _raw<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.source {
            Source::Native(n) => Ok(n.raw(py)?.into_any()),
            Source::Raw(raw) => Ok(raw_of(py, raw)),
        }
    }

    /// Parsed JSON body, cached. ``None`` for an empty body.
    ///
    /// A body that is not JSON raises :class:`InvalidJSON`, which is both an
    /// ``HTTPError(400)`` (so an unhandled one answers the caller with a 400
    /// rather than a 500: the client sent it) and a ``ValueError`` (so code
    /// that catches ``json.JSONDecodeError``'s base class keeps working).
    fn json<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.parsed_json(py)
    }

    /// Look a value up across path params, query string, then JSON body.
    ///
    /// Mirrors the Rust-side resolution order so a handler and a declarative
    /// route read their inputs the same way.
    #[pyo3(signature = (name, default = None))]
    fn get<'py>(slf: &Bound<'py, Self>, name: &Bound<'py, PyAny>, default: Option<Bound<'py, PyAny>>) -> PyResult<Bound<'py, PyAny>> {
        let py = slf.py();
        let default = default.unwrap_or_else(|| py.None().into_bound(py));
        let this = slf.get();
        // The runtime's own request, not subclassed, looked up by a plain
        // str: straight from its parts unless a dict was already made.
        if slf.is_exact_instance_of::<Request>()
            && let Some(parts) = this.parts()
            && let Ok(key) = name.cast_exact::<PyString>()
        {
            let key_str = key.to_str()?;
            match this.params_made(py) {
                Some(d) => {
                    if let Some(v) = d.get_item(key)? {
                        return Ok(v);
                    }
                }
                None => {
                    if let Some(v) = parts.path_params.get(key_str) {
                        return Ok(PyString::new(py, v).into_any());
                    }
                }
            }
            match this.query_made(py) {
                Some(d) => {
                    if let Some(v) = d.get_item(key)? {
                        return Ok(v);
                    }
                }
                None => {
                    if let Some(v) = parts.query.get(key_str) {
                        return Ok(PyString::new(py, v).into_any());
                    }
                }
            }
            let body = this.parsed_json(py)?;
            if let Ok(d) = body.cast_exact::<PyDict>() {
                return Ok(d.get_item(key)?.unwrap_or(default));
            }
            if body.is_instance_of::<PyDict>() && body.contains(key)? {
                return body.get_item(key);
            }
            return Ok(default);
        }
        // Anything else: the 2.9.1 method, through the (possibly overridden)
        // properties.
        let params = slf.getattr(intern!(py, "params"))?;
        if params.contains(name)? {
            return slf.getattr(intern!(py, "params"))?.get_item(name);
        }
        let query = slf.getattr(intern!(py, "query"))?;
        if query.contains(name)? {
            return slf.getattr(intern!(py, "query"))?.get_item(name);
        }
        let body = slf.call_method0(intern!(py, "json"))?;
        if body.is_instance_of::<PyDict>() && body.contains(name)? {
            return body.get_item(name);
        }
        Ok(default)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let py = slf.py();
        let method = format_value(&slf.getattr(intern!(py, "method"))?)?;
        let path = format_value(&slf.getattr(intern!(py, "path"))?)?;
        Ok(format!("<Request {method} {path}>"))
    }
}

/// A native-mode `Request` built from plain values, as the runtime would
/// build it: for tests and benchmarks of the native paths.
#[pyfunction]
#[pyo3(signature = (method, path, path_params = None, query = None, headers = None, body = None, query_all = None))]
pub(crate) fn _native_request(
    method: String,
    path: String,
    path_params: Option<BTreeMap<String, String>>,
    query: Option<BTreeMap<String, String>>,
    headers: Option<BTreeMap<String, String>>,
    body: Option<Vec<u8>>,
    query_all: Option<Vec<(String, String)>>,
) -> Request {
    let query = query.unwrap_or_default();
    let query_pairs = query_all.unwrap_or_else(|| query.iter().map(|(k, v)| (k.clone(), v.clone())).collect());
    Request::native(Parts {
        method,
        path,
        path_params: path_params.unwrap_or_default(),
        query,
        query_pairs,
        headers: headers.unwrap_or_default(),
        body: bytes::Bytes::from(body.unwrap_or_default()),
        user_id: "anonymous".into(),
        authenticated: false,
        scopes: Vec::new(),
    })
}
