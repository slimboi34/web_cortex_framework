//! Model Context Protocol server.
//!
//! This is the feature that earns the "for AI agents" framing. Any route marked
//! `tool=True` is callable by any MCP client the moment the server boots — no
//! separate tool server, no hand-maintained schema, no drift. Tool calls go
//! through [`crate::surface`] to `App::dispatch` in-process, so an agent pays a
//! function call rather than a loopback HTTP round trip, and meets the same
//! scopes, approval gates and emergency stop as any other caller.
//!
//! Two eras are served on one endpoint, decided per message (see [`era`]):
//! the stateless 2026-07-28 form and the `initialize` handshake of 2025-11-25,
//! 2025-06-18, 2025-03-26 and 2024-11-05. Transports: Streamable HTTP
//! (`server.rs`) and stdio (`webcortex-py`), both through [`process`].
//!
//! Not implemented, on purpose: sampling, roots, elicitation, the tasks
//! extension, completion, subscriptions, the old HTTP+SSE transport and MCP
//! logging (deprecated in 2026-07-28; logs go to stderr or OTLP).

pub mod era;
mod page;
pub mod prompts;
pub mod resources;
pub mod stdio;
pub mod tools;

use crate::app::App;
use crate::auth::Principal;
use crate::http::WebCortexResponse;
use crate::surface::{ProgressSink, Surface};
use era::Era;
use serde_json::{Value, json};
use std::collections::BTreeMap;

pub use era::{MODERN as PROTOCOL_VERSION, negotiate_version};
pub use resources::{ERRORS_URI, STATUS_URI};
pub use tools::{EXPLAIN_TOOL, STATUS_TOOL, TRACE_TOOL};

/// Most messages one JSON-RPC batch may carry. Each one can be a tool call;
/// a batch is accepted only from handshake-era clients (2025-06-18 dropped
/// batching, 2026-07-28 refuses it), within this cap.
pub const MAX_BATCH: usize = 32;

/// The methods this server answers, for the hint on an unknown one.
const METHODS: &str = "server/discover, initialize, ping, tools/list, tools/call, resources/list, \
                       resources/templates/list, resources/read, prompts/list, prompts/get";

/// A JSON-RPC error: code, message, and `data` carrying the WC code and hint.
#[derive(Debug, Clone)]
pub struct RpcError {
    pub code: i64,
    pub message: String,
    pub data: Value,
}

impl RpcError {
    pub fn new(code: i64, message: impl Into<String>, wc: &str) -> Self {
        Self { code, message: message.into(), data: json!({"code": wc, "hint": crate::errors::hint(wc)}) }
    }
}

/// Makes a progress sink for one request's `progressToken`; the transport
/// decides where the notifications go.
pub type ProgressFactory<'a> = &'a (dyn Fn(&Value) -> Option<ProgressSink> + Sync);

/// Who is asking, and through which transport.
pub struct Conn<'a> {
    pub caller: &'a Principal,
    pub surface: Surface,
    /// The HTTP request id, so a failing call can be found in the status view.
    pub request_id: &'a str,
    /// The HTTP request's headers: present only on HTTP, where 2026-07-28
    /// requests must mirror their method and name in headers.
    pub headers: Option<&'a BTreeMap<String, String>>,
    /// Charged once per `tools/call`, except one an HTTP POST already paid for.
    pub rate_key: Option<String>,
    pub prepaid: bool,
    pub progress: Option<ProgressFactory<'a>>,
}

impl<'a> Conn<'a> {
    /// A connection with no transport extras: in-process, legacy defaults.
    pub fn local(caller: &'a Principal, surface: Surface) -> Self {
        Self { caller, surface, request_id: "", headers: None, rate_key: None, prepaid: true, progress: None }
    }

    /// The progress sink for a request that asked for progress.
    pub(crate) fn progress_for(&self, params: &Value) -> Option<ProgressSink> {
        let token = params.get("_meta").and_then(|m| m.get("progressToken"))?;
        if !(token.is_string() || token.is_i64() || token.is_u64()) {
            return None;
        }
        self.progress.and_then(|make| make(token))
    }
}

/// An answer to one POST body or stdio line: `None` for "nothing to send"
/// (notifications only), with the HTTP status a modern error calls for.
#[derive(Debug, Clone)]
pub struct Answer {
    pub status: u16,
    pub body: Option<Value>,
}

