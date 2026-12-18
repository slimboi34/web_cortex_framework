//! `webcortex._core` — the Python-facing surface of the runtime.
//!
//! Python's job is to describe the application and to supply handler callables.
//! Rust owns the event loop, the socket, and the router. When a `Python` op
//! fires, work is handed to the Python-side dispatcher, which spreads it across
//! free-threaded interpreter workers and calls back into [`Completer`].

mod behaviour;
mod bind;
mod coerce;
mod dispatch;
mod encode;
mod jsonparse;
mod local;
mod pool;
mod pyjson;
mod request;

use behaviour::{BehaviourContext, BehaviourHalted, py_to_json};
use webcortex_core::{App, Manifest, WebCortexRequest, WebCortexResponse, PyBridge};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;

use std::sync::{Arc, Mutex};

/// Handed to Python with each dispatched request. Calling it exactly once
/// resolves the pending Rust future.
#[pyclass(frozen)]
pub(crate) struct Completer {
    tx: Mutex<Option<tokio::sync::oneshot::Sender<Result<WebCortexResponse, String>>>>,
}

#[pymethods]
impl Completer {
    /// Deliver a successful response. `headers` is an optional list of pairs.
    #[pyo3(signature = (status, body, content_type = "application/json".to_string(), headers = None))]
    fn complete(
        &self,
        status: u16,
        body: &[u8],
        content_type: String,
        headers: Option<Vec<(String, String)>>,
    ) -> PyResult<()> {
        self.send_response(status, bytes::Bytes::copy_from_slice(body), content_type, headers.unwrap_or_default())
    }

    /// Deliver a handler failure. The message reaches the client as a 500 and
    /// the log as an error; the Python side is responsible for deciding how
    /// much of the traceback is safe to include.
    fn fail(&self, message: String) -> PyResult<()> {
        self.send(Err(message))
    }

    /// True once nobody is waiting for this response: the request timed out
    /// or the client went away. An actuator queued that long is not started.
    fn abandoned(&self) -> bool {
        self.tx
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .as_ref()
            .is_none_or(|tx| tx.is_closed())
    }
}

/// The emergency stop, handed to Python with each actuator call so the
/// dispatcher can check it as the handler starts rather than when it queued.
#[pyclass]
pub(crate) struct ActuatorGate {
    gate: webcortex_core::bridge::HaltGate,
}

impl ActuatorGate {
    pub(crate) fn new(gate: webcortex_core::bridge::HaltGate) -> Self {
        ActuatorGate { gate }
    }
}

#[pymethods]
impl ActuatorGate {
    /// The 423 message while the stop is engaged, else `None`.
    fn refusal(&self) -> Option<String> {
        self.gate.refusal()
    }
}

/// Why `name: value` cannot be sent as an HTTP header, if it cannot: an empty
/// or non-token name, or a value with a control character (CR/LF would split
/// the response).
fn header_problem(name: &str, value: &str) -> Option<&'static str> {
    let token = |c: char| c.is_ascii_alphanumeric() || "!#$%&'*+-.^_`|~".contains(c);
    if name.is_empty() || !name.chars().all(token) {
        return Some("the name is not a valid header name");
    }
    if value.chars().any(|c| c.is_control() && c != '\t' && (c as u32) < 0x80) {
        return Some("the value contains a control character");
    }
    None
}

impl Completer {
    pub(crate) fn new(tx: tokio::sync::oneshot::Sender<Result<WebCortexResponse, String>>) -> Self {
        Completer { tx: Mutex::new(Some(tx)) }
    }

    /// `complete`, for callers that already hold Rust values (`_core.deliver`).
    pub(crate) fn send_response(
        &self,
        status: u16,
        body: bytes::Bytes,
        content_type: String,
        headers: Vec<(String, String)>,
    ) -> PyResult<()> {
        // Checked here as well as in `_bridge._encode`, because anything that
        // reaches the HTTP layer invalid becomes a bare-text 500 with no code
        // and no clue which handler produced it. Refusing here raises in the
        // Python caller, which then fails the request with the reason.
        if !(100..=599).contains(&status) {
            return Err(PyValueError::new_err(format!(
                "invalid HTTP status {status}: a response status is from 100 to 599"
            )));
        }
        let mut hs = Vec::with_capacity(headers.len() + 1);
        hs.push(("content-type".to_string(), content_type));
        hs.extend(headers);
        for (name, value) in &hs {
            if let Some(problem) = header_problem(name, value) {
                return Err(PyValueError::new_err(format!("response header {name:?}: {problem}")));
            }
        }
        self.send(Ok(WebCortexResponse { status, headers: hs, body }))
    }

