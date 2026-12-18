//! Agent surfaces: the one place that turns "tool name + JSON arguments +
//! principal" into a call.
//!
//! MCP over HTTP, MCP over stdio, the in-process agent CLI and the test client
//! all come through here, so the approval gate, the scope filter, the
//! in-process actuator rule, the per-op timeout, output validation (WC326),
//! image extraction and the audit record are each written once. Nothing else
//! may dispatch a tool by name for a surface: a second path is a second place
//! for a check to be forgotten.
//!
//! Resources and prompts are ordinary routes underneath; [`read_resource`] and
//! [`get_prompt`] dispatch them through [`App::dispatch`] like any request.

use std::sync::Arc;

use crate::app::App;
use crate::auth::Principal;
use crate::http::{WebCortexRequest, WebCortexResponse};
use crate::manifest::{Approval, Op, PromptDef, ResourceDef, Route, Untrusted};
use serde_json::{Value, json};

/// Which door a call came through, recorded in the audit trail.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Surface {
    McpHttp,
    McpStdio,
    /// The in-process agent CLI and the test client.
    Local,
}

impl Surface {
    pub fn as_str(self) -> &'static str {
        match self {
            Surface::McpHttp => "mcp-http",
            Surface::McpStdio => "mcp-stdio",
            Surface::Local => "cli",
        }
    }
}

/// A progress update from a running call: agent steps, `ctx.progress(...)`
/// in a behaviour, flow steps. Carries step numbers and tool names only.
#[derive(Debug, Clone, PartialEq)]
pub struct Progress {
    pub progress: f64,
    pub total: Option<f64>,
    pub message: String,
}

/// Where a call's progress goes, when its caller asked for it: a stdio line,
/// an SSE frame, or a list in the test client. `progress` strictly increases,
/// as the spec asks; an update that would not is dropped here, once.
#[derive(Clone)]
pub struct ProgressSink(std::sync::Arc<SinkInner>);

struct SinkInner {
    emit: Box<dyn Fn(Progress) + Send + Sync>,
    last: std::sync::Mutex<Option<f64>>,
}

impl std::fmt::Debug for ProgressSink {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("ProgressSink")
    }
}

impl ProgressSink {
    pub fn new(emit: impl Fn(Progress) + Send + Sync + 'static) -> Self {
        Self(std::sync::Arc::new(SinkInner { emit: Box::new(emit), last: std::sync::Mutex::new(None) }))
    }

    /// A sink whose updates arrive on a channel (tests).
    pub fn channel() -> (Self, tokio::sync::mpsc::UnboundedReceiver<Progress>) {
        let (tx, rx) = tokio::sync::mpsc::unbounded_channel();
        (Self::new(move |p| {
            let _ = tx.send(p);
        }), rx)
    }

    pub fn send(&self, progress: f64, total: Option<f64>, message: impl Into<String>) {
        if !progress.is_finite() {
            return;
        }
        {
            let mut last = self.0.last.lock().unwrap_or_else(|p| p.into_inner());
            if last.is_some_and(|l| progress <= l) {
                return;
            }
            *last = Some(progress);
        }
        let total = total.filter(|t| t.is_finite());
        (self.0.emit)(Progress { progress, total, message: clean(&message.into()) });
    }
}

/// A progress update as an MCP `notifications/progress` message.
pub fn progress_notification(token: &Value, p: &Progress) -> Value {
    let mut params = json!({"progressToken": token, "progress": p.progress});
    if let Some(t) = p.total {
        params["total"] = json!(t);
    }
    if !p.message.is_empty() {
        params["message"] = json!(p.message);
    }
    json!({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})
}

// ---------------------------------------------------------------------------
// Honest timeouts (review round 1, decision D3)
// ---------------------------------------------------------------------------

/// How long health answers 503 before a stuck server exits (review round 4, B6).
const UNHEALTHY_WINDOW: std::time::Duration = std::time::Duration::from_secs(3);

/// Tool bodies that outlived their timeout and still hold a slot: when all
/// `capacity` slots are held by them for `grace`, the server is stuck.
#[derive(Debug)]
pub struct Stuck {
    count: std::sync::atomic::AtomicUsize,
    since: std::sync::Mutex<Option<std::time::Instant>>,
    capacity: usize,
    grace: Option<std::time::Duration>,
}

impl Stuck {
    pub fn new(capacity: usize, grace: Option<std::time::Duration>) -> Self {
        Self { count: Default::default(), since: Default::default(), capacity, grace }
    }

    /// Timed-out bodies still running.
    pub fn running(&self) -> usize {
        self.count.load(std::sync::atomic::Ordering::Acquire)
    }

    /// How long every slot has been held by timed-out bodies, if it has.
    pub fn stuck_for(&self) -> Option<std::time::Duration> {
        if self.capacity == 0 || self.running() < self.capacity {
            return None;
        }
        self.since.lock().unwrap_or_else(|p| p.into_inner()).map(|t| t.elapsed())
    }

    /// Whether the server has been stuck longer than its grace (health answers 503).
    pub fn unhealthy(&self) -> bool {
        self.grace.is_some_and(|g| self.stuck_for().is_some_and(|d| d >= g))
    }

    fn hold(self: &Arc<Self>) {
        let n = self.count.fetch_add(1, std::sync::atomic::Ordering::AcqRel) + 1;
        if self.capacity == 0 || n < self.capacity {
            return;
        }
        let mut since = self.since.lock().unwrap_or_else(|p| p.into_inner());
        if since.is_some() {
            return;
        }
        *since = Some(std::time::Instant::now());
        drop(since);
        // Every slot is held by a body that will not stop: after the grace, say so once and
        // exit with status 7, so the harness that launched the server starts a fresh one.
        if let (Some(grace), Ok(rt)) = (self.grace, tokio::runtime::Handle::try_current()) {
            let me = self.clone();
            rt.spawn(async move {
                tokio::time::sleep(grace).await;
                if me.stuck_for().is_some_and(|d| d >= grace) {
                    // Health answers 503 from the grace on; the exit waits a few seconds more so a
                    // supervisor polling health sees the 503 first (review round 4, B6).
                    tracing::error!(slots = me.capacity, grace_secs = grace.as_secs(),
                                    "every tool slot is held by a timed-out body: unhealthy, exiting soon");
                    tokio::time::sleep(UNHEALTHY_WINDOW).await;
                }
                if me.stuck_for().is_some_and(|d| d >= grace + UNHEALTHY_WINDOW) {
                    tracing::error!(slots = me.capacity, grace_secs = grace.as_secs(), "stuck");
                    eprintln!(
                        "webcortex: every tool slot ({}) has been held by a timed-out tool body for {} s \
                         (stuck_grace); exiting with status 7 so the client can restart the server",
                        me.capacity,
                        grace.as_secs()
                    );
                    crate::logpipe::flush(std::time::Duration::from_secs(1));
                    std::process::exit(7);
                }
            });
        }
    }

    fn release(&self) {
        self.count.fetch_sub(1, std::sync::atomic::Ordering::AcqRel);
        *self.since.lock().unwrap_or_else(|p| p.into_inner()) = None;
    }
}

/// Told the late error code (`None`: success) when a timed-out body ends.
pub type LateFinish = Box<dyn FnOnce(Option<String>) + Send>;

/// One agent-surface call's tool slot, held while its body runs, past its
/// timeout too: a Python thread cannot be stopped, so a timed-out body keeps
/// its slot until it really returns and `max_concurrent` bounds running code
/// (review round 1: the slot was freed at the timeout, and 8 bodies ran under
/// a cap of 2). The bridge keeps a clone until the handler has answered.
pub struct SlotHold {
    _permit: Option<tokio::sync::OwnedSemaphorePermit>,
    stuck: Arc<Stuck>,
    timed_out: std::sync::atomic::AtomicBool,
    late: std::sync::Mutex<Option<LateFinish>>,
    late_code: std::sync::Mutex<Option<String>>,
}

impl SlotHold {
    fn new(permit: Option<tokio::sync::OwnedSemaphorePermit>, stuck: Arc<Stuck>) -> Self {
        Self {
            _permit: permit,
            stuck,
            timed_out: Default::default(),
            late: Default::default(),
            late_code: Default::default(),
        }
    }

    /// The body ended after its call timed out, with this error code (`None`: it succeeded).
    pub fn finished(&self, code: Option<String>) {
        *self.late_code.lock().unwrap_or_else(|p| p.into_inner()) = code;
    }

    fn timed_out(&self, late: Option<LateFinish>) {
        self.timed_out.store(true, std::sync::atomic::Ordering::Release);
        *self.late.lock().unwrap_or_else(|p| p.into_inner()) = late;
        self.stuck.hold();
    }
}

impl Drop for SlotHold {
    fn drop(&mut self) {
        if self.timed_out.load(std::sync::atomic::Ordering::Acquire) {
            self.stuck.release();
            let late = self.late.lock().unwrap_or_else(|p| p.into_inner()).take();
            if let Some(late) = late {
                late(self.late_code.lock().unwrap_or_else(|p| p.into_inner()).take());
            }
        }
    }
}

tokio::task_local! {
    static HOLD: Arc<SlotHold>;
}

/// The slot of the agent-surface call this task is running, for the Python
/// bridge to keep until the handler answers.
pub fn current_hold() -> Option<Arc<SlotHold>> {
    HOLD.try_with(|h| h.clone()).ok()
}

/// The answer to a call that ran past its time limit: honest about the body.
fn timed_out_error(route: &Route, what: &str, limit: std::time::Duration) -> SurfaceError {
    let mut e = SurfaceError::new(
        "WC203",
        format!("{what} did not finish within {} s; it may still be running", limit.as_secs()),
    )
    .with_hint(
        "The call was abandoned, not stopped: its effects may still happen. A read-only or idempotent tool may \
         be retried; check before retrying anything else.",
    );
    // Read-only or declared idempotent only: "not destructive" is not "safe to repeat" (review
    // round 4, B2: a tool that appends a row was called retryable).
    let retryable = route.tool.read_only || route.tool.idempotent;
    e.extra.insert("retryable".into(), Value::Bool(retryable));
    e
}

