//! `_core.LocalApp`: an app built in this process for an in-process agent
//! surface — the test client, the agent CLI and the stdio MCP server.
//!
//! It owns a runtime and one [`App`], built once and kept, and speaks MCP
//! JSON-RPC to it through the same [`webcortex_core::mcp`] handler the HTTP
//! endpoint uses, so every call goes through [`webcortex_core::surface`].
//! Nothing is bound to a port.
//!
//! The app is built *in-process* ([`App::into_in_process`]) unless
//! `actuators=True` (tests only): permanently halted, because the emergency
//! stop that governs actuators lives in the served app, in another process.
//!
//! Locking: every method blocks only inside `py.detach`; the runtime is never
//! dropped while attached (its threads re-attach to release their thread
//! states as they stop).

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use serde_json::{Value, json};
use std::sync::{Arc, Mutex};
use webcortex_core::auth::Principal;
use webcortex_core::mcp;
use webcortex_core::surface::{ProgressSink, Surface};
use webcortex_core::{App, Manifest};

pub(crate) struct Inner {
    pub(crate) rt: Option<tokio::runtime::Runtime>,
    pub(crate) app: Arc<App>,
}

impl Inner {
    pub(crate) fn rt(&self) -> &tokio::runtime::Runtime {
        self.rt.as_ref().expect("runtime present until drop")
    }
}

impl Drop for Inner {
    fn drop(&mut self) {
        // Possibly attached (garbage collection): never wait for the
        // runtime's threads here, they may need the interpreter to stop.
        if let Some(rt) = self.rt.take() {
            rt.shutdown_background();
        }
    }
}

#[pyclass(frozen)]
pub(crate) struct LocalApp {
    inner: Mutex<Option<Arc<Inner>>>,
}

impl LocalApp {
    pub(crate) fn inner(&self) -> PyResult<Arc<Inner>> {
        self.inner
            .lock()
            .map_err(|_| PyRuntimeError::new_err("LocalApp lock poisoned"))?
            .clone()
            .ok_or_else(|| PyRuntimeError::new_err("this LocalApp is closed"))
    }
}

pub(crate) fn principal_from(json_text: Option<&str>) -> PyResult<Principal> {
    match json_text {
        None => Ok(Principal::anonymous()),
        Some(t) => serde_json::from_str(t).map_err(|e| PyValueError::new_err(format!("invalid principal: {e}"))),
    }
}

#[pymethods]
impl LocalApp {
    #[new]
    #[pyo3(signature = (manifest_json, dispatcher, workers, *, mode = "live", cassette_json = None, actuators = false))]
    fn new(
        py: Python<'_>,
        manifest_json: &str,
        dispatcher: Py<PyAny>,
        workers: usize,
        mode: &str,
        cassette_json: Option<&str>,
        actuators: bool,
    ) -> PyResult<Self> {
        use webcortex_core::agent::replay::{FingerprintScope, RecordingProvider, ReplayProvider};

        let manifest: Manifest = serde_json::from_str(manifest_json)
            .map_err(|e| PyValueError::new_err(format!("invalid manifest: {e}")))?;
        let replayer = match (mode, cassette_json) {
            ("replay", Some(text)) => {
                let cassette: Value = serde_json::from_str(text)
                    .map_err(|e| PyValueError::new_err(format!("WC320: the cassette is not valid JSON: {e}")))?;
                Some(Arc::new(
                    ReplayProvider::from_cassette(&cassette).map_err(|e| PyValueError::new_err(format!("WC320: {e}")))?,
                ))
            }
            ("replay", None) => return Err(PyValueError::new_err("WC320: replay needs a cassette")),
            ("live" | "record", _) => None,
            (other, _) => {
                return Err(PyValueError::new_err(format!("WC320: unknown mode {other:?}; use live, record or replay")));
            }
        };
        let record = mode == "record";
        let bridge = Arc::new(crate::PythonBridge::new(dispatcher.bind(py), workers)?);
        py.detach(|| {
            let rt = crate::python_runtime()?;
            let app = rt.block_on(async {
                let app = App::build(manifest, bridge)
                    .await
                    .map_err(|e| PyRuntimeError::new_err(format!("invalid application: {e}")))?;
                let scope = FingerprintScope::of(&app);
                if let Some(r) = &replayer {
                    r.set_scope(scope.clone());
                }
                let app = match (record, &replayer) {
                    (true, _) => {
                        let recorder = Arc::new(RecordingProvider::new(app.provider().clone()).with_scope(scope));
                        app.with_provider(recorder)
                    }
                    (false, Some(r)) => app.with_provider(r.clone()),
                    (false, None) => app,
                };
                let app = if actuators { app } else { app.into_in_process() };
                Ok::<_, PyErr>(app.into_arc())
            });
            match app {
                Ok(app) => Ok(LocalApp { inner: Mutex::new(Some(Arc::new(Inner { rt: Some(rt), app }))) }),
                Err(e) => {
                    rt.shutdown_timeout(std::time::Duration::from_secs(1));
                    Err(e)
                }
            }
        })
    }