    fn send(&self, value: Result<WebCortexResponse, String>) -> PyResult<()> {
        let mut guard = self
            .tx
            .lock()
            .map_err(|_| PyRuntimeError::new_err("completer lock poisoned"))?;
        match guard.take() {
            Some(tx) => {
                // The receiver is gone if the client disconnected first; that is
                // normal, not an error worth propagating into Python.
                let _ = tx.send(value);
                Ok(())
            }
            None => Err(PyRuntimeError::new_err(
                "completer already used; a handler resolved its request twice",
            )),
        }
    }
}

/// One interpreter thread state per runtime thread, kept for the thread's life.
///
/// `Python::attach` on a thread that has no thread state creates one, and the
/// matching release destroys it again. Each tokio thread used to pay that on
/// every request it handed to Python: about 3 µs on a GIL build, and on
/// free-threaded 3.14t most of the cost of a Python route (2.9.1 served a
/// small-dict route at 6.5k req/s there against 47.7k on the GIL build).
/// Creating the state once when the thread starts and leaving it detached makes
/// each later attach a resume instead.
mod thread_state {
    use pyo3::ffi;
    use std::cell::Cell;

    thread_local! {
        static KEPT: Cell<*mut ffi::PyThreadState> = const { Cell::new(std::ptr::null_mut()) };
    }

    pub(crate) fn finalizing() -> bool {
        // SAFETY (both FFI branches): the functions only read interpreter-global state.
        #[cfg(Py_3_13)]
        return unsafe { ffi::Py_IsFinalizing() } != 0;
        #[cfg(all(not(Py_3_13), not(windows)))]
        {
            unsafe extern "C" {
                fn _Py_IsFinalizing() -> std::ffi::c_int;
            }
            unsafe { _Py_IsFinalizing() != 0 }
        }
        // python312.dll does not export `_Py_IsFinalizing` (the public
        // `Py_IsFinalizing` arrived in 3.13), so on Windows 3.12 an `atexit`
        // hook sets this flag: it runs just before finalization starts, which
        // is the safe side for "do not attach again".
        #[cfg(all(not(Py_3_13), windows))]
        {
            EXITING.load(std::sync::atomic::Ordering::Acquire)
        }
    }

    #[cfg(all(not(Py_3_13), windows))]
    pub(crate) static EXITING: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

    /// Registered with `atexit` on Windows 3.12 (see [`finalizing`]).
    #[cfg(all(not(Py_3_13), windows))]
    #[pyo3::pyfunction]
    pub(crate) fn _mark_exiting() {
        EXITING.store(true, std::sync::atomic::Ordering::Release);
    }

    /// `on_thread_start`: create this thread's state, then detach from it.
    pub(crate) fn keep() {
        // SAFETY: a runtime thread starts detached, so `PyGILState_Ensure`
        // creates a fresh state and attaches it; `PyEval_SaveThread` detaches
        // again and leaves the gilstate counter at one, which is what keeps the
        // state alive across later attach/release pairs on this thread.
        unsafe {
            if ffi::Py_IsInitialized() == 0 || finalizing() {
                return;
            }
            let _ = ffi::PyGILState_Ensure();
            KEPT.with(|kept| kept.set(ffi::PyEval_SaveThread()));
        }
    }

    /// `on_thread_stop`: delete the state, so a runtime thread that exits (an
    /// idle blocking-pool thread, or every thread when the runtime is dropped)
    /// does not leave it behind. Left in place once the interpreter is
    /// finalizing, when attaching is no longer possible.
    pub(crate) fn release() {
        let tstate = KEPT.with(|kept| kept.replace(std::ptr::null_mut()));
        if tstate.is_null() {
            return;
        }
        // SAFETY: `tstate` is this thread's own state from `keep`, currently
        // detached. Re-attaching it and releasing the gilstate counter `keep`
        // took drops the counter to zero, which clears and deletes the state.
        unsafe {
            if ffi::Py_IsInitialized() == 0 || finalizing() {
                return;
            }
            ffi::PyEval_RestoreThread(tstate);
            ffi::PyGILState_Release(ffi::PyGILState_STATE::PyGILState_UNLOCKED);
        }
    }
}