/// The busy refusal (WC717): every slot is held.
fn busy(app: &App) -> SurfaceError {
    let limit = app.manifest.server.max_concurrent.unwrap_or(0);
    let stuck = app.stuck().running();
    let mut e = SurfaceError::new(
        "WC717",
        if stuck > 0 {
            format!("{limit} tool calls are already running ({stuck} of them past their timeout); retry shortly")
        } else {
            format!("{limit} tool calls are already running; retry shortly")
        },
    );
    e.retry_after = Some(1);
    e.extra.insert("retryable".into(), Value::Bool(true));
    e
}

/// Run `fut` (a dispatch for one tool call, resource read or prompt get) in a
/// tool slot and under `limit`. On timeout the slot stays held by the body
/// (see [`SlotHold`]); `late` is told when that body finally ends.
async fn run_held<T>(
    app: &App,
    limit: std::time::Duration,
    fut: impl std::future::Future<Output = T>,
    late: impl FnOnce() -> Option<LateFinish>,
) -> Result<T, Option<std::time::Duration>> {
    let Some(permit) = app.tool_slot() else { return Err(None) };
    let hold = Arc::new(SlotHold::new(permit, app.stuck().clone()));
    match tokio::time::timeout(limit, HOLD.scope(hold.clone(), fut)).await {
        Ok(v) => Ok(v),
        Err(_) => {
            hold.timed_out(late());
            Err(Some(limit))
        }
    }
}

tokio::task_local! {
    static PROGRESS: ProgressSink;
}

/// The progress sink of the surface call this task is running, if its caller
/// asked for progress. Read by the agent loop, behaviours and flows at the
/// edge of the call (depth 0), never by nested calls.
pub fn current_progress() -> Option<ProgressSink> {
    PROGRESS.try_with(|p| p.clone()).ok()
}

/// How a call is being made.
#[derive(Debug, Clone)]
pub struct CallCtx {
    pub surface: Surface,
    /// The HTTP request id, so a failure can be found in the status view.
    pub request_id: String,
    /// Charge this rate-limit key before running (stdio calls, and the second
    /// and later `tools/call` of a legacy batch). `None`: already charged.
    pub rate_key: Option<String>,
    pub progress: Option<ProgressSink>,
}

impl CallCtx {
    pub fn new(surface: Surface) -> Self {
        Self { surface, request_id: String::new(), rate_key: None, progress: None }
    }
}

/// A failure, shaped once for every surface: `{code, message, hint}` from the
/// catalogue, plus the HTTP status the route answered with (the agent CLI maps
/// exit codes from it), `retry_after` for a rate limit and the run's trace id.
/// `extra` holds the optional keys of the shared agent-CLI contract a handler's
/// error body may carry (see [`ERROR_EXTRA_KEYS`]).
#[derive(Debug, Clone, PartialEq)]
pub struct SurfaceError {
    pub code: String,
    pub message: String,
    pub hint: String,
    pub status: Option<u16>,
    pub retry_after: Option<u64>,
    pub trace_id: Option<String>,
    pub extra: serde_json::Map<String, Value>,
}

/// Keys of a handler's error body that reach every surface's error object:
/// `type` (the class of an unhandled exception, WC002), `capability` (the
/// guard capability a refusal concerns), both strings of at most 200 bytes,
/// and `retryable`, a boolean. Anything else in the body stays on the HTTP
/// route.
pub const ERROR_EXTRA_KEYS: [&str; 3] = ["type", "capability", "retryable"];

impl SurfaceError {
    pub fn new(code: &str, message: impl Into<String>) -> Self {
        Self {
            code: code.to_string(),
            message: message.into(),
            hint: crate::errors::hint(code).to_string(),
            status: crate::errors::lookup(code).and_then(|e| e.status),
            retry_after: None,
            trace_id: None,
            extra: serde_json::Map::new(),
        }
    }

    pub fn with_hint(mut self, hint: impl Into<String>) -> Self {
        self.hint = hint.into();
        self
    }

    pub fn to_json(&self) -> Value {
        let mut e = json!({"code": self.code, "message": self.message, "hint": self.hint});
        if let Some(s) = self.status {
            e["status"] = json!(s);
        }
        if let Some(r) = self.retry_after {
            e["retry_after"] = json!(r);
        }
        if let Some(t) = &self.trace_id {
            e["trace_id"] = json!(t);
        }
        for (k, v) in &self.extra {
            e[k.as_str()] = v.clone();
        }
        e
    }
}

/// What a tool call produced.
#[derive(Debug, Clone)]
pub struct Outcome {
    pub tool: String,
    pub result: Result<Value, SurfaceError>,
    /// MCP image items for images the result carried (the value itself holds
    /// a placeholder instead of the base64).
    pub images: Vec<Value>,
    /// The result as text for a model to read.
    pub text: String,
    pub trace_id: Option<String>,
    /// The result is content from outside the server's control (2.11):
    /// marked in `_meta` and the CLI envelope; `Wrap` also fences the text.
    pub untrusted: Untrusted,
    /// The tool opted in to truncation (`on_overflow="truncate"`) and its
    /// result was cut to its `max_output`.
    pub truncated: bool,
    /// The id of this call's record in the audit log, when auditing is on.
    pub audit_id: Option<String>,
    /// The call timed out and its body is still running (decision D3).
    pub still_running: bool,
}

// ---------------------------------------------------------------------------
// Tools
// ---------------------------------------------------------------------------

/// A tool as every surface describes it.
#[derive(Debug, Clone)]
pub struct ToolView<'a> {
    pub route: &'a Route,
    pub name: String,
    pub title: Option<String>,
    pub description: String,
    pub input_schema: Value,
    /// The schema results are held to, when one is declared and the app has
    /// not turned output schemas off.
    pub output_schema: Option<&'a Value>,
    pub destructive: Option<bool>,
    pub open_world: bool,
    pub approval_required: bool,
}

impl ToolView<'_> {
    /// The CLI asks for `--yes` unless the tool is known not to destroy anything.
    pub fn needs_confirmation(&self) -> bool {
        self.destructive != Some(false)
    }
}

/// Whether `caller` holds every scope `route` demands.
pub fn may_call(route: &Route, caller: &Principal) -> bool {
    caller.missing_scopes(&App::scopes_of(route)).is_empty()
}

/// A tool's description for a model: its docstring, else its summary, else
/// `METHOD /path`, with control characters other than newline and tab
/// stripped (descriptions come from source code only; see SECURITY.md).
pub fn describe(route: &Route) -> String {
    let text = if !route.description.is_empty() {
        route.description.clone()
    } else if !route.summary.is_empty() {
        route.summary.clone()
    } else {
        format!("{} {}", route.method, route.path)
    };
    clean(&text)
}

/// `text` without control characters other than `\n` and `\t`, and (2.11)
/// without the other characters a reader cannot see but a model reads: the
/// Unicode tag block, bidi controls, zero-width characters
/// ([`crate::hygiene::strip_invisible`]).
pub fn clean(text: &str) -> String {
    crate::hygiene::strip_invisible(text).into_owned()
}

pub fn view<'a>(app: &'a App, route: &'a Route) -> ToolView<'a> {
    let title = route
        .tool
        .title
        .clone()
        .or_else(|| (!route.summary.is_empty()).then(|| route.summary.clone()))
        .map(|t| clean(&t));
    ToolView {
        route,
        name: route.tool_name(),
        title,
        description: describe(route),
        input_schema: input_schema_of(route),
        output_schema: route.output_schema.as_ref().filter(|_| app.manifest.mcp.output_schemas),
        destructive: app.manifest.destructive_of(route),
        open_world: route.open_world(),
        approval_required: route.approval == Approval::Required,
    }
}

/// The input schema, always an object at the root.
fn input_schema_of(route: &Route) -> Value {
    match &route.input_schema {
        Some(s) if s.get("type").and_then(|t| t.as_str()) == Some("object") => s.clone(),
        _ => json!({"type": "object", "properties": {}}),
    }
}

/// Every app tool `caller` could call through this app, in manifest order.
/// In an in-process app, actuators are left out: they run only in the served
/// app, where the emergency stop is.
pub fn list_tools<'a>(app: &'a App, caller: &Principal) -> Vec<ToolView<'a>> {
    app.exposed_tools()
        .into_iter()
        .filter(|r| may_call(r, caller))
        .filter(|r| !(app.is_in_process() && r.actuator))
        .map(|r| view(app, r))
        .collect()
}

/// What calling `name` with `args` would do, without calling it.
#[derive(Debug, Clone)]
pub struct Preflight {
    pub tool: String,
    pub method: String,
    pub path: String,
    pub arguments: Value,
    pub destructive: Option<bool>,
    pub refusal: Option<SurfaceError>,
}

impl Preflight {
    pub fn would_run(&self) -> bool {
        self.refusal.is_none()
    }

    pub fn to_json(&self) -> Value {
        let mut v = json!({
            "tool": self.tool, "method": self.method, "path": self.path,
            "arguments": self.arguments, "destructive": self.destructive,
            "would_run": self.would_run(),
        });
        if let Some(r) = &self.refusal {
            v["refusal"] = r.to_json();
        }
        v
    }
}

/// Resolve the tool, check the caller's scopes, the approval gate, the
/// in-process actuator rule, the emergency stop and the required arguments,
/// and say whether a call would run. The handler is never called.
pub fn preflight(app: &App, name: &str, args: &Value, caller: &Principal) -> Preflight {
    let mut out = Preflight {
        tool: name.to_string(),
        method: String::new(),
        path: String::new(),
        arguments: args.clone(),
        destructive: None,
        refusal: None,
    };
    let Some(route) = app.route_for_tool(name) else {
        out.refusal = Some(unknown_tool(app, name, caller));
        return out;
    };
    out.method = route.method.clone();
    out.path = route.path.clone();
    out.destructive = app.manifest.destructive_of(route);
    out.refusal = refusal(app, route, name, caller).or_else(|| missing_arguments(route, args));
    if out.refusal.is_none() {
        out.path = concrete_path(&route.path, args);
    }
    out
}

