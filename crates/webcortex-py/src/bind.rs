//! `_core.Binder`: what `app._make_binder` returns since 2.10.0.
//!
//! The 2.9.1 binder, per parameter in signature order: the `Request` itself
//! for the request parameter; every `?name=` value (`query_list`) for a
//! sequence-typed parameter given only in the query; otherwise
//! `req.get(name)` (path params, then query, then a JSON-object body); a
//! missing parameter takes its default or raises
//! `HTTPError(422, "missing required parameter 'name'")` (the message made in
//! Python, once); the raw value then goes through `coerce` (`coerce.rs`).
//!
//! For the runtime's own `Request` the values are read from its parts,
//! without building the `params`/`query` dicts, unless the handler's request
//! already has them; any other request object is read through its Python
//! attributes, as 2.9.1 read it.

use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};
use pyo3::intern;

use crate::coerce::Plan;
use crate::request::{Parts, Request};

struct Param {
    name: Py<PyString>,
    annotation: Py<PyAny>,
    /// `None` for a required parameter.
    default: Option<Py<PyAny>>,
    is_request: bool,
    is_sequence: bool,
    missing: Py<PyString>,
}

/// Binds a request to a handler's keyword arguments.
#[pyclass(frozen, module = "webcortex._core", name = "Binder")]
pub(crate) struct Binder {
    params: Vec<Param>,
    plans: PyOnceLock<Vec<Plan>>,
}

static MISSING: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// A sentinel no request value can be.
fn missing(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    Ok(MISSING
        .get_or_try_init(py, || -> PyResult<_> { Ok(py.import("builtins")?.getattr("object")?.call0()?.unbind()) })?
        .bind(py))
}

/// How a request's values are read.
enum Source<'a, 'py> {
    /// The runtime's own `Request`, not subclassed.
    Native(&'a Request, Bound<'py, Request>),
    /// The runtime's request with no `Request` object (the handler takes
    /// none); its body is parsed at most once, for this bind.
    Parts(&'a Parts, std::cell::RefCell<Option<Bound<'py, PyAny>>>),
    /// Anything else, through its attributes.
    Python(Bound<'py, PyAny>),
}

impl<'a, 'py> Source<'a, 'py> {
    fn in_params(&self, py: Python<'py>, name: &Bound<'py, PyString>) -> PyResult<bool> {
        match self {
            Source::Native(req, _) => match req.params_made(py) {
                Some(d) => d.contains(name),
                None => Ok(req.parts().is_some_and(|p| p.path_params.contains_key(name.to_str().unwrap_or("\u{0}")))),
            },
            Source::Parts(parts, _) => Ok(parts.path_params.contains_key(name.to_str().unwrap_or("\u{0}"))),
            Source::Python(req) => req.getattr(intern!(py, "params"))?.contains(name),
        }
    }

    fn in_query(&self, py: Python<'py>, name: &Bound<'py, PyString>) -> PyResult<bool> {
        match self {
            Source::Native(req, _) => match req.query_made(py) {
                Some(d) => d.contains(name),
                None => Ok(req.parts().is_some_and(|p| p.query.contains_key(name.to_str().unwrap_or("\u{0}")))),
            },
            Source::Parts(parts, _) => Ok(parts.query.contains_key(name.to_str().unwrap_or("\u{0}"))),
            Source::Python(req) => req.getattr(intern!(py, "query"))?.contains(name),
        }
    }

    fn query_list(&self, py: Python<'py>, name: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyAny>> {
        match self {
            Source::Native(_, obj) => obj.call_method1(intern!(py, "query_list"), (name,)),
            Source::Parts(parts, _) => {
                let key = name.to_str()?;
                let values: Vec<&str> = parts.query_pairs.iter().filter(|(k, _)| k == key).map(|(_, v)| v.as_str()).collect();
                Ok(PyList::new(py, values)?.into_any())
            }
            Source::Python(req) => req.call_method1(intern!(py, "query_list"), (name,)),
        }
    }

    /// `req.get(name, MISSING)`, as `None` when missing.
    fn get(&self, py: Python<'py>, name: &Bound<'py, PyString>) -> PyResult<Option<Bound<'py, PyAny>>> {
        if let Source::Parts(parts, body) = self {
            // `Request.get`: path params, query, then a JSON-object body.
            let key = name.to_str()?;
            if let Some(v) = parts.path_params.get(key).or_else(|| parts.query.get(key)) {
                return Ok(Some(PyString::new(py, v).into_any()));
            }
            if body.borrow().is_none() {
                let parsed = crate::request::parse_body(py, &parts.body, || Ok(pyo3::types::PyBytes::new(py, &parts.body).into_any()))?;
                *body.borrow_mut() = Some(parsed.into_bound(py));
            }
            let body = body.borrow();
            return match body.as_ref().map(|b| b.cast_exact::<PyDict>()) {
                Some(Ok(d)) => d.get_item(name),
                _ => match body.as_ref() {
                    Some(b) if b.is_instance_of::<PyDict>() && b.contains(name)? => Ok(Some(b.get_item(name)?)),
                    _ => Ok(None),
                },
            };
        }
        let sentinel = missing(py)?;
        let value = match self {
            Source::Native(_, obj) => obj.call_method1(intern!(py, "get"), (name, sentinel))?,
            Source::Python(req) => req.call_method1(intern!(py, "get"), (name, sentinel))?,
            Source::Parts(..) => unreachable!("handled above"),
        };
        Ok(if value.is(sentinel) { None } else { Some(value) })
    }
}