/// The multi-threaded runtime `serve` and `eval_call` run on: every thread
/// keeps one interpreter thread state (see [`thread_state`]).
fn python_runtime() -> PyResult<tokio::runtime::Runtime> {
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .on_thread_start(thread_state::keep)
        .on_thread_stop(thread_state::release)
        .build()
        .map_err(|e| PyRuntimeError::new_err(format!("tokio runtime: {e}")))
}

/// Bridges [`PyBridge`] onto the native dispatcher (`dispatch.rs`), which the
/// Python `Dispatcher` holds as `_native`. Nothing here attaches to the
/// interpreter in steady state: requests and behaviour runs are queued for
/// pool threads, which do all the Python work.
struct PythonBridge {
    dispatch: Arc<dispatch::Shared>,
    workers: usize,
}

/// A reply still to come from a Python handler, holding the agent-surface
/// call's tool slot (decision D3): if the caller stops waiting (its timeout),
/// the wait moves to a task that keeps the slot until the handler answers, since
/// a Python thread cannot be stopped and `max_concurrent` must bound running code.
struct Pending<T: Send + 'static> {
    rx: Option<tokio::sync::oneshot::Receiver<T>>,
    hold: Option<Arc<webcortex_core::surface::SlotHold>>,
    code: fn(&T) -> Option<String>,
}

impl<T: Send + 'static> Pending<T> {
    fn new(rx: tokio::sync::oneshot::Receiver<T>, code: fn(&T) -> Option<String>) -> Self {
        Pending { rx: Some(rx), hold: webcortex_core::surface::current_hold(), code }
    }

    async fn wait(mut self) -> Result<T, tokio::sync::oneshot::error::RecvError> {
        let result = match self.rx.as_mut() {
            Some(rx) => rx.await,
            None => unreachable!("waited once"),
        };
        self.rx = None; // answered: nothing left to hold for
        result
    }
}

impl<T: Send + 'static> Drop for Pending<T> {
    fn drop(&mut self) {
        let (Some(rx), Some(hold)) = (self.rx.take(), self.hold.take()) else { return };
        if let Ok(rt) = tokio::runtime::Handle::try_current() {
            let code = self.code;
            rt.spawn(async move {
                if let Ok(value) = rx.await {
                    hold.finished(code(&value));
                }
                drop(hold);
            });
        }
    }
}

fn reply_code(r: &Result<WebCortexResponse, String>) -> Option<String> {
    match r {
        Ok(res) if res.status < 400 => None,
        Ok(res) => Some(res.error_code().unwrap_or_else(|| format!("HTTP {}", res.status))),
        Err(_) => Some("WC002".into()),
    }
}

fn value_code(r: &Result<serde_json::Value, String>) -> Option<String> {
    r.as_ref().err().map(|_| "WC002".to_string())
}

impl PythonBridge {
    /// For `serve` and `eval_call`: the dispatcher must be `_bridge.Dispatcher`.
    fn new(dispatcher: &Bound<'_, PyAny>, workers: usize) -> PyResult<Self> {
        let native = dispatcher
            .getattr("_native")
            .and_then(|n| n.cast_into::<dispatch::NativeDispatcher>().map_err(PyErr::from))
            .map_err(|_| PyValueError::new_err("the dispatcher must be a webcortex._bridge.Dispatcher"))?;
        Ok(PythonBridge { dispatch: native.get().shared.clone(), workers })
    }

    fn submit<'a>(
        &'a self,
        handler: u32,
        req: WebCortexRequest,
        gate: Option<webcortex_core::bridge::HaltGate>,
    ) -> futures::future::BoxFuture<'a, Result<WebCortexResponse, String>> {
        let (tx, rx) = tokio::sync::oneshot::channel();
        dispatch::submit_http(&self.dispatch, handler as usize, req, gate, tx);
        let pending = Pending::new(rx, reply_code);
        Box::pin(async move {
            match pending.wait().await {
                Ok(result) => result,
                Err(_) => Err("Python handler dropped the request without responding".to_string()),
            }
        })
    }
}