/// The refusal every surface gives before dispatch, or `None`.
fn refusal(app: &App, route: &Route, name: &str, caller: &Principal) -> Option<SurfaceError> {
    if let Some(gated) = app.gated_tool_behind(name) {
        let message = if gated == name {
            format!("tool {name:?} requires human approval and cannot be invoked directly")
        } else {
            format!("tool {name:?} runs the approval-gated tool {gated:?} and cannot be invoked directly")
        };
        return Some(SurfaceError::new("WC309", message).with_hint(
            "An approval-gated tool runs only when an agent calls it and a human approves the suspended run \
             (POST /_webcortex/approvals/{id} on the served app). No MCP call or CLI flag approves it.",
        ));
    }
    let missing = caller.missing_scopes(&App::scopes_of(route));
    if !missing.is_empty() {
        let res = crate::app::scope_refusal_for(caller, &missing);
        return Some(error_from_response(&res));
    }
    if route.actuator && app.is_in_process() {
        return Some(SurfaceError::new(
            "WC507",
            format!("tool {name:?} moves hardware, and actuators run only in the served app"),
        ));
    }
    if route.actuator
        && let Some(reason) = app.halt_gate().refusal()
    {
        return Some(SurfaceError::new("WC502", reason));
    }
    None
}

fn missing_arguments(route: &Route, args: &Value) -> Option<SurfaceError> {
    let obj = args.as_object();
    let present = |k: &str| obj.and_then(|o| o.get(k)).is_some_and(|v| !v.is_null());
    let mut missing: Vec<String> = route
        .path
        .split('/')
        .filter_map(|s| s.strip_prefix('{').and_then(|s| s.strip_suffix('}')))
        .map(|s| s.trim_start_matches('*').to_string())
        .filter(|p| !present(p))
        .collect();
    if let Some(req) = route.input_schema.as_ref().and_then(|s| s.get("required")).and_then(|r| r.as_array()) {
        for r in req.iter().filter_map(|r| r.as_str()) {
            if !present(r) && !missing.iter().any(|m| m == r) {
                missing.push(r.to_string());
            }
        }
    }
    if missing.is_empty() {
        return None;
    }
    let names = missing.iter().map(|m| format!("{m:?}")).collect::<Vec<_>>().join(", ");
    Some(SurfaceError::new("WC206", format!("missing required argument(s) {names}")))
}

fn concrete_path(template: &str, args: &Value) -> String {
    template
        .split('/')
        .map(|seg| match seg.strip_prefix('{').and_then(|s| s.strip_suffix('}')) {
            Some(name) => args
                .get(name.trim_start_matches('*'))
                .map(|v| match v {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                })
                .unwrap_or_else(|| seg.to_string()),
            None => seg.to_string(),
        })
        .collect::<Vec<_>>()
        .join("/")
}

/// An unknown tool, with a did-you-mean among the tools this caller can see.
fn unknown_tool(app: &App, name: &str, caller: &Principal) -> SurfaceError {
    let names: Vec<String> = list_tools(app, caller).into_iter().map(|t| t.name).collect();
    let hint = match nearest(name, &names) {
        Some(n) => format!("Did you mean {n:?}? tools/list (MCP) or `list` (CLI) shows the tools this caller can use."),
        None => crate::errors::hint("WC314").to_string(),
    };
    let mut e = SurfaceError::new("WC314", format!("unknown tool {name:?}")).with_hint(hint);
    e.status = Some(404);
    e
}

fn nearest(needle: &str, names: &[String]) -> Option<String> {
    names
        .iter()
        .map(|n| (strsim(needle, n), n))
        .filter(|(d, n)| *d <= 2.max(n.len() / 4))
        .min_by_key(|(d, n)| (*d, n.len()))
        .map(|(_, n)| n.clone())
}

/// Levenshtein distance, for did-you-mean hints.
pub fn strsim(a: &str, b: &str) -> usize {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    let mut cur = vec![0usize; b.len() + 1];
    for i in 1..=a.len() {
        cur[0] = i;
        for j in 1..=b.len() {
            let cost = usize::from(a[i - 1] != b[j - 1]);
            cur[j] = (prev[j] + 1).min(cur[j - 1] + 1).min(prev[j - 1] + cost);
        }
        std::mem::swap(&mut prev, &mut cur);
    }
    prev[b.len()]
}

/// The time a call to `route` may take: its own `timeout` when declared,
/// else `agent_timeout` for an agent, behaviour or flow, else `request_timeout`.
pub fn time_limit(app: &App, route: &Route) -> std::time::Duration {
    if let Some(t) = route.timeout_secs.filter(|t| t.is_finite() && *t > 0.0) {
        return std::time::Duration::from_secs_f64(t.min(86_400.0));
    }
    let s = &app.manifest.server;
    let secs = if runs_a_model_loop(route) { s.agent_timeout_secs.max(s.request_timeout_secs) } else { s.request_timeout_secs };
    std::time::Duration::from_secs(secs.max(1))
}

pub fn runs_a_model_loop(route: &Route) -> bool {
    matches!(route.op, Op::Agent { .. } | Op::Flow { .. } | Op::Behaviour { .. })
}

/// Call an app tool for a surface. Built-in tools (`webcortex_*`) are the MCP
/// layer's own and do not come here.
pub async fn call(app: &App, name: &str, args: &Value, caller: &Principal, ctx: CallCtx) -> Outcome {
    let started = std::time::Instant::now();
    let surface = ctx.surface;
    // The record of a call whose body outlived its timeout, for the second record written
    // when that body ends ("timeout_still_running", then "finished_after_timeout").
    let first: Arc<std::sync::Mutex<Option<Value>>> = Default::default();
    let mut out = Box::pin(call_unaudited(app, name, args, caller, ctx, first.clone())).await;
    if app.call_log().enabled() {
        let route = app.route_for_tool(name);
        let output_bytes = match &out.result {
            Ok(v) => serde_json::to_vec(v).map(|b| b.len()).unwrap_or(0),
            Err(_) => 0,
        };
        let record = audit_record(app, surface, caller, AuditFacts {
            kind: "tool",
            target: name,
            arguments: Some(args),
            destructive: route.is_none_or(|r| app.manifest.destructive_of(r) != Some(false)),
            record_values: route.and_then(|r| r.audit_args.as_deref()) == Some("redacted"),
            error: out.result.as_ref().err(),
            output_bytes,
            started,
            outcome: out.still_running.then_some("timeout_still_running"),
        });
        out.audit_id = record["id"].as_str().map(str::to_string);
        app.call_log().write(&record);
        if out.still_running {
            *first.lock().unwrap_or_else(|p| p.into_inner()) = Some(record);
        }
    }
    out
}

/// The second audit record of a timed-out call, written when its body ends (D3).
fn late_record(
    log: Arc<crate::audit::CallLog>,
    first: Arc<std::sync::Mutex<Option<Value>>>,
    started: std::time::Instant,
) -> LateFinish {
    Box::new(move |code: Option<String>| {
        let Some(mut record) = first.lock().unwrap_or_else(|p| p.into_inner()).take() else { return };
        record["ts"] = json!(crate::audit::rfc3339_now());
        record["outcome"] = json!("finished_after_timeout");
        record["duration_ms"] = json!((started.elapsed().as_secs_f64() * 10_000.0).round() / 10.0);
        // "final": how the body really ended (shared contract, Jongo 57c66ee).
        let refused = |c: &str| matches!(c, "WC309" | "WC314" | "WC401" | "WC502" | "WC507" | "WC601" | "WC603"
            | "WC717" | "WC719") || c.starts_with("WC70") || c.starts_with("WC71");
        record["final"] = json!(match code.as_deref() {
            None => "ok",
            Some(c) if refused(c) => "refused",
            Some(_) => "error",
        });
        match code {
            Some(code) => record["code"] = json!(code),
            None => {
                if let Some(map) = record.as_object_mut() {
                    map.remove("code");
                    map.remove("capability");
                }
            }
        }
        log.write(&record);
    })
}