/// The live view is control-plane data: visible to whoever may read the
/// control plane — anyone when no auth is configured, otherwise
/// `webcortex:admin`. Reaching `/mcp` with `webcortex:mcp` does not show it.
pub(crate) fn may_observe(app: &App, caller: &Principal) -> bool {
    let auth = &app.manifest.auth;
    (auth.api_keys.is_empty() && auth.jwt.is_none()) || caller.has_scope("webcortex:admin")
}

fn auth_configured(app: &App) -> bool {
    !app.manifest.auth.api_keys.is_empty() || app.manifest.auth.jwt.is_some()
}

/// A handshake-era POST with no headers: what every caller of MCP got
/// through 2.10, and what tests and older embedders still call.
pub async fn handle(app: &App, body: &[u8], caller: &Principal) -> WebCortexResponse {
    handle_request(app, body, caller, "").await
}

/// As [`handle`], with the HTTP request id.
pub async fn handle_request(app: &App, body: &[u8], caller: &Principal, request_id: &str) -> WebCortexResponse {
    let mut conn = Conn::local(caller, Surface::McpHttp);
    conn.request_id = request_id;
    respond(process(app, body, &conn).await)
}

/// A Streamable HTTP POST: headers checked for 2026-07-28 requests, errors
/// answered with the status that era calls for.
pub async fn handle_http(app: &App, body: &[u8], conn: &Conn<'_>) -> WebCortexResponse {
    respond(process(app, body, conn).await)
}

fn respond(answer: Answer) -> WebCortexResponse {
    match answer.body {
        Some(v) => WebCortexResponse::json(answer.status, &v),
        // Notifications get 202 with no body, per the spec.
        None => WebCortexResponse { status: 202, headers: vec![], body: bytes::Bytes::new() },
    }
}

/// `GET` or `DELETE` on the endpoint: 2026-07-28 opens no server stream and
/// keeps no session, so both are 405 with `Allow: POST`.
pub fn method_not_allowed(method: &str) -> WebCortexResponse {
    let mut res = WebCortexResponse::coded(
        405,
        "WC202",
        format!("{method} is not allowed on the MCP endpoint; POST a JSON-RPC message"),
    );
    res.headers.push(("allow".into(), "POST".into()));
    res
}

/// Answer one POST body or stdio line.
pub async fn process(app: &App, body: &[u8], conn: &Conn<'_>) -> Answer {
    let modern_header = conn
        .headers
        .and_then(|h| h.get("mcp-protocol-version"))
        .is_some_and(|v| v.trim() == era::MODERN);
    let parsed: Value = match serde_json::from_slice(body) {
        Ok(v) => v,
        Err(e) => {
            let status = if modern_header { 400 } else { 200 };
            return Answer {
                status,
                body: Some(error_obj(Value::Null, &RpcError::new(-32700, format!("parse error: {e}"), "WC205"))),
            };
        }
    };
    match parsed {
        Value::Array(items) => {
            let modern = modern_header || items.iter().any(|i| i.get("params").and_then(era::requested_version).is_some());
            if modern {
                return Answer {
                    status: 400,
                    body: Some(error_obj(
                        Value::Null,
                        &RpcError::new(-32600, "a 2026-07-28 request is one JSON-RPC object, not a batch", "WC205"),
                    )),
                };
            }
            // An empty batch is itself an invalid request (JSON-RPC 2.0 §6).
            if items.is_empty() {
                return Answer {
                    status: 200,
                    body: Some(error_obj(Value::Null, &RpcError::new(-32600, "an empty batch is not a request", "WC205"))),
                };
            }
            if items.len() > MAX_BATCH {
                return Answer {
                    status: 200,
                    body: Some(error_obj(
                        Value::Null,
                        &RpcError::new(
                            -32600,
                            format!("a batch may hold at most {MAX_BATCH} messages ({} sent)", items.len()),
                            "WC405",
                        ),
                    )),
                };
            }
            let mut calls = 0usize;
            let mut out = Vec::new();
            for item in items {
                if let Some((res, _)) = one(app, item, conn, &mut calls).await {
                    out.push(res);
                }
            }
            Answer { status: 200, body: (!out.is_empty()).then_some(Value::Array(out)) }
        }
        single => {
            let mut calls = 0usize;
            match one(app, single, conn, &mut calls).await {
                Some((res, status)) => Answer { status, body: Some(res) },
                None => Answer { status: 202, body: None },
            }
        }
    }
}