impl PyBridge for PythonBridge {
    fn call<'a>(
        &'a self,
        handler: u32,
        req: WebCortexRequest,
    ) -> futures::future::BoxFuture<'a, Result<WebCortexResponse, String>> {
        self.submit(handler, req, None)
    }

    fn call_actuator<'a>(
        &'a self,
        handler: u32,
        req: WebCortexRequest,
        gate: webcortex_core::bridge::HaltGate,
    ) -> futures::future::BoxFuture<'a, Result<WebCortexResponse, String>> {
        self.submit(handler, req, Some(gate))
    }

    #[allow(clippy::too_many_arguments)]
    fn call_behaviour<'a>(
        &'a self,
        app: Arc<App>,
        def: webcortex_core::manifest::BehaviourDef,
        input: serde_json::Value,
        principal: webcortex_core::auth::Principal,
        depth: u32,
        budget: Arc<webcortex_core::agent::SharedBudget>,
        trace: Option<webcortex_core::trace::TraceCtx>,
    ) -> futures::future::BoxFuture<'a, Result<serde_json::Value, String>> {
        let (tx, rx) = tokio::sync::oneshot::channel();
        // Captured here, on a tokio thread. The behaviour later runs on a Python
        // worker thread and uses this handle to re-enter the runtime.
        let handle = tokio::runtime::Handle::current();
        // No call the behaviour makes may wait longer than its route may run,
        // nor once nobody is waiting for the run: `waiting` is held by the
        // future returned below, so a request timeout or a caller that gives
        // up drops it, and every wait in the behaviour then ends.
        let limit = std::time::Duration::from_secs(
            app.manifest.server.agent_timeout_secs.max(app.manifest.server.request_timeout_secs).max(1),
        );
        let (waiting, caller) = tokio::sync::watch::channel(());
        // The context is plain Rust; it becomes a Python object on the
        // behaviour thread.
        let ctx = BehaviourContext::new(
            app.clone(),
            handle,
            principal,
            app.provider().clone(),
            uuid::Uuid::new_v4().to_string(),
            def.name.clone(),
            def.tools.clone(),
            def.context.clone(),
            def.max_steps,
            def.token_budget,
            def.model.clone(),
            def.max_tokens,
            def.temperature,
            def.reasoning.clone(),
            depth,
            budget,
            input.clone(),
            def.options.clone(),
            trace,
            limit,
            caller,
        )
        // A run started at the edge of a surface call (depth 1: the
        // behaviour's own calls are one deeper than its route) reports
        // `ctx.progress` to the caller that asked; nested runs never do.
        .with_progress(if depth == 1 { webcortex_core::surface::current_progress() } else { None });
        // Admitted here, without attaching: past the cap it is refused at once
        // with the WC215 text the Python dispatcher made.
        let admitted = dispatch::submit_behaviour(&self.dispatch, def.handler as usize, ctx, input, tx);
        let pending = Pending::new(rx, value_code);

        Box::pin(async move {
            let _waiting = waiting;
            admitted?;
            match pending.wait().await {
                Ok(result) => result,
                Err(_) => Err("behaviour dropped without producing a result".to_string()),
            }
        })
    }

    fn workers(&self) -> usize {
        self.workers
    }
}

/// Resolves a behaviour run with a JSON value rather than an HTTP response.
#[pyclass]
pub(crate) struct ValueCompleter {
    tx: Mutex<Option<tokio::sync::oneshot::Sender<Result<serde_json::Value, String>>>>,
}

#[pymethods]
impl ValueCompleter {
    fn complete(&self, value: &Bound<'_, PyAny>) -> PyResult<()> {
        let json = py_to_json(value)?;
        self.send(Ok(json))
    }

    fn fail(&self, message: String) -> PyResult<()> {
        self.send(Err(message))
    }
}

impl ValueCompleter {
    pub(crate) fn new(tx: tokio::sync::oneshot::Sender<Result<serde_json::Value, String>>) -> Self {
        ValueCompleter { tx: Mutex::new(Some(tx)) }
    }

    fn send(&self, value: Result<serde_json::Value, String>) -> PyResult<()> {
        let mut guard = self
            .tx
            .lock()
            .map_err(|_| PyRuntimeError::new_err("completer lock poisoned"))?;
        match guard.take() {
            Some(tx) => {
                let _ = tx.send(value);
                Ok(())
            }
            None => Err(PyRuntimeError::new_err("behaviour completed twice")),
        }
    }
}

/// Wait, at most `timeout_ms`, for log lines already produced to be written
/// (the writer thread is a daemon; Python calls this at exit).
#[pyfunction]
#[pyo3(signature = (timeout_ms = 1000))]
fn flush_logs(py: Python<'_>, timeout_ms: u64) {
    py.detach(|| webcortex_core::logpipe::flush(std::time::Duration::from_millis(timeout_ms)));
}

