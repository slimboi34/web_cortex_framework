//! The switch: how a handler call gets from the runtime to Python.
//!
//! Runtime (tokio) threads never attach to the interpreter in steady state.
//! `PythonBridge::submit` moves the request into a pool's queue
//! ([`submit_http`]) and awaits a oneshot; everything that creates a Python
//! object happens on a pool thread. The one exception is starting a pool
//! thread, at most `size` times per pool (counted in
//! `pool::RUNTIME_ATTACH_THREAD_START`); refusals at shutdown and unknown
//! handler indexes are cold paths (`pool::RUNTIME_ATTACH_COLD`).
//!
//! On the pool thread a sync handler takes the fast path ([`run_sync`]):
//! `_ABANDONED` set, bind (in Rust, `bind.rs`), call, the awaitable check,
//! encode (`encode.rs`), complete, `_ABANDONED` reset. A typed handler that
//! takes no `Request` gets no `Request` object. Every failure is the existing
//! Python function (`_deliver_exception`, `_unsendable`, `_refused`), and an
//! actuator call (a halt gate) runs the 2.9.1 `_sync_task(_gated(...))`
//! unchanged.
//!
//! Async handlers are handed to their event loop from a small feed pool
//! ([`run_feed`]), through the unchanged `_LoopWorker`/`_run_async`/
//! `_settle_task`; behaviours are admitted here, on the runtime thread, with
//! the WC215 refusal text made in Python, and run the unchanged
//! `_behaviour_task` on a behaviour thread ([`run_behaviour`]).
//!
//! `Dispatcher.submit` called from Python (tests, duck-typed completers) takes
//! the same paths with a Python request and completer.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};
use pyo3::intern;
use tokio::sync::oneshot;
use webcortex_core::bridge::HaltGate;
use webcortex_core::{WebCortexRequest, WebCortexResponse};

use crate::behaviour::{json_to_py, BehaviourContext};
use crate::bind::Binder;
use crate::encode::{self, bridge_fn};
use crate::pool::{Job, Pool, RUNTIME_ATTACH_COLD};
use crate::request::{Parts, Request};

pub(crate) type Reply = Result<WebCortexResponse, String>;

/// The request a job carries.
pub(crate) enum ReqSource {
    /// From the runtime: made into a `Request` (or not at all) on the pool thread.
    Native(Box<WebCortexRequest>),
    /// From `Dispatcher.submit` in Python: a `Request` already.
    Python(Py<PyAny>),
}

/// Where the answer goes.
pub(crate) enum Sink {
    Native(oneshot::Sender<Reply>),
    /// A completer object (`complete(...)`/`fail(...)`).
    Python(Py<PyAny>),
}

/// An actuator's emergency stop.
pub(crate) enum Gate {
    Native(HaltGate),
    Python(Py<PyAny>),
}

/// Which handler a job calls.
pub(crate) enum HandlerRef {
    /// The runtime's index into the table captured at boot.
    Index(usize),
    /// `Dispatcher.submit` from Python: the handler it looked up just now in
    /// `Dispatcher._handlers` (which a caller may have changed since boot).
    Object(Py<PyAny>),
}

pub(crate) struct HttpJob {
    dispatch: Arc<Shared>,
    handler: HandlerRef,
    req: ReqSource,
    sink: Sink,
    gate: Option<Gate>,
}

pub(crate) struct BehaviourJob {
    dispatch: Arc<Shared>,
    handler: usize,
    ctx: BehaviourContext,
    input: serde_json::Value,
    tx: oneshot::Sender<Result<serde_json::Value, String>>,
}

/// A typed handler the dispatcher binds and calls itself.
struct NativeCall {
    func: Py<PyAny>,
    binder: Py<Binder>,
    positional: Vec<Py<PyString>>,
}