/// One JSON-RPC message, as a stdio transport hands it over. `None` for a
/// notification or a response, which are never answered.
pub async fn handle_message(app: &App, msg: Value, conn: &Conn<'_>) -> Option<Value> {
    let mut calls = 0usize;
    one(app, msg, conn, &mut calls).await.map(|(v, _)| v)
}

/// Whether an HTTP POST should be answered as SSE: one `tools/call` with a
/// `progressToken`, from a client whose `Accept` lists `text/event-stream`,
/// of a tool that runs a model loop (agent, behaviour, flow), and otherwise
/// a request this server will answer normally (era and headers in order).
pub fn wants_stream(app: &App, body: &[u8], headers: &BTreeMap<String, String>) -> bool {
    let accepts = headers.get("accept").is_some_and(|a| a.to_ascii_lowercase().contains("text/event-stream"));
    if !accepts {
        return false;
    }
    let Ok(msg) = serde_json::from_slice::<Value>(body) else { return false };
    if msg.get("method").and_then(|m| m.as_str()) != Some("tools/call") || request_id_of(&msg).is_none() {
        return false;
    }
    let params = msg.get("params").cloned().unwrap_or_else(|| json!({}));
    let token = params.get("_meta").and_then(|m| m.get("progressToken"));
    if !token.is_some_and(|t| t.is_string() || t.is_i64() || t.is_u64()) {
        return false;
    }
    let Some(route) = params.get("name").and_then(|n| n.as_str()).and_then(|n| app.route_for_tool(n)) else {
        return false;
    };
    if !crate::surface::runs_a_model_loop(route) {
        return false;
    }
    match era::detect("tools/call", &params) {
        Ok(Era::Modern) => era::check_headers(headers, "tools/call", &params).is_ok(),
        Ok(Era::Legacy) => true,
        Err(_) => false,
    }
}

/// The JSON-RPC id of a single `tools/call` body, as a key.
pub fn call_id(body: &[u8]) -> Option<String> {
    let msg: Value = serde_json::from_slice(body).ok()?;
    (msg.get("method")?.as_str()? == "tools/call").then_some(())?;
    request_id_of(&msg).map(|id| id.to_string())
}

/// The id of a request message, when it is one this server would answer.
pub fn request_id_of(msg: &Value) -> Option<Value> {
    let obj = msg.as_object()?;
    obj.get("method")?.as_str()?;
    obj.get("id").filter(|id| id.is_string() || id.is_number()).cloned()
}

