//! Typed-parameter conversion: `schema.coerce`, run from a compiled plan.
//!
//! `schema.coercion_plan(annotation)` does the annotation's half of `_coerce`
//! once (in Python, with `_coerce`'s own tests in its order); this module does
//! the value's half per request. Every conversion is the call 2.9.1 made —
//! `PyLong_FromUnicodeObject` is `int(str)`, `PyFloat_FromString` is
//! `float(str)`, and user classes, `fromisoformat`, `uuid.UUID`, `Decimal`
//! and `b64decode` are still Python calls — so results are exact; the only
//! shortcuts are for exact builtins (`"42"` to `42` by its ASCII digits).
//!
//! As before, conversion never raises the four classes `coerce` swallows: at
//! the top, `RecursionError`, `ArithmeticError`, `ValueError` and `TypeError`
//! return the original value, and the inner `try`s of `_coerce` (a dataclass
//! that refuses its fields, an unhashable set) are kept at their nodes.

use std::collections::HashMap;

use pyo3::exceptions::{PyArithmeticError, PyOverflowError, PyRecursionError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBool, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PyString, PyTuple};
use pyo3::{ffi, intern, IntoPyObjectExt};

/// `_coerce`'s depth cut-off: past it values pass through.
const MAX_DEPTH: u32 = 32;

pub(crate) enum Node {
    Pass,
    Str,
    Int,
    Float,
    Bool,
    Literal { choices: Vec<Py<PyAny>>, texts: Vec<Option<Py<PyAny>>> },
    Enum(Py<PyAny>),
    /// `date`, `datetime` or `time`; `is_date` refuses a `datetime` as a `date`.
    Dt { cls: Py<PyAny>, is_date: bool },
    Uuid(Py<PyAny>),
    Decimal(Py<PyAny>),
    Bytes,
    List(Box<Node>),
    Set(Box<Node>, Py<PyAny>),
    TupleVar(Box<Node>),
    TupleFixed(Vec<Node>),
    TupleBare,
    Dict(Box<Node>),
    Class(usize),
    /// `schema._coerce(value, annotation, depth)`, per request, as 2.9.1.
    Python(Py<PyAny>),
}

pub(crate) enum ClassPlan {
    Dataclass { cls: Py<PyAny>, names: Py<PyFrozenSet>, fields: HashMap<String, Node> },
    TypedDict { fields: HashMap<String, Node> },
}

/// A compiled `coercion_plan`.
pub(crate) struct Plan {
    root: Node,
    classes: Vec<ClassPlan>,
}

/// The Python objects the executor calls, looked up once.
struct Refs {
    schema_coerce: Py<PyAny>,
    datetime: Py<PyAny>,
    invalid_operation: Py<PyAny>,
    b64decode: Py<PyAny>,
    planner: Py<PyAny>,
}

static REFS: PyOnceLock<Refs> = PyOnceLock::new();