impl NativeCall {
    /// From a `_bind_handler` wrapper's `__webcortex_native__`, if it has one.
    fn of(handler: &Bound<'_, PyAny>) -> PyResult<Option<Self>> {
        let py = handler.py();
        let Some(triple) = handler.getattr_opt(intern!(py, "__webcortex_native__"))? else {
            return Ok(None);
        };
        let t = triple.cast::<PyTuple>()?;
        Ok(Some(NativeCall {
            func: t.get_item(0)?.unbind(),
            binder: t.get_item(1)?.cast_into::<Binder>()?.unbind(),
            positional: t
                .get_item(2)?
                .try_iter()?
                .map(|n| Ok(n?.cast_into::<PyString>()?.unbind()))
                .collect::<PyResult<_>>()?,
        }))
    }
}

enum Kind {
    Sync { handler: Py<PyAny>, native: Option<NativeCall> },
    Async { handler: Py<PyAny> },
}

pub(crate) struct Shared {
    kinds: Vec<Kind>,
    loops: Vec<Py<PyAny>>,
    counter: AtomicUsize,
    sync_pool: Py<Pool>,
    behaviour_pool: Py<Pool>,
    feed_pool: Option<Py<Pool>>,
    refusal: String,
}

/// The native half of `_bridge.Dispatcher`, which holds it as `_native`.
#[pyclass(frozen, module = "webcortex._core", name = "NativeDispatcher")]
pub(crate) struct NativeDispatcher {
    pub(crate) shared: Arc<Shared>,
}

#[pymethods]
impl NativeDispatcher {
    /// `NativeDispatcher(handlers, is_async, loops, sync_pool, behaviour_pool,
    /// feed_pool, behaviour_refusal)`.
    #[new]
    #[allow(clippy::too_many_arguments)]
    fn new(
        handlers: &Bound<'_, PyList>,
        is_async: Vec<bool>,
        loops: Vec<Py<PyAny>>,
        sync_pool: Py<Pool>,
        behaviour_pool: Py<Pool>,
        feed_pool: Option<Py<Pool>>,
        behaviour_refusal: String,
    ) -> PyResult<Self> {
        let mut kinds = Vec::with_capacity(handlers.len());
        for (handler, is_async) in handlers.iter().zip(is_async) {
            if is_async {
                kinds.push(Kind::Async { handler: handler.unbind() });
                continue;
            }
            let native = NativeCall::of(&handler)?;
            kinds.push(Kind::Sync { handler: handler.unbind(), native });
        }
        Ok(Self {
            shared: Arc::new(Shared {
                kinds,
                loops,
                counter: AtomicUsize::new(0),
                sync_pool,
                behaviour_pool,
                feed_pool,
                refusal: behaviour_refusal,
            }),
        })
    }

    /// `Dispatcher.submit` from Python for a sync handler it has just looked
    /// up: queue the call. False when the pool refuses it (shutting down).
    #[pyo3(signature = (handler, request, completer, gate = None))]
    fn submit(&self, py: Python<'_>, handler: Py<PyAny>, request: Py<PyAny>, completer: Py<PyAny>, gate: Option<Py<PyAny>>) -> PyResult<bool> {
        let shared = &self.shared;
        let job = HttpJob {
            dispatch: shared.clone(),
            handler: HandlerRef::Object(handler),
            req: ReqSource::Python(request),
            sink: Sink::Python(completer),
            gate: gate.map(Gate::Python),
        };
        Pool::submit_job(shared.sync_pool.bind(py), Job::Http(Box::new(job)))
    }
}

/// Hand an async call to the next loop: `_start_async` (the 2.9.1 code).
fn start_async(
    py: Python<'_>,
    shared: &Shared,
    handler: &Bound<'_, PyAny>,
    req: &Bound<'_, PyAny>,
    completer: &Bound<'_, PyAny>,
    gate: Option<&Bound<'_, PyAny>>,
) -> PyResult<()> {
    let worker = shared.loops[shared.counter.fetch_add(1, Ordering::Relaxed) % shared.loops.len()].bind(py);
    let gate = gate.cloned().unwrap_or_else(|| py.None().into_bound(py));
    bridge_fn(py, intern!(py, "_start_async"))?.call1((worker, handler, req, completer, gate))?;
    Ok(())
}