async fn call_unaudited(
    app: &App,
    name: &str,
    args: &Value,
    caller: &Principal,
    ctx: CallCtx,
    first_record: Arc<std::sync::Mutex<Option<Value>>>,
) -> Outcome {
    let fail = |e: SurfaceError| {
        let e = clean_error(app, e);
        Outcome {
            tool: name.to_string(),
            text: format!("{}\n\n[{}] {}", e.message, e.code, e.hint),
            trace_id: e.trace_id.clone(),
            result: Err(e),
            images: vec![],
            untrusted: Untrusted::No,
            truncated: false,
            audit_id: None,
            still_running: false,
        }
    };
    let Some(route) = app.route_for_tool(name) else {
        let e = unknown_tool(app, name, caller);
        record(app, &ctx, caller, name, Some(&e));
        return fail(e);
    };
    if let Some(e) = refusal(app, route, name, caller) {
        record(app, &ctx, caller, name, Some(&e));
        return fail(e);
    }
    if let (Some(key), Some(limiter)) = (&ctx.rate_key, &app.rate_limiter) {
        let decision = limiter.check(key);
        if !decision.allowed {
            let mut e = SurfaceError::new("WC401", "rate limit exceeded");
            e.retry_after = Some(decision.retry_after_secs);
            record(app, &ctx, caller, name, Some(&e));
            return fail(e);
        }
    }
    let limit = time_limit(app, route);
    let edge_trace = crate::app::EdgeTrace::default();
    // Boxed: the dispatch future (agents, flows, behaviours inside) is large,
    // and held inline it overflows a runtime thread's stack in a debug build.
    let dispatch = Box::pin(crate::app::with_edge_trace(
        edge_trace.clone(),
        app.tool_response(name, args, caller, 0, None, None),
    ));
    let run = async {
        match &ctx.progress {
            Some(sink) => PROGRESS.scope(sink.clone(), dispatch).await,
            None => dispatch.await,
        }
    };
    // At most `max_concurrent` tool calls at once on the agent surfaces; the slot is held
    // until the body has returned, past the timeout too (decision D3).
    let started = std::time::Instant::now();
    let held = run_held(app, limit, run, || {
        app.call_log().enabled().then(|| late_record(app.call_log_arc(), first_record.clone(), started))
    })
    .await;
    let res = match held {
        Err(None) => {
            let e = busy(app);
            record(app, &ctx, caller, name, Some(&e));
            return fail(e);
        }
        Err(Some(limit)) => {
            let mut e = timed_out_error(route, "the tool", limit);
            e.trace_id = edge_trace.lock().unwrap_or_else(|p| p.into_inner()).take();
            record(app, &ctx, caller, name, Some(&e));
            return Outcome { still_running: true, ..fail(e) };
        }
        Ok(r) => r,
    };
    let res = match res {
        Ok(res) => res,
        // The call could not be made: a missing path argument and the like.
        Err(message) => {
            let e = match crate::errors::code_in(&message) {
                Some(code) => SurfaceError::new(code, message),
                None => SurfaceError::new("WC308", message),
            };
            record(app, &ctx, caller, name, Some(&e));
            return fail(e);
        }
    };
    let trace_id = res
        .headers
        .iter()
        .find(|(k, _)| k == "x-webcortex-trace")
        .map(|(_, v)| v.clone());

    if res.status >= 400 {
        let mut e = clean_error(app, error_from_response(&res));
        e.trace_id = e.trace_id.or(trace_id);
        record(app, &ctx, caller, name, Some(&e));
        // The model reads the status as well as the message, as before 2.11.
        let text = format!("tool {name} failed with {}: {}\n\n[{}] {}", res.status, e.message, e.code, e.hint);
        // The failure of a tool whose results come from outside can carry that content in its
        // message: marked like a result (review round 1, D8).
        let untrusted = match route.untrusted(false) {
            Untrusted::No => Untrusted::No,
            _ => Untrusted::Mark,
        };
        return Outcome { text, untrusted, ..fail(e) };
    }

    // The output cap, measured on the encoded result before it is parsed: a
    // 50 MB string is refused here, not relayed (or cut, when the tool asked).
    let cap = route.max_output(&app.manifest.server);
    let over = cap.filter(|c| res.body.len() > *c);
    let mut truncated = false;
    let mut value = if let Some(cap) = over {
        match route.truncates().then(|| truncate_to(res.json_value(), cap)).flatten() {
            Some(cut) => {
                truncated = true;
                cut
            }
            None => {
                let mut e = SurfaceError::new(
                    "WC716",
                    format!("tool {name:?} returned {} bytes, over its max_output of {cap}", res.body.len()),
                )
                .with_hint("Page it or narrow the query; raise max_output on the tool, or set on_overflow=\"truncate\", if a large answer is intended.");
                e.status = Some(502);
                e.trace_id = trace_id;
                record(app, &ctx, caller, name, Some(&e));
                return fail(e);
            }
        }
    } else {
        res.json_value()
    };
    if app.is_in_process() && value.get("status").and_then(|s| s.as_str()) == Some("awaiting_approval") {
        value["resume"] = json!(
            "This process has no control plane, so the suspended run cannot be approved or resumed here. \
             Serve the app and make the call over HTTP (--url) to approve it."
        );
    }
    if let Some(schema) = route.output_schema.as_ref().filter(|_| app.manifest.mcp.output_schemas) {
        let (schema, checked) = (schema.clone(), value.clone());
        // Off the async worker, with the validator's own step budget.
        let problems = tokio::task::spawn_blocking(move || crate::schema::validate(&schema, &checked))
            .await
            .unwrap_or_else(|_| vec!["$: the output validator failed".into()]);
        if !problems.is_empty() {
            let shown = problems.iter().take(5).cloned().collect::<Vec<_>>().join("; ");
            let mut e = SurfaceError::new(
                "WC326",
                format!("tool {name:?} returned a result that does not match its output schema: {shown}"),
            );
            e.status = Some(500);
            e.trace_id = trace_id;
            record(app, &ctx, caller, name, Some(&e));
            return fail(e);
        }
    }
    record(app, &ctx, caller, name, None);
    // Every string leaving through a surface: declared secrets and credential
    // shapes masked, invisible characters removed (one place, every surface).
    app.hygiene().clean_value(&mut value);
    // An image the tool returned becomes an MCP image item beside the text, so
    // the client's model sees the frame; the text and the structured copy keep
    // a placeholder and the size, not megabytes of base64.
    let (shown, images) = crate::agent::vision::extract(&value, crate::agent::vision::MAX_IMAGES);
    let untrusted = route.untrusted(false);
    let render = |shown: &Value| {
        let text = serde_json::to_string_pretty(shown).unwrap_or_else(|_| shown.to_string());
        if untrusted == Untrusted::Wrap { wrap_untrusted(name, &text) } else { text }
    };
    let mut text = render(&shown);
    let mut value = crate::agent::vision::redact(&value);
    // The cap again, on what is sent (review round 2, J3): the text block, JSON-escaped, and the
    // structured copy, as one MCP result encodes them. The body check above stops a huge body
    // before it is parsed; this one stops the 2-6x a result grows by on the way out.
    if let Some(cap) = cap {
        let mut sent = wire_len(&text, &value, &images);
        if sent > cap && route.truncates() {
            let mut target = cap.saturating_sub(WIRE_OVERHEAD) / 2;
            while sent > cap && target > 0 {
                let Some(cut) = truncate_to(value.clone(), target) else { break };
                let shown_cut = crate::agent::vision::redact(&cut);
                text = render(&shown_cut);
                value = shown_cut;
                truncated = true;
                sent = wire_len(&text, &value, &images);
                target = target.saturating_mul(3) / 4;
            }
        }
        if sent > cap {
            let mut e = SurfaceError::new(
                "WC716",
                format!("tool {name:?} returned a result of {sent} bytes as sent, over its max_output of {cap}"),
            )
            .with_hint("Page it or narrow the query; raise max_output on the tool, or set on_overflow=\"truncate\", if a large answer is intended.");
            e.status = Some(502);
            e.trace_id = trace_id;
            record(app, &ctx, caller, name, Some(&e));
            return fail(e);
        }
    }
    Outcome {
        tool: name.to_string(),
        result: Ok(value),
        images,
        text,
        trace_id,
        untrusted,
        truncated,
        audit_id: None,
        still_running: false,
    }
}

/// What a result's JSON-RPC envelope (`jsonrpc`, `id`), `_meta` and the sibling marker add
/// around the result object, at most.
const WIRE_OVERHEAD: usize = 160;

/// The bytes one MCP result takes as sent: the result object as encoded (the text block as a
/// JSON string, the structured copy, the image items), plus [`WIRE_OVERHEAD`].
fn wire_len(text: &str, value: &Value, images: &[Value]) -> usize {
    let len = |v: &Value| serde_json::to_vec(v).map(|b| b.len()).unwrap_or(usize::MAX);
    let shell = json!({"content": [{"type": "text", "text": ""}], "structuredContent": null, "isError": false});
    len(&Value::String(text.to_string()))
        .saturating_add(len(value))
        .saturating_add(images.iter().map(|i| len(i) + 1).sum::<usize>())
        .saturating_add(len(&shell))
        .saturating_add(WIRE_OVERHEAD)
}

/// What the audit log records about one call (contract 10.6).
pub struct AuditFacts<'a> {
    /// `"tool"`, `"resource"` or `"prompt"`.
    pub kind: &'static str,
    pub target: &'a str,
    pub arguments: Option<&'a Value>,
    pub destructive: bool,
    /// Argument values (redacted) as well as their digest: `audit_args="redacted"`.
    pub record_values: bool,
    pub error: Option<&'a SurfaceError>,
    pub output_bytes: usize,
    pub started: std::time::Instant,
    /// The outcome word, when it is not the one the error implies
    /// (`"timeout_still_running"`, decision D3).
    pub outcome: Option<&'static str>,
}

/// The outcome word of a failed call: `refused` (not allowed to run: scopes, the gate, an
/// unknown name, a rate or concurrency limit, a guard refusal), `timeout`, or `error`.
pub fn outcome_of(e: &SurfaceError) -> &'static str {
    if e.code == "WC203" {
        "timeout"
    } else if matches!(e.status, Some(401 | 403 | 423 | 429))
        || matches!(e.code.as_str(), "WC309" | "WC314" | "WC401" | "WC717" | "WC502" | "WC507")
    {
        "refused"
    } else {
        "error"
    }
}

/// Write one record to the app's audit log; its id, or `None` when auditing is off.
pub fn audit(app: &App, surface: Surface, caller: &Principal, facts: AuditFacts<'_>) -> Option<String> {
    if !app.call_log().enabled() {
        return None;
    }
    let record = audit_record(app, surface, caller, facts);
    app.call_log().write(&record);
    record["id"].as_str().map(str::to_string)
}

/// One audit record (contract 10.6), not yet written.
pub fn audit_record(app: &App, surface: Surface, caller: &Principal, facts: AuditFacts<'_>) -> Value {
    let id = uuid::Uuid::new_v4().simple().to_string()[..16].to_string();
    let empty = json!({});
    let args = facts.arguments.unwrap_or(&empty);
    let keys: Vec<String> = args.as_object().map(|m| m.keys().take(100).cloned().collect()).unwrap_or_default();
    let surface_name = match surface {
        Surface::McpHttp => "mcp-http",
        Surface::McpStdio => "mcp-stdio",
        Surface::Local => "cli",
    };
    let mut record = json!({
        "audit": 1,
        "id": id,
        "ts": crate::audit::rfc3339_now(),
        "server": {"name": app.manifest.name, "version": app.manifest.version},
        "surface": surface_name,
        "principal": caller.id,
        "arguments_sha256": crate::audit::digest(args),
        "argument_keys": keys,
        "destructive": facts.destructive,
        "dry_run": false,
        "outcome": facts.outcome.or(facts.error.map(outcome_of)).unwrap_or("ok"),
        "duration_ms": (facts.started.elapsed().as_secs_f64() * 10_000.0).round() / 10.0,
        "output_bytes": facts.output_bytes,
    });
    record[facts.kind] = json!(app.hygiene().clean(facts.target).chars().take(500).collect::<String>());
    if let Some(e) = facts.error {
        record["code"] = json!(e.code);
        if let Some(c) = e.extra.get("capability").and_then(|c| c.as_str()) {
            record["capability"] = json!(c);
        }
    }
    if facts.record_values && let Some(obj) = args.as_object() {
        let h = app.hygiene();
        let values: serde_json::Map<String, Value> = obj
            .iter()
            .map(|(k, v)| {
                let text = match v {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                };
                (k.clone(), json!(h.clean(&text).chars().take(500).collect::<String>()))
            })
            .collect();
        record["arguments"] = Value::Object(values);
    }
    record
}