async fn one(app: &App, req: Value, conn: &Conn<'_>, calls: &mut usize) -> Option<(Value, u16)> {
    // Something that is not a request object at all — `[1, 2]`, `"x"` — is an
    // Invalid Request, id null; never dropped as if it were a notification.
    let Some(obj) = req.as_object() else {
        return Some((error_obj(Value::Null, &RpcError::new(-32600, "a JSON-RPC message must be an object", "WC205")), 200));
    };
    let method = obj.get("method").and_then(|m| m.as_str());
    let id = obj.get("id").cloned();

    let Some(method) = method else {
        // A response to a request: this server sends none, so there is nothing
        // to match it to, and a response must never be answered.
        if id.is_some() && (obj.contains_key("result") || obj.contains_key("error")) {
            tracing::debug!("mcp: ignored a JSON-RPC response from the client");
            return None;
        }
        let message = if obj.contains_key("method") { "'method' must be a string" } else { "a request needs a 'method'" };
        return Some((error_obj(valid_id(id.as_ref()), &RpcError::new(-32600, message, "WC205")), 200));
    };

    let Some(id) = id else {
        // A notification. Over HTTP, `notifications/cancelled` stops a call
        // the same authenticated caller started (stdio handles its own);
        // nothing else needs a reaction.
        if method == "notifications/cancelled"
            && conn.surface == Surface::McpHttp
            && !conn.caller.is_anonymous()
            && let Some(rid) = obj.get("params").and_then(|p| p.get("requestId"))
        {
            let key = (conn.caller.id.clone(), rid.to_string());
            if let Some(task) = app.mcp_in_flight().lock().unwrap_or_else(|p| p.into_inner()).remove(&key) {
                task.abort();
            }
        }
        tracing::debug!(method, "mcp notification");
        return None;
    };
    // MCP ids are strings or integers, never null; JSON-RPC allows numbers.
    if !(id.is_string() || id.is_number()) {
        return Some((error_obj(Value::Null, &RpcError::new(-32600, "'id' must be a string or a number", "WC205")), 200));
    }
    // MCP params are always an object. An empty list is read as "no params";
    // anything else is refused rather than silently replaced with nothing.
    let params = match obj.get("params") {
        None | Some(Value::Null) => json!({}),
        Some(Value::Array(a)) if a.is_empty() => json!({}),
        Some(p @ Value::Object(_)) => p.clone(),
        Some(_) => return Some((error_obj(id, &RpcError::new(-32602, "'params' must be an object", "WC206")), 200)),
    };

    let era = match era::detect(method, &params) {
        Ok(e) => e,
        Err((code, message, data)) => {
            return Some((error_obj(id, &RpcError { code, message, data }), era::http_status(code)));
        }
    };
    let status_for = |code: i64| if era == Era::Modern { era::http_status(code) } else { 200 };
    if era == Era::Modern
        && era::requested_version(&params).is_some()
        && let Some(headers) = conn.headers
        && let Err(problem) = era::check_headers(headers, method, &params)
    {
        return Some((error_obj(id, &RpcError::new(-32020, problem, "WC221")), 400));
    }

    let server_info = json!({"name": app.manifest.name, "version": app.manifest.version});
    let scope = if auth_configured(app) { "private" } else { "public" };
    let list_cache = Some((era::LIST_TTL_MS, scope));
    let page_size = app.manifest.mcp.page_size;
    let paged = |(items, names): (Vec<Value>, Vec<String>), key: &str| -> Result<Value, RpcError> {
        let (items, next) =
            page::page(items, &names, &params, page_size).map_err(|m| RpcError::new(-32602, m, "WC206"))?;
        let mut v = json!({key: items});
        if let Some(c) = next {
            v["nextCursor"] = json!(c);
        }
        Ok(v)
    };

    let result: Result<(Value, Cache), RpcError> = match method {
        "initialize" => {
            let requested = params.get("protocolVersion").and_then(|v| v.as_str());
            let result = json!({
                "protocolVersion": negotiate_version(requested),
                "capabilities": capabilities(app, conn.caller),
                "serverInfo": server_info,
                "instructions": instructions(app),
            });
            // The handshake is the legacy era's own: never stamped as modern.
            return Some((json!({"jsonrpc": "2.0", "id": id, "result": result}), 200));
        }
        "server/discover" => Ok((
            json!({
                "supportedVersions": [era::MODERN],
                "capabilities": capabilities(app, conn.caller),
                "instructions": instructions(app),
            }),
            list_cache,
        )),
        // Gone from 2026-07-28, still answered: a liveness probe costs nothing.
        "ping" => Ok((json!({}), None)),
        "tools/list" => paged(tools::list(app, conn.caller, era), "tools").map(|v| (v, list_cache)),
        "tools/call" => {
            let charge = !conn.prepaid || *calls > 0;
            *calls += 1;
            tools::call(app, &params, conn, era, charge).await.map(|v| (v, None))
        }
        "resources/list" => paged(resources::list(app, conn.caller), "resources").map(|v| (v, list_cache)),
        "resources/templates/list" => {
            paged(resources::templates(app, conn.caller), "resourceTemplates").map(|v| (v, list_cache))
        }
        // Resource contents are live data: immediately stale.
        "resources/read" => {
            let started = std::time::Instant::now();
            let answer = resources::read(app, &params, conn.caller, era).await;
            audit_read(app, conn, "resource", params.get("uri"), None, &answer, started);
            answer.map(|v| (v, Some((0, scope))))
        }
        "prompts/list" => paged(prompts::list(app, conn.caller), "prompts").map(|v| (v, list_cache)),
        "prompts/get" => {
            let started = std::time::Instant::now();
            let answer = prompts::get(app, &params, conn.caller).await;
            audit_read(app, conn, "prompt", params.get("name"), params.get("arguments"), &answer, started);
            answer.map(|v| (v, None))
        }
        // The agent CLI's --dry-run: what a call would do, never running it.
        "webcortex/preflight" => {
            let name = params.get("name").and_then(|n| n.as_str()).unwrap_or_default();
            let args = params.get("arguments").cloned().unwrap_or_else(|| json!({}));
            Ok((crate::surface::preflight(app, name, &args, conn.caller).to_json(), None))
        }
        other => {
            let mut e = RpcError::new(-32601, format!("method not found: {other}"), "WC212");
            // WC212's own hint lists control-plane GET paths, no help here.
            e.data["hint"] = json!(format!("This MCP server implements {METHODS}."));
            Err(e)
        }
    };
    Some(match result {
        Ok((value, cache)) => (json!({"jsonrpc": "2.0", "id": id, "result": era::finish(value, era, &server_info, cache)}), 200),
        Err(e) => {
            let status = status_for(e.code);
            (error_obj(id, &e), status)
        }
    })
}