fn completer_object<'py>(py: Python<'py>, sink: Sink) -> PyResult<Bound<'py, PyAny>> {
    Ok(match sink {
        Sink::Native(tx) => Bound::new(py, crate::Completer::new(tx))?.into_any(),
        Sink::Python(c) => c.into_bound(py),
    })
}

fn gate_object<'py>(py: Python<'py>, gate: Gate) -> PyResult<Bound<'py, PyAny>> {
    Ok(match gate {
        Gate::Native(gate) => Bound::new(py, crate::ActuatorGate::new(gate))?.into_any(),
        Gate::Python(g) => g.into_bound(py),
    })
}

fn request_object(py: Python<'_>, req: ReqSource) -> PyResult<Bound<'_, PyAny>> {
    Ok(match req {
        ReqSource::Native(req) => Bound::new(py, Request::native(Parts::from_request(*req)))?.into_any(),
        ReqSource::Python(obj) => obj.into_bound(py),
    })
}

/// Queue a runtime request. Called on a runtime thread; never attaches
/// except to start a pool thread, or on the cold paths.
pub(crate) fn submit_http(shared: &Arc<Shared>, handler: usize, req: WebCortexRequest, gate: Option<HaltGate>, tx: oneshot::Sender<Reply>) {
    let Some(kind) = shared.kinds.get(handler) else {
        cold(|py| {
            let completer = completer_object(py, Sink::Native(tx))?;
            bridge_fn(py, intern!(py, "_no_handler"))?.call1((handler, completer, "handler"))?;
            Ok(())
        });
        return;
    };
    let job = Box::new(HttpJob {
        dispatch: shared.clone(),
        handler: HandlerRef::Index(handler),
        req: ReqSource::Native(Box::new(req)),
        sink: Sink::Native(tx),
        gate: gate.map(Gate::Native),
    });
    match kind {
        Kind::Sync { .. } => {
            if let Err(job) = Pool::submit_detached(&shared.sync_pool, Job::Http(job)) {
                // The pool is closed: the server is shutting down.
                let Job::Http(job) = job else { unreachable!("an HTTP job comes back") };
                cold(|py| {
                    let completer = completer_object(py, job.sink)?;
                    bridge_fn(py, intern!(py, "_refuse_sync"))?.call1((completer,))?;
                    Ok(())
                });
            }
        }
        Kind::Async { .. } => {
            let feed = shared.feed_pool.as_ref().expect("a dispatcher with async handlers has a feed pool");
            if let Err(job) = Pool::submit_detached(feed, Job::Feed(job)) {
                // Shutting down: hand it to its loop here, as 2.9.1 did.
                let Job::Feed(job) = job else { unreachable!("a feed job comes back") };
                cold(|py| run_feed(py, *job));
            }
        }
    }
}

/// A runtime-thread attach off the steady-state path.
fn cold(f: impl FnOnce(Python<'_>) -> PyResult<()>) {
    RUNTIME_ATTACH_COLD.fetch_add(1, Ordering::Relaxed);
    Python::attach(|py| {
        if let Err(err) = f(py) {
            crate::pool::print_exception(py, &err);
        }
    });
}

/// Admit a behaviour run on a runtime thread. `Err` is the refusal (the
/// WC215 text) when every behaviour slot is taken.
pub(crate) fn submit_behaviour(
    shared: &Arc<Shared>,
    handler: usize,
    ctx: BehaviourContext,
    input: serde_json::Value,
    tx: oneshot::Sender<Result<serde_json::Value, String>>,
) -> Result<(), String> {
    if handler >= shared.kinds.len() {
        cold(|py| {
            let completer = Bound::new(py, crate::ValueCompleter::new(tx))?;
            bridge_fn(py, intern!(py, "_no_handler"))?.call1((handler, completer, "behaviour"))?;
            Ok(())
        });
        return Ok(());
    }
    let job = Box::new(BehaviourJob { dispatch: shared.clone(), handler, ctx, input, tx });
    match Pool::submit_detached(&shared.behaviour_pool, Job::Behaviour(job)) {
        Ok(()) => Ok(()),
        Err(_) => Err(shared.refusal.clone()),
    }
}

/// `inspect.isawaitable(value) or hasattr(value, "__aiter__")` is false for
/// these without asking Python.
fn plainly_not_awaitable(value: &Bound<'_, PyAny>) -> bool {
    value.is_none()
        || value.is_exact_instance_of::<PyDict>()
        || value.is_exact_instance_of::<PyList>()
        || value.is_exact_instance_of::<PyString>()
        || value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyFloat>()
        || value.is_exact_instance_of::<PyBool>()
        || value.is_exact_instance_of::<PyTuple>()
        || value.is_exact_instance_of::<PyBytes>()
}

/// A sync handler's call, settled on this pool thread.
pub(crate) fn run_sync(py: Python<'_>, job: HttpJob) -> PyResult<()> {
    let HttpJob { dispatch, handler, req, sink, gate } = job;
    let completer = completer_object(py, sink)?;
    let looked_up;
    let (handler_obj, native): (Bound<'_, PyAny>, Option<&NativeCall>) = match &handler {
        HandlerRef::Index(i) => match dispatch.kinds.get(*i) {
            Some(Kind::Sync { handler, native }) => (handler.bind(py).clone(), native.as_ref()),
            _ => unreachable!("the runtime queues only sync handlers it knows on the sync pool"),
        },
        HandlerRef::Object(obj) => {
            looked_up = NativeCall::of(obj.bind(py))?;
            (obj.bind(py).clone(), looked_up.as_ref())
        }
    };

    if let Some(gate) = gate {
        // An actuator: the 2.9.1 path, which checks the stop as it starts.
        let req = request_object(py, req)?;
        let gate = gate_object(py, gate)?;
        let gated = bridge_fn(py, intern!(py, "_gated"))?.call1((&handler_obj, gate, &completer, false))?;
        bridge_fn(py, intern!(py, "_sync_task"))?.call1((gated, req, &completer))?;
        return Ok(());
    }

    // A typed handler that takes no Request gets none.
    let wants_object = native.as_ref().is_none_or(|n| n.binder.get().takes_request());
    let (req_obj, parts) = match req {
        ReqSource::Native(r) if !wants_object => (None, Some(Parts::from_request(*r))),
        other => (Some(request_object(py, other)?), None),
    };

    let check = encode::abandoned_check(&completer)?;
    let token = encode::abandoned_set(py, &check)?;
    let called = (|| -> PyResult<Bound<'_, PyAny>> {
        let result = match native {
            Some(call) => {
                let binder = call.binder.get();
                let kwargs = match (&req_obj, &parts) {
                    (Some(obj), _) => binder.bind(obj),
                    (None, Some(parts)) => binder.bind_parts(py, parts),
                    (None, None) => unreachable!("a request is always there"),
                };
                kwargs.and_then(|kwargs| {
                    let mut args = Vec::with_capacity(call.positional.len());
                    for name in &call.positional {
                        let name = name.bind(py);
                        args.push(kwargs.get_item(name)?.expect("the binder binds every parameter"));
                        kwargs.del_item(name)?;
                    }
                    call.func.bind(py).call(PyTuple::new(py, args)?, Some(&kwargs))
                })
            }
            None => handler_obj.call1((req_obj.as_ref().expect("made above"),)),
        };
        let result = result.map_err(|e| handler_exit(py, e))?;
        if plainly_not_awaitable(&result) {
            return Ok(result);
        }
        // A sync callable that handed back a coroutine or an async iterator.
        bridge_fn(py, intern!(py, "_awaited"))?.call1((result,))
    })();
    match called {
        Err(err) => {
            encode::abandoned_reset(py, &token)?;
            bridge_fn(py, intern!(py, "_deliver_exception"))?.call1((err.value(py), &completer))?;
            Ok(())
        }
        Ok(value) => {
            let encoded = encode::encode(py, &value);
            encode::abandoned_reset(py, &token)?;
            match encoded {
                Ok(encoded) => encode::complete(py, encoded, &completer),
                Err(err) => encode::deliver_failure(py, err, &completer),
            }
        }
    }
}

/// `SystemExit`/`KeyboardInterrupt` from a handler become `_HandlerExit`, an
/// ordinary exception that fails only its request.
fn handler_exit(py: Python<'_>, err: PyErr) -> PyErr {
    if !(err.is_instance_of::<pyo3::exceptions::PySystemExit>(py) || err.is_instance_of::<pyo3::exceptions::PyKeyboardInterrupt>(py)) {
        return err;
    }
    match bridge_fn(py, intern!(py, "_handler_exit")).and_then(|f| f.call1((err.value(py),))) {
        Ok(wrapped) => PyErr::from_value(wrapped),
        Err(e) => e,
    }
}

/// An async call, handed to its loop from a feed thread.
pub(crate) fn run_feed(py: Python<'_>, job: HttpJob) -> PyResult<()> {
    let HttpJob { dispatch, handler, req, sink, gate } = job;
    let handler_obj = match &handler {
        HandlerRef::Index(i) => match dispatch.kinds.get(*i) {
            Some(Kind::Async { handler }) => handler.bind(py).clone(),
            _ => unreachable!("the runtime feeds only async handlers it knows"),
        },
        HandlerRef::Object(obj) => obj.bind(py).clone(),
    };
    let completer = completer_object(py, sink)?;
    let started = (|| {
        let req = request_object(py, req)?;
        let gate = gate.map(|g| gate_object(py, g)).transpose()?;
        start_async(py, &dispatch, &handler_obj, &req, &completer, gate.as_ref())
    })();
    if let Err(err) = started {
        let message = format!("failed to submit request to Python: {err}");
        // The completer may already be spent; nothing more to do then.
        drop(completer.call_method1(intern!(py, "fail"), (message,)));
    }
    Ok(())
}

/// A behaviour run on a behaviour thread: the context and input become
/// Python objects here, then the unchanged `_behaviour_task` runs it.
pub(crate) fn run_behaviour(py: Python<'_>, job: BehaviourJob) -> PyResult<()> {
    let BehaviourJob { dispatch, handler, ctx, input, tx } = job;
    let (Kind::Sync { handler, .. } | Kind::Async { handler }) =
        dispatch.kinds.get(handler).expect("checked when the run was admitted");
    let completer = Bound::new(py, crate::ValueCompleter::new(tx))?;
    let prepared = (|| -> PyResult<_> { Ok((Bound::new(py, ctx)?, json_to_py(py, &input)?)) })();
    match prepared {
        Ok((ctx, payload)) => {
            bridge_fn(py, intern!(py, "_run_behaviour"))?.call1((handler.bind(py), ctx, payload, &completer))?;
        }
        Err(err) => {
            let message = format!("failed to submit behaviour to Python: {err}");
            drop(completer.call_method1(intern!(py, "fail"), (message,)));
        }
    }
    Ok(())
}

/// `_core._runtime_attaches()`: how often runtime threads attached, by reason.
#[pyfunction]
pub(crate) fn _runtime_attaches(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("thread_start", crate::pool::RUNTIME_ATTACH_THREAD_START.load(Ordering::Relaxed))?;
    d.set_item("cold", RUNTIME_ATTACH_COLD.load(Ordering::Relaxed))?;
    Ok(d)
}
