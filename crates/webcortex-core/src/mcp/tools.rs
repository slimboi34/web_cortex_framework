//! `tools/list` and `tools/call`: the app's tools (through
//! [`crate::surface`]) and the built-in `webcortex_*` ones.

use super::era::Era;
use super::{Conn, RpcError, may_observe};
use crate::app::App;
use crate::auth::Principal;
use crate::surface::{self, CallCtx, Outcome, ToolView};
use serde_json::{Value, json};

/// Built-in tools every app's MCP endpoint offers to callers who may read the
/// control plane, so a coding agent can ask what the running app is doing.
/// An app tool of the same name wins.
pub const STATUS_TOOL: &str = "webcortex_status";
pub const EXPLAIN_TOOL: &str = "webcortex_explain";
pub const TRACE_TOOL: &str = "webcortex_trace";

/// The sections `webcortex_status` can return on their own.
const STATUS_SECTIONS: [&str; 7] = ["requests", "errors", "agents", "usage", "budgets", "estop", "devices"];

/// Every tool `caller` may call, app tools first in manifest order, then the
/// built-ins: deterministic, as the spec asks. With each tool's name.
pub fn list(app: &App, caller: &Principal, era: Era) -> (Vec<Value>, Vec<String>) {
    let mut items: Vec<Value> = Vec::new();
    let mut names: Vec<String> = Vec::new();
    for t in surface::list_tools(app, caller) {
        names.push(t.name.clone());
        items.push(descriptor(&t, era));
    }
    if app.manifest.mcp.builtins && may_observe(app, caller) {
        for b in builtin_tools(app) {
            names.push(b["name"].as_str().unwrap_or_default().to_string());
            items.push(b);
        }
    }
    (items, names)
}

/// One tool as MCP describes it. `destructiveHint` is left out when the tool
/// does not say, so the spec's default (`true`) applies: saying `false` for a
/// tool nobody vouched for is the unsafe direction.
pub fn descriptor(t: &ToolView, era: Era) -> Value {
    let r = t.route;
    let mut annotations = json!({
        "readOnlyHint": r.tool.read_only,
        "idempotentHint": r.tool.idempotent,
        "openWorldHint": t.open_world,
        // Deprecated in 2.11 (read _meta): kept inside annotations this release.
        "requiresApproval": t.approval_required,
        "actuator": r.actuator,
    });
    if let Some(title) = &t.title {
        annotations["title"] = json!(title);
    }
    if let Some(d) = t.destructive {
        annotations["destructiveHint"] = json!(d);
    }
    let mut meta = json!({
        "webcortex/approval": if t.approval_required { "required" } else { "never" },
        "webcortex/actuator": r.actuator,
        "webcortex/op": r.op.kind(),
        "webcortex/destructive": t.destructive,
    });
    if !r.tool.examples.is_empty() {
        meta["webcortex/examples"] = json!(r.tool.examples);
    }
    let mut d = json!({
        "name": t.name,
        "description": t.description,
        "inputSchema": t.input_schema,
        "annotations": annotations,
        "_meta": meta,
    });
    if let Some(title) = &t.title {
        d["title"] = json!(title);
    }
    if let Some(schema) = t.output_schema {
        d["outputSchema"] = match era {
            Era::Modern => schema.clone(),
            Era::Legacy => object_output_schema(schema),
        };
    }
    d
}

/// An output schema with an object at its root, as MCP before 2026-07-28
/// requires: a non-object result is sent as `{"result": value}`, so its
/// schema is wrapped the same way, with `$defs` kept at the root where its
/// `$ref`s point.
pub fn object_output_schema(schema: &Value) -> Value {
    if schema.get("type").and_then(|t| t.as_str()) == Some("object") {
        return schema.clone();
    }
    let mut inner = schema.clone();
    let mut wrapper = json!({"type": "object", "properties": {}, "required": ["result"]});
    if let Some(obj) = inner.as_object_mut() {
        for key in ["$defs", "definitions"] {
            if let Some(defs) = obj.remove(key) {
                wrapper[key] = defs;
            }
        }
    }
    wrapper["properties"]["result"] = inner;
    wrapper
}