/// How long a client may cache a result, and for whom; `None`: not cacheable.
type Cache = Option<(u64, &'static str)>;

/// What this server offers: tools always; resources and prompts when there
/// are any.
fn capabilities(app: &App, caller: &Principal) -> Value {
    let mut caps = json!({"tools": {"listChanged": false}});
    if resources::any(app, caller) {
        caps["resources"] = json!({"listChanged": false, "subscribe": false});
    }
    if prompts::any(app) {
        caps["prompts"] = json!({"listChanged": false});
    }
    caps
}

/// `app.mcp(instructions=...)`, else the app's description. Fixed at boot
/// from source code; no runtime data reaches it.
fn instructions(app: &App) -> String {
    let m = &app.manifest;
    let text = if !m.mcp.instructions.is_empty() {
        m.mcp.instructions.clone()
    } else if !m.description.is_empty() {
        m.description.clone()
    } else {
        format!("Tools exposed by the {} WebCortex application.", m.name)
    };
    crate::surface::clean(&text)
}

/// The id to answer an invalid request with: its own when usable, else null.
fn valid_id(id: Option<&Value>) -> Value {
    match id {
        Some(v) if v.is_string() || v.is_number() => v.clone(),
        _ => Value::Null,
    }
}

fn error_obj(id: Value, e: &RpcError) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "error": {"code": e.code, "message": e.message, "data": e.data}})
}