    /// Answer one MCP JSON-RPC body as `principal_json` (anonymous when
    /// `None`). Returns `{"status", "body", "notifications"}`: `body` is the
    /// JSON-RPC answer (`null` for a notification) and `notifications` the
    /// progress notifications the call sent, in order.
    #[pyo3(signature = (body, principal_json = None))]
    fn mcp(&self, py: Python<'_>, body: &[u8], principal_json: Option<&str>) -> PyResult<String> {
        let inner = self.inner()?;
        let caller = principal_from(principal_json)?;
        let body = body.to_vec();
        py.detach(move || {
            let notes: Arc<Mutex<Vec<Value>>> = Arc::default();
            let sink_notes = notes.clone();
            let factory = move |token: &Value| -> Option<ProgressSink> {
                let token = token.clone();
                let notes = sink_notes.clone();
                Some(ProgressSink::new(move |p| {
                    notes
                        .lock()
                        .unwrap_or_else(|e| e.into_inner())
                        .push(webcortex_core::surface::progress_notification(&token, &p));
                }))
            };
            let mut conn = mcp::Conn::local(&caller, Surface::Local);
            conn.progress = Some(&factory);
            let answer = inner.rt().block_on(mcp::process(&inner.app, &body, &conn));
            let notifications = std::mem::take(&mut *notes.lock().unwrap_or_else(|e| e.into_inner()));
            Ok(json!({"status": answer.status, "body": answer.body, "notifications": notifications}).to_string())
        })
    }

    /// Authenticate `headers_json` (an object of lower-case header names)
    /// with the app's own authenticator. A credential it refuses raises
    /// `ValueError("WC603: ...")`; no credential is the anonymous principal
    /// with the app's anonymous scopes.
    fn authenticate(&self, py: Python<'_>, headers_json: &str) -> PyResult<String> {
        let inner = self.inner()?;
        let headers: std::collections::BTreeMap<String, String> = serde_json::from_str(headers_json)
            .map_err(|e| PyValueError::new_err(format!("headers must be a JSON object of strings: {e}")))?;
        py.detach(|| match inner.app.authenticator.authenticate(&headers) {
            Ok(p) => Ok(serde_json::to_string(&p).unwrap_or_default()),
            Err(e) => Err(PyValueError::new_err(format!("WC603: {}", e.message()))),
        })
    }

    /// What calling `name` with `args_json` would do, without calling it.
    #[pyo3(signature = (name, args_json, principal_json = None))]
    fn preflight(&self, py: Python<'_>, name: &str, args_json: &str, principal_json: Option<&str>) -> PyResult<String> {
        let inner = self.inner()?;
        let caller = principal_from(principal_json)?;
        let args: Value = serde_json::from_str(args_json).map_err(|e| PyValueError::new_err(format!("arguments: {e}")))?;
        py.detach(|| Ok(webcortex_core::surface::preflight(&inner.app, name, &args, &caller).to_json().to_string()))
    }

    /// Serve MCP over stdio on `in_fd` / `out_fd` as `principal_json` until
    /// the input ends; returns a JSON summary. The descriptors (on Windows,
    /// OS handles) must be the caller's own duplicates: this takes ownership
    /// and closes them. Logs go to stderr.
    #[pyo3(signature = (in_fd, out_fd, principal_json = None))]
    fn serve_stdio(&self, py: Python<'_>, in_fd: i64, out_fd: i64, principal_json: Option<&str>) -> PyResult<String> {
        let inner = self.inner()?;
        let caller = principal_from(principal_json)?;
        webcortex_core::init_tracing_stderr("warn");
        let input = owned_file(in_fd)?;
        let output = owned_file(out_fd)?;
        py.detach(move || {
            let app = inner.app.clone();
            let summary = inner
                .rt()
                .block_on(async move {
                    webcortex_core::mcp::stdio::serve(
                        app,
                        tokio::fs::File::from_std(input),
                        tokio::fs::File::from_std(output),
                        caller,
                    )
                    .await
                })
                .map_err(|e| PyRuntimeError::new_err(format!("stdio transport failed: {e}")))?;
            webcortex_core::logpipe::flush(std::time::Duration::from_secs(1));
            Ok(json!({"requests": summary.requests, "cancelled": summary.cancelled,
                      "abandoned": summary.abandoned})
            .to_string())
        })
    }

    /// Whether this app refuses actuators (built in-process).
    #[getter]
    fn in_process(&self) -> PyResult<bool> {
        Ok(self.inner()?.app.is_in_process())
    }

    /// Stop the runtime. Calls in flight finish first (up to a second).
    fn close(&self, py: Python<'_>) -> PyResult<()> {
        let taken = self.inner.lock().map_err(|_| PyRuntimeError::new_err("LocalApp lock poisoned"))?.take();
        if let Some(inner) = taken {
            py.detach(move || {
                if let Ok(mut inner) = Arc::try_unwrap(inner)
                    && let Some(rt) = inner.rt.take()
                {
                    rt.shutdown_timeout(std::time::Duration::from_secs(1));
                }
            });
        }
        Ok(())
    }
}

/// A file owning the descriptor (handle, on Windows) the caller duplicated
/// for this transport.
#[cfg(unix)]
fn owned_file(fd: i64) -> PyResult<std::fs::File> {
    use std::os::fd::{FromRawFd, OwnedFd, RawFd};
    let fd = RawFd::try_from(fd).map_err(|_| PyValueError::new_err("not a file descriptor"))?;
    if fd < 0 {
        return Err(PyValueError::new_err("not a file descriptor"));
    }
    // SAFETY: the Python caller duplicated this descriptor (os.dup) for the
    // transport alone and hands over its ownership; nothing else closes it.
    Ok(std::fs::File::from(unsafe { OwnedFd::from_raw_fd(fd) }))
}

#[cfg(windows)]
fn owned_file(handle: i64) -> PyResult<std::fs::File> {
    use std::os::windows::io::{FromRawHandle, OwnedHandle, RawHandle};
    if handle == 0 || handle == -1 {
        return Err(PyValueError::new_err("not a handle"));
    }
    // SAFETY: the Python caller duplicated a descriptor for the transport
    // alone (os.dup) and passes its OS handle (msvcrt.get_osfhandle), never
    // using that descriptor again; ownership is handed over.
    Ok(std::fs::File::from(unsafe { OwnedHandle::from_raw_handle(handle as isize as RawHandle) }))
}
