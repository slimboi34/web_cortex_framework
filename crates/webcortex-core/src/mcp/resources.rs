//! `resources/list`, `resources/templates/list` and `resources/read`: the
//! app's resources (routes underneath, through [`crate::surface`]) and the
//! built-in `webcortex://` ones.

use super::era::Era;
use super::{RpcError, may_observe};
use crate::app::App;
use crate::auth::Principal;
use crate::surface::{self, ReadError};
use serde_json::{Value, json};

pub const STATUS_URI: &str = "webcortex://status";
pub const ERRORS_URI: &str = "webcortex://errors";

fn builtins_visible(app: &App, caller: &Principal) -> bool {
    app.manifest.mcp.builtins && may_observe(app, caller)
}

fn builtin_resources() -> Vec<Value> {
    vec![
        json!({
            "uri": STATUS_URI,
            "name": "status",
            "title": "Live status",
            "description": "What the running app is doing: requests per route, recent errors with codes, \
                            agent runs in flight and recent, spend, budgets, e-stop, devices.",
            "mimeType": "application/json",
        }),
        json!({
            "uri": ERRORS_URI,
            "name": "errors",
            "title": "Error catalogue",
            "description": "Every WCnnn error code with its meaning and what to do about it.",
            "mimeType": "application/json",
        }),
    ]
}

fn entry(def: &crate::manifest::ResourceDef, uri_key: &str) -> Value {
    let mut v = json!({uri_key: def.uri, "name": def.name, "mimeType": def.mime_type});
    if !def.title.is_empty() {
        v["title"] = json!(surface::clean(&def.title));
    }
    if !def.description.is_empty() {
        v["description"] = json!(surface::clean(&def.description));
    }
    v
}

/// Whether any resource could be listed: the capability is declared then.
pub fn any(app: &App, caller: &Principal) -> bool {
    !app.manifest.mcp_resources.is_empty() || builtins_visible(app, caller)
}

/// Fixed-URI resources the caller may read, then the built-ins.
pub fn list(app: &App, caller: &Principal) -> (Vec<Value>, Vec<String>) {
    let mut items: Vec<Value> = surface::list_resources(app, caller).iter().map(|d| entry(d, "uri")).collect();
    if builtins_visible(app, caller) {
        items.extend(builtin_resources());
    }
    let names = items.iter().map(|i| i["uri"].as_str().unwrap_or_default().to_string()).collect();
    (items, names)
}

/// Templated resources the caller may read.
pub fn templates(app: &App, caller: &Principal) -> (Vec<Value>, Vec<String>) {
    let defs = surface::list_templates(app, caller);
    let names = defs.iter().map(|d| d.uri.clone()).collect();
    (defs.iter().map(|d| entry(d, "uriTemplate")).collect(), names)
}

/// The resource-not-found error of each era: `-32002` before 2026-07-28,
/// `-32602` from it. An unknown URI and one the caller may not read look the same.
fn not_found(uri: &str, era: Era) -> RpcError {
    let code = if era == Era::Modern { -32602 } else { -32002 };
    let mut e = RpcError::new(code, format!("resource not found: {uri}"), "WC207");
    e.data["uri"] = json!(uri);
    e
}

pub async fn read(app: &App, params: &Value, caller: &Principal, era: Era) -> Result<Value, RpcError> {
    let Some(uri) = params.get("uri").and_then(|u| u.as_str()) else {
        return Err(RpcError::new(-32602, "resources/read requires a 'uri'", "WC206"));
    };
    if uri.starts_with("webcortex://") {
        if !builtins_visible(app, caller) {
            return Err(not_found(uri, era));
        }
        let value = match uri {
            STATUS_URI => app.status(),
            ERRORS_URI => json!({"errors": crate::errors::catalogue_json()}),
            _ => return Err(not_found(uri, era)),
        };
        return Ok(json!({"contents": [{
            "uri": uri,
            "mimeType": "application/json",
            "text": serde_json::to_string_pretty(&value).unwrap_or_default(),
        }]}));
    }
    match surface::read_resource(app, uri, caller).await {
        Ok(c) => {
            let mut item = json!({"uri": c.uri, "mimeType": c.mime_type});
            match c.body {
                Ok(text) => item["text"] = json!(text),
                Err(blob) => item["blob"] = json!(blob),
            }
            let mut out = json!({"contents": [item]});
            if c.untrusted {
                out["_meta"] = json!({"webcortex/untrusted": true});
                out["untrusted"] = json!(true);
            }
            Ok(out)
        }
        Err(ReadError::NotFound) => Err(not_found(uri, era)),
        Err(ReadError::Failed(e)) if e.status == Some(404) => {
            let mut nf = not_found(uri, era);
            nf.data["code"] = json!(e.code);
            nf.data["hint"] = json!(e.hint);
            if let Some(u) = e.extra.get("untrusted") {
                nf.data["untrusted"] = u.clone();
            }
            Err(nf)
        }
        Err(ReadError::Failed(e)) => {
            let code = if e.code == "WC206" || e.code == "WC209" { -32602 } else { -32603 };
            let mut err = RpcError::new(code, e.message.clone(), &e.code);
            err.data = e.to_json();
            Err(err)
        }
    }
}