/// The audit record of a resource read or a prompt get (tool calls are recorded in
/// `surface::call`).
fn audit_read(app: &App, conn: &Conn<'_>, kind: &'static str, target: Option<&Value>, arguments: Option<&Value>,
              answer: &Result<Value, RpcError>, started: std::time::Instant) {
    if !app.call_log().enabled() {
        return;
    }
    let target = target.and_then(|t| t.as_str()).unwrap_or_default();
    let error = answer.as_ref().err().map(|e| {
        let code = e.data.get("code").and_then(|c| c.as_str()).unwrap_or("WC200");
        let mut se = crate::surface::SurfaceError::new(code, e.message.clone());
        if e.code == -32002 || code == "WC207" || code == "WC314" {
            se.status = Some(404);
        }
        se
    });
    let output_bytes = answer.as_ref().map(|v| serde_json::to_vec(v).map(|b| b.len()).unwrap_or(0)).unwrap_or(0);
    crate::surface::audit(app, conn.surface, conn.caller, crate::surface::AuditFacts {
        kind,
        target,
        arguments,
        destructive: false,
        record_values: false,
        error: error.as_ref(),
        output_bytes,
        started,
        outcome: None,
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::Manifest;

    async fn app() -> std::sync::Arc<App> {
        let m: Manifest = serde_json::from_value(json!({
            "name": "m",
            "routes": [
                {"id": 0, "method": "POST", "path": "/echo", "op": {"kind": "static", "body": {"ok": true}},
                 "tool": {"expose": true, "name": "echo"}},
                {"id": 1, "method": "GET", "path": "/list", "op": {"kind": "static", "body": [1, 2, 3]},
                 "tool": {"expose": true, "name": "list"}}
            ]
        }))
        .unwrap();
        App::build_without_python(m).await.expect("app").into_arc()
    }

    fn who() -> Principal {
        Principal::anonymous()
    }

    async fn send(app: &App, body: Value) -> (u16, Value) {
        let res = handle(app, &serde_json::to_vec(&body).unwrap(), &who()).await;
        let status = res.status;
        (status, if res.body.is_empty() { Value::Null } else { res.json_value() })
    }

    #[tokio::test]
    async fn initialize_answers_with_the_clients_revision_when_supported() {
        let app = app().await;
        for (asked, answered) in [
            (json!("2024-11-05"), "2024-11-05"),
            (json!("2025-03-26"), "2025-03-26"),
            (json!("2025-06-18"), "2025-06-18"),
            (json!("2025-11-25"), "2025-11-25"),
            // 2.11: an unknown revision gets the newest handshake one (was 2025-06-18).
            (json!("2099-01-01"), "2025-11-25"),
            (json!(7), "2025-11-25"),
            (Value::Null, "2025-11-25"),
        ] {
            let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                            "params": {"protocolVersion": asked}})).await;
            assert_eq!(out["result"]["protocolVersion"], answered, "asked {asked}");
        }
    }

    #[tokio::test]
    async fn invalid_messages_get_an_invalid_request_error_not_silence() {
        let app = app().await;
        // 2.5.3 read each of these as a notification and answered 202, empty.
        let (status, out) = send(&app, json!([1, "x"])).await;
        assert_eq!(status, 200);
        let errors = out.as_array().expect("one error per item");
        assert_eq!(errors.len(), 2);
        assert!(errors.iter().all(|e| e["error"]["code"] == -32600 && e["id"].is_null()));

        let (_, out) = send(&app, json!(5)).await;
        assert_eq!(out["error"]["code"], -32600);
        let (_, out) = send(&app, json!([])).await;
        assert_eq!(out["error"]["code"], -32600, "an empty batch is invalid");

        let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": 3})).await;
        assert_eq!((out["error"]["code"].clone(), out["id"].clone()), (json!(-32600), json!(3)));
        let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": 3, "method": 9})).await;
        assert_eq!(out["error"]["code"], -32600);

        for bad in [json!({"a": 1}), json!([1]), json!(true), Value::Null] {
            let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": bad, "method": "ping"})).await;
            assert_eq!(out["error"]["code"], -32600, "id {bad}");
            assert!(out["id"].is_null());
        }
        // Numbers and strings are fine, and are echoed exactly.
        for good in [json!(0), json!(-4), json!(1.5), json!("abc"), json!("")] {
            let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": good, "method": "ping"})).await;
            assert_eq!(out["id"], good);
            assert!(out.get("result").is_some());
        }
    }

    #[tokio::test]
    async fn a_response_from_the_client_is_not_answered() {
        let app = app().await;
        let (status, out) = send(&app, json!({"jsonrpc": "2.0", "id": 4, "result": {}})).await;
        assert_eq!((status, out), (202, Value::Null));
        let (status, _) = send(&app, json!({"jsonrpc": "2.0", "id": 5, "error": {"code": 1, "message": "x"}})).await;
        assert_eq!(status, 202);
        // In a batch beside a request, only the request is answered.
        let (_, out) = send(&app, json!([{"jsonrpc": "2.0", "id": 4, "result": {}},
                                         {"jsonrpc": "2.0", "id": 6, "method": "ping"},
                                         {"jsonrpc": "2.0", "method": "notifications/initialized"}])).await;
        assert_eq!(out.as_array().unwrap().len(), 1);
        assert_eq!(out[0]["id"], 6);
    }

    #[tokio::test]
    async fn tool_arguments_that_are_not_an_object_are_refused() {
        let app = app().await;
        for bad in [json!([1]), json!("n=3"), json!(4)] {
            let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "echo", "arguments": bad}})).await;
            assert_eq!(out["error"]["code"], -32602, "{bad}");
            assert_eq!(out["error"]["data"]["code"], "WC206");
        }
        let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": "echo", "arguments": null}})).await;
        assert_eq!(out["result"]["isError"], false, "null is no arguments");
        let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]})).await;
        assert_eq!(out["error"]["code"], -32602);
        let (_, out) = send(&app, json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": []})).await;
        assert!(out["result"]["tools"].is_array(), "an empty params list is no params");
    }

    #[tokio::test]
    async fn structured_content_is_always_an_object_and_a_full_batch_is_answered_in_order() {
        let app = app().await;
        let calls: Vec<Value> = (0..MAX_BATCH)
            .map(|i| json!({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                            "params": {"name": if i % 2 == 0 { "echo" } else { "list" }}}))
            .collect();
        let (_, out) = send(&app, Value::Array(calls)).await;
        let out = out.as_array().unwrap();
        assert_eq!(out.len(), MAX_BATCH);
        for (i, r) in out.iter().enumerate() {
            assert_eq!(r["id"], i);
            assert!(r["result"]["structuredContent"].is_object());
        }
        assert_eq!(out[1]["result"]["structuredContent"], json!({"result": [1, 2, 3]}));
    }
}