/// The process-wide refusal budget (logpipe): `None` to suppress a line of
/// `kind`, else how many of its kind were suppressed since the last one.
#[pyfunction]
fn log_refusal(kind: &str) -> Option<u64> {
    webcortex_core::logpipe::refusal(kind)
}

/// Register a secret value with the runtime's result hygiene, process-wide: Python calls it
/// when a secret is loaded or reloaded (a rotated `NAME_FILE`), so results stop showing it.
#[pyfunction]
fn register_secret(name: &str, value: &str) {
    webcortex_core::hygiene::register(name, value);
}

/// Hand `text` (one or more lines) to the stderr writer thread; never waits.
#[pyfunction]
fn log_line(text: &str) {
    use std::io::Write as _;
    let mut line = text.to_string();
    if !line.ends_with('\n') {
        line.push('\n');
    }
    let _ = webcortex_core::logpipe::LineSender::stderr().write(line.as_bytes());
}

/// Build the app and serve forever. Blocks the calling thread with the GIL
/// released, so Python worker threads run unimpeded.
#[pyfunction]
#[pyo3(signature = (manifest_json, dispatcher, workers = 0))]
fn serve(py: Python<'_>, manifest_json: &str, dispatcher: Py<PyAny>, workers: usize) -> PyResult<()> {
    let manifest: Manifest = serde_json::from_str(manifest_json)
        .map_err(|e| PyValueError::new_err(format!("invalid manifest: {e}")))?;

    webcortex_core::init_tracing("info");

    let bridge = Arc::new(PythonBridge::new(dispatcher.bind(py), workers)?);

    py.detach(|| {
        let rt = python_runtime()?;

        rt.block_on(async move {
            let app = App::build(manifest, bridge)
                .await
                .map_err(PyRuntimeError::new_err)?;
            // `into_arc` rather than `Arc::new`: behaviours need the App's own
            // Arc in order to call tools.
            webcortex_core::server::serve(app.into_arc())
                .await
                .map_err(PyRuntimeError::new_err)
        })
    })
}

/// Validate a manifest and return the derived route/tool table without binding
/// a socket. Used by `webcortex check` and by tests.
#[pyfunction]
fn inspect_manifest(manifest_json: &str) -> PyResult<String> {
    let manifest: Manifest = serde_json::from_str(manifest_json)
        .map_err(|e| PyValueError::new_err(format!("invalid manifest: {e}")))?;
    manifest
        .validate()
        .map_err(|e| PyValueError::new_err(format!("invalid application: {e}")))?;
    // Templates are loaded and parsed exactly as a boot would, so a page whose
    // template is missing or does not parse fails the check, not only `run`.
    webcortex_core::app::load_templates(&manifest)
        .map_err(|e| PyValueError::new_err(format!("invalid application: {e}")))?;

    let report = serde_json::json!({
        "name": manifest.name,
        "routes": manifest.routes.len(),
        "native_routes": manifest.routes.iter()
            .filter(|r| !matches!(r.op, webcortex_core::manifest::Op::Python { .. }))
            .count(),
        "tools": manifest.routes.iter().filter(|r| r.tool.expose)
            .map(|r| r.tool_name()).collect::<Vec<_>>(),
        "agents": manifest.agents.iter().map(|a| &a.name).collect::<Vec<_>>(),
        "behaviours": manifest.behaviours.iter().map(|b| &b.name).collect::<Vec<_>>(),
        "flows": manifest.flows.iter().map(|f| &f.name).collect::<Vec<_>>(),
        "contexts": manifest.contexts.iter().map(|c| &c.name).collect::<Vec<_>>(),
        // What MCP and the agent CLI would show, and what to fix first.
        "agent_surface": webcortex_core::surface::problems(&manifest),
    });
    Ok(report.to_string())
}

/// Render the OpenAPI document for a manifest without starting a server.
#[pyfunction]
fn openapi_for(manifest_json: &str) -> PyResult<String> {
    let manifest: Manifest = serde_json::from_str(manifest_json)
        .map_err(|e| PyValueError::new_err(format!("invalid manifest: {e}")))?;
    Ok(webcortex_core::openapi::generate(&manifest).to_string())
}

/// Generate a dependency-free typed TypeScript client.
#[pyfunction]
fn typescript_client(manifest_json: &str) -> PyResult<String> {
    let manifest: Manifest = serde_json::from_str(manifest_json)
        .map_err(|e| PyValueError::new_err(format!("invalid manifest: {e}")))?;
    manifest
        .validate()
        .map_err(|e| PyValueError::new_err(format!("invalid application: {e}")))?;
    Ok(webcortex_core::typegen::generate(&manifest))
}