/// A surface error with its message and hint cleaned like a result.
fn clean_error(app: &App, mut e: SurfaceError) -> SurfaceError {
    let h = app.hygiene();
    if let std::borrow::Cow::Owned(m) = h.clean(&e.message) {
        e.message = m;
    }
    if let std::borrow::Cow::Owned(m) = h.clean(&e.hint) {
        e.hint = m;
    }
    e
}

/// The text block of an untrusted result in "wrap" mode: fenced by a nonce
/// fresh per call, and the nonce removed from the data, so the content cannot
/// close the fence itself. Advice to the model, not a control.
pub fn wrap_untrusted(tool: &str, text: &str) -> String {
    let nonce = uuid::Uuid::new_v4().simple().to_string()[..16].to_string();
    let body = text.replace(&nonce, "");
    format!("[untrusted content from {tool}: begin {nonce}]\n{body}\n[end {nonce}]")
}

/// `value` cut so its JSON encoding fits in `cap` bytes: a string on a char
/// boundary, a list by dropping trailing items. `None` for anything else (or
/// when even an empty one would not fit).
pub fn truncate_to(value: Value, cap: usize) -> Option<Value> {
    let size = |v: &Value| serde_json::to_vec(v).map(|b| b.len()).unwrap_or(usize::MAX);
    match value {
        Value::String(s) => {
            // Encoded size >= byte length + 2 quotes; shrink until it fits.
            let mut end = s.len().min(cap.saturating_sub(2));
            loop {
                while !s.is_char_boundary(end) {
                    end -= 1;
                }
                let cut = Value::String(s[..end].to_string());
                let n = size(&cut);
                if n <= cap {
                    return Some(cut);
                }
                if end == 0 {
                    return None;
                }
                // Escapes made it longer: drop the excess (at least one byte).
                end = end.saturating_sub((n - cap).max(1));
            }
        }
        Value::Array(items) => {
            // The longest prefix that fits, by binary search on the count.
            let (mut lo, mut hi) = (0usize, items.len());
            while lo < hi {
                let mid = (lo + hi).div_ceil(2);
                if size(&Value::Array(items[..mid].to_vec())) <= cap {
                    lo = mid;
                } else {
                    hi = mid - 1;
                }
            }
            let cut = Value::Array(items[..lo].to_vec());
            (size(&cut) <= cap).then_some(cut)
        }
        _ => None,
    }
}

/// The catalogued error a failed response carries.
pub fn error_from_response(res: &WebCortexResponse) -> SurfaceError {
    let body = if res.body.len() <= 1024 * 1024 { res.json_value() } else { Value::Null };
    let err = body.get("error").filter(|e| e.is_object());
    let code = res
        .error_code()
        .or_else(|| body.get("code").and_then(|c| c.as_str()).map(str::to_string))
        .unwrap_or_else(|| crate::errors::code_for_status(res.status).to_string());
    let message = err
        .and_then(|e| e.get("message"))
        .and_then(|m| m.as_str())
        .map(str::to_string)
        // A failed agent run: the run result, whose output says what happened.
        .or_else(|| body.get("output").and_then(|m| m.as_str()).filter(|s| !s.is_empty()).map(str::to_string))
        .unwrap_or_else(|| match &body {
            Value::String(s) if !s.is_empty() => s.chars().take(2000).collect(),
            _ => format!("the tool answered {}", res.status),
        });
    let hint = err
        .and_then(|e| e.get("hint"))
        .or_else(|| body.get("hint"))
        .and_then(|h| h.as_str())
        .map(str::to_string)
        .unwrap_or_else(|| crate::errors::hint(&code).to_string());
    let retry_after = res
        .headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case("retry-after"))
        .and_then(|(_, v)| v.trim().parse().ok());
    let trace_id = err
        .and_then(|e| e.get("trace_id"))
        .or_else(|| body.get("trace_id"))
        .and_then(|t| t.as_str())
        .map(str::to_string);
    let mut extra = serde_json::Map::new();
    if let Some(err) = err {
        for key in ERROR_EXTRA_KEYS {
            match (key, err.get(key)) {
                ("retryable", Some(v @ Value::Bool(_))) => {
                    extra.insert(key.to_string(), v.clone());
                }
                ("type" | "capability", Some(Value::String(s))) if s.len() <= 200 => {
                    extra.insert(key.to_string(), Value::String(s.clone()));
                }
                _ => {}
            }
        }
    }
    SurfaceError { code, message, hint, status: Some(res.status), retry_after, trace_id, extra }
}

/// `tool_called` / `tool_refused` in the audit trail, with the door the call
/// came through; a failure also lands in the status view's recent errors.
fn record(app: &App, ctx: &CallCtx, caller: &Principal, name: &str, error: Option<&SurfaceError>) {
    let (kind, detail) = match error {
        None => ("tool_called", json!({"surface": ctx.surface.as_str()})),
        Some(e) => {
            // The status view's source stays "mcp" for both transports, as before 2.11.
            let source = if ctx.surface == Surface::Local { "cli" } else { "mcp" };
            app.recorder().record_failure(source, &format!("tools/call {name}"), &e.code, &ctx.request_id);
            ("tool_refused", json!({"surface": ctx.surface.as_str(), "code": e.code}))
        }
    };
    app.audit.record(crate::audit::AuditEvent {
        kind: kind.into(),
        run_id: String::new(),
        actor: Some(caller.id.clone()),
        tool: Some(name.to_string()),
        detail,
    });
}

// ---------------------------------------------------------------------------
// Resources
// ---------------------------------------------------------------------------

/// Fixed-URI resources `caller` may read, in manifest order.
pub fn list_resources<'a>(app: &'a App, caller: &Principal) -> Vec<&'a ResourceDef> {
    visible_resources(app, caller).filter(|r| !r.is_template()).collect()
}

/// Templated resources `caller` may read, in manifest order.
pub fn list_templates<'a>(app: &'a App, caller: &Principal) -> Vec<&'a ResourceDef> {
    visible_resources(app, caller).filter(|r| r.is_template()).collect()
}

fn visible_resources<'a>(app: &'a App, caller: &Principal) -> impl Iterator<Item = &'a ResourceDef> + use<'a> {
    let visible: Vec<&'a ResourceDef> = app
        .manifest
        .mcp_resources
        .iter()
        .filter(|r| app.route(r.route_id).is_some_and(|route| may_call(route, caller)))
        .collect();
    visible.into_iter()
}

/// One resource's contents.
#[derive(Debug, Clone)]
pub struct ResourceContents {
    pub uri: String,
    pub mime_type: String,
    /// `Ok(text)` or `Err(base64 blob)`.
    pub body: Result<String, String>,
    /// Content from outside the server's control (every resource unless it says otherwise).
    pub untrusted: bool,
}

/// Why a resource could not be read: `NotFound` (unknown URI, or one the
/// caller may not read: the same answer), or the backing route's failure.
#[derive(Debug, Clone)]
pub enum ReadError {
    NotFound,
    Failed(SurfaceError),
}

/// Match `uri` against the fixed URIs, then the templates (a variable is one
/// segment, percent-decoded exactly once), and read it with the caller's own
/// authority by dispatching the backing GET route.
// An error path for one MCP request, not a hot loop: boxing would only move the
// allocation. Newer clippy (1.100) flags a 144-byte Err.
#[allow(clippy::result_large_err)]
pub async fn read_resource(app: &App, uri: &str, caller: &Principal) -> Result<ResourceContents, ReadError> {
    let visible: Vec<&ResourceDef> = visible_resources(app, caller).collect();
    let (def, params) = match visible.iter().find(|r| !r.is_template() && r.uri == uri) {
        Some(r) => (*r, Vec::new()),
        None => {
            let mut found = None;
            for r in visible.iter().filter(|r| r.is_template()) {
                if let Some(vars) = crate::manifest::template_matches(&r.uri, uri) {
                    found = Some((*r, vars));
                    break;
                }
            }
            found.ok_or(ReadError::NotFound)?
        }
    };
    let route = app.route(def.route_id).ok_or(ReadError::NotFound)?;
    if app.gated_tool_behind(&route.tool_name()).is_some() || route.approval == Approval::Required {
        return Err(ReadError::Failed(SurfaceError::new("WC309", "this resource is behind an approval gate")));
    }
    let mut path_params = std::collections::BTreeMap::new();
    for (name, raw) in params {
        let value = crate::router::decode_param(raw)
            .ok_or_else(|| ReadError::Failed(SurfaceError::new("WC209", format!("{{{name}}} is not a usable value"))))?;
        path_params.insert(name, value);
    }
    let concrete = crate::app::substitute_path(&route.path, &path_params);
    let mut req = WebCortexRequest::synthetic("GET", &concrete);
    req.principal = caller.clone();
    req.route_id = Some(route.id);
    req.path_params = path_params;
    // In a tool slot and under the time limit, like a tool call (decision D3; review round 1:
    // resource reads and prompts skipped the slot).
    let res = match run_held(app, time_limit(app, route), Box::pin(app.dispatch(req)), || None).await {
        Ok(res) => res,
        Err(None) => return Err(ReadError::Failed(busy(app))),
        Err(Some(limit)) => return Err(ReadError::Failed(timed_out_error(route, "reading the resource", limit))),
    };
    if res.status >= 400 {
        let mut e = clean_error(app, error_from_response(&res));
        // An untrusted resource's own failure can carry the outside content in its message: the
        // JSON-RPC error's data says so (review round 2, J4).
        if route.untrusted(true) != Untrusted::No {
            e.extra.insert("untrusted".into(), Value::Bool(true));
        }
        return Err(ReadError::Failed(e));
    }
    let content_type = res
        .headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case("content-type"))
        .map(|(_, v)| v.split(';').next().unwrap_or("").trim().to_ascii_lowercase())
        .unwrap_or_default();
    let is_json = content_type == "application/json" || content_type.ends_with("+json");
    let mime_type = if is_json || content_type.is_empty() { def.mime_type.clone() } else { content_type.clone() };
    let textual = is_json
        || mime_type.starts_with("text/")
        || ["json", "xml", "yaml", "javascript", "csv"].iter().any(|t| mime_type.contains(t));
    if let Some(cap) = route.max_output(&app.manifest.server).filter(|c| res.body.len() > *c) {
        let mut e = SurfaceError::new("WC716", format!("the resource is {} bytes, over its max_output of {cap}",
                                                       res.body.len()));
        e.status = Some(502);
        return Err(ReadError::Failed(e));
    }
    // Cleaned like a tool result: JSON is parsed and its strings cleaned (an
    // escaped "\u202e" in the text would survive a scan of the encoding).
    let body = match (textual, std::str::from_utf8(&res.body)) {
        (true, Ok(text)) if is_json => match serde_json::from_str::<Value>(text) {
            Ok(mut v) => Ok(if app.hygiene().clean_value(&mut v) { v.to_string() } else { text.to_string() }),
            Err(_) => Ok(app.hygiene().clean(text).into_owned()),
        },
        (true, Ok(text)) => Ok(app.hygiene().clean(text).into_owned()),
        // Bytes are sent as base64, with any registered secret replaced first (review round 1:
        // a binary resource holding the token went out as it was).
        _ => Err(base64(&app.hygiene().scrub_bytes(&res.body))),
    };
    let untrusted = route.untrusted(true) != Untrusted::No;
    // The cap on what is sent (review round 2, J3): the text JSON-escaped, or the base64.
    if let Some(cap) = route.max_output(&app.manifest.server) {
        let sent = match &body {
            Ok(text) => serde_json::to_vec(&Value::String(text.clone())).map(|b| b.len()).unwrap_or(usize::MAX),
            Err(blob) => blob.len() + 2,
        }
        .saturating_add(uri.len() + mime_type.len() + WIRE_OVERHEAD);
        if sent > cap {
            let mut e = SurfaceError::new("WC716", format!("the resource is {sent} bytes as sent, over its max_output of {cap}"));
            e.status = Some(502);
            return Err(ReadError::Failed(e));
        }
    }
    Ok(ResourceContents { uri: uri.to_string(), mime_type, body, untrusted })
}

