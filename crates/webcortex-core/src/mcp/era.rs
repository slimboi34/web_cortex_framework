//! Protocol eras: the stateless 2026-07-28 form, where every request names
//! its revision in `_meta`, and the `initialize` handshake of the revisions
//! before it. The era is decided per message, so one endpoint (or one stdio
//! process) serves both, and no session is ever minted.

use serde_json::{Value, json};

/// The stateless revision: the version travels on every request.
pub const MODERN: &str = "2026-07-28";

/// Revisions an `initialize` may ask for and get back unchanged, newest first.
pub const HANDSHAKE_VERSIONS: [&str; 4] = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];

/// Every revision this server speaks, for `-32022`'s `data.supported`.
pub const ALL_VERSIONS: [&str; 5] = [MODERN, "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];

/// `_meta` keys of the 2026-07-28 request envelope.
pub const META_VERSION: &str = "io.modelcontextprotocol/protocolVersion";
pub const META_CAPABILITIES: &str = "io.modelcontextprotocol/clientCapabilities";
pub const META_SERVER_INFO: &str = "io.modelcontextprotocol/serverInfo";

/// How long a client may cache a list or discover result.
pub const LIST_TTL_MS: u64 = 300_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Era {
    /// 2026-07-28: `resultType` and serverInfo on every result, cache hints on
    /// lists, structured content as the tool's value.
    Modern,
    /// The handshake revisions: results as 2025-11-25 shapes them.
    Legacy,
}

/// The revision to answer `initialize` with: the client's when this server
/// supports it, otherwise the newest handshake revision.
pub fn negotiate_version(requested: Option<&str>) -> &'static str {
    requested
        .and_then(|r| HANDSHAKE_VERSIONS.iter().find(|v| **v == r))
        .copied()
        .unwrap_or(HANDSHAKE_VERSIONS[0])
}

/// The revision a message's `_meta` names, if it carries the modern envelope.
pub fn requested_version(params: &Value) -> Option<&Value> {
    params.get("_meta").and_then(|m| m.get(META_VERSION))
}

/// Decide a request's era, or the protocol error that refuses it: an
/// unsupported revision (`-32022`), or a modern envelope without the client
/// capabilities it must carry (`-32602`).
pub fn detect(method: &str, params: &Value) -> Result<Era, (i64, String, Value)> {
    let Some(version) = requested_version(params) else {
        // `server/discover` is the modern era's own method; a probe that
        // forgot the envelope is still answered as one.
        return Ok(if method == "server/discover" { Era::Modern } else { Era::Legacy });
    };
    if version.as_str() != Some(MODERN) {
        return Err((
            -32022,
            "Unsupported protocol version".into(),
            json!({"supported": ALL_VERSIONS, "requested": version, "code": "WC220",
                   "hint": crate::errors::hint("WC220")}),
        ));
    }
    let caps = params.get("_meta").and_then(|m| m.get(META_CAPABILITIES));
    if !caps.is_some_and(|c| c.is_object()) {
        return Err((
            -32602,
            format!("a {MODERN} request must carry _meta[\"{META_CAPABILITIES}\"] (an object; {{}} for none)"),
            json!({"code": "WC206", "hint": crate::errors::hint("WC206")}),
        ));
    }
    Ok(Era::Modern)
}

/// The HTTP status a modern JSON-RPC error is answered with.
pub fn http_status(code: i64) -> u16 {
    match code {
        -32700 | -32600 | -32602 | -32020 | -32021 | -32022 => 400,
        -32601 => 404,
        _ => 200,
    }
}

/// Decode an MCP header value: `=?base64?…?=` carries UTF-8 that is not
/// plain visible ASCII. `None` when the value is malformed.
pub fn decode_header(raw: &str) -> Option<String> {
    use base64::Engine as _;
    match raw.strip_prefix("=?base64?").and_then(|r| r.strip_suffix("?=")) {
        Some(b64) => base64::engine::general_purpose::STANDARD
            .decode(b64)
            .ok()
            .and_then(|bytes| String::from_utf8(bytes).ok()),
        None => Some(raw.to_string()),
    }
}

/// Check a modern HTTP request's routing headers against its body:
/// `MCP-Protocol-Version`, `Mcp-Method`, and `Mcp-Name` for the methods that
/// name something. `Err` is the `-32020` message.
pub fn check_headers(
    headers: &std::collections::BTreeMap<String, String>,
    method: &str,
    params: &Value,
) -> Result<(), String> {
    let get = |name: &str| headers.get(name).map(|v| v.trim());
    match get("mcp-protocol-version") {
        Some(v) if v == MODERN => {}
        Some(v) => return Err(format!("MCP-Protocol-Version is {v:?} but the request's _meta names {MODERN}")),
        None => return Err("a 2026-07-28 request must send the MCP-Protocol-Version header".into()),
    }
    match get("mcp-method").map(decode_header) {
        Some(Some(m)) if m == method => {}
        Some(_) => return Err(format!("the Mcp-Method header does not match the body's method {method:?}")),
        None => return Err("a 2026-07-28 request must send the Mcp-Method header".into()),
    }
    let named = match method {
        "tools/call" | "prompts/get" => params.get("name"),
        "resources/read" => params.get("uri"),
        _ => return Ok(()),
    };
    let Some(expected) = named.and_then(|v| v.as_str()) else { return Ok(()) };
    match get("mcp-name").map(decode_header) {
        Some(Some(n)) if n == expected => Ok(()),
        Some(_) => Err(format!("the Mcp-Name header does not match the body's {expected:?}")),
        None => Err(format!("a 2026-07-28 {method} request must send the Mcp-Name header")),
    }
}