pub async fn call(app: &App, params: &Value, conn: &Conn<'_>, era: Era, charge: bool) -> Result<Value, RpcError> {
    let name = params
        .get("name")
        .and_then(|n| n.as_str())
        .ok_or_else(|| RpcError::new(-32602, "tools/call requires a 'name'", "WC206"))?;
    // An argument list or a bare value was coerced to `{}`, and the tool ran
    // with none of what the client meant to pass.
    let args = match params.get("arguments") {
        None | Some(Value::Null) => json!({}),
        Some(a @ Value::Object(_)) => a.clone(),
        Some(_) => return Err(RpcError::new(-32602, "tools/call 'arguments' must be an object", "WC206")),
    };

    if app.manifest.mcp.builtins
        && may_observe(app, conn.caller)
        && let Some(result) = call_builtin(app, name, &args)
    {
        return Ok(result);
    }

    // An unknown tool is a protocol error (-32602), not a tool result.
    // Built-ins the caller may not observe are absent from `tools/list`, so
    // they are unknown here too.
    if app.route_for_tool(name).is_none() {
        let source = if conn.surface == surface::Surface::Local { "cli" } else { "mcp" };
        app.recorder().record_failure(source, &format!("tools/call {name}"), "WC314", conn.request_id);
        return Err(RpcError::new(-32602, format!("unknown tool {name:?}"), "WC314"));
    }

    let ctx = CallCtx {
        surface: conn.surface,
        request_id: conn.request_id.to_string(),
        rate_key: if charge { conn.rate_key.clone() } else { None },
        progress: conn.progress_for(params),
    };
    let outcome = Box::pin(surface::call(app, name, &args, conn.caller, ctx)).await;
    Ok(result(outcome, era))
}

/// A tool call's outcome as an MCP `CallToolResult`. A failing tool is a
/// successful protocol exchange reporting an error, so the model can read it
/// and adapt rather than seeing a transport fault.
pub fn result(outcome: Outcome, era: Era) -> Value {
    match outcome.result {
        Ok(value) => {
            // Before 2026-07-28 `structuredContent` must be an object: a list
            // or scalar result (every `list_*` resource route, for one) is
            // wrapped as `{"result": …}`; strict clients reject the bare value.
            let structured = match era {
                Era::Legacy if !value.is_object() => json!({"result": value}),
                _ => value,
            };
            let mut content = vec![json!({"type": "text", "text": outcome.text})];
            content.extend(outcome.images.iter().filter_map(mcp_image));
            let mut result = json!({"content": content, "structuredContent": structured, "isError": false});
            let mut meta = serde_json::Map::new();
            if outcome.untrusted != crate::manifest::Untrusted::No {
                meta.insert("webcortex/untrusted".into(), json!(true));
                // Beside structuredContent too, which a client may show instead of the text
                // (review round 1, D8; the field Jongo sets).
                result["untrusted"] = json!(true);
            }
            if outcome.truncated {
                meta.insert("webcortex/truncated".into(), json!(true));
            }
            if let Some(id) = &outcome.audit_id {
                meta.insert("webcortex/audit_id".into(), json!(id));
            }
            if !meta.is_empty() {
                result["_meta"] = Value::Object(meta);
            }
            result
        }
        Err(e) => {
            let mut result = json!({
                "content": [{"type": "text", "text": outcome.text}],
                "structuredContent": {"error": e.to_json()},
                "isError": true,
            });
            if outcome.untrusted != crate::manifest::Untrusted::No {
                result["untrusted"] = json!(true);
                result["_meta"] = json!({"webcortex/untrusted": true});
            }
            result
        }
    }
}

/// A canonical base64 image block as an MCP image content item. URL images
/// have no MCP form; their placeholder text already carries the URL.
fn mcp_image(block: &Value) -> Option<Value> {
    let source = block.get("source")?;
    if source.get("type")?.as_str()? != "base64" {
        return None;
    }
    Some(json!({
        "type": "image",
        "data": source.get("data")?,
        "mimeType": source.get("media_type")?,
    }))
}

fn builtin_annotations() -> Value {
    json!({"readOnlyHint": true, "idempotentHint": true, "destructiveHint": false,
           "openWorldHint": false, "requiresApproval": false, "actuator": false})
}