/// Mint an API key suitable for handing to a client.
#[pyfunction]
fn generate_api_key() -> String {
    webcortex_core::auth::generate_api_key()
}

/// One model completion, outside any server, using the app's model
/// configuration (aliases, providers) and the process environment.
///
/// This is what `webcortex evolve` uses: the same resolution rules as the
/// runtime, so `model="fast"` means the same thing on the command line as it
/// does in a behaviour. Returns the text, or the JSON string of structured
/// output when `schema_json` is given.
#[pyfunction]
#[pyo3(signature = (manifest_json, model, system, prompt, schema_json = None, max_tokens = 8192))]
fn ask_model(
    py: Python<'_>,
    manifest_json: &str,
    model: &str,
    system: &str,
    prompt: &str,
    schema_json: Option<&str>,
    max_tokens: u32,
) -> PyResult<String> {
    let manifest: Manifest = serde_json::from_str(manifest_json)
        .map_err(|e| PyValueError::new_err(format!("invalid manifest: {e}")))?;
    let schema: Option<serde_json::Value> = match schema_json {
        Some(s) => Some(serde_json::from_str(s).map_err(|e| PyValueError::new_err(format!("invalid schema: {e}")))?),
        None => None,
    };
    let model = model.to_string();
    let system = system.to_string();
    let prompt = prompt.to_string();

    py.detach(|| {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
            .map_err(|e| PyRuntimeError::new_err(format!("tokio runtime: {e}")))?;
        rt.block_on(async move {
            use webcortex_core::agent::provider::{CompletionRequest, ModelProvider};
            use webcortex_core::agent::{Conversation, Message, ToolSpec};

            let registry = webcortex_core::agent::ProviderRegistry::from_env(&manifest.models);
            let def = webcortex_core::manifest::AgentDef {
                name: "webcortex-cli".into(),
                description: String::new(),
                model,
                system,
                tools: Vec::new(),
                max_steps: Some(1),
                token_budget: None,
                max_tool_calls: None,
                max_seconds: None,
                scopes: Vec::new(),
                temperature: None,
                reasoning: None,
                max_tokens,
                handoffs: Vec::new(),
                context: Vec::new(),
                cache: false,
                policy: Default::default(),
                options: Default::default(),
                output_schema: None,
                betas: Vec::new(),
            };
            let mut conversation = Conversation {
                messages: vec![Message { role: "user".into(), content: serde_json::json!(prompt) }],
            };
            let tools: Vec<ToolSpec> = match &schema {
                Some(s) => vec![ToolSpec {
                    name: "respond".into(),
                    description: "Respond in the required shape.".into(),
                    input_schema: s.clone(),
                }],
                None => Vec::new(),
            };
            let ask = |conversation: &Conversation| {
                let conversation = conversation.clone();
                let (def, tools, registry, forced) = (&def, &tools, &registry, schema.as_ref().map(|_| "respond"));
                async move {
                    let req = CompletionRequest { agent: def, conversation: &conversation, tools, force_tool: forced, system_suffix: "" };
                    let res = registry.complete(&req).await.map_err(PyRuntimeError::new_err)?;
                    match res.refusal_error() {
                        Some(e) => Err(PyRuntimeError::new_err(e)),
                        None => Ok(res),
                    }
                }
            };
            let mut res = ask(&conversation).await?;
            // A model that refuses a forced tool_choice was asked to call
            // `respond`; answered in text, it is asked once more (WC329 after).
            if schema.is_some() && res.skipped_unforced("respond") {
                conversation.messages.extend(webcortex_core::agent::correction_turns(
                    &res,
                    &webcortex_core::agent::provider::call_the_tool_now("respond"),
                ));
                res = ask(&conversation).await?;
                if res.skipped_unforced("respond") {
                    return Err(PyRuntimeError::new_err(webcortex_core::agent::provider::not_called_message("respond", &res.model)));
                }
            }
            if schema.is_some() {
                let value = res
                    .tool_calls
                    .iter()
                    .find(|c| c.name == "respond")
                    .map(|c| c.arguments.clone())
                    .or_else(|| if res.unforced { None } else { webcortex_core::agent::recover_json(&res.text) })
                    .ok_or_else(|| PyRuntimeError::new_err(format!(
                        "model did not return structured output; it said: {}", res.text
                    )))?;
                return Ok(value.to_string());
            }
            Ok(res.text)
        })
    })
}