/// Stamp a successful result for its era: `resultType` and serverInfo on
/// every modern result, and the cache hints on cacheable ones.
pub fn finish(mut result: Value, era: Era, server_info: &Value, cache: Option<(u64, &'static str)>) -> Value {
    if era == Era::Modern
        && let Some(obj) = result.as_object_mut()
    {
        obj.insert("resultType".into(), json!("complete"));
        let meta = obj.entry("_meta").or_insert_with(|| json!({}));
        if let Some(m) = meta.as_object_mut() {
            m.insert(META_SERVER_INFO.into(), server_info.clone());
        }
        if let Some((ttl, scope)) = cache {
            obj.insert("ttlMs".into(), json!(ttl));
            obj.insert("cacheScope".into(), json!(scope));
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn eras_are_told_apart_by_the_envelope() {
        let modern = json!({"_meta": {META_VERSION: MODERN, META_CAPABILITIES: {}}});
        assert_eq!(detect("tools/list", &modern), Ok(Era::Modern));
        assert_eq!(detect("tools/list", &json!({})), Ok(Era::Legacy));
        assert_eq!(detect("server/discover", &json!({})), Ok(Era::Modern));
        let old = json!({"_meta": {META_VERSION: "2099-01-01", META_CAPABILITIES: {}}});
        let (code, _, data) = detect("tools/list", &old).unwrap_err();
        assert_eq!((code, data["requested"].clone()), (-32022, json!("2099-01-01")));
        assert_eq!(data["supported"].as_array().unwrap().len(), 5);
        let bare = json!({"_meta": {META_VERSION: MODERN}});
        assert_eq!(detect("tools/list", &bare).unwrap_err().0, -32602);
    }

    #[test]
    fn handshake_versions_negotiate_to_themselves_or_the_newest() {
        for v in HANDSHAKE_VERSIONS {
            assert_eq!(negotiate_version(Some(v)), v);
        }
        assert_eq!(negotiate_version(Some("2026-07-28")), "2025-11-25");
        assert_eq!(negotiate_version(Some("2099-01-01")), "2025-11-25");
        assert_eq!(negotiate_version(None), "2025-11-25");
    }

    #[test]
    fn routing_headers_must_match_the_body() {
        use std::collections::BTreeMap;
        let h = |pairs: &[(&str, &str)]| pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect::<BTreeMap<_, _>>();
        let params = json!({"name": "café"});
        let good = h(&[("mcp-protocol-version", MODERN), ("mcp-method", "tools/call"),
                       ("mcp-name", "=?base64?Y2Fmw6k=?=")]);
        assert!(check_headers(&good, "tools/call", &params).is_ok());
        let plain = h(&[("mcp-protocol-version", MODERN), ("mcp-method", "tools/call"), ("mcp-name", "tea")]);
        assert!(check_headers(&plain, "tools/call", &json!({"name": "tea"})).is_ok());
        assert!(check_headers(&plain, "tools/call", &params).is_err(), "wrong name");
        let no_name = h(&[("mcp-protocol-version", MODERN), ("mcp-method", "tools/call")]);
        assert!(check_headers(&no_name, "tools/call", &params).is_err());
        let wrong_method = h(&[("mcp-protocol-version", MODERN), ("mcp-method", "tools/list")]);
        assert!(check_headers(&wrong_method, "tools/call", &params).is_err());
        let old = h(&[("mcp-protocol-version", "2025-06-18"), ("mcp-method", "tools/list")]);
        assert!(check_headers(&old, "tools/list", &json!({})).is_err());
        assert!(check_headers(&h(&[("mcp-method", "tools/list")]), "tools/list", &json!({})).is_err());
        let bad_b64 = h(&[("mcp-protocol-version", MODERN), ("mcp-method", "prompts/get"), ("mcp-name", "=?base64?!!?=")]);
        assert!(check_headers(&bad_b64, "prompts/get", &json!({"name": "p"})).is_err());
        let list = h(&[("mcp-protocol-version", MODERN), ("mcp-method", "tools/list")]);
        assert!(check_headers(&list, "tools/list", &json!({})).is_ok(), "no Mcp-Name needed");
    }

    #[test]
    fn modern_results_are_stamped_and_legacy_ones_are_not() {
        let info = json!({"name": "a", "version": "1"});
        let m = finish(json!({"tools": []}), Era::Modern, &info, Some((LIST_TTL_MS, "public")));
        assert_eq!(m["resultType"], "complete");
        assert_eq!(m["_meta"][META_SERVER_INFO], info);
        assert_eq!((m["ttlMs"].clone(), m["cacheScope"].clone()), (json!(LIST_TTL_MS), json!("public")));
        let l = finish(json!({"tools": []}), Era::Legacy, &info, Some((LIST_TTL_MS, "public")));
        assert_eq!(l, json!({"tools": []}));
        assert_eq!(http_status(-32601), 404);
        assert_eq!(http_status(-32022), 400);
        assert_eq!(http_status(-32603), 200);
    }
}