fn refs(py: Python<'_>) -> PyResult<&'static Refs> {
    REFS.get_or_try_init(py, || {
        let schema = py.import("webcortex.schema")?;
        Ok::<_, PyErr>(Refs {
            schema_coerce: schema.getattr("_coerce")?.unbind(),
            planner: schema.getattr("coercion_plan")?.unbind(),
            datetime: py.import("datetime")?.getattr("datetime")?.unbind(),
            invalid_operation: py.import("decimal")?.getattr("InvalidOperation")?.unbind(),
            b64decode: py.import("base64")?.getattr("b64decode")?.unbind(),
        })
    })
}

// ---------------------------------------------------------------- compiling

fn tag(node: &Bound<'_, PyTuple>) -> PyResult<String> {
    node.get_item(0)?.extract()
}

fn compile_node(node: &Bound<'_, PyAny>) -> PyResult<Node> {
    let node = node.cast::<PyTuple>()?;
    let item = |i: usize| node.get_item(i);
    Ok(match tag(node)?.as_str() {
        "pass" => Node::Pass,
        "str" => Node::Str,
        "int" => Node::Int,
        "float" => Node::Float,
        "bool" => Node::Bool,
        "literal" => {
            let choices = item(1)?.cast_into::<PyTuple>()?.iter().map(Bound::unbind).collect();
            let texts = item(2)?
                .cast_into::<PyTuple>()?
                .iter()
                .map(|t| if t.is_none() { None } else { Some(t.unbind()) })
                .collect();
            Node::Literal { choices, texts }
        }
        "enum" => Node::Enum(item(1)?.unbind()),
        "dt" => {
            let cls = item(1)?;
            let is_date = cls.is(node.py().get_type::<pyo3::types::PyDate>());
            Node::Dt { cls: cls.unbind(), is_date }
        }
        "uuid" => Node::Uuid(item(1)?.unbind()),
        "decimal" => Node::Decimal(item(1)?.unbind()),
        "bytes" => Node::Bytes,
        "list" => Node::List(Box::new(compile_node(&item(1)?)?)),
        "set" => Node::Set(Box::new(compile_node(&item(1)?)?), item(2)?.unbind()),
        "tuple_var" => Node::TupleVar(Box::new(compile_node(&item(1)?)?)),
        "tuple_fixed" => Node::TupleFixed(item(1)?.try_iter()?.map(|n| compile_node(&n?)).collect::<PyResult<_>>()?),
        "tuple_bare" => Node::TupleBare,
        "dict" => Node::Dict(Box::new(compile_node(&item(1)?)?)),
        "class" => Node::Class(item(1)?.extract()?),
        "python" => Node::Python(item(1)?.unbind()),
        other => return Err(PyValueError::new_err(format!("unknown coercion plan node {other:?}"))),
    })
}

fn compile_fields(fields: &Bound<'_, PyAny>) -> PyResult<HashMap<String, Node>> {
    let mut out = HashMap::new();
    for (name, node) in fields.cast::<PyDict>()?.iter() {
        out.insert(name.extract::<String>()?, compile_node(&node)?);
    }
    Ok(out)
}

impl Plan {
    /// `schema.coercion_plan(annotation)`, compiled.
    pub(crate) fn for_annotation(py: Python<'_>, annotation: &Bound<'_, PyAny>) -> PyResult<Plan> {
        let planned = refs(py)?.planner.bind(py).call1((annotation,))?;
        let planned = planned.cast::<PyTuple>()?;
        let mut classes = Vec::new();
        for class in planned.get_item(1)?.try_iter()? {
            let class = class?;
            let class = class.cast::<PyTuple>()?;
            classes.push(match tag(class)?.as_str() {
                "dataclass" => ClassPlan::Dataclass {
                    cls: class.get_item(1)?.unbind(),
                    names: class.get_item(2)?.cast_into::<PyFrozenSet>()?.unbind(),
                    fields: compile_fields(&class.get_item(3)?)?,
                },
                "typeddict" => ClassPlan::TypedDict { fields: compile_fields(&class.get_item(2)?)? },
                other => return Err(PyValueError::new_err(format!("unknown class plan {other:?}"))),
            });
        }
        Ok(Plan { root: compile_node(&planned.get_item(0)?)?, classes })
    }

    /// `coerce(value, annotation)`: never raises what `coerce` swallows.
    pub(crate) fn coerce<'py>(&self, value: Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let py = value.py();
        match self.run(&value, &self.root, 0) {
            Ok(v) => Ok(v),
            Err(e)
                if e.is_instance_of::<PyRecursionError>(py)
                    || e.is_instance_of::<PyArithmeticError>(py)
                    || e.is_instance_of::<PyValueError>(py)
                    || e.is_instance_of::<PyTypeError>(py) =>
            {
                Ok(value)
            }
            Err(e) => Err(e),
        }
    }

    fn run<'py>(&self, value: &Bound<'py, PyAny>, node: &Node, depth: u32) -> PyResult<Bound<'py, PyAny>> {
        let py = value.py();
        if value.is_none() || depth > MAX_DEPTH {
            return Ok(value.clone());
        }
        let r = refs(py)?;
        let ptr = value.as_ptr();
        // SAFETY (all type checks below): reads of a live object's type.
        match node {
            Node::Pass => Ok(value.clone()),
            Node::Str => {
                if value.is_instance_of::<PyString>() {
                    Ok(value.clone())
                } else if (value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>()) && !value.is_instance_of::<PyBool>() {
                    Ok(value.str()?.into_any())
                } else {
                    Ok(value.clone())
                }
            }
            Node::Int => {
                if value.is_instance_of::<PyInt>() {
                    return Ok(value.clone());
                }
                if unsafe { ffi::PyFloat_CheckExact(ptr) } != 0 {
                    let x = unsafe { ffi::PyFloat_AS_DOUBLE(ptr) };
                    if x.is_finite() && x.fract() == 0.0 {
                        // SAFETY: a new reference or NULL; `int(x)` for an integral float.
                        return unsafe { Bound::from_owned_ptr_or_err(py, ffi::PyLong_FromDouble(x)) };
                    }
                    return Ok(value.clone());
                }
                if value.is_instance_of::<PyFloat>() {
                    if value.call_method0(intern!(py, "is_integer"))?.is_truthy()? {
                        return py.get_type::<PyInt>().call1((value,));
                    }
                    return Ok(value.clone());
                }
                if value.is_instance_of::<PyString>() {
                    // `int(s)`: `PyLong_FromUnicodeObject(s, 10)` for an exact
                    // str, and whatever a subclass's `__int__` says.
                    if let Ok(s) = value.cast_exact::<PyString>()
                        && let Some(n) = ascii_int(s)
                    {
                        return n.into_bound_py_any(py);
                    }
                    let parsed = py.get_type::<PyInt>().call1((value,));
                    return match parsed {
                        Ok(n) => Ok(n),
                        Err(e) if e.is_instance_of::<PyValueError>(py) => Ok(value.clone()),
                        Err(e) => Err(e),
                    };
                }
                Ok(value.clone())
            }
            Node::Float => {
                if value.is_instance_of::<PyFloat>() {
                    return Ok(value.clone());
                }
                if value.is_instance_of::<PyInt>() && !value.is_instance_of::<PyBool>() {
                    // Only a float that equals the int.
                    if unsafe { ffi::PyLong_CheckExact(ptr) } != 0
                        && let Ok(n) = value.extract::<i64>()
                        && n.unsigned_abs() <= 1 << 53
                    {
                        return Ok(PyFloat::new(py, n as f64).into_any());
                    }
                    let number = match py.get_type::<PyFloat>().call1((value,)) {
                        Ok(f) => f,
                        Err(e) if e.is_instance_of::<PyOverflowError>(py) => return Ok(value.clone()),
                        Err(e) => return Err(e),
                    };
                    return Ok(if number.eq(value)? { number } else { value.clone() });
                }
                if value.is_instance_of::<PyString>() {
                    let parsed = if value.is_exact_instance_of::<PyString>() {
                        // SAFETY: `float(s)` for an exact str; new reference or NULL.
                        unsafe { Bound::from_owned_ptr_or_err(py, ffi::PyFloat_FromString(ptr)) }
                    } else {
                        py.get_type::<PyFloat>().call1((value,))
                    };
                    return match parsed {
                        Ok(f) => {
                            let x: f64 = f.extract()?;
                            Ok(if x.is_finite() { f } else { value.clone() })
                        }
                        Err(e) if e.is_instance_of::<PyValueError>(py) => Ok(value.clone()),
                        Err(e) => Err(e),
                    };
                }
                Ok(value.clone())
            }
            Node::Bool => {
                if value.is_instance_of::<PyBool>() {
                    return Ok(value.clone());
                }
                let text = value.str()?;
                let truth = match text.cast_exact::<PyString>().ok().and_then(|t| t.to_str().ok()).filter(|t| t.is_ascii()) {
                    Some(t) => truthiness(&py_strip_lower_ascii(t)),
                    None => {
                        let folded = text.call_method0(intern!(py, "strip"))?.call_method0(intern!(py, "lower"))?;
                        match folded.cast::<PyString>().ok().and_then(|t| t.to_str().ok()) {
                            Some(t) => truthiness(t),
                            None => None,
                        }
                    }
                };
                Ok(match truth {
                    Some(b) => PyBool::new(py, b).to_owned().into_any(),
                    None => value.clone(),
                })
            }
            Node::Literal { choices, texts } => {
                for c in choices {
                    let c = c.bind(py);
                    if value.eq(c)? && value.get_type().is(c.get_type()) {
                        return Ok(value.clone());
                    }
                }
                // A query string carries `1` for `Literal[1, 2]` as "1".
                let mut text: Option<Bound<'py, PyString>> = None;
                for (c, t) in choices.iter().zip(texts) {
                    let Some(t) = t else { continue };
                    if text.is_none() {
                        text = Some(value.str()?);
                    }
                    if t.bind(py).eq(text.as_ref().expect("set above").as_any())? {
                        return Ok(c.bind(py).clone());
                    }
                }
                Ok(value.clone())
            }
            Node::Enum(cls) => {
                let cls = cls.bind(py);
                if value.is_instance(cls)? {
                    return Ok(value.clone());
                }
                match cls.call1((value,)) {
                    Ok(member) => return Ok(member),
                    Err(e) if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<PyTypeError>(py) => {}
                    Err(e) => return Err(e),
                }
                if value.is_instance_of::<PyString>() {
                    for member in cls.try_iter()? {
                        let member = member?;
                        if member.getattr(intern!(py, "name"))?.eq(value)?
                            || member.getattr(intern!(py, "value"))?.str()?.as_any().eq(value)?
                        {
                            return Ok(member);
                        }
                    }
                }
                Ok(value.clone())
            }
            Node::Dt { cls, is_date } => {
                let cls = cls.bind(py);
                if value.is_instance(cls)? && (!is_date || !value.is_instance(r.datetime.bind(py))?) {
                    return Ok(value.clone());
                }
                if value.is_instance_of::<PyString>() {
                    return match cls.call_method1(intern!(py, "fromisoformat"), (value,)) {
                        Ok(v) => Ok(v),
                        Err(e) if e.is_instance_of::<PyValueError>(py) => Ok(value.clone()),
                        Err(e) => Err(e),
                    };
                }
                Ok(value.clone())
            }
            Node::Uuid(cls) => {
                if value.is_instance_of::<PyString>() {
                    return match cls.bind(py).call1((value,)) {
                        Ok(v) => Ok(v),
                        Err(e) if e.is_instance_of::<PyValueError>(py) => Ok(value.clone()),
                        Err(e) => Err(e),
                    };
                }
                Ok(value.clone())
            }
            Node::Decimal(cls) => {
                let numeric = value.is_instance_of::<PyString>() || value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>();
                if numeric && !value.is_instance_of::<PyBool>() {
                    let number = match value.str().and_then(|s| cls.bind(py).call1((s,))) {
                        Ok(n) => n,
                        Err(e) if e.is_instance(py, r.invalid_operation.bind(py)) => return Ok(value.clone()),
                        Err(e) => return Err(e),
                    };
                    let finite = number.call_method0(intern!(py, "is_finite"))?.is_truthy()?;
                    return Ok(if finite { number } else { value.clone() });
                }
                Ok(value.clone())
            }
            Node::Bytes => {
                if value.is_instance_of::<PyString>() {
                    let kwargs = PyDict::new(py);
                    kwargs.set_item("validate", true)?;
                    return match r.b64decode.bind(py).call((value,), Some(&kwargs)) {
                        Ok(v) => Ok(v),
                        // binascii.Error is a ValueError.
                        Err(e) if e.is_instance_of::<PyValueError>(py) => Ok(value.clone()),
                        Err(e) => Err(e),
                    };
                }
                Ok(value.clone())
            }
            Node::List(item) => {
                if !value.is_instance_of::<PyList>() {
                    return Ok(value.clone());
                }
                Ok(PyList::new(py, self.items(value, item, depth)?)?.into_any())
            }
            Node::Set(item, origin) => {
                if !value.is_instance_of::<PyList>() {
                    return Ok(value.clone());
                }
                let items = PyList::new(py, self.items(value, item, depth)?)?;
                match origin.bind(py).call1((items,)) {
                    Ok(s) => Ok(s),
                    Err(e) if e.is_instance_of::<PyTypeError>(py) => Ok(value.clone()),
                    Err(e) => Err(e),
                }
            }
            Node::TupleVar(item) => {
                if !value.is_instance_of::<PyList>() {
                    return Ok(value.clone());
                }
                Ok(PyTuple::new(py, self.items(value, item, depth)?)?.into_any())
            }
            Node::TupleFixed(items) => {
                if !value.is_instance_of::<PyList>() {
                    return Ok(value.clone());
                }
                if value.len()? != items.len() {
                    return Ok(value.clone());
                }
                let mut out = Vec::with_capacity(items.len());
                for (v, n) in value.try_iter()?.zip(items) {
                    out.push(self.run(&v?, n, depth + 1)?);
                }
                Ok(PyTuple::new(py, out)?.into_any())
            }
            Node::TupleBare => {
                if !value.is_instance_of::<PyList>() {
                    return Ok(value.clone());
                }
                // SAFETY: a new reference or NULL.
                unsafe { Bound::from_owned_ptr_or_err(py, ffi::PySequence_Tuple(ptr)) }
            }
            Node::Dict(item) => {
                if !value.is_instance_of::<PyDict>() {
                    return Ok(value.clone());
                }
                let out = PyDict::new(py);
                for (k, v) in self.dict_items(value)? {
                    out.set_item(k, self.run(&v, item, depth + 1)?)?;
                }
                Ok(out.into_any())
            }
            Node::Class(index) => {
                if !value.is_instance_of::<PyDict>() {
                    return Ok(value.clone());
                }
                match &self.classes[*index] {
                    ClassPlan::Dataclass { cls, names, fields } => {
                        let names = names.bind(py);
                        for key in value.try_iter()? {
                            if !names.contains(key?)? {
                                return Ok(value.clone());
                            }
                        }
                        // One `try` around the fields and the call, as in
                        // `_coerce`: a field that fails to convert, or a class
                        // that refuses its arguments, leaves the dict as sent.
                        let built = (|| -> PyResult<Bound<'py, PyAny>> {
                            let kwargs = PyDict::new(py);
                            for (k, v) in self.dict_items(value)? {
                                let converted = match field_plan(fields, &k) {
                                    Some(n) => self.run(&v, n, depth + 1)?,
                                    None => v,
                                };
                                kwargs.set_item(k, converted)?;
                            }
                            cls.bind(py).call((), Some(&kwargs))
                        })();
                        match built {
                            Ok(v) => Ok(v),
                            Err(e) if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) => Ok(value.clone()),
                            Err(e) => Err(e),
                        }
                    }
                    ClassPlan::TypedDict { fields } => {
                        let out = PyDict::new(py);
                        for (k, v) in self.dict_items(value)? {
                            let converted = match field_plan(fields, &k) {
                                Some(n) => self.run(&v, n, depth + 1)?,
                                None => v,
                            };
                            out.set_item(k, converted)?;
                        }
                        Ok(out.into_any())
                    }
                }
            }
            Node::Python(annotation) => r.schema_coerce.bind(py).call1((value, annotation.bind(py), depth)),
        }
    }

    fn items<'py>(&self, value: &Bound<'py, PyAny>, item: &Node, depth: u32) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let mut out = Vec::new();
        for v in value.try_iter()? {
            out.push(self.run(&v?, item, depth + 1)?);
        }
        Ok(out)
    }

    /// `value.items()`: an exact dict's own, a subclass's method.
    fn dict_items<'py>(&self, value: &Bound<'py, PyAny>) -> PyResult<Vec<(Bound<'py, PyAny>, Bound<'py, PyAny>)>> {
        if let Ok(d) = value.cast_exact::<PyDict>() {
            return Ok(d.iter().collect());
        }
        let mut out = Vec::new();
        for pair in value.call_method0(intern!(value.py(), "items"))?.try_iter()? {
            let pair = pair?;
            out.push((pair.get_item(0)?, pair.get_item(1)?));
        }
        Ok(out)
    }
}