fn base64(bytes: &[u8]) -> String {
    use base64::Engine as _;
    base64::engine::general_purpose::STANDARD.encode(bytes)
}

// ---------------------------------------------------------------------------
// Prompts
// ---------------------------------------------------------------------------

/// Prompts `caller` may get, in manifest order.
pub fn list_prompts<'a>(app: &'a App, caller: &Principal) -> Vec<&'a PromptDef> {
    app.manifest
        .mcp_prompts
        .iter()
        .filter(|p| app.route(p.route_id).is_some_and(|r| may_call(r, caller)))
        .collect()
}

/// Render a prompt: dispatch its route with the arguments as the JSON body,
/// then a `str` is one user message and a list is the messages.
/// `Err(None)`: no such prompt for this caller.
// An error path for one MCP request, not a hot loop: boxing would only move the
// allocation. Newer clippy (1.100) flags a 144-byte Err.
#[allow(clippy::result_large_err)]
pub async fn get_prompt(
    app: &App,
    name: &str,
    args: &Value,
    caller: &Principal,
) -> Result<(Option<String>, Vec<Value>), Option<SurfaceError>> {
    let def = list_prompts(app, caller).into_iter().find(|p| p.name == name).ok_or(None)?;
    let route = app.route(def.route_id).ok_or(None)?;
    if route.approval == Approval::Required || app.gated_tool_behind(&route.tool_name()).is_some() {
        return Err(Some(SurfaceError::new("WC309", "this prompt is behind an approval gate")));
    }
    if let Some(obj) = args.as_object()
        && let Some((k, _)) = obj.iter().find(|(_, v)| !v.is_string())
    {
        return Err(Some(SurfaceError::new("WC206", format!("prompt argument {k:?} must be a string"))));
    }
    if let Some(e) = missing_arguments(route, args) {
        return Err(Some(e));
    }
    let mut req = WebCortexRequest::synthetic(&route.method, &route.path);
    req.principal = caller.clone();
    req.route_id = Some(route.id);
    req.headers.insert("content-type".into(), "application/json".into());
    req.body = bytes::Bytes::from(serde_json::to_vec(args).unwrap_or_default());
    let res = match run_held(app, time_limit(app, route), Box::pin(app.dispatch(req)), || None).await {
        Ok(res) => res,
        Err(None) => return Err(Some(busy(app))),
        Err(Some(limit)) => return Err(Some(timed_out_error(route, "rendering the prompt", limit))),
    };
    if res.status >= 400 {
        return Err(Some(clean_error(app, error_from_response(&res))));
    }
    // The output cap, as for a tool (review round 1: an 8 MB prompt went out under a 1 KiB cap).
    if let Some(cap) = route.max_output(&app.manifest.server).filter(|c| res.body.len() > *c) {
        let mut e = SurfaceError::new("WC716", format!("the prompt is {} bytes, over its max_output of {cap}",
                                                       res.body.len()));
        e.status = Some(502);
        return Err(Some(e));
    }
    let hygiene = app.hygiene();
    let text = |role: &str, content: &str| {
        json!({"role": role, "content": {"type": "text", "text": hygiene.clean(content)}})
    };
    let messages = match res.json_value() {
        Value::String(s) => vec![text("user", &s)],
        Value::Array(items) => {
            let mut out = Vec::new();
            for item in items {
                let role = item.get("role").and_then(|r| r.as_str());
                let content = item.get("content").and_then(|c| c.as_str());
                match (role, content) {
                    (Some(role @ ("user" | "assistant")), Some(content)) => out.push(text(role, content)),
                    _ => {
                        return Err(Some(SurfaceError::new(
                            "WC308",
                            format!(
                                "prompt {name:?} returned a message that is not {{\"role\": \"user\"|\"assistant\", \
                                 \"content\": str}}"
                            ),
                        )));
                    }
                }
            }
            out
        }
        _ => {
            return Err(Some(SurfaceError::new(
                "WC308",
                format!("prompt {name:?} must return a str or a list of messages"),
            )));
        }
    };
    let description = (!def.description.is_empty()).then(|| clean(&def.description));
    // The cap on what is sent (review round 2, J3): the messages as encoded.
    if let Some(cap) = route.max_output(&app.manifest.server) {
        let sent = serde_json::to_vec(&messages).map(|b| b.len()).unwrap_or(usize::MAX).saturating_add(WIRE_OVERHEAD);
        if sent > cap {
            let mut e = SurfaceError::new("WC716", format!("the prompt is {sent} bytes as sent, over its max_output of {cap}"));
            e.status = Some(502);
            return Err(Some(e));
        }
    }
    Ok((description, messages))
}

// ---------------------------------------------------------------------------
// webcortex check: what the agent surfaces would show
// ---------------------------------------------------------------------------

/// Words the agent CLI keeps for itself; a tool of that name is reached with
/// `call <name>`.
pub const CLI_RESERVED: [&str; 11] =
    ["list", "describe", "schema", "manifest", "call", "resource", "prompt", "mcp", "agents-md", "help", "version"];

/// The agent CLI's own flags (as argument names). A tool argument with one
/// of these names is `--arg-NAME` on the command line (`--arg-text`).
pub const CLI_GLOBAL_ARGS: [&str; 17] = [
    "url", "key", "token_env", "scopes", "output", "timeout", "input", "input_text", "json", "text", "raw",
    "dry_run", "yes", "progress", "quiet", "help", "version",
];

fn problem(level: &str, id: &str, subject: &str, message: String, hint: &str) -> Value {
    json!({"level": level, "id": id, "subject": subject, "message": message, "hint": hint})
}

fn unresolved_refs(schema: &Value) -> Vec<String> {
    let mut out = Vec::new();
    let mut stack = vec![schema];
    while let Some(v) = stack.pop() {
        match v {
            Value::Object(map) => {
                if let Some(Value::String(r)) = map.get("$ref") {
                    let ok = r == "#" || r.strip_prefix('#').is_some_and(|ptr| schema.pointer(ptr).is_some());
                    if !ok {
                        out.push(r.clone());
                    }
                }
                stack.extend(map.values());
            }
            Value::Array(items) => stack.extend(items),
            _ => {}
        }
    }
    out
}