impl Binder {
    fn plans<'s>(&'s self, py: Python<'_>) -> PyResult<&'s Vec<Plan>> {
        self.plans.get_or_try_init(py, || {
            self.params.iter().map(|p| Plan::for_annotation(py, p.annotation.bind(py))).collect::<PyResult<Vec<_>>>()
        })
    }

    /// Whether a parameter receives the `Request` itself.
    pub(crate) fn takes_request(&self) -> bool {
        self.params.iter().any(|p| p.is_request)
    }

    /// The keyword arguments for `req`.
    pub(crate) fn bind<'py>(&self, req: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyDict>> {
        let source = match req.cast_exact::<Request>() {
            Ok(native) if native.get().parts().is_some() => Source::Native(native.get(), native.clone()),
            _ => Source::Python(req.clone()),
        };
        self.bind_from(req.py(), &source, Some(req))
    }

    /// The keyword arguments for the runtime's request, for a handler that
    /// takes no `Request` (see [`Self::takes_request`]).
    pub(crate) fn bind_parts<'py>(&self, py: Python<'py>, parts: &Parts) -> PyResult<Bound<'py, PyDict>> {
        self.bind_from(py, &Source::Parts(parts, std::cell::RefCell::new(None)), None)
    }

    fn bind_from<'py>(&self, py: Python<'py>, source: &Source<'_, 'py>, req: Option<&Bound<'py, PyAny>>) -> PyResult<Bound<'py, PyDict>> {
        let plans = self.plans(py)?;
        let kwargs = PyDict::new(py);
        for (param, plan) in self.params.iter().zip(plans) {
            let name = param.name.bind(py);
            if param.is_request {
                kwargs.set_item(name, req.expect("a handler that takes the Request is bound with one"))?;
                continue;
            }
            let raw = if param.is_sequence && !source.in_params(py, name)? && source.in_query(py, name)? {
                // `tags: list[str]` gets every `?tags=` value, not just the last.
                Some(source.query_list(py, name)?)
            } else {
                source.get(py, name)?
            };
            match raw {
                Some(value) => kwargs.set_item(name, plan.coerce(value)?)?,
                None => match &param.default {
                    Some(default) => kwargs.set_item(name, default.bind(py))?,
                    None => {
                        let http_error = crate::encode::refs(py)?.http_error.bind(py);
                        return Err(PyErr::from_value(http_error.call1((422, param.missing.bind(py)))?));
                    }
                },
            }
        }
        Ok(kwargs)
    }
}

#[pymethods]
impl Binder {
    /// `Binder(params, request_param, empty)`: `params` is a list of
    /// `(name, annotation, default, is_sequence, missing_message)` in
    /// signature order, `default is empty` for a required parameter.
    #[new]
    fn new(py: Python<'_>, params: &Bound<'_, PyList>, request_param: Option<String>, empty: &Bound<'_, PyAny>) -> PyResult<Self> {
        let mut out = Vec::with_capacity(params.len());
        for item in params.iter() {
            let t = item.cast::<PyTuple>()?;
            let name = t.get_item(0)?.cast_into::<PyString>()?;
            let default = t.get_item(2)?;
            out.push(Param {
                is_request: request_param.as_deref() == Some(name.to_str()?),
                name: name.unbind(),
                annotation: t.get_item(1)?.unbind(),
                default: if default.is(empty) { None } else { Some(default.unbind()) },
                is_sequence: t.get_item(3)?.is_truthy()?,
                missing: t.get_item(4)?.cast_into::<PyString>()?.unbind(),
            });
        }
        let _ = py;
        Ok(Binder { params: out, plans: PyOnceLock::new() })
    }

    /// Compile the coercion plans now (the dispatcher does this at boot, so
    /// names defined after a route still resolve; otherwise the first call).
    fn prepare(&self, py: Python<'_>) -> PyResult<()> {
        self.plans(py).map(drop)
    }

    fn __call__<'py>(&self, req: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyDict>> {
        self.bind(req)
    }
}