/// The plan for a dataclass or `TypedDict` key (its declared fields only).
fn field_plan<'a>(fields: &'a HashMap<String, Node>, key: &Bound<'_, PyAny>) -> Option<&'a Node> {
    fields.get(key.cast::<PyString>().ok()?.to_str().ok()?)
}

/// `int(s)` for a plain ASCII integer of at most 18 digits.
fn ascii_int(s: &Bound<'_, PyString>) -> Option<i64> {
    let t = s.to_str().ok()?;
    let digits = t.strip_prefix(['+', '-']).unwrap_or(t);
    if digits.is_empty() || digits.len() > 18 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    t.parse().ok()
}

/// `str.strip().lower()` for ASCII text (Python's whitespace set, which has
/// the four separators 0x1c-0x1f that Rust's `trim` does not).
fn py_strip_lower_ascii(t: &str) -> String {
    let space = |c: char| matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0b' | '\x0c' | '\x1c'..='\x1f');
    t.trim_matches(space).to_ascii_lowercase()
}

fn truthiness(t: &str) -> Option<bool> {
    match t {
        "1" | "true" | "yes" | "on" => Some(true),
        "0" | "false" | "no" | "off" => Some(false),
        _ => None,
    }
}

/// `schema.coerce(value, annotation)` through a freshly compiled plan: the
/// native path, for the differential tests.
#[pyfunction]
pub(crate) fn coerce_planned<'py>(py: Python<'py>, value: Bound<'py, PyAny>, annotation: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    Plan::for_annotation(py, annotation)?.coerce(value)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_strip_set_includes_the_separators() {
        assert_eq!(py_strip_lower_ascii("\x1c TRUE\x1f\t"), "true");
        assert_eq!(py_strip_lower_ascii("  "), "");
        assert_eq!(truthiness("on"), Some(true));
        assert_eq!(truthiness("2"), None);
    }
}