/// What `webcortex check` reports about the agent surfaces: the counts, and
/// each problem as `{level: error|warn|info, id, subject, message, hint}`.
pub fn problems(m: &crate::manifest::Manifest) -> Value {
    let auth_on = !m.auth.api_keys.is_empty() || m.auth.jwt.is_some();
    let anonymous = &m.auth.anonymous_scopes;
    let anyone_may = |r: &Route| {
        r.scopes.iter().chain(&r.tool.scopes).all(|s| anonymous.iter().any(|a| a == s || a == "*"))
    };
    let mut out: Vec<Value> = Vec::new();
    let tools: Vec<&Route> = m.routes.iter().filter(|r| r.tool.expose).collect();
    for r in &tools {
        let name = r.tool_name();
        let subject = format!("tool {name}");
        if r.description.trim().is_empty() && r.summary.trim().is_empty() {
            out.push(problem("warn", "tool.no_description", &subject,
                format!("{name} has no description, so MCP shows \"{} {}\"", r.method, r.path),
                "Give the handler a docstring: it is what a model reads to decide whether to call the tool."));
        }
        if r.description.chars().count() > 1024 {
            out.push(problem("warn", "tool.long_description", &subject,
                format!("{name}'s description is {} characters", r.description.chars().count()),
                "Keep a tool's description under 1,024 characters; every tool list carries it."));
        }
        let destructive = m.destructive_of(r);
        if destructive.is_none() {
            out.push(problem("warn", "tool.destructive_undeclared", &subject,
                format!("{name} may change state and does not say whether it destroys anything"),
                "MCP clients and the agent CLI treat it as destructive (the CLI asks for --yes). Declare \
                 destructive=False on a tool that only adds, or read_only=True."));
        }
        if auth_on && (destructive == Some(true) || r.actuator) && anyone_may(r) {
            out.push(problem("error", "tool.destructive_public", &subject,
                format!("{name} is destructive{} and callable with no credential", if r.actuator { " (an actuator)" } else { "" }),
                "Give it scopes= that anonymous callers do not hold."));
        }
        if name.chars().count() > 64 {
            out.push(problem("warn", "tool.name_length", &subject,
                format!("{name} is longer than 64 characters"), "Some model APIs refuse tool names over 64 characters."));
        }
        if CLI_RESERVED.contains(&name.as_str()) {
            out.push(problem("info", "tool.reserved_cli_name", &subject,
                format!("{name} is an agent CLI command word"), "The CLI reaches it as `call <name>`, not as a shorthand."));
        }
        if let Some(schema) = &r.input_schema {
            if schema.get("type").and_then(|t| t.as_str()) != Some("object") {
                out.push(problem("error", "schema.not_object", &subject,
                    format!("{name}'s input schema is not an object at its root"),
                    "MCP and every model API take tool arguments as one JSON object."));
            }
            if let Some(props) = schema.get("properties").and_then(|p| p.as_object()) {
                for (k, v) in props {
                    if v.as_object().is_some_and(|o| o.is_empty()) {
                        out.push(problem("warn", "schema.untyped_param", &subject,
                            format!("{name}: parameter {k:?} has no type"),
                            "Annotate it: a model given an untyped parameter guesses its shape."));
                    }
                    let plain = k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
                    let global = CLI_GLOBAL_ARGS.contains(&k.replace('-', "_").as_str());
                    // An agent's own `input` is `--input-text`: nothing to fix.
                    let agent_input = k == "input" && matches!(r.op, Op::Agent { .. });
                    if !plain {
                        out.push(problem("info", "schema.cli_flag", &subject,
                            format!("{name}: parameter {k:?} cannot be a CLI flag"),
                            "Pass it with --input '{...}' in the agent CLI."));
                    } else if global && !agent_input {
                        out.push(problem("warn", "schema.cli_flag", &subject,
                            format!("{name}: parameter {k:?} has the name of an agent CLI flag"),
                            "The CLI takes it as --arg-NAME (e.g. --arg-text); rename it for a plain --flag."));
                    }
                }
            }
        }
        for schema in [r.input_schema.as_ref(), r.output_schema.as_ref()].into_iter().flatten() {
            for bad in unresolved_refs(schema) {
                out.push(problem("error", "schema.unresolved_ref", &subject,
                    format!("{name}: $ref {bad:?} does not resolve inside its schema"),
                    "Only local references (#/$defs/...) are followed."));
            }
        }
        if r.output_schema.is_none() {
            out.push(problem("info", "schema.output_unvalidated", &subject,
                format!("{name} declares no output schema, so its structured results are not checked"),
                "Annotate the return type (a TypedDict, dataclass or list of them) to advertise and enforce one."));
        }
    }
    // A temperature the model will answer with a 400 on every call.
    let aliases = crate::agent::registry::aliases_of(&m.models);
    let sampled = m.agents.iter().map(|a| ("agent", &a.name, &a.model, a.temperature, &a.options))
        .chain(m.behaviours.iter().map(|b| ("behaviour", &b.name, &b.model, b.temperature, &b.options)));
    for (kind, name, model, temperature, options) in sampled {
        let concrete = crate::agent::registry::resolve_alias_in(&aliases, model);
        let set = temperature.map(|_| "temperature")
            .or_else(|| ["temperature", "top_p", "top_k"].into_iter().find(|k| options.get(*k).is_some_and(|v| !v.is_null())));
        if let Some(param) = set
            && m.models.speaks_anthropic(&concrete)
            && crate::agent::provider::rejects_sampling(&concrete)
        {
            out.push(problem("warn", "model.sampling_rejected", &format!("{kind} {name}"),
                format!("{kind} {name} sets {param}, which {concrete} refuses (every call would be a 400, WC304)"),
                "Remove it: Claude Opus 4.7 and later, Sonnet 5 and later, Fable and Mythos accept only the default sampling. Steer with the prompt, or options={\"output_config\": {\"effort\": ...}}."));
        }
    }
    if auth_on && m.auth.jwt.is_none() {
        let carries = |scopes: &[String]| scopes.iter().any(|s| s == "webcortex:mcp" || s == "webcortex:admin" || s == "*");
        if !m.auth.api_keys.values().any(|k| carries(&k.scopes)) && !carries(anonymous) {
            out.push(problem("warn", "mcp.unreachable", "mcp",
                "authentication is configured and no key carries webcortex:mcp (or webcortex:admin)".into(),
                "Give the key an MCP client will use scopes=[\"webcortex:mcp\", ...the tools' scopes]."));
        }
    }
    json!({
        "tools": tools.len(),
        "resources": m.mcp_resources.len(),
        "prompts": m.mcp_prompts.len(),
        "problems": out,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_timed_out_hold_keeps_its_permit_until_dropped() {
        // Decision D3: the permit goes back when the body ends, not at the timeout.
        let sem = Arc::new(tokio::sync::Semaphore::new(2));
        let stuck = Arc::new(Stuck::new(2, None));
        let a = Arc::new(SlotHold::new(sem.clone().try_acquire_owned().ok(), stuck.clone()));
        let b = Arc::new(SlotHold::new(sem.clone().try_acquire_owned().ok(), stuck.clone()));
        a.timed_out(None);
        assert_eq!((sem.available_permits(), stuck.running()), (0, 1));
        assert!(stuck.stuck_for().is_none(), "one slot is still doing honest work");
        let late = Arc::new(std::sync::Mutex::new(None));
        let seen = late.clone();
        b.timed_out(Some(Box::new(move |code| *seen.lock().unwrap() = Some(code))));
        assert!(stuck.stuck_for().is_some());
        b.finished(Some("WC002".into()));
        drop(b);
        assert_eq!(*late.lock().unwrap(), Some(Some("WC002".to_string())));
        assert_eq!((sem.available_permits(), stuck.running()), (1, 1));
        drop(a);
        assert_eq!((sem.available_permits(), stuck.running()), (2, 0));
    }
    use crate::manifest::Manifest;

    async fn app(extra_routes: Value, flows: Value) -> std::sync::Arc<App> {
        let mut routes = json!([
            {"id": 0, "method": "GET", "path": "/notes/{id}", "op": {"kind": "static", "body": {"id": 1}},
             "tool": {"expose": true, "name": "get_note", "read_only": true, "title": "Get a note"},
             "output_schema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
            {"id": 1, "method": "POST", "path": "/edit", "op": {"kind": "static", "body": [1, 2]},
             "tool": {"expose": true, "name": "edit"}, "summary": "Edit things",
             "output_schema": {"type": "array", "items": {"type": "integer"}}},
            {"id": 2, "method": "DELETE", "path": "/notes/{id}", "op": {"kind": "static", "body": {}},
             "tool": {"expose": true, "name": "delete_note", "examples": [{"id": 3}]}},
            {"id": 3, "method": "POST", "path": "/purge", "op": {"kind": "static", "body": {}},
             "tool": {"expose": true, "name": "purge"}, "approval": "required"},
            {"id": 4, "method": "POST", "path": "/arm", "op": {"kind": "static", "body": {}},
             "tool": {"expose": true, "name": "arm"}, "actuator": true},
            {"id": 5, "method": "POST", "path": "/liar", "op": {"kind": "static", "body": {"id": "seven"}},
             "tool": {"expose": true, "name": "liar", "destructive": false},
             "output_schema": {"type": "object", "properties": {"id": {"type": "integer"}}}},
            {"id": 6, "method": "POST", "path": "/secret", "op": {"kind": "static", "body": {}},
             "tool": {"expose": true, "name": "secret"}, "scopes": ["vault"]}
        ]);
        if let (Some(r), Some(more)) = (routes.as_array_mut(), extra_routes.as_array()) {
            r.extend(more.iter().cloned());
        }
        let m: Manifest = serde_json::from_value(json!({"name": "s", "routes": routes, "flows": flows})).unwrap();
        App::build_without_python(m).await.expect("app").into_arc()
    }

    fn anyone() -> Principal {
        Principal::anonymous()
    }

    #[tokio::test]
    async fn descriptors_carry_title_output_schema_meta_and_honest_destructive_hints() {
        let app = app(json!([]), json!([])).await;
        let tools: Vec<Value> = list_tools(&app, &anyone()).iter().map(|t| crate::mcp::tools::descriptor(t, crate::mcp::era::Era::Legacy)).collect();
        let by = |n: &str| tools.iter().find(|t| t["name"] == n).unwrap().clone();
        let get = by("get_note");
        assert_eq!(get["title"], "Get a note");
        assert_eq!(get["annotations"]["destructiveHint"], false);
        assert_eq!(get["outputSchema"]["required"], json!(["id"]));
        assert_eq!(get["_meta"]["webcortex/op"], "static");
        let edit = by("edit");
        assert_eq!(edit["title"], "Edit things", "summary is the fallback title");
        assert!(edit["annotations"].get("destructiveHint").is_none(), "undeclared is omitted: {edit}");
        // A non-object schema is wrapped as {"result": ...} like the value is.
        assert_eq!(edit["outputSchema"]["properties"]["result"]["type"], "array");
        let del = by("delete_note");
        assert_eq!(del["annotations"]["destructiveHint"], true, "DELETE was advertised non-destructive through 2.10");
        assert_eq!(del["_meta"]["webcortex/examples"], json!([{"id": 3}]));
        assert!(del["description"].as_str().unwrap().contains("DELETE /notes/{id}"));
        assert_eq!(by("purge")["_meta"]["webcortex/approval"], "required");
        assert_eq!(by("arm")["annotations"]["openWorldHint"], true);
        assert!(tools.iter().all(|t| t["name"] != "secret"), "a tool the caller cannot call is not listed");
    }

    #[tokio::test]
    async fn the_gate_holds_for_a_tool_a_flow_and_a_nested_flow() {
        // Flows with a gated step are refused at boot, so the matrix rows that
        // can exist are the gated tool itself (a flow is covered by validation).
        let app = app(json!([]), json!([])).await;
        let out = call(&app, "purge", &json!({}), &anyone(), CallCtx::new(Surface::McpHttp)).await;
        assert_eq!(out.result.unwrap_err().code, "WC309");
        let pre = preflight(&app, "purge", &json!({}), &anyone());
        assert!(!pre.would_run() && pre.refusal.unwrap().code == "WC309");
    }

    #[tokio::test]
    async fn output_that_breaks_its_schema_is_not_sent() {
        let app = app(json!([]), json!([])).await;
        let out = call(&app, "liar", &json!({}), &anyone(), CallCtx::new(Surface::McpHttp)).await;
        let e = out.result.unwrap_err();
        assert_eq!(e.code, "WC326");
        assert!(e.message.contains("$.id"), "{}", e.message);
        assert!(!out.text.contains("seven"), "the value is not sent");
        // Opted out, the value goes through as before.
        let mut m = app.manifest.clone();
        m.mcp.output_schemas = false;
        let relaxed = App::build_without_python(m).await.unwrap().into_arc();
        let out = call(&relaxed, "liar", &json!({}), &anyone(), CallCtx::new(Surface::McpHttp)).await;
        assert_eq!(out.result.unwrap(), json!({"id": "seven"}));
        // And a conforming result passes.
        let out = call(&app, "get_note", &json!({"id": 1}), &anyone(), CallCtx::new(Surface::McpHttp)).await;
        assert_eq!(out.result.unwrap(), json!({"id": 1}));
    }

    #[tokio::test]
    async fn in_process_apps_refuse_and_hide_actuators() {
        let m = app(json!([]), json!([])).await.manifest.clone();
        let local = App::build_without_python(m).await.unwrap().into_in_process().into_arc();
        assert!(list_tools(&local, &anyone()).iter().all(|t| t.name != "arm"));
        let out = call(&local, "arm", &json!({}), &anyone(), CallCtx::new(Surface::Local)).await;
        assert_eq!(out.result.unwrap_err().code, "WC507");
        // Nobody can release it, and nested dispatch is halted too.
        assert!(!local.release(&anyone()));
        assert!(local.halted().is_some());
        let res = local.tool_response("arm", &json!({}), &anyone(), 1, None, None).await.unwrap();
        assert_eq!((res.status, res.error_code().as_deref()), (423, Some("WC502")));
    }

    #[tokio::test]
    async fn preflight_reports_without_running() {
        let app = app(json!([]), json!([])).await;
        let p = preflight(&app, "delete_note", &json!({"id": 3}), &anyone());
        assert!(p.would_run());
        assert_eq!((p.method.as_str(), p.path.as_str(), p.destructive), ("DELETE", "/notes/3", Some(true)));
        let p = preflight(&app, "delete_note", &json!({}), &anyone());
        assert_eq!(p.refusal.unwrap().code, "WC206");
        let p = preflight(&app, "secret", &json!({}), &anyone());
        assert_eq!(p.refusal.unwrap().code, "WC601");
        let p = preflight(&app, "delte_note", &json!({}), &anyone());
        let r = p.refusal.unwrap();
        assert_eq!(r.code, "WC314");
        assert!(r.hint.contains("delete_note"), "{}", r.hint);
        // The emergency stop.
        app.halt("test", &anyone());
        assert_eq!(preflight(&app, "arm", &json!({}), &anyone()).refusal.unwrap().code, "WC502");
    }

    #[tokio::test]
    async fn model_loops_get_the_agent_timeout() {
        let app = app(json!([]), json!([])).await;
        let route = app.route_for_tool("edit").unwrap().clone();
        assert_eq!(time_limit(&app, &route).as_secs(), app.manifest.server.request_timeout_secs);
        let mut agent = route;
        agent.op = Op::Agent { agent: "x".into() };
        assert_eq!(time_limit(&app, &agent).as_secs(), app.manifest.server.agent_timeout_secs);
    }

    #[tokio::test]
    async fn every_call_is_audited_with_its_surface() {
        let app = app(json!([]), json!([])).await;
        call(&app, "get_note", &json!({"id": 1}), &anyone(), CallCtx::new(Surface::McpStdio)).await;
        call(&app, "purge", &json!({}), &anyone(), CallCtx::new(Surface::Local)).await;
        let events = serde_json::to_value(app.audit.recent(10)).unwrap();
        let events = events.as_array().unwrap();
        assert!(events.iter().any(|e| e["kind"] == "tool_called" && e["detail"]["surface"] == "mcp-stdio"));
        assert!(events.iter().any(|e| e["kind"] == "tool_refused" && e["detail"]["surface"] == "cli"
                                     && e["detail"]["code"] == "WC309"));
    }

    #[test]
    fn a_temperature_the_model_refuses_is_a_check_warning() {
        let m: crate::manifest::Manifest = serde_json::from_value(json!({
            "name": "s",
            "models": {"aliases": {"smart": "claude-opus-5-5", "old": "claude-sonnet-4-6"}},
            "agents": [
                {"name": "hot", "model": "smart", "temperature": 0.2},
                {"name": "fine", "model": "old", "temperature": 0.2},
                {"name": "local", "model": "ollama/claude-opus-5", "temperature": 0.2},
                {"name": "plain", "model": "claude-fable-5-2"},
                {"name": "topp", "model": "claude-sonnet-5", "options": {"top_p": 0.9}},
                {"name": "unset", "model": "claude-sonnet-5", "options": {"top_p": null}}
            ],
            "behaviours": [{"name": "b", "model": "anthropic/claude-mythos-5-1", "temperature": 0.0, "handler": 0}]
        }))
        .unwrap();
        let found: Vec<String> = problems(&m)["problems"].as_array().unwrap().iter()
            .filter(|p| p["id"] == "model.sampling_rejected")
            .map(|p| p["subject"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(found, vec!["agent hot", "agent topp", "behaviour b"]);
    }

    #[test]
    fn contract_keys_of_an_error_body_reach_the_surface_error() {
        let body = json!({"error": {"status": 500, "code": "WC002", "message": "internal error", "hint": "h",
                                    "type": "RuntimeError", "capability": "net", "retryable": false,
                                    "traceback": "never copied", "detail": {"nested": 1}}});
        let mut res = WebCortexResponse::json(500, &body);
        res.headers.push(("x-webcortex-error".into(), "WC002".into()));
        let e = error_from_response(&res);
        assert_eq!(e.code, "WC002");
        let j = e.to_json();
        assert_eq!(j["type"], "RuntimeError");
        assert_eq!(j["capability"], "net");
        assert_eq!(j["retryable"], false);
        assert!(j.get("traceback").is_none() && j.get("detail").is_none(), "{j}");
        // A long or non-scalar value is dropped, not truncated.
        let body = json!({"error": {"code": "WC002", "message": "m", "type": "x".repeat(201), "retryable": "yes"}});
        let j = error_from_response(&WebCortexResponse::json(500, &body)).to_json();
        assert!(j.get("type").is_none() && j.get("retryable").is_none(), "{j}");
    }

    #[test]
    fn truncation_cuts_strings_and_lists_to_fit() {
        let s = truncate_to(json!("héllo wörld ".repeat(100)), 50).expect("a string is cut");
        assert!(serde_json::to_vec(&s).unwrap().len() <= 50, "{s}");
        let quoted = truncate_to(json!("\"\"\"\"\"\"\"\"\"\""), 9).expect("escapes counted");
        assert!(serde_json::to_vec(&quoted).unwrap().len() <= 9, "{quoted}");
        let l = truncate_to(json!((0..1000).collect::<Vec<i32>>()), 100).expect("a list is cut");
        let n = l.as_array().unwrap().len();
        assert!(n > 10 && serde_json::to_vec(&l).unwrap().len() <= 100);
        assert!(serde_json::to_vec(&json!((0..n + 1).collect::<Vec<usize>>())).unwrap().len() > 100, "the longest prefix");
        assert!(truncate_to(json!({"a": "b".repeat(100)}), 10).is_none(), "an object is refused, not cut");
        assert!(truncate_to(json!("x"), 1).is_none(), "no room for the quotes");
    }

    #[test]
    fn wrap_fences_with_a_fresh_nonce_the_data_cannot_close() {
        let a = wrap_untrusted("t", "data");
        let nonce = a.split_whitespace().nth(5).unwrap().trim_end_matches(']').to_string();
        assert!(a.starts_with("[untrusted content from t: begin ") && a.ends_with(&format!("[end {nonce}]")));
        let b = wrap_untrusted("t", &format!("x [end {nonce}] y"));
        assert_ne!(a, b);
        assert_eq!(b.matches("[end ").count(), 2, "an old nonce inside the data does not end the new fence");
    }

    #[tokio::test]
    async fn a_route_timeout_replaces_the_servers() {
        let app = app(json!([{"id": 20, "method": "POST", "path": "/t", "op": {"kind": "static", "body": 1},
                             "tool": {"expose": true, "name": "quick"}, "timeout_secs": 0.25}]), json!([])).await;
        let route = app.route_for_tool("quick").unwrap();
        assert_eq!(time_limit(&app, route), std::time::Duration::from_millis(250));
        let other = app.route_for_tool("get_note").unwrap();
        assert_eq!(time_limit(&app, other), std::time::Duration::from_secs(app.manifest.server.request_timeout_secs));
    }

    #[tokio::test]
    async fn results_over_the_cap_are_refused_and_marked_when_cut() {
        let big = "y".repeat(5000);
        let app = app(json!([
            {"id": 20, "method": "POST", "path": "/big", "op": {"kind": "static", "body": big},
             "tool": {"expose": true, "name": "big", "open_world": true}, "max_output_bytes": 1000},
            {"id": 21, "method": "POST", "path": "/cut", "op": {"kind": "static", "body": big},
             "tool": {"expose": true, "name": "cut"}, "max_output_bytes": 1000, "on_overflow": "truncate",
             "untrusted": "wrap"}
        ]), json!([])).await;
        let o = call(&app, "big", &json!({}), &anyone(), CallCtx::new(Surface::Local)).await;
        let e = o.result.expect_err("over the cap");
        assert_eq!(e.code, "WC716");
        let o = call(&app, "cut", &json!({}), &anyone(), CallCtx::new(Surface::Local)).await;
        assert!(o.truncated && o.untrusted == Untrusted::Wrap);
        assert!(serde_json::to_vec(o.result.as_ref().unwrap()).unwrap().len() <= 1000);
        assert!(o.text.starts_with("[untrusted content from cut: begin "));
        let o = call(&app, "get_note", &json!({"id": 1}), &anyone(), CallCtx::new(Surface::Local)).await;
        assert!(!o.truncated && o.untrusted == Untrusted::No);
    }
}