fn builtin_tools(app: &App) -> Vec<Value> {
    let mut out = Vec::new();
    if app.route_for_tool(STATUS_TOOL).is_none() {
        out.push(json!({
            "name": STATUS_TOOL,
            "title": "Live status",
            "description": "What is this WebCortex app doing right now? Uptime, versions, requests per route \
                            and status class, latency, recent errors (code, route, request id), agent runs \
                            in flight and recent (steps, tokens, cost, outcome), budgets, e-stop, devices \
                            and watchers. Pass section to get one part only.",
            "inputSchema": {"type": "object", "properties": {
                "section": {"type": "string", "enum": STATUS_SECTIONS}
            }},
            "annotations": builtin_annotations(),
        }));
    }
    if app.route_for_tool(EXPLAIN_TOOL).is_none() {
        out.push(json!({
            "name": EXPLAIN_TOOL,
            "title": "Explain an error code",
            "description": "Explain a WebCortex error code (WCnnn) from an error body, a run result or the \
                            status view: what it means and what to do about it.",
            "inputSchema": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
            "annotations": builtin_annotations(),
        }));
    }
    if app.route_for_tool(TRACE_TOOL).is_none() && app.tracer().enabled() {
        out.push(json!({
            "name": TRACE_TOOL,
            "title": "Run traces",
            "description": "What did a recent agent, flow or behaviour run do? Without arguments, lists the \
                            recent traces (root run, duration, model and tool calls, tokens, error codes). \
                            With trace_id (from a run result, the x-webcortex-trace header, or \"latest\"), \
                            returns every span: each agent, model call, tool call and handoff with its \
                            parent, duration, tokens and error code.",
            "inputSchema": {"type": "object", "properties": {"trace_id": {"type": "string"}}},
            "annotations": builtin_annotations(),
        }));
    }
    out
}

/// A built-in tool's error result with a hint of its own.
fn builtin_error(code: &str, message: String, hint: &str) -> Value {
    json!({
        "content": [{"type": "text", "text": format!("{message}\n\n[{code}] {hint}")}],
        "structuredContent": {"error": {"code": code, "message": message, "hint": hint}},
        "isError": true,
    })
}

/// A built-in tool call, or `None` when `name` is not one (or an app tool shadows it).
fn call_builtin(app: &App, name: &str, args: &Value) -> Option<Value> {
    if app.route_for_tool(name).is_some() {
        return None;
    }
    let value = match name {
        STATUS_TOOL => {
            let all = app.status();
            match args.get("section").and_then(|s| s.as_str()).filter(|s| !s.is_empty()) {
                None => all,
                Some(section) if STATUS_SECTIONS.contains(&section) && all.get(section).is_some() => {
                    json!({ section: all[section] })
                }
                // A typo used to return the whole document silently, so the
                // caller could not tell its filter had been ignored.
                Some(section) => {
                    return Some(builtin_error(
                        "WC206",
                        format!("unknown status section {section:?}"),
                        &format!("Pass one of {}, or omit section for everything.", STATUS_SECTIONS.join(", ")),
                    ));
                }
            }
        }
        EXPLAIN_TOOL => {
            let code = args.get("code").and_then(|c| c.as_str()).unwrap_or("").trim().to_ascii_uppercase();
            if code.is_empty() {
                return Some(builtin_error(
                    "WC206",
                    "missing required argument \"code\"".into(),
                    "Pass the code to explain, e.g. {\"code\": \"WC402\"}; read webcortex://errors for the list.",
                ));
            }
            match crate::errors::lookup(&code) {
                Some(e) => json!({"code": e.code, "title": e.title, "category": e.category,
                                  "status": e.status, "hint": e.hint}),
                None => {
                    return Some(json!({
                        "content": [{"type": "text", "text": format!("{code:?} is not a WebCortex error code")}],
                        "structuredContent": {"error": {"code": "WC205", "message": "unknown error code",
                                                        "hint": "Codes look like WC201; read webcortex://errors for the list."}},
                        "isError": true,
                    }));
                }
            }
        }
        TRACE_TOOL if app.tracer().enabled() => {
            match args.get("trace_id").and_then(|t| t.as_str()).map(str::trim).filter(|t| !t.is_empty()) {
                None => app.tracer().list(),
                Some(id) => {
                    let id = if id == "latest" { app.tracer().latest().unwrap_or_default() } else { id.to_string() };
                    match app.tracer().get(&id) {
                        Some(trace) => trace,
                        None => {
                            return Some(builtin_error(
                                "WC219",
                                format!("no trace {id:?} is held"),
                                crate::errors::hint("WC219"),
                            ));
                        }
                    }
                }
            }
        }
        _ => return None,
    };
    Some(json!({
        "content": [{"type": "text", "text": serde_json::to_string_pretty(&value).unwrap_or_default()}],
        "structuredContent": value,
        "isError": false,
    }))
}
