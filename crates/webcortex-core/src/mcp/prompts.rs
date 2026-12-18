//! `prompts/list` and `prompts/get`: prompt templates, routes underneath.

use super::RpcError;
use crate::app::App;
use crate::auth::Principal;
use crate::surface;
use serde_json::{Value, json};

pub fn any(app: &App) -> bool {
    !app.manifest.mcp_prompts.is_empty()
}

pub fn list(app: &App, caller: &Principal) -> (Vec<Value>, Vec<String>) {
    let defs = surface::list_prompts(app, caller);
    let names = defs.iter().map(|p| p.name.clone()).collect();
    let items = defs
        .iter()
        .map(|p| {
            let mut v = json!({
                "name": p.name,
                "arguments": p.arguments.iter().map(|a| {
                    let mut arg = json!({"name": a.name, "required": a.required});
                    if !a.description.is_empty() {
                        arg["description"] = json!(surface::clean(&a.description));
                    }
                    arg
                }).collect::<Vec<_>>(),
            });
            if !p.title.is_empty() {
                v["title"] = json!(surface::clean(&p.title));
            }
            if !p.description.is_empty() {
                v["description"] = json!(surface::clean(&p.description));
            }
            v
        })
        .collect();
    (items, names)
}

pub async fn get(app: &App, params: &Value, caller: &Principal) -> Result<Value, RpcError> {
    let Some(name) = params.get("name").and_then(|n| n.as_str()) else {
        return Err(RpcError::new(-32602, "prompts/get requires a 'name'", "WC206"));
    };
    let args = match params.get("arguments") {
        None | Some(Value::Null) => json!({}),
        Some(a @ Value::Object(_)) => a.clone(),
        Some(_) => return Err(RpcError::new(-32602, "prompts/get 'arguments' must be an object", "WC206")),
    };
    match surface::get_prompt(app, name, &args, caller).await {
        Ok((description, messages)) => {
            let mut v = json!({"messages": messages});
            if let Some(d) = description {
                v["description"] = json!(d);
            }
            Ok(v)
        }
        Err(None) => Err(RpcError::new(-32602, format!("unknown prompt {name:?}"), "WC314")),
        Err(Some(e)) => {
            let code = if e.code == "WC206" { -32602 } else { -32603 };
            let mut err = RpcError::new(code, e.message.clone(), &e.code);
            err.data = e.to_json();
            Err(err)
        }
    }
}