/// Run one eval: build the app, call one of its tools in-process as the
/// principal `eval` holding `scopes`, and return what happened as JSON.
///
/// `mode` chooses where model responses come from: `"live"` asks the app's
/// providers (or the fake one under `WEBCORTEX_FAKE_PROVIDER`), `"record"`
/// does the same and returns the responses as a cassette, and `"replay"`
/// answers from `cassette_json` with no network. Tools always run for real.
///
/// Nothing is bound to a port. The result is
/// `{"status", "body", "error", "duration_ms", "usage", "trace", "cassette"?,
/// "replay"?}`: `status` and `body` are the HTTP status and JSON body the tool's
/// route produced, and `error` is set instead when the call could not be made.
/// An unreadable cassette or an unknown mode raises `ValueError` (`WC320`).
#[pyfunction]
#[pyo3(signature = (manifest_json, dispatcher, workers, tool, args_json, scopes, mode = "live", cassette_json = None))]
#[allow(clippy::too_many_arguments)]
fn eval_call(
    py: Python<'_>,
    manifest_json: &str,
    dispatcher: Py<PyAny>,
    workers: usize,
    tool: &str,
    args_json: &str,
    scopes: Vec<String>,
    mode: &str,
    cassette_json: Option<&str>,
) -> PyResult<String> {
    use webcortex_core::agent::replay::{FingerprintScope, RecordingProvider, ReplayProvider};

    let manifest: Manifest = serde_json::from_str(manifest_json)
        .map_err(|e| PyValueError::new_err(format!("invalid manifest: {e}")))?;
    let args: serde_json::Value = serde_json::from_str(args_json)
        .map_err(|e| PyValueError::new_err(format!("WC320: the eval's input is not JSON: {e}")))?;
    let replayer = match (mode, cassette_json) {
        ("replay", Some(text)) => {
            let cassette: serde_json::Value = serde_json::from_str(text)
                .map_err(|e| PyValueError::new_err(format!("WC320: the cassette is not valid JSON: {e}")))?;
            Some(Arc::new(
                ReplayProvider::from_cassette(&cassette).map_err(|e| PyValueError::new_err(format!("WC320: {e}")))?,
            ))
        }
        ("replay", None) => return Err(PyValueError::new_err("WC320: replay needs a cassette")),
        ("live" | "record", _) => None,
        (other, _) => {
            return Err(PyValueError::new_err(format!(
                "WC320: unknown eval mode {other:?}; use live, record or replay"
            )));
        }
    };
    let record = mode == "record";
    let tool = tool.to_string();

    // Quiet by default: an eval run prints a report, not a server log.
    webcortex_core::init_tracing("error");
    let bridge = Arc::new(PythonBridge::new(dispatcher.bind(py), workers)?);

    py.detach(|| {
        let rt = python_runtime()?;
        rt.block_on(async move {
            // Prefixed as `check` and `run` prefix it, so the eval reports
            // WC101 for an app that cannot boot (through 2.9.0 it was WC001,
            // an internal error, with a hint pointing at a server log).
            let app = App::build(manifest, bridge)
                .await
                .map_err(|e| PyRuntimeError::new_err(format!("invalid application: {e}")))?;
            // Both sides fingerprint against the app's aliases, provider options and contexts.
            let scope = FingerprintScope::of(&app);
            if let Some(r) = &replayer {
                r.set_scope(scope.clone());
            }
            let recorder = record.then(|| Arc::new(RecordingProvider::new(app.provider().clone()).with_scope(scope)));
            let app = match (&recorder, &replayer) {
                (Some(r), _) => app.with_provider(r.clone()),
                (None, Some(r)) => app.with_provider(r.clone()),
                (None, None) => app,
            };
            let limit = std::time::Duration::from_secs(
                app.manifest.server.agent_timeout_secs.max(app.manifest.server.request_timeout_secs).max(1),
            );
            let app = app.into_arc();
            let principal = webcortex_core::Principal {
                id: "eval".into(),
                kind: webcortex_core::PrincipalKind::ApiKey,
                scopes,
                claims: Default::default(),
            };
            let started = std::time::Instant::now();
            let call = app.tool_response(&tool, &args, &principal, 0, None, None);
            let outcome = match tokio::time::timeout(limit, call).await {
                Ok(outcome) => outcome,
                Err(_) => Err(format!("the eval did not finish within {} s", limit.as_secs())),
            };
            let mut out = serde_json::json!({
                "duration_ms": started.elapsed().as_millis() as u64,
                "usage": app.ledger().snapshot(|m| app.registry().price_for(m)),
                "trace": app.tracer().latest().and_then(|id| app.tracer().get(&id)),
            });
            match outcome {
                Ok(res) => {
                    out["status"] = serde_json::json!(res.status);
                    out["body"] = res.json_value();
                    out["error"] = serde_json::Value::Null;
                }
                Err(e) => {
                    out["status"] = serde_json::Value::Null;
                    out["body"] = serde_json::Value::Null;
                    out["error"] = serde_json::json!(e);
                }
            }
            if let Some(r) = &recorder {
                out["cassette"] = r.cassette();
            }
            if let Some(r) = &replayer {
                out["replay"] = r.stats();
            }
            Ok(out.to_string())
        })
    })
}

/// The error catalogue as JSON: `[{code, title, category, status, hint}]`.
/// The Rust table is the single source; `webcortex explain` reads it here.
#[pyfunction]
fn error_catalogue() -> String {
    webcortex_core::errors::catalogue_json().to_string()
}

/// How every model the app names would resolve right now, from the manifest
/// and the environment, without calling anything: the runtime's own routing,
/// so `webcortex doctor` reports exactly the error a run would fail with.
#[pyfunction]
fn diagnose_models(manifest_json: &str, models: Vec<String>) -> PyResult<String> {
    let manifest: Manifest = serde_json::from_str(manifest_json)
        .map_err(|e| PyValueError::new_err(format!("invalid manifest: {e}")))?;
    let registry = webcortex_core::ProviderRegistry::from_env(&manifest.models);
    let out: Vec<serde_json::Value> = models.iter().map(|m| registry.diagnose(m)).collect();
    Ok(serde_json::json!({"fake": registry.describe()["fake"], "models": out}).to_string())
}

// `gil_used = false` marks this extension as free-threading compatible, which is
// what lets CPython 3.13+/3.14 skip re-enabling the GIL when it is imported.
#[pymodule(gil_used = false)]
fn _core(py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    #[cfg(all(not(Py_3_13), windows))]
    py.import("atexit")?.call_method1("register", (wrap_pyfunction!(thread_state::_mark_exiting, m)?,))?;
    m.add_class::<Completer>()?;
    m.add_class::<ValueCompleter>()?;
    m.add_class::<BehaviourContext>()?;
    m.add_class::<pool::Pool>()?;
    m.add_class::<local::LocalApp>()?;
    m.add_class::<request::Request>()?;
    m.add_function(wrap_pyfunction!(request::_native_request, m)?)?;
    m.add_class::<bind::Binder>()?;
    m.add_class::<dispatch::NativeDispatcher>()?;
    m.add_function(wrap_pyfunction!(dispatch::_runtime_attaches, m)?)?;
    m.add_function(wrap_pyfunction!(coerce::coerce_planned, m)?)?;
    m.add("BehaviourHalted", py.get_type::<BehaviourHalted>())?;
    m.add_function(wrap_pyfunction!(encode::encode_response, m)?)?;
    m.add_function(wrap_pyfunction!(encode::deliver, m)?)?;
    m.add("ENCODER_MAX_DEPTH", encode::MAX_DEPTH)?;
    m.add_function(wrap_pyfunction!(serve, m)?)?;
    m.add_function(wrap_pyfunction!(flush_logs, m)?)?;
    m.add_function(wrap_pyfunction!(log_refusal, m)?)?;
    m.add_function(wrap_pyfunction!(log_line, m)?)?;
    m.add_function(wrap_pyfunction!(register_secret, m)?)?;
    m.add_function(wrap_pyfunction!(inspect_manifest, m)?)?;
    m.add_function(wrap_pyfunction!(openapi_for, m)?)?;
    m.add_function(wrap_pyfunction!(typescript_client, m)?)?;
    m.add_function(wrap_pyfunction!(generate_api_key, m)?)?;
    m.add_function(wrap_pyfunction!(ask_model, m)?)?;
    m.add_function(wrap_pyfunction!(eval_call, m)?)?;
    m.add_function(wrap_pyfunction!(error_catalogue, m)?)?;
    m.add_function(wrap_pyfunction!(diagnose_models, m)?)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}
