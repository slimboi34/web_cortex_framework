//! Model providers.
//!
//! Deliberately *not* a universal LLM abstraction. There are exactly two wire
//! formats here — Anthropic Messages and OpenAI Chat Completions — each
//! implemented properly, plus a trait narrow enough that the runtime never has
//! to know which one it is talking to. The OpenAI format is what Ollama, vLLM,
//! LM Studio, Groq, OpenRouter and OpenAI itself all speak, which is how one
//! implementation covers local models and most hosted ones.
//!
//! The canonical conversation shape is Anthropic's content-block form (text,
//! `tool_use`, `tool_result`). The OpenAI provider translates at its boundary in
//! both directions, so the runtime, the audit trail and the session store see
//! one representation regardless of provider.

use super::{Conversation, ToolSpec};
use crate::manifest::AgentDef;
use futures::future::BoxFuture;
use serde_json::{Value, json};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StopReason {
    EndTurn,
    ToolUse,
    MaxTokens,
    /// The response filled the model's context window before `max_tokens`
    /// (Anthropic's `model_context_window_exceeded`). Cut off, like
    /// `MaxTokens`, and reported as WC330.
    ContextWindow,
    /// The model declined to answer (Anthropic's `refusal`). Never an answer
    /// and never structured output: [`ProviderResponse::refusal`] says why,
    /// and every caller turns it into WC328.
    Refusal,
    Other,
}

/// Why a model declined: Anthropic's `stop_details` on a `refusal`. Either
/// field may be `null` there, permanently, so both are optional.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Refusal {
    /// The policy area (`cyber`, `bio`, `frontier_llm`, `reasoning_extraction`,
    /// `general_harms`, or one added later).
    pub category: Option<String>,
    /// Human-readable, and not stable: shown, never parsed.
    pub explanation: Option<String>,
}

impl Refusal {
    /// The error a caller fails with: catalogued as WC328, category first.
    pub fn message(&self, model: &str) -> String {
        let category = self.category.as_deref().unwrap_or("none given");
        let mut out = format!("model {model:?} refused to answer (WC328, category {category})");
        if let Some(e) = self.explanation.as_deref().filter(|e| !e.is_empty()) {
            out.push_str(": ");
            out.push_str(e);
        }
        out
    }
}

/// The error for a model that was asked twice to answer through `tool` and
/// answered in text both times (WC329).
pub fn not_called_message(tool: &str, model: &str) -> String {
    format!(
        "model {model:?} answered in text instead of calling the {tool} tool, after being asked again \
         (WC329): it does not accept a forced tool_choice, so the call cannot be required"
    )
}

/// What the model is told when it answered in text where a tool call was
/// required and could not be forced.
pub fn call_the_tool_now(tool: &str) -> String {
    format!(
        "You answered in text, but this answer must be a call to the {tool} tool. Call {tool} now, \
         with the whole answer as its arguments, and do not answer in text."
    )
}

#[derive(Debug, Clone)]
pub struct ToolCall {
    pub id: String,
    pub name: String,
    pub arguments: Value,
}

#[derive(Debug, Clone)]
pub struct ProviderResponse {
    pub text: String,
    pub tool_calls: Vec<ToolCall>,
    pub stop_reason: StopReason,
    pub input_tokens: u64,
    pub output_tokens: u64,
    /// Tokens served from the provider's prompt cache. Billed at a fraction of
    /// the input rate, so they are tracked separately.
    pub cache_read_tokens: u64,
    /// Tokens written to the prompt cache this call.
    pub cache_write_tokens: u64,
    /// The concrete model that answered, after alias resolution.
    pub model: String,
    /// The assistant turn exactly as the provider returned it, so it can be
    /// replayed verbatim in the next request without lossy reconstruction.
    pub raw_content: Value,
    /// Why the model declined, when `stop_reason` is `Refusal`.
    pub refusal: Option<Refusal>,
    /// The request named a tool to force, but the model does not accept a
    /// forced `tool_choice`, so it was sent with `tool_choice: auto` and an
    /// instruction to call the tool instead. The model may still have
    /// answered in text: the caller asks once more, then fails with WC329.
    pub unforced: bool,
}

impl ProviderResponse {
    /// Every token the call spent, cached or not: what a budget is charged.
    /// Saturating, because the counts are whatever the upstream reported.
    pub fn total_tokens(&self) -> u64 {
        self.input_tokens
            .saturating_add(self.output_tokens)
            .saturating_add(self.cache_read_tokens)
            .saturating_add(self.cache_write_tokens)
    }

    /// Whether the response calls `tool`.
    pub fn calls(&self, tool: &str) -> bool {
        self.tool_calls.iter().any(|c| c.name == tool)
    }

    /// A forced call that could not be forced and was not made: the model
    /// answered without calling `tool` at all.
    pub fn skipped_unforced(&self, tool: &str) -> bool {
        self.unforced && self.stop_reason != StopReason::Refusal && !self.calls(tool)
    }

    /// The WC328 error for a refusal, `None` for any other response.
    pub fn refusal_error(&self) -> Option<String> {
        (self.stop_reason == StopReason::Refusal)
            .then(|| self.refusal.clone().unwrap_or_default().message(&self.model))
    }
}

/// Everything a provider needs for one completion.
pub struct CompletionRequest<'a> {
    pub agent: &'a AgentDef,
    pub conversation: &'a Conversation,
    pub tools: &'a [ToolSpec],
    /// Force the model to call this tool. This is how structured output is
    /// made a guarantee rather than a request. On a Claude model that refuses
    /// forced tool use ([`refuses_forced_tools`]) the Anthropic provider asks
    /// instead, and marks the response [`ProviderResponse::unforced`].
    pub force_tool: Option<&'a str>,
    /// Extra system text appended after the agent's own system prompt: resolved
    /// context providers, handoff instructions.
    pub system_suffix: &'a str,
}

pub trait ModelProvider: Send + Sync + 'static {
    fn complete<'a>(
        &'a self,
        req: &'a CompletionRequest<'a>,
    ) -> BoxFuture<'a, Result<ProviderResponse, String>>;

    fn name(&self) -> &'static str;

    /// Where requests go, for `webcortex doctor --online`. `None` for
    /// providers with no network endpoint (the fakes).
    fn base_url(&self) -> Option<&str> {
        None
    }
}

fn full_system(req: &CompletionRequest<'_>) -> String {
    let mut s = req.agent.system.clone();
    if !req.system_suffix.is_empty() {
        if !s.is_empty() {
            s.push_str("\n\n");
        }
        s.push_str(req.system_suffix);
    }
    s
}

// ---------------------------------------------------------------------------
// The wire, shared by both formats
// ---------------------------------------------------------------------------

/// Extra attempts after a transient failure: a refused connection, or one of
/// [`RETRY_STATUSES`]. The official SDKs retry the same set twice. A timeout
/// is not retried — the client's timeout is ten minutes, and a third of an
/// hour spent re-asking would outlast any request that is waiting on it.
pub const PROVIDER_RETRIES: u32 = 2;

/// Rate limited, overloaded (529 is Anthropic's), or a gateway that lost its
/// upstream: an answer that is likely to be different a moment later.
pub const RETRY_STATUSES: [u16; 8] = [408, 409, 429, 500, 502, 503, 504, 529];

/// Longest `retry-after` honoured. A longer one is the provider saying "not
/// soon", and the run is better told so now than after a minute of silence.
const MAX_RETRY_AFTER: std::time::Duration = std::time::Duration::from_secs(10);

/// How long to wait before attempt `attempt + 1`.
fn retry_delay(attempt: u32, retry_after: Option<std::time::Duration>) -> std::time::Duration {
    retry_after
        .filter(|d| *d <= MAX_RETRY_AFTER)
        .unwrap_or_else(|| std::time::Duration::from_millis(250u64 << attempt.min(6)))
}

/// Send one completion request and return its JSON body, retrying transient
/// failures. Errors keep the shapes the error classifier reads:
/// `"<label> request failed: …"` (WC303), `"<label> <status>: <detail>"`
/// (WC304) and `"<label> returned an unreadable body: …"` (WC305).
///
/// The body is read as bytes before it is parsed, so an error status survives
/// a body that is not JSON: a 429 or 502 from a proxy answers in text or HTML,
/// and parsing first reported it as an unreadable body, losing the status.
/// The most of a provider's response body that is read: a completion is
/// kilobytes, and a server that sends more (a misconfigured proxy, a hostile
/// endpoint) is refused rather than buffered into memory.
pub const MAX_PROVIDER_BODY: usize = 32 * 1024 * 1024;

/// The HTTP client every model provider uses. Redirects are never followed:
/// reqwest drops `Authorization` on a cross-host redirect but not
/// `x-api-key`, so a provider that answered 307 to another host was sent the
/// Anthropic key (and the prompt, re-POSTed). A redirect is an error naming
/// the status; point the base URL at the final address instead.
pub fn provider_client() -> Option<reqwest::Client> {
    reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(600))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .ok()
}

/// True for a URL whose host is this machine: `localhost` (and `*.localhost`),
/// 127.0.0.0/8 or `::1`, as the URL parser normalises them.
pub fn is_loopback_url(url: &str) -> bool {
    let Ok(parsed) = reqwest::Url::parse(url) else { return false };
    let Some(host) = parsed.host_str() else { return false };
    let host = host.trim_start_matches('[').trim_end_matches(']').trim_end_matches('.').to_ascii_lowercase();
    match host.parse::<std::net::IpAddr>() {
        Ok(ip) => ip.is_loopback() || matches!(ip, std::net::IpAddr::V6(v6) if v6.to_ipv4_mapped().is_some_and(|v4| v4.is_loopback())),
        Err(_) => host == "localhost" || host.ends_with(".localhost"),
    }
}

/// Why a model endpoint may not be used, or `None`. A base URL must be
/// `https://`, or `http://` to this machine (a local Ollama, vLLM or LM
/// Studio): a credential sent in plaintext across a network can be read by
/// anyone on the path. `allow_insecure` (declared providers only) lifts this
/// for an endpoint on a network the operator trusts.
pub fn endpoint_refusal(label: &str, base_url: &str, has_key: bool, allow_insecure: bool) -> Option<String> {
    let lower = base_url.trim().to_ascii_lowercase();
    if lower.starts_with("https://") {
        return None;
    }
    if !lower.starts_with("http://") {
        return Some(format!(
            "{label}: base URL {:?} must start with https:// (or http:// to this machine) (WC111)",
            crate::context::clip(base_url, 120)
        ));
    }
    if is_loopback_url(base_url) || allow_insecure || !has_key {
        return None;
    }
    Some(format!(
        "{label}: refusing to send an API key over plain http to {:?}; use https://, or http:// only to \
         localhost (WC111)",
        reqwest::Url::parse(base_url).ok().and_then(|u| u.host_str().map(str::to_string)).unwrap_or_default()
    ))
}

/// `text` with every occurrence of `secret` masked. Provider errors quote
/// what the upstream said, and some upstreams quote the key they refused.
pub fn scrub_secret(text: String, secret: Option<&str>) -> String {
    match secret {
        Some(k) if k.len() >= 8 && text.contains(k) => text.replace(k, "[redacted]"),
        _ => text,
    }
}

/// Read at most [`MAX_PROVIDER_BODY`] bytes of a response.
async fn read_capped(label: &str, mut res: reqwest::Response) -> Result<Vec<u8>, String> {
    let too_big = || format!("{label} returned an unreadable body: larger than {} MiB, not read", MAX_PROVIDER_BODY >> 20);
    if res.content_length().is_some_and(|n| n > MAX_PROVIDER_BODY as u64) {
        return Err(too_big());
    }
    let mut out: Vec<u8> = Vec::new();
    while let Some(chunk) = res.chunk().await.map_err(|e| format!("{label} returned an unreadable body: {}", e.without_url()))? {
        if out.len() + chunk.len() > MAX_PROVIDER_BODY {
            return Err(too_big());
        }
        out.extend_from_slice(&chunk);
    }
    Ok(out)
}

async fn send_with_retries(label: &str, request: reqwest::RequestBuilder, secret: Option<&str>) -> Result<Value, String> {
    send_unscrubbed(label, request).await.map_err(|e| scrub_secret(e, secret))
}

async fn send_unscrubbed(label: &str, request: reqwest::RequestBuilder) -> Result<Value, String> {
    let mut attempt = 0u32;
    loop {
        let Some(this) = request.try_clone() else {
            return Err(format!("{label} request failed: the request body could not be replayed"));
        };
        let res = match this.send().await {
            Ok(res) => res,
            Err(e) if e.is_connect() && attempt < PROVIDER_RETRIES => {
                tokio::time::sleep(retry_delay(attempt, None)).await;
                attempt += 1;
                continue;
            }
            // Without the URL: a base URL can carry credentials in its userinfo.
            Err(e) => return Err(format!("{label} request failed: {}", e.without_url())),
        };
        let status = res.status();
        let retry_after = res
            .headers()
            .get(reqwest::header::RETRY_AFTER)
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.trim().parse::<f64>().ok())
            .filter(|s| s.is_finite() && *s >= 0.0)
            .map(std::time::Duration::from_secs_f64);
        let body = read_capped(label, res).await?;
        if !status.is_success() {
            if RETRY_STATUSES.contains(&status.as_u16()) && attempt < PROVIDER_RETRIES {
                tracing::debug!(provider = label, %status, attempt, "retrying a transient provider failure");
                tokio::time::sleep(retry_delay(attempt, retry_after)).await;
                attempt += 1;
                continue;
            }
            return Err(format!("{label} {status}: {}", crate::context::clip(&error_detail(&body), 500)));
        }
        return serde_json::from_slice(&body).map_err(|e| {
            format!("{label} returned an unreadable body: {e} (it began {:?})", snippet(&body))
        });
    }
}

/// What an error response says went wrong: `error.message` (both formats),
/// a bare `error` string, or the start of a body that is not JSON at all.
fn error_detail(body: &[u8]) -> String {
    match serde_json::from_slice::<Value>(body) {
        Ok(payload) => match payload.get("error") {
            Some(e) => e
                .get("message")
                .and_then(|m| m.as_str())
                .map(str::to_string)
                .or_else(|| e.as_str().map(str::to_string))
                .unwrap_or_else(|| e.to_string()),
            None => payload
                .get("message")
                .and_then(|m| m.as_str())
                .map(str::to_string)
                .unwrap_or_else(|| "no detail".into()),
        },
        Err(_) => {
            let text = snippet(body);
            if text.is_empty() { "no detail".into() } else { text }
        }
    }
}

/// The first couple of hundred characters of a body, whitespace collapsed.
fn snippet(body: &[u8]) -> String {
    let text = String::from_utf8_lossy(body);
    let mut out: String = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if out.chars().count() > 200 {
        out = out.chars().take(200).collect::<String>() + "…";
    }
    out
}

/// A token count from a `usage` field. Some OpenAI-compatible servers report
/// them as floats (`12.0`); reading only integers charged those calls nothing.
fn token_count(v: Option<&Value>) -> u64 {
    match v {
        Some(Value::Number(n)) => n.as_u64().unwrap_or_else(|| match n.as_f64() {
            Some(f) if f.is_finite() && f > 0.0 => f.round().min(u64::MAX as f64) as u64,
            _ => 0,
        }),
        _ => 0,
    }
}

/// A tool-call id the rest of the turn can rely on: present, non-empty and
/// unique within the turn. A server that omits ids, sends `""`, or repeats one
/// left `tool_result`s that could not be matched to their calls.
fn call_id(given: Option<&str>, seen: &mut std::collections::HashSet<String>) -> String {
    let id = match given.map(str::trim) {
        Some(id) if !id.is_empty() && !seen.contains(id) => id.to_string(),
        _ => format!("call_{}", uuid::Uuid::new_v4().simple()),
    };
    seen.insert(id.clone());
    id
}

/// What a tool call's arguments are taken to be. Anything that is not a JSON
/// object is kept as it came — the runtime refuses such a call (WC317) rather
/// than run the tool with no arguments, which is what a truncated or garbled
/// argument string used to do.
fn call_arguments(raw: Option<&Value>) -> Value {
    match raw {
        None | Some(Value::Null) => json!({}),
        Some(Value::String(s)) if s.trim().is_empty() => json!({}),
        Some(Value::String(s)) => serde_json::from_str::<Value>(s).unwrap_or_else(|_| Value::String(s.clone())),
        Some(v) => v.clone(),
    }
}

/// The `input` a canonical `tool_use` block replays with. Anthropic accepts
/// only an object there; a malformed call is replayed as `{}` and answered
/// with an error result.
fn replay_input(arguments: &Value) -> Value {
    if arguments.is_object() { arguments.clone() } else { json!({}) }
}

// ---------------------------------------------------------------------------
// Anthropic
// ---------------------------------------------------------------------------

/// The `anthropic-version` sent unless configured otherwise.
///
/// `2026-10-21` exists, and WebCortex reads every response field the same way
/// under it, but it refuses `temperature`, `top_p` and `top_k` on every model
/// (a 400 even at the default), and an agent's `temperature=` or a sampling
/// option is a supported declaration. Moving the default would turn those
/// apps' calls into errors, so the newer version is opt-in:
/// [`ANTHROPIC_VERSION_ENV`] or `app.provider(..., api_version=...)`. Its other
/// Messages changes (no `document` blocks in assistant turns, no `citations`
/// on user text) concern blocks WebCortex never writes.
pub const ANTHROPIC_VERSION: &str = "2023-06-01";

/// The environment variable that sets the API version for the built-in
/// Anthropic provider, and for a declared `kind="anthropic"` provider that
/// does not set `api_version` itself.
pub const ANTHROPIC_VERSION_ENV: &str = "WEBCORTEX_ANTHROPIC_VERSION";

/// The first API version that refuses sampling parameters outright.
const SAMPLING_REFUSED_FROM: &str = "2026-10-21";

/// Whether `v` has the shape of an Anthropic API version: `YYYY-MM-DD`.
pub fn valid_api_version(v: &str) -> bool {
    let b = v.as_bytes();
    b.len() == 10
        && b[4] == b'-'
        && b[7] == b'-'
        && b.iter().enumerate().all(|(i, c)| i == 4 || i == 7 || c.is_ascii_digit())
}

/// Why a beta token cannot be sent, if it cannot. Tokens go into the
/// `anthropic-beta` header, so only `[a-z0-9-]` is accepted: nothing that
/// could end the header or start another one.
pub fn beta_problem(token: &str) -> Option<String> {
    if token.is_empty() || token.len() > 64 {
        return Some(format!("beta {token:?} must be 1 to 64 characters"));
    }
    if !token.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-') {
        return Some(format!("beta {token:?} may contain only a-z, 0-9 and '-' (e.g. server-side-fallback-2026-07-01)"));
    }
    None
}

/// Claude models that refuse `tool_choice` `{"type": "tool"}` and `"any"`
/// with a 400 (`tool_choice: type "tool" and "any" are not supported for
/// this model.`), from the Claude API docs as of 2026-11. A forced call to
/// one of them is sent with `tool_choice: auto` instead.
pub const FORCED_TOOL_REFUSED_BY: [&str; 6] = [
    "claude-fable-5-2",
    "claude-mythos-5-2",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-fable-5-1",
    "claude-mythos-5-1",
];

/// Models that answered a forced call with that 400 while this process ran.
/// Kept for the life of the process, so a model released after this list
/// costs one failed request, not one per call.
fn learned_unforceable() -> &'static std::sync::Mutex<std::collections::HashSet<String>> {
    static SET: std::sync::OnceLock<std::sync::Mutex<std::collections::HashSet<String>>> = std::sync::OnceLock::new();
    SET.get_or_init(Default::default)
}

/// Tool schemas the API refused under `strict: true` while this process ran.
fn strict_refused() -> &'static std::sync::Mutex<std::collections::HashSet<String>> {
    static SET: std::sync::OnceLock<std::sync::Mutex<std::collections::HashSet<String>>> = std::sync::OnceLock::new();
    SET.get_or_init(Default::default)
}

/// Whether `id` appears in `model` as a whole name: `claude-opus-5-5` in
/// `anthropic.claude-opus-5-5` or `claude-opus-5-5[1m]`, not in
/// `claude-opus-5-50`.
fn names_model(model: &str, id: &str) -> bool {
    model.match_indices(id).any(|(i, _)| {
        let before = model[..i].chars().next_back();
        let after = model[i + id.len()..].chars().next();
        !before.is_some_and(|c| c.is_ascii_alphanumeric()) && !after.is_some_and(|c| c.is_ascii_alphanumeric())
    })
}

/// Whether a call to `model` must not force a tool: it is a model the docs
/// list as refusing forced tool use, or it answered a forced call with that
/// 400 earlier in this process.
pub fn refuses_forced_tools(model: &str) -> bool {
    FORCED_TOOL_REFUSED_BY.iter().any(|id| names_model(model, id))
        || learned_unforceable().lock().is_ok_and(|s| s.contains(model))
}

/// Whether a Claude model refuses `temperature`, `top_p` and `top_k` with a
/// 400 under every API version: Opus 4.7 and later, Sonnet 5 and later, and
/// the Fable and Mythos models. For `webcortex check`.
pub fn rejects_sampling(model: &str) -> bool {
    let m = model.rsplit('/').next().unwrap_or(model);
    let m = m.rsplit('.').next().unwrap_or(m);
    if m.contains("claude-fable") || m.contains("claude-mythos") {
        return true;
    }
    let version = |family: &str| -> Option<(u32, u32)> {
        let rest = m.split(family).nth(1)?;
        let mut parts = rest.split(|c: char| !c.is_ascii_digit()).filter(|p| !p.is_empty());
        let major: u32 = parts.next()?.parse().ok()?;
        // A dated snapshot's date is not a minor version.
        let minor = parts.next().and_then(|p| (p.len() <= 2).then(|| p.parse().ok()).flatten()).unwrap_or(0);
        Some((major, minor))
    };
    if let Some(v) = version("claude-opus-") {
        return v >= (4, 7);
    }
    if let Some(v) = version("claude-sonnet-") {
        return v >= (5, 0);
    }
    false
}

/// Whether a provider error is the 400 a model gives a forced `tool_choice`
/// it does not support.
fn is_forced_tool_refusal(error: &str) -> bool {
    error.starts_with("anthropic 400") && error.contains("tool_choice") && error.contains("not supported")
}

/// Whether a 400 is about a tool's schema, the answer to a `strict: true`
/// tool whose schema the API cannot compile.
fn is_schema_refusal(error: &str) -> bool {
    error.starts_with("anthropic 400") && (error.contains("strict") || error.contains("schema") || error.contains("grammar"))
}

/// The largest schema sent with `strict: true`, in nodes. The API documents
/// complexity limits without numbers, so a schema past this is sent as it
/// would be anyway (validated by the runtime, not constrained by the API).
const STRICT_MAX_NODES: usize = 200;

/// Whether `schema` can be sent with `strict: true`: inside the JSON Schema
/// subset strict tool use compiles, by a conservative reading of the docs.
/// Every object closed with `additionalProperties: false`; types, `enum`,
/// `const`, `anyOf` (not beside `type` or `properties`), `items`, `minItems`
/// of 0 or 1, the listed string formats and annotations. Anything else
/// (`$ref`, bounds, `pattern`, `oneOf`, `allOf`, `nullable`, …) and the tool
/// is sent without `strict`, as it is to every model that accepts forcing.
pub fn strict_compatible(schema: &Value) -> bool {
    fn node(v: &Value, depth: usize, budget: &mut usize) -> bool {
        const FORMATS: [&str; 10] = ["date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"];
        const TYPES: [&str; 7] = ["object", "array", "string", "integer", "number", "boolean", "null"];
        let Some(map) = v.as_object() else { return false };
        if depth > 16 || *budget == 0 {
            return false;
        }
        *budget -= 1;
        let scalar = |v: &Value| !v.is_object() && !v.is_array();
        let types: Vec<&str> = match map.get("type") {
            None => Vec::new(),
            Some(Value::String(t)) => vec![t.as_str()],
            Some(Value::Array(ts)) => match ts.iter().map(|t| t.as_str()).collect::<Option<Vec<_>>>() {
                Some(ts) => ts,
                None => return false,
            },
            Some(_) => return false,
        };
        if !types.iter().all(|t| TYPES.contains(t)) {
            return false;
        }
        for (key, value) in map {
            let ok = match key.as_str() {
                "type" | "description" | "title" | "default" => true,
                "enum" => value.as_array().is_some_and(|vs| !vs.is_empty() && vs.iter().all(scalar)),
                "const" => scalar(value),
                "format" => value.as_str().is_some_and(|f| FORMATS.contains(&f)),
                "minItems" => matches!(value.as_u64(), Some(0 | 1)),
                "required" => value.as_array().is_some_and(|r| r.iter().all(Value::is_string)),
                "additionalProperties" => value == &Value::Bool(false),
                "properties" => value
                    .as_object()
                    .is_some_and(|props| props.values().all(|p| node(p, depth + 1, budget))),
                "items" => node(value, depth + 1, budget),
                "anyOf" => {
                    !map.contains_key("type")
                        && !map.contains_key("properties")
                        && value.as_array().is_some_and(|alts| !alts.is_empty() && alts.iter().all(|a| node(a, depth + 1, budget)))
                }
                _ => false,
            };
            if !ok {
                return false;
            }
        }
        // Every object is closed, which strict mode requires.
        let is_object = types.contains(&"object") || map.contains_key("properties");
        !is_object || map.get("additionalProperties") == Some(&Value::Bool(false))
    }
    let mut budget = STRICT_MAX_NODES;
    schema.get("type").and_then(Value::as_str) == Some("object") && node(schema, 0, &mut budget)
}

/// How the tool a request forces is asked for on the wire.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Forcing {
    /// `tool_choice: {"type": "tool", "name": …}`, as for every model that
    /// accepts it.
    Forced,
    /// `tool_choice: auto`, an instruction in the system prompt, and
    /// `strict: true` on the tool when its schema qualifies and `strict` is
    /// allowed.
    Asked { strict: bool },
}

pub struct AnthropicProvider {
    client: reqwest::Client,
    api_key: String,
    base_url: String,
    version: String,
}

impl AnthropicProvider {
    /// Build from the environment. Returns `None` when no key is configured, so
    /// an app with declared-but-unused agents still boots, and `Some(Err)`
    /// when [`ANTHROPIC_VERSION_ENV`] is set to something that is not a
    /// version (reported when a Claude model is asked for, and by `doctor`).
    pub fn from_env() -> Option<Result<Self, String>> {
        let api_key = std::env::var("ANTHROPIC_API_KEY").ok().filter(|k| !k.is_empty())?;
        let base_url = std::env::var("ANTHROPIC_BASE_URL")
            .unwrap_or_else(|_| "https://api.anthropic.com".into());
        let provider = Self::new(api_key, base_url)?;
        Some(match version_from_env() {
            Ok(Some(v)) => provider.with_version(&v),
            Ok(None) => Ok(provider),
            Err(e) => Err(e),
        })
    }

    pub fn new(api_key: String, base_url: String) -> Option<Self> {
        Some(Self {
            client: provider_client()?,
            api_key,
            base_url,
            version: ANTHROPIC_VERSION.into(),
        })
    }

    /// The same provider sending `anthropic-version: version`.
    pub fn with_version(mut self, version: &str) -> Result<Self, String> {
        if !valid_api_version(version) {
            return Err(format!(
                "{version:?} is not an Anthropic API version (YYYY-MM-DD, e.g. 2026-10-21) (WC101)"
            ));
        }
        self.version = version.to_string();
        Ok(self)
    }

    /// The `anthropic-version` this provider sends.
    pub fn version(&self) -> &str {
        &self.version
    }

    async fn send(&self, req: &CompletionRequest<'_>, body: &Value) -> Result<Value, String> {
        let mut request = self
            .client
            .post(format!("{}/v1/messages", self.base_url.trim_end_matches('/')))
            .header("x-api-key", &self.api_key)
            .header("anthropic-version", &self.version)
            .header("content-type", "application/json");
        let betas = &req.agent.betas;
        if !betas.is_empty() {
            // Refused at boot already; checked again because this is a header.
            if let Some(problem) = betas.iter().find_map(|b| beta_problem(b)) {
                return Err(format!("agent {:?}: {problem} (WC101)", req.agent.name));
            }
            request = request.header("anthropic-beta", betas.join(","));
        }
        send_with_retries("anthropic", request.json(body), Some(&self.api_key)).await
    }
}

/// [`ANTHROPIC_VERSION_ENV`], when set: `Err` when it is not a version.
pub fn version_from_env() -> Result<Option<String>, String> {
    match std::env::var(ANTHROPIC_VERSION_ENV) {
        Ok(v) if v.trim().is_empty() => Ok(None),
        Ok(v) if valid_api_version(v.trim()) => Ok(Some(v.trim().to_string())),
        Ok(v) => Err(format!(
            "{ANTHROPIC_VERSION_ENV} is {v:?}, which is not an Anthropic API version (YYYY-MM-DD, \
             e.g. 2026-10-21); unset it to send {ANTHROPIC_VERSION} (WC101)"
        )),
        Err(_) => Ok(None),
    }
}

impl ModelProvider for AnthropicProvider {
    fn name(&self) -> &'static str {
        "anthropic"
    }

    fn base_url(&self) -> Option<&str> {
        Some(&self.base_url)
    }

    fn complete<'a>(
        &'a self,
        req: &'a CompletionRequest<'a>,
    ) -> BoxFuture<'a, Result<ProviderResponse, String>> {
        Box::pin(async move {
            let agent = req.agent;
            let forced = req.force_tool.filter(|_| !req.tools.is_empty());
            let mut forcing = if forced.is_some() && refuses_forced_tools(&agent.model) {
                Forcing::Asked { strict: true }
            } else {
                Forcing::Forced
            };
            loop {
                let body = anthropic_body_as(req, forcing);
                if self.version.as_str() >= SAMPLING_REFUSED_FROM
                    && let Some(k) = ["temperature", "top_p", "top_k"].into_iter().find(|k| body.get(k).is_some())
                {
                    return Err(format!(
                        "agent {:?} sends {k}, which anthropic-version {} refuses on every model; remove \
                         it (temperature= or options=), or send API version {ANTHROPIC_VERSION} (WC101)",
                        agent.name, self.version
                    ));
                }
                match self.send(req, &body).await {
                    Ok(payload) => {
                        let mut response = parse_anthropic(&payload, &agent.model)?;
                        response.unforced = matches!(forcing, Forcing::Asked { .. });
                        return Ok(response);
                    }
                    // An unlisted model that refuses forcing: ask instead,
                    // and remember it, so no later call pays for the 400.
                    Err(e) if forced.is_some() && forcing == Forcing::Forced && is_forced_tool_refusal(&e) => {
                        tracing::info!(model = %agent.model, "the model refuses a forced tool_choice; asking instead");
                        if let Ok(mut set) = learned_unforceable().lock() {
                            set.insert(agent.model.clone());
                        }
                        forcing = Forcing::Asked { strict: true };
                    }
                    // A schema the API would not compile under `strict`:
                    // send it as every other model gets it, and remember.
                    Err(e) if forcing == (Forcing::Asked { strict: true }) && strict_tool(req, forcing).is_some() && is_schema_refusal(&e) => {
                        if let (Some(schema), Ok(mut set)) = (strict_tool(req, forcing), strict_refused().lock()) {
                            set.insert(schema.to_string());
                        }
                        forcing = Forcing::Asked { strict: false };
                    }
                    Err(e) => return Err(e),
                }
            }
        })
    }
}

/// A temperature as the number the app wrote. It is held as an `f32`, and
/// widening one to `f64` sends `0.9` as `0.8999999761581421`; going through
/// its shortest decimal form sends `0.9`.
fn wire_temperature(t: f32) -> Value {
    json!(t.to_string().parse::<f64>().unwrap_or(f64::from(t)))
}

/// The Messages API request body for one completion, as it is first sent: a
/// forced tool is forced, unless the model refuses forcing
/// ([`refuses_forced_tools`]), when it is asked for instead (see
/// [`AnthropicProvider`]'s `complete`).
pub fn anthropic_body(req: &CompletionRequest<'_>) -> Value {
    let forcing = if req.force_tool.is_some() && refuses_forced_tools(&req.agent.model) {
        Forcing::Asked { strict: true }
    } else {
        Forcing::Forced
    };
    anthropic_body_as(req, forcing)
}

/// The schema of the forced tool, when it goes out with `strict: true`.
fn strict_tool<'a>(req: &'a CompletionRequest<'_>, forcing: Forcing) -> Option<&'a Value> {
    let Forcing::Asked { strict: true } = forcing else { return None };
    let name = req.force_tool?;
    let schema = &req.tools.iter().find(|t| t.name == name)?.input_schema;
    let refused = strict_refused().lock().is_ok_and(|s| s.contains(&schema.to_string()));
    (!refused && strict_compatible(schema)).then_some(schema)
}

fn anthropic_body_as(req: &CompletionRequest<'_>, forcing: Forcing) -> Value {
    let agent = req.agent;
    let messages: Vec<Value> = req
        .conversation
        .messages
        .iter()
        .map(|m| json!({"role": m.role, "content": m.content}))
        .collect();

    let mut body = json!({
        "model": agent.model,
        "max_tokens": agent.max_tokens,
        "messages": messages,
    });
    // Only when the app set one: Claude Opus 5, Opus 4.7/4.8 and Sonnet 5
    // reject sampling parameters outright.
    if let Some(t) = agent.temperature {
        body["temperature"] = wire_temperature(t);
    }

    let forced = req.force_tool.filter(|_| !req.tools.is_empty());
    let asked = forced.filter(|_| matches!(forcing, Forcing::Asked { .. }));
    let system = full_system(req);
    let mut blocks = Vec::new();
    if !system.is_empty() {
        // Block form so a cache breakpoint can sit on it. The system prompt
        // and tool list are identical on every step of a run, which is exactly
        // the shape prompt caching rewards.
        let mut block = json!({"type": "text", "text": system});
        if agent.cache {
            block["cache_control"] = json!({"type": "ephemeral"});
        }
        blocks.push(block);
    }
    // A tool that cannot be forced is asked for: a block of its own, after
    // the cached one, so the cached prefix is the same on every step.
    if let Some(name) = asked {
        blocks.push(json!({"type": "text", "text": format!(
            "Answer by calling the {name} tool now: its arguments are your whole answer. \
             Do not answer in plain text."
        )}));
    }
    if !blocks.is_empty() {
        body["system"] = Value::Array(blocks);
    }
    if !req.tools.is_empty() {
        let n = req.tools.len();
        let strict = strict_tool(req, forcing).is_some();
        body["tools"] = Value::Array(
            req.tools
                .iter()
                .enumerate()
                .map(|(i, t)| {
                    let mut tool = json!({
                        "name": t.name,
                        "description": t.description,
                        "input_schema": t.input_schema,
                    });
                    if strict && asked == Some(t.name.as_str()) {
                        tool["strict"] = json!(true);
                    }
                    if agent.cache && i + 1 == n {
                        tool["cache_control"] = json!({"type": "ephemeral"});
                    }
                    tool
                })
                .collect(),
        );
        match (forced, forcing) {
            (Some(name), Forcing::Forced) => body["tool_choice"] = json!({"type": "tool", "name": name}),
            (Some(_), Forcing::Asked { .. }) => body["tool_choice"] = json!({"type": "auto"}),
            (None, _) => {}
        }
    }
    apply_options(&mut body, &agent.options);
    body
}

/// Merge an agent's request options into a provider request body.
///
/// Each key becomes a top-level field of the body, replacing whatever the
/// runtime put there; a `null` value removes the field instead (how
/// `max_tokens` is swapped for `max_completion_tokens` on models that insist).
/// The fields the tool loop depends on ([`crate::manifest::RESERVED_OPTIONS`])
/// are skipped here as well as refused at boot, so no path can clobber them.
pub fn apply_options(body: &mut Value, options: &crate::manifest::RequestOptions) {
    let Some(map) = body.as_object_mut() else { return };
    for (key, value) in options {
        if crate::manifest::RESERVED_OPTIONS.contains(&key.as_str()) {
            continue;
        }
        if value.is_null() {
            map.remove(key);
        } else {
            map.insert(key.clone(), value.clone());
        }
    }
}

pub fn parse_anthropic(payload: &Value, model: &str) -> Result<ProviderResponse, String> {
    let content = payload
        .get("content")
        .and_then(|c| c.as_array())
        .ok_or("anthropic returned an unreadable body: the response had no content array")?;

    let mut text = String::new();
    let mut tool_calls = Vec::new();
    let mut raw = Vec::with_capacity(content.len());
    let mut seen = std::collections::HashSet::new();

    for block in content {
        match block.get("type").and_then(|t| t.as_str()) {
            Some("text") => {
                if let Some(t) = block.get("text").and_then(|t| t.as_str()) {
                    text.push_str(t);
                }
                raw.push(block.clone());
            }
            Some("tool_use") => {
                let id = call_id(block.get("id").and_then(|i| i.as_str()), &mut seen);
                let name = block.get("name").and_then(|n| n.as_str()).unwrap_or_default().to_string();
                let arguments = call_arguments(block.get("input"));
                // Replayed with the id and input the rest of the turn uses, so
                // a repaired id still pairs with its result.
                let mut replay = block.clone();
                replay["id"] = json!(id);
                replay["input"] = replay_input(&arguments);
                raw.push(replay);
                tool_calls.push(ToolCall { id, name, arguments });
            }
            _ => raw.push(block.clone()),
        }
    }

    let stop_reason = match payload.get("stop_reason").and_then(|s| s.as_str()) {
        Some("tool_use") => StopReason::ToolUse,
        Some("end_turn") | Some("stop_sequence") => StopReason::EndTurn,
        Some("max_tokens") => StopReason::MaxTokens,
        Some("model_context_window_exceeded") => StopReason::ContextWindow,
        Some("refusal") => StopReason::Refusal,
        // `pause_turn` is the one other value, and it cannot arise: it ends a
        // server-tool loop, and WebCortex never sends a server tool (every
        // tool is a route with an input schema, and `tools` is a reserved
        // option no app can set).
        _ => StopReason::Other,
    };
    let refusal = (stop_reason == StopReason::Refusal).then(|| {
        let details = payload.get("stop_details");
        let field = |k: &str| details.and_then(|d| d.get(k)).and_then(|v| v.as_str()).map(str::to_string);
        Refusal { category: field("category"), explanation: field("explanation") }
    });

    // With `usage.iterations` (a server-side fallback, compaction), the top
    // level counts only the attempt that produced this message; every
    // attempt is billed on its own entry, so a budget is charged their sum.
    let usage = payload.get("usage");
    let iterations = usage
        .and_then(|u| u.get("iterations"))
        .and_then(|i| i.as_array())
        .filter(|i| !i.is_empty());
    let get = |k: &str| match iterations {
        Some(attempts) => attempts.iter().fold(0u64, |sum, a| sum.saturating_add(token_count(a.get(k)))),
        None => token_count(usage.and_then(|u| u.get(k))),
    };
    Ok(ProviderResponse {
        text,
        tool_calls,
        stop_reason,
        input_tokens: get("input_tokens"),
        output_tokens: get("output_tokens"),
        cache_read_tokens: get("cache_read_input_tokens"),
        cache_write_tokens: get("cache_creation_input_tokens"),
        model: payload
            .get("model")
            .and_then(|m| m.as_str())
            .unwrap_or(model)
            .to_string(),
        raw_content: Value::Array(raw),
        refusal,
        unforced: false,
    })
}

// ---------------------------------------------------------------------------
// OpenAI Chat Completions — Ollama, vLLM, LM Studio, OpenAI, Groq, OpenRouter
// ---------------------------------------------------------------------------

pub struct OpenAiCompatProvider {
    client: reqwest::Client,
    api_key: Option<String>,
    base_url: String,
    label: &'static str,
}

impl OpenAiCompatProvider {
    pub fn new(base_url: String, api_key: Option<String>, label: &'static str) -> Option<Self> {
        Some(Self {
            client: provider_client()?,
            api_key,
            base_url,
            label,
        })
    }
}

impl ModelProvider for OpenAiCompatProvider {
    fn name(&self) -> &'static str {
        self.label
    }

    fn base_url(&self) -> Option<&str> {
        Some(&self.base_url)
    }

    fn complete<'a>(
        &'a self,
        req: &'a CompletionRequest<'a>,
    ) -> BoxFuture<'a, Result<ProviderResponse, String>> {
        Box::pin(async move {
            let agent = req.agent;
            let body = openai_body(req);

            let mut builder = self
                .client
                .post(format!("{}/chat/completions", self.base_url.trim_end_matches('/')))
                .header("content-type", "application/json");
            if let Some(key) = &self.api_key {
                builder = builder.bearer_auth(key);
            }
            let payload = send_with_retries(self.label, builder.json(&body), self.api_key.as_deref()).await?;
            parse_openai(&payload, &agent.model)
        })
    }
}

/// The Chat Completions request for one step.
pub fn openai_body(req: &CompletionRequest) -> Value {
    let agent = req.agent;
    let mut messages: Vec<Value> = Vec::new();
    let system = full_system(req);
    if !system.is_empty() {
        messages.push(json!({"role": "system", "content": system}));
    }
    for m in &req.conversation.messages {
        messages.extend(to_openai_messages(&m.role, &m.content));
    }

    let mut body = json!({
        "model": agent.model,
        "max_tokens": agent.max_tokens,
        "messages": messages,
    });
    if let Some(t) = agent.temperature {
        body["temperature"] = wire_temperature(t);
    }
    // Only when the app set it. `none` is how a local thinking model (Qwen,
    // Gemma 4, MiniCPM through Ollama) is told to answer instead of deliberate.
    if let Some(r) = &agent.reasoning {
        body["reasoning_effort"] = json!(r);
    }
    if !req.tools.is_empty() {
        body["tools"] = Value::Array(
            req.tools
                .iter()
                .map(|t| {
                    json!({
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.input_schema,
                        }
                    })
                })
                .collect(),
        );
        if let Some(name) = req.force_tool {
            body["tool_choice"] = json!({"type": "function", "function": {"name": name}});
        }
    }
    apply_options(&mut body, &agent.options);
    body
}

/// Translate one canonical (Anthropic-shaped) message into OpenAI messages.
/// A user turn holding tool results becomes one `tool` message per result.
///
/// OpenAI `tool` messages carry text only, so images a tool returned travel in
/// one `user` message after the tool messages, labelled with the call they
/// came from. Images sent with the input become `image_url` parts.
pub fn to_openai_messages(role: &str, content: &Value) -> Vec<Value> {
    match (role, content) {
        (_, Value::String(s)) => vec![json!({"role": role, "content": s})],
        ("user", Value::Array(blocks)) => {
            let mut out = Vec::new();
            let mut text = String::new();
            let mut parts: Vec<Value> = Vec::new();
            for b in blocks {
                match b.get("type").and_then(|t| t.as_str()) {
                    Some("tool_result") => {
                        let id = b.get("tool_use_id").cloned().unwrap_or(Value::Null);
                        let (body, images) = match b.get("content") {
                            Some(Value::String(s)) => (s.clone(), Vec::new()),
                            Some(Value::Array(inner)) => (
                                crate::agent::message_text(&Value::Array(inner.clone())),
                                inner.iter().filter_map(super::vision::openai_part).collect(),
                            ),
                            Some(other) => (other.to_string(), Vec::new()),
                            None => (String::new(), Vec::new()),
                        };
                        if !images.is_empty() {
                            parts.push(json!({"type": "text", "text": format!(
                                "Images returned by tool call {}:",
                                id.as_str().unwrap_or("?")
                            )}));
                            parts.extend(images);
                        }
                        out.push(json!({"role": "tool", "tool_call_id": id, "content": body}));
                    }
                    Some("text") => {
                        if let Some(t) = b.get("text").and_then(|t| t.as_str()) {
                            text.push_str(t);
                        }
                    }
                    Some("image") => parts.extend(super::vision::openai_part(b)),
                    _ => {}
                }
            }
            if parts.is_empty() {
                if !text.is_empty() {
                    out.push(json!({"role": "user", "content": text}));
                }
            } else {
                if !text.is_empty() {
                    parts.push(json!({"type": "text", "text": text}));
                }
                out.push(json!({"role": "user", "content": parts}));
            }
            out
        }
        ("assistant", Value::Array(blocks)) => {
            let mut text = String::new();
            let mut calls = Vec::new();
            for b in blocks {
                match b.get("type").and_then(|t| t.as_str()) {
                    Some("text") => {
                        if let Some(t) = b.get("text").and_then(|t| t.as_str()) {
                            text.push_str(t);
                        }
                    }
                    Some("tool_use") => calls.push(json!({
                        "id": b.get("id").cloned().unwrap_or(Value::Null),
                        "type": "function",
                        "function": {
                            "name": b.get("name").cloned().unwrap_or(Value::Null),
                            "arguments": b.get("input")
                                .map(|i| i.to_string())
                                .unwrap_or_else(|| "{}".into()),
                        }
                    })),
                    _ => {}
                }
            }
            let mut m = json!({"role": "assistant"});
            m["content"] = if text.is_empty() { Value::Null } else { json!(text) };
            if !calls.is_empty() {
                m["tool_calls"] = Value::Array(calls);
            }
            vec![m]
        }
        (_, other) => vec![json!({"role": role, "content": other.to_string()})],
    }
}

pub fn parse_openai(payload: &Value, model: &str) -> Result<ProviderResponse, String> {
    // OpenRouter and some proxies report a failure in a 200 body.
    if payload.get("choices").is_none()
        && let Some(e) = payload.get("error")
    {
        return Err(format!("the provider returned an error: {}", error_detail(json!({"error": e}).to_string().as_bytes())));
    }
    let choice = payload
        .get("choices")
        .and_then(|c| c.as_array())
        .and_then(|c| c.first())
        .ok_or("the provider returned an unreadable body: the chat completion had no choices")?;
    let message = choice
        .get("message")
        .filter(|m| m.is_object())
        .ok_or("the provider returned an unreadable body: the chat completion choice had no message")?;

    let text = match message.get("content") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(parts)) => parts
            .iter()
            .filter_map(|p| p.get("text").and_then(|t| t.as_str()))
            .collect::<Vec<_>>()
            .join(""),
        _ => String::new(),
    };

    let mut tool_calls = Vec::new();
    let mut raw = Vec::new();
    if !text.is_empty() {
        raw.push(json!({"type": "text", "text": text}));
    }
    if let Some(calls) = message.get("tool_calls").and_then(|c| c.as_array()) {
        let mut seen = std::collections::HashSet::new();
        for c in calls {
            let id = call_id(c.get("id").and_then(|i| i.as_str()), &mut seen);
            let f = c.get("function").cloned().unwrap_or(Value::Null);
            let name = f
                .get("name")
                .and_then(|n| n.as_str())
                .unwrap_or_default()
                .to_string();
            let arguments = call_arguments(f.get("arguments"));
            raw.push(json!({"type": "tool_use", "id": id, "name": name, "input": replay_input(&arguments)}));
            tool_calls.push(ToolCall { id, name, arguments });
        }
    }

    let stop_reason = match choice.get("finish_reason").and_then(|s| s.as_str()) {
        Some("tool_calls") | Some("function_call") => StopReason::ToolUse,
        Some("length") => StopReason::MaxTokens,
        // Ollama, vLLM and others answer `stop` for a turn that holds tool
        // calls. Read as the end of the turn, the calls were never run and the
        // run "completed" with no output.
        _ if !tool_calls.is_empty() => StopReason::ToolUse,
        Some("stop") => StopReason::EndTurn,
        _ => StopReason::Other,
    };

    let usage = payload.get("usage");
    let get = |k: &str| token_count(usage.and_then(|u| u.get(k)));
    Ok(ProviderResponse {
        text,
        tool_calls,
        stop_reason,
        input_tokens: get("prompt_tokens"),
        output_tokens: get("completion_tokens"),
        cache_read_tokens: token_count(
            usage.and_then(|u| u.get("prompt_tokens_details")).and_then(|d| d.get("cached_tokens")),
        ),
        cache_write_tokens: 0,
        model: payload
            .get("model")
            .and_then(|m| m.as_str())
            .unwrap_or(model)
            .to_string(),
        raw_content: Value::Array(raw),
        refusal: None,
        unforced: false,
    })
}

/// Best-effort recovery of structured output from prose.
///
/// A forced tool call is honoured by hosted providers, but smaller local models
/// frequently answer in text — often *correct* JSON, sometimes wrapped in a
/// code fence. Accepting that costs nothing and turns a class of "model did not
/// return structured output" failures into successes.
///
/// When the whole text is not JSON, every fenced block and every balanced
/// `{ … }` in it is a candidate, and the one that ends last and parses wins:
/// prose that mentions braces before the answer ("the fields are {a, b}"), or
/// shows a draft first, still yields the final answer, which comes last.
pub fn recover_json(text: &str) -> Option<Value> {
    let trimmed = text.trim();
    if let Ok(v) = serde_json::from_str::<Value>(trimmed)
        && (v.is_object() || v.is_array()) {
            return Some(v);
        }
    let unfenced = trimmed
        .strip_prefix("```json")
        .or_else(|| trimmed.strip_prefix("```"))
        .and_then(|s| s.strip_suffix("```"))
        .map(str::trim);
    if let Some(inner) = unfenced
        && let Ok(v) = serde_json::from_str::<Value>(inner) {
            return Some(v);
        }
    // (end, start) of each candidate, so sorting puts the last-ending first
    // and, of two ending together, the outer one.
    let mut candidates: Vec<(usize, std::cmp::Reverse<usize>)> = Vec::new();
    let mut fences = trimmed.match_indices("```").map(|(i, _)| i);
    while let (Some(open), Some(close)) = (fences.next(), fences.next()) {
        // Skip the info string ("json") on the opening fence's line.
        let body = trimmed[open + 3..close].find('\n').map(|nl| open + 3 + nl + 1).unwrap_or(open + 3);
        if body < close {
            candidates.push((close, std::cmp::Reverse(body)));
        }
    }
    // Balanced braces, one pass: strings are only tracked inside a group, so
    // an apostrophe in the prose around it does not matter.
    let mut open: Vec<usize> = Vec::new();
    let mut in_str = false;
    let mut escape = false;
    for (i, ch) in trimmed.char_indices() {
        if in_str {
            if escape {
                escape = false;
            } else if ch == '\\' {
                escape = true;
            } else if ch == '"' {
                in_str = false;
            }
            continue;
        }
        match ch {
            '"' if !open.is_empty() => in_str = true,
            '{' => open.push(i),
            '}' => {
                if let Some(start) = open.pop() {
                    candidates.push((i + 1, std::cmp::Reverse(start)));
                }
            }
            _ => {}
        }
    }
    candidates.sort_unstable_by(|a, b| b.cmp(a));
    // Bounded: a pathological text with thousands of groups is not parsed
    // thousands of times.
    candidates
        .into_iter()
        .take(64)
        .filter_map(|(end, std::cmp::Reverse(start))| serde_json::from_str::<Value>(trimmed[start..end].trim()).ok())
        .find(|v| v.is_object() || v.is_array())
}

// ---------------------------------------------------------------------------
// Scripted provider, for Rust unit tests
// ---------------------------------------------------------------------------

/// Replays a fixed script. Lets the whole agent runtime — budgets, gates, scope
/// delegation — be tested deterministically without a network or an API key.
pub struct ScriptedProvider {
    turns: Vec<Turn>,
    calls: std::sync::atomic::AtomicUsize,
    input_tokens: u64,
    output_tokens: u64,
    repeat_last: bool,
    seen: std::sync::Mutex<Vec<CompletionSnapshot>>,
}

/// What a scripted provider was asked, recorded for assertions.
#[derive(Debug, Clone)]
pub struct CompletionSnapshot {
    pub model: String,
    pub system: String,
    pub system_suffix: String,
    pub message_count: usize,
    pub tool_names: Vec<String>,
    pub force_tool: Option<String>,
    pub messages: Vec<Value>,
}

#[derive(Clone)]
enum Turn {
    Text(String),
    Tool { name: String, arguments: Value },
    Tools(Vec<(String, Value)>),
    Error(String),
    /// Text cut off at `max_tokens`.
    Truncated(String),
    /// A response exactly as given, for wire shapes the others cannot express.
    Response(Box<ProviderResponse>),
}

impl ScriptedProvider {
    fn new(turns: Vec<Turn>, repeat_last: bool) -> Self {
        Self {
            turns,
            calls: std::sync::atomic::AtomicUsize::new(0),
            input_tokens: 10,
            output_tokens: 10,
            repeat_last,
            seen: std::sync::Mutex::new(Vec::new()),
        }
    }

    pub fn text(s: &str) -> Self {
        Self::new(vec![Turn::Text(s.into())], false)
    }

    pub fn error(s: &str) -> Self {
        Self::new(vec![Turn::Error(s.into())], true)
    }

    pub fn tool_then_text(tool: &str, arguments: Value, then: &str) -> Self {
        Self::new(
            vec![
                Turn::Tool { name: tool.into(), arguments },
                Turn::Text(then.into()),
            ],
            false,
        )
    }

    /// Several tool calls in one turn, then a text answer.
    pub fn tools_then_text(tools: Vec<(&str, Value)>, then: &str) -> Self {
        Self::new(
            vec![
                Turn::Tools(tools.into_iter().map(|(n, a)| (n.to_string(), a)).collect()),
                Turn::Text(then.into()),
            ],
            false,
        )
    }

    /// An arbitrary sequence: each entry is `("tool", name, args)` or
    /// `("text", s, _)`.
    pub fn sequence(turns: Vec<(&str, &str, Value)>) -> Self {
        Self::new(
            turns
                .into_iter()
                .map(|(kind, a, b)| match kind {
                    "tool" => Turn::Tool { name: a.into(), arguments: b },
                    "error" => Turn::Error(a.into()),
                    "truncated" => Turn::Truncated(a.into()),
                    _ => Turn::Text(a.into()),
                })
                .collect(),
            false,
        )
    }

    /// Replay these responses verbatim, in order.
    pub fn responses(responses: Vec<ProviderResponse>) -> Self {
        Self::new(responses.into_iter().map(|r| Turn::Response(Box::new(r))).collect(), false)
    }

    pub fn always_tool(tool: &str, arguments: Value) -> Self {
        Self::new(vec![Turn::Tool { name: tool.into(), arguments }], true)
    }

    pub fn with_tokens(mut self, input: u64, output: u64) -> Self {
        self.input_tokens = input;
        self.output_tokens = output;
        self
    }

    pub fn snapshots(&self) -> Vec<CompletionSnapshot> {
        self.seen.lock().map(|s| s.clone()).unwrap_or_default()
    }

    pub fn calls(&self) -> usize {
        self.calls.load(std::sync::atomic::Ordering::SeqCst)
    }
}

impl ModelProvider for ScriptedProvider {
    fn name(&self) -> &'static str {
        "scripted"
    }

    fn complete<'a>(
        &'a self,
        req: &'a CompletionRequest<'a>,
    ) -> BoxFuture<'a, Result<ProviderResponse, String>> {
        Box::pin(async move {
            if let Ok(mut seen) = self.seen.lock() {
                seen.push(CompletionSnapshot {
                    model: req.agent.model.clone(),
                    system: req.agent.system.clone(),
                    system_suffix: req.system_suffix.to_string(),
                    message_count: req.conversation.messages.len(),
                    tool_names: req.tools.iter().map(|t| t.name.clone()).collect(),
                    force_tool: req.force_tool.map(str::to_string),
                    messages: req
                        .conversation
                        .messages
                        .iter()
                        .map(|m| json!({"role": m.role, "content": m.content}))
                        .collect(),
                });
            }
            let n = self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let turn = match self.turns.get(n) {
                Some(t) => t.clone(),
                None if self.repeat_last => {
                    self.turns.last().cloned().unwrap_or(Turn::Text(String::new()))
                }
                None => Turn::Text(String::new()),
            };

            let model = req.agent.model.clone();
            match turn {
                Turn::Error(e) => Err(e),
                Turn::Response(r) => Ok(*r),
                Turn::Truncated(text) => Ok(ProviderResponse {
                    raw_content: json!([{"type": "text", "text": text}]),
                    text,
                    tool_calls: Vec::new(),
                    stop_reason: StopReason::MaxTokens,
                    input_tokens: self.input_tokens,
                    output_tokens: self.output_tokens,
                    cache_read_tokens: 0,
                    cache_write_tokens: 0,
                    model,
                    refusal: None,
                    unforced: false,
                }),
                Turn::Text(text) => Ok(ProviderResponse {
                    raw_content: json!([{"type": "text", "text": text}]),
                    text,
                    tool_calls: Vec::new(),
                    stop_reason: StopReason::EndTurn,
                    input_tokens: self.input_tokens,
                    output_tokens: self.output_tokens,
                    cache_read_tokens: 0,
                    cache_write_tokens: 0,
                    model,
                    refusal: None,
                    unforced: false,
                }),
                Turn::Tool { name, arguments } => {
                    let id = format!("call_{n}");
                    Ok(ProviderResponse {
                        raw_content: json!([{
                            "type": "tool_use", "id": id,
                            "name": name, "input": arguments
                        }]),
                        text: String::new(),
                        tool_calls: vec![ToolCall { id, name, arguments }],
                        stop_reason: StopReason::ToolUse,
                        input_tokens: self.input_tokens,
                        output_tokens: self.output_tokens,
                        cache_read_tokens: 0,
                        cache_write_tokens: 0,
                        model,
                        refusal: None,
                        unforced: false,
                    })
                }
                Turn::Tools(list) => {
                    let mut raw = Vec::new();
                    let mut calls = Vec::new();
                    for (i, (name, arguments)) in list.into_iter().enumerate() {
                        let id = format!("call_{n}_{i}");
                        raw.push(json!({"type": "tool_use", "id": id, "name": name, "input": arguments}));
                        calls.push(ToolCall { id, name, arguments });
                    }
                    Ok(ProviderResponse {
                        raw_content: Value::Array(raw),
                        text: String::new(),
                        tool_calls: calls,
                        stop_reason: StopReason::ToolUse,
                        input_tokens: self.input_tokens,
                        output_tokens: self.output_tokens,
                        cache_read_tokens: 0,
                        cache_write_tokens: 0,
                        model,
                        refusal: None,
                        unforced: false,
                    })
                }
            }
        })
    }
}

// ---------------------------------------------------------------------------
// Fake provider, for offline end-to-end tests over HTTP
// ---------------------------------------------------------------------------

/// A deterministic stand-in for a model, driven by a tiny command language in
/// the latest user message. Enabled with `WEBCORTEX_FAKE_PROVIDER=1`; never
/// selected otherwise. It exists so the *whole* stack — HTTP, sessions,
/// handoffs, approval resume, budgets — can be exercised by the Python test
/// suite without a network or a key.
///
/// Commands, one per `;`-separated clause of the last user text:
///
/// * `tool:<name> <json>`   — request that tool call
/// * `handoff:<agent>`      — request `transfer_to_<agent>`
/// * `json:<object>`        — when a tool is being forced, answer with it
/// * `context?`             — answer with the resolved system suffix, so a
///   test can see what context providers injected
/// * `options?`             — answer with the request options the call
///   carries (the provider's merged with the agent's), as JSON
/// * `fail:<message>`       — fail as a provider error with that message
/// * `refuse:<category>`    — decline, as a `refusal` with that category
/// * anything else          — answered as text, prefixed by the agent name
///
/// After tool results come back the fake answers with a text summary of them,
/// so a run terminates.
pub struct FakeProvider;

impl ModelProvider for FakeProvider {
    fn name(&self) -> &'static str {
        "fake"
    }

    fn complete<'a>(
        &'a self,
        req: &'a CompletionRequest<'a>,
    ) -> BoxFuture<'a, Result<ProviderResponse, String>> {
        Box::pin(async move {
            let model = req.agent.model.clone();
            // Rough but monotone: the more conversation, the more input tokens,
            // which is what makes compaction observable.
            let input_tokens: u64 = req
                .conversation
                .messages
                .iter()
                .map(|m| m.content.to_string().len() as u64 / 4 + 1)
                .sum::<u64>()
                + req.system_suffix.len() as u64 / 4;
            let done = |text: String, calls: Vec<ToolCall>, raw: Value, stop: StopReason| {
                Ok(ProviderResponse {
                    text,
                    tool_calls: calls,
                    stop_reason: stop,
                    input_tokens,
                    output_tokens: 10,
                    cache_read_tokens: 0,
                    cache_write_tokens: 0,
                    model: model.clone(),
                    raw_content: raw,
                    refusal: None,
                    unforced: false,
                })
            };

            let last = req.conversation.messages.last();
            let is_tool_results = |c: &Value| {
                c.as_array().is_some_and(|bs| {
                    bs.iter().any(|b| b.get("type").and_then(|t| t.as_str()) == Some("tool_result"))
                })
            };
            let last_text = match last.map(|m| &m.content) {
                Some(Value::String(s)) => Some(s.clone()),
                // Input sent with images: the text block is the prompt.
                Some(c @ Value::Array(_)) if !is_tool_results(c) => Some(crate::agent::message_text(c)),
                _ => None,
            };
            // So a test can see that pixels reached the model.
            let seen = last.map(|m| super::vision::count(&m.content)).unwrap_or(0);
            let images_note = if seen > 0 { format!(" [saw {seen} image(s)]") } else { String::new() };

            // A forced tool: structured output.
            if let Some(forced) = req.force_tool {
                let mut prompt = last_text.clone().unwrap_or_default();
                // A forced call that follows a correction (structured output
                // being repaired) answers from the newest earlier message that
                // carries `json:`, as a model would answer the original ask.
                if !prompt.contains("json:")
                    && let Some(earlier) = req.conversation.messages.iter().rev().find_map(|m| {
                        let text = crate::agent::message_text(&m.content);
                        (m.role == "user" && text.contains("json:")).then_some(text)
                    })
                {
                    prompt = earlier;
                }
                // The first JSON value after `json:`, ignoring whatever follows
                // it — a flow's classifier appends the input after the prompt.
                let args = prompt
                    .find("json:")
                    .and_then(|i| {
                        serde_json::Deserializer::from_str(prompt[i + 5..].trim())
                            .into_iter::<Value>()
                            .next()
                            .and_then(|v| v.ok())
                    })
                    .unwrap_or_else(|| json!({"text": prompt, "agent": req.agent.name}));
                let id = "fake_forced".to_string();
                return done(
                    String::new(),
                    vec![ToolCall { id: id.clone(), name: forced.into(), arguments: args.clone() }],
                    json!([{"type": "tool_use", "id": id, "name": forced, "input": args}]),
                    StopReason::ToolUse,
                );
            }

            let Some(text) = last_text else {
                // Tool results just came back: summarise them and stop.
                // The tail of each result, plus its length: the tail is where
                // a truncation marker lives, and the length is how a test can
                // tell that bounding happened.
                let summary = match last.map(|m| &m.content) {
                    Some(Value::Array(blocks)) => blocks
                        .iter()
                        .filter_map(|b| b.get("content"))
                        .map(|c| c.as_str().map(str::to_string).unwrap_or_else(|| crate::agent::message_text(c)))
                        .map(|s| {
                            let n = s.chars().count();
                            let tail: String = s.chars().skip(n.saturating_sub(160)).collect();
                            format!("{tail} (len={n})")
                        })
                        .collect::<Vec<_>>()
                        .join(" | "),
                    _ => String::new(),
                };

                let reply = format!("{} says: {summary}{images_note}", req.agent.name);
                return done(
                    reply.clone(),
                    Vec::new(),
                    json!([{"type": "text", "text": reply}]),
                    StopReason::EndTurn,
                );
            };

            if text.trim() == "context?" {
                let reply = format!("{}|{}", req.agent.system, req.system_suffix);
                return done(
                    reply.clone(),
                    Vec::new(),
                    json!([{"type": "text", "text": reply}]),
                    StopReason::EndTurn,
                );
            }

            if text.trim() == "options?" {
                let reply = Value::Object(req.agent.options.clone()).to_string();
                return done(
                    reply.clone(),
                    Vec::new(),
                    json!([{"type": "text", "text": reply}]),
                    StopReason::EndTurn,
                );
            }

            // `fail:<message>` answers as a provider error would, so the failure
            // path (codes, hints, the status view) is testable offline. Write
            // the message the way a real provider error reads, e.g.
            // `fail:anthropic 529: overloaded`.
            if let Some(message) = text.trim().strip_prefix("fail:") {
                return Err(message.trim().to_string());
            }

            // `refuse:<category>` declines as Anthropic's classifiers do: no
            // content, `stop_reason: refusal`, the category in the details.
            if let Some(category) = text.trim().strip_prefix("refuse:") {
                let category = category.trim();
                let mut response = done(String::new(), Vec::new(), json!([]), StopReason::Refusal)?;
                response.refusal = Some(Refusal {
                    category: (!category.is_empty()).then(|| category.to_string()),
                    explanation: Some("declined by the fake provider".into()),
                });
                return Ok(response);
            }

            let mut calls = Vec::new();
            let mut raw = Vec::new();
            for (i, clause) in text.split(';').map(str::trim).enumerate() {

                let (name, args) = if let Some(rest) = clause.strip_prefix("tool:") {
                    let (name, args) = rest.trim().split_once(' ').unwrap_or((rest.trim(), "{}"));
                    (name.to_string(), serde_json::from_str(args.trim()).unwrap_or_else(|_| json!({})))
                } else if let Some(agent) = clause.strip_prefix("handoff:") {
                    (format!("transfer_to_{}", agent.trim()), json!({"reason": "asked to"}))
                } else {
                    continue;
                };
                let id = format!("fake_{i}");
                raw.push(json!({"type": "tool_use", "id": id, "name": name, "input": args}));
                calls.push(ToolCall { id, name, arguments: args });
            }
            if !calls.is_empty() {
                return done(String::new(), calls, Value::Array(raw), StopReason::ToolUse);
            }

            let reply = format!("{} echoes: {text}{images_note}", req.agent.name);
            done(
                reply.clone(),
                Vec::new(),
                json!([{"type": "text", "text": reply}]),
                StopReason::EndTurn,
            )
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn temperature_is_sent_only_when_the_app_set_one() {
        let mut agent: AgentDef =
            serde_json::from_value(json!({"name": "a", "model": "claude-opus-5"})).unwrap();
        let conversation = Conversation::default();
        let body = |agent: &AgentDef| {
            anthropic_body(&CompletionRequest {
                agent,
                conversation: &conversation,
                tools: &[],
                force_tool: None,
                system_suffix: "",
            })
        };
        assert!(body(&agent).get("temperature").is_none(), "Opus 5 rejects any sampling parameter");
        agent.temperature = Some(0.2);
        assert_eq!(body(&agent)["temperature"], json!(0.2));
    }

    #[test]
    fn temperature_goes_on_the_wire_as_written_on_both_formats() {
        let conversation = Conversation::default();
        for t in [0.9f32, 0.7, 0.1, 1.0, 0.33, 2.0, 0.0] {
            let mut agent: AgentDef = serde_json::from_value(json!({"name": "a", "model": "m"})).unwrap();
            agent.temperature = Some(t);
            let req = CompletionRequest { agent: &agent, conversation: &conversation, tools: &[], force_tool: None, system_suffix: "" };
            let written: f64 = t.to_string().parse().unwrap();
            for body in [anthropic_body(&req), openai_body(&req)] {
                assert_eq!(body["temperature"], json!(written), "{t}");
                assert!(body.to_string().contains(&format!("\"temperature\":{}", json!(written))), "{body}");
            }
        }
        let mut agent: AgentDef = serde_json::from_value(json!({"name": "a", "model": "m"})).unwrap();
        agent.temperature = Some(0.9);
        let req = CompletionRequest { agent: &agent, conversation: &conversation, tools: &[], force_tool: None, system_suffix: "" };
        assert!(openai_body(&req).to_string().contains("\"temperature\":0.9,") || openai_body(&req).to_string().contains("\"temperature\":0.9}"));
    }

    #[test]
    fn reasoning_is_sent_as_reasoning_effort_only_on_the_openai_format() {
        let mut agent: AgentDef =
            serde_json::from_value(json!({"name": "a", "model": "ollama/qwen3.5:4b"})).unwrap();
        let conversation = Conversation::default();
        fn request<'a>(agent: &'a AgentDef, conversation: &'a Conversation) -> CompletionRequest<'a> {
            CompletionRequest { agent, conversation, tools: &[], force_tool: None, system_suffix: "" }
        }
        assert!(openai_body(&request(&agent, &conversation)).get("reasoning_effort").is_none());
        agent.reasoning = Some("none".into());
        assert_eq!(openai_body(&request(&agent, &conversation))["reasoning_effort"], json!("none"));
        assert!(
            anthropic_body(&request(&agent, &conversation)).get("reasoning_effort").is_none(),
            "the Anthropic format has no such field"
        );
    }

    #[test]
    fn parses_a_text_response() {
        let payload = json!({
            "content": [{"type": "text", "text": "hello"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 7,
                      "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2}
        });
        let r = parse_anthropic(&payload, "m").expect("parses");
        assert_eq!(r.text, "hello");
        assert_eq!(r.stop_reason, StopReason::EndTurn);
        assert_eq!((r.input_tokens, r.output_tokens), (5, 7));
        assert_eq!((r.cache_read_tokens, r.cache_write_tokens), (3, 2));
    }

    #[test]
    fn parses_tool_use_including_mixed_content() {
        let payload = json!({
            "content": [
                {"type": "text", "text": "let me check"},
                {"type": "tool_use", "id": "t1", "name": "lookup", "input": {"q": "x"}}
            ],
            "stop_reason": "tool_use"
        });
        let r = parse_anthropic(&payload, "m").expect("parses");
        assert_eq!(r.stop_reason, StopReason::ToolUse);
        assert_eq!(r.text, "let me check");
        assert_eq!(r.tool_calls.len(), 1);
        assert_eq!(r.tool_calls[0].name, "lookup");
        assert_eq!(r.tool_calls[0].arguments, json!({"q": "x"}));
    }

    #[test]
    fn raw_content_round_trips_for_replay() {
        let content = json!([{"type": "text", "text": "hi"}]);
        let r = parse_anthropic(&json!({"content": content, "stop_reason": "end_turn"}), "m")
            .expect("parses");
        assert_eq!(r.raw_content, content);
    }

    #[test]
    fn a_missing_content_array_is_an_error_not_a_panic() {
        assert!(parse_anthropic(&json!({"stop_reason": "end_turn"}), "m").is_err());
    }

    #[test]
    fn max_tokens_is_distinguished_from_a_normal_stop() {
        let r = parse_anthropic(&json!({"content": [], "stop_reason": "max_tokens"}), "m")
            .expect("parses");
        assert_eq!(r.stop_reason, StopReason::MaxTokens);
    }

    #[test]
    fn openai_tool_calls_parse_and_arguments_are_decoded_from_their_string_form() {
        let payload = json!({
            "model": "qwen3.5:9b",
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": null,
                    "tool_calls": [{
                        "id": "call_abc",
                        "type": "function",
                        "function": {"name": "list_books", "arguments": "{\"limit\": 5}"}
                    }]
                }
            }],
            "usage": {"prompt_tokens": 40, "completion_tokens": 9,
                      "prompt_tokens_details": {"cached_tokens": 30}}
        });
        let r = parse_openai(&payload, "ollama/qwen3.5:9b").expect("parses");
        assert_eq!(r.stop_reason, StopReason::ToolUse);
        assert_eq!(r.tool_calls[0].name, "list_books");
        assert_eq!(r.tool_calls[0].arguments, json!({"limit": 5}));
        assert_eq!(r.cache_read_tokens, 30);
        assert_eq!(r.model, "qwen3.5:9b");
        // The raw content is canonical Anthropic-shaped, so the conversation
        // store never sees provider-specific structure.
        assert_eq!(r.raw_content[0]["type"], "tool_use");
    }

    #[test]
    fn openai_text_answer_parses() {
        let payload = json!({
            "choices": [{"finish_reason": "stop",
                         "message": {"role": "assistant", "content": "hello"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}
        });
        let r = parse_openai(&payload, "m").expect("parses");
        assert_eq!(r.text, "hello");
        assert_eq!(r.stop_reason, StopReason::EndTurn);
    }

    #[test]
    fn canonical_tool_results_become_openai_tool_messages() {
        let content = json!([
            {"type": "tool_result", "tool_use_id": "c1", "content": "{\"ok\":true}", "is_error": false},
            {"type": "tool_result", "tool_use_id": "c2", "content": "{\"n\":2}", "is_error": false}
        ]);
        let out = to_openai_messages("user", &content);
        assert_eq!(out.len(), 2);
        assert_eq!(out[0]["role"], "tool");
        assert_eq!(out[0]["tool_call_id"], "c1");
        assert_eq!(out[1]["content"], "{\"n\":2}");
    }

    #[test]
    fn images_reach_openai_as_image_url_parts_after_the_tool_messages() {
        let img = json!({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}});
        let content = json!([
            {"type": "tool_result", "tool_use_id": "c1", "is_error": false,
             "content": [{"type": "text", "text": "{\"frame\":\"[image 1]\"}"}, img]},
        ]);
        let out = to_openai_messages("user", &content);
        assert_eq!(out.len(), 2, "tool message, then the images");
        assert_eq!(out[0]["role"], "tool");
        assert_eq!(out[0]["content"], "{\"frame\":\"[image 1]\"}");
        assert_eq!(out[1]["role"], "user");
        assert_eq!(out[1]["content"][1]["image_url"]["url"], "data:image/png;base64,AAAA");

        let input = json!([img, {"type": "text", "text": "what is this?"}]);
        let out = to_openai_messages("user", &input);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0]["content"][0]["type"], "image_url");
        assert_eq!(out[0]["content"][1]["text"], "what is this?");
    }

    #[test]
    fn canonical_assistant_tool_use_becomes_openai_tool_calls() {
        let content = json!([
            {"type": "text", "text": "checking"},
            {"type": "tool_use", "id": "c1", "name": "lookup", "input": {"q": 1}}
        ]);
        let out = to_openai_messages("assistant", &content);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0]["content"], "checking");
        assert_eq!(out[0]["tool_calls"][0]["function"]["name"], "lookup");
        assert_eq!(out[0]["tool_calls"][0]["function"]["arguments"], "{\"q\":1}");
    }

    #[test]
    fn openai_tool_calls_under_a_stop_finish_are_still_tool_use() {
        // Ollama and vLLM answer `finish_reason: "stop"` for a turn of calls.
        let payload = json!({"choices": [{"finish_reason": "stop", "message": {"content": null,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]}}]});
        assert_eq!(parse_openai(&payload, "m").unwrap().stop_reason, StopReason::ToolUse);
        let cut = json!({"choices": [{"finish_reason": "length", "message": {
            "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{\"a\":"}}]}}]});
        assert_eq!(parse_openai(&cut, "m").unwrap().stop_reason, StopReason::MaxTokens, "a cut-off turn is never run");
    }

    #[test]
    fn tool_call_ids_are_present_and_unique_within_a_turn() {
        let payload = json!({"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [
            {"function": {"name": "f", "arguments": "{}"}},
            {"id": "", "function": {"name": "f", "arguments": "{}"}},
            {"id": "dup", "function": {"name": "f", "arguments": "{}"}},
            {"id": "dup", "function": {"name": "f", "arguments": "{}"}}
        ]}}]});
        let r = parse_openai(&payload, "m").unwrap();
        let ids: std::collections::HashSet<_> = r.tool_calls.iter().map(|c| c.id.clone()).collect();
        assert_eq!(ids.len(), 4, "{:?}", r.tool_calls);
        assert!(ids.iter().all(|i| !i.is_empty()));
        assert_eq!(r.tool_calls[2].id, "dup", "a usable id is kept");
        // The replayed turn carries the same ids, so results pair with calls.
        let replayed: Vec<_> = r.raw_content.as_array().unwrap().iter().map(|b| b["id"].as_str().unwrap().to_string()).collect();
        assert_eq!(replayed, r.tool_calls.iter().map(|c| c.id.clone()).collect::<Vec<_>>());

        let anthropic = json!({"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "name": "f", "input": {}},
            {"type": "tool_use", "id": "", "name": "f", "input": {}}]});
        let r = parse_anthropic(&anthropic, "m").unwrap();
        assert_ne!(r.tool_calls[0].id, r.tool_calls[1].id);
        assert_eq!(r.raw_content[1]["id"], json!(r.tool_calls[1].id));
    }

    #[test]
    fn garbled_arguments_are_kept_as_they_came_and_replayed_as_an_object() {
        let payload = json!({"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [
            {"id": "a", "function": {"name": "f", "arguments": "{\"id\": 5, \"conf"}},
            {"id": "b", "function": {"name": "f", "arguments": "[1,2]"}},
            {"id": "c", "function": {"name": "f", "arguments": ""}},
            {"id": "d", "function": {"name": "f", "arguments": {"x": 1}}}
        ]}}]});
        let r = parse_openai(&payload, "m").unwrap();
        assert_eq!(r.tool_calls[0].arguments, json!("{\"id\": 5, \"conf"), "not silently {{}}");
        assert_eq!(r.tool_calls[1].arguments, json!([1, 2]));
        assert_eq!(r.tool_calls[2].arguments, json!({}), "no arguments at all is an empty object");
        assert_eq!(r.tool_calls[3].arguments, json!({"x": 1}));
        assert_eq!(r.raw_content[0]["input"], json!({}), "Anthropic replays only an object");
        let anthropic = json!({"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": "a", "name": "f", "input": "x"}]});
        let r = parse_anthropic(&anthropic, "m").unwrap();
        assert_eq!(r.tool_calls[0].arguments, json!("x"));
        assert_eq!(r.raw_content[0]["input"], json!({}));
    }

    #[test]
    fn usage_reported_as_floats_is_still_counted() {
        let payload = json!({"choices": [{"finish_reason": "stop", "message": {"content": "x"}}],
                             "usage": {"prompt_tokens": 12.0, "completion_tokens": 3.4,
                                       "prompt_tokens_details": {"cached_tokens": -1}}});
        let r = parse_openai(&payload, "m").unwrap();
        assert_eq!((r.input_tokens, r.output_tokens, r.cache_read_tokens), (12, 3, 0));
        let r = parse_anthropic(&json!({"content": [], "usage": {"input_tokens": 1e30, "output_tokens": "9"}}), "m").unwrap();
        assert_eq!((r.input_tokens, r.output_tokens), (u64::MAX, 0), "huge saturates; a string is not a count");
    }

    #[test]
    fn an_error_body_that_is_not_json_still_says_what_happened() {
        assert_eq!(error_detail(br#"{"error": {"message": "overloaded"}}"#), "overloaded");
        assert_eq!(error_detail(br#"{"error": "bad model"}"#), "bad model");
        assert_eq!(error_detail(br#"{"error": {"code": 7}}"#), r#"{"code":7}"#);
        assert_eq!(error_detail(b"<html>\n  <h1>502 Bad Gateway</h1>\n</html>"), "<html> <h1>502 Bad Gateway</h1> </html>");
        assert_eq!(error_detail(b""), "no detail");
        assert!(error_detail(&vec![b'x'; 5000]).chars().count() <= 201);
        // The message keeps the shape the classifier reads as WC304.
        let msg = format!("openai 429 Too Many Requests: {}", error_detail(b"slow down"));
        assert_eq!(crate::errors::classify_run_error(&msg), "WC304");
    }

    #[test]
    fn malformed_success_bodies_are_unreadable_responses_with_their_detail() {
        use crate::errors::classify_run_error as code;
        let e = parse_anthropic(&json!({"type": "message"}), "m").unwrap_err();
        assert_eq!(code(&e), "WC305", "{e}");
        let e = parse_openai(&json!({"choices": []}), "m").unwrap_err();
        assert_eq!(code(&e), "WC305", "{e}");
        let e = parse_openai(&json!({"choices": [{"message": null}]}), "m").unwrap_err();
        assert_eq!(code(&e), "WC305", "{e}");
        let e = parse_openai(&json!({"error": {"message": "credit exhausted"}}), "m").unwrap_err();
        assert!(e.contains("credit exhausted") && code(&e) == "WC304", "{e}");
        let e = parse_openai(&json!({"error": "nope"}), "m").unwrap_err();
        assert!(e.contains("nope"), "{e}");
    }

    #[test]
    fn retries_back_off_and_honour_a_short_retry_after() {
        use std::time::Duration;
        assert_eq!(retry_delay(0, None), Duration::from_millis(250));
        assert_eq!(retry_delay(1, None), Duration::from_millis(500));
        assert_eq!(retry_delay(0, Some(Duration::from_secs(2))), Duration::from_secs(2));
        assert_eq!(retry_delay(0, Some(Duration::from_secs(3600))), Duration::from_millis(250), "a long wait is not honoured");
        assert_eq!(retry_delay(u32::MAX, None), Duration::from_millis(250 << 6), "no shift overflow");
    }

    // ------------------------------------------------ the current Claude API

    fn closed_schema() -> Value {
        json!({"type": "object", "properties": {"label": {"type": "string", "enum": ["a", "b"]}},
               "required": ["label"], "additionalProperties": false})
    }

    fn forced_request<'a>(agent: &'a AgentDef, conversation: &'a Conversation, tools: &'a [ToolSpec]) -> CompletionRequest<'a> {
        CompletionRequest { agent, conversation, tools, force_tool: Some("respond"), system_suffix: "" }
    }

    fn respond_tool(schema: Value) -> Vec<ToolSpec> {
        vec![ToolSpec { name: "respond".into(), description: "Answer.".into(), input_schema: schema }]
    }

    fn agent(model: &str) -> AgentDef {
        serde_json::from_value(json!({"name": "a", "model": model, "system": "Be brief."})).unwrap()
    }

    #[test]
    fn a_model_that_accepts_forcing_gets_the_same_body_as_before() {
        let conversation = Conversation::default();
        let tools = respond_tool(closed_schema());
        for model in ["claude-opus-5", "claude-haiku-5-5", "claude-sonnet-5", "claude-opus-5-50", "claude-fable-5"] {
            let def = agent(model);
            let body = anthropic_body(&forced_request(&def, &conversation, &tools));
            assert_eq!(body["tool_choice"], json!({"type": "tool", "name": "respond"}), "{model}");
            assert!(body["tools"][0].get("strict").is_none(), "{model}");
            assert_eq!(body["system"].as_array().unwrap().len(), 1, "{model}: no instruction block");
            assert_eq!(body["system"][0], json!({"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}));
        }
    }

    #[test]
    fn a_model_that_refuses_forcing_is_asked_with_auto_strict_and_an_instruction() {
        let conversation = Conversation::default();
        for model in FORCED_TOOL_REFUSED_BY.iter().map(|m| m.to_string())
            .chain(["anthropic.claude-opus-5-5".into(), "global.anthropic.claude-fable-5-2".into(), "claude-sonnet-5-5[1m]".into()])
        {
            let def = agent(&model);
            let tools = respond_tool(closed_schema());
            let body = anthropic_body(&forced_request(&def, &conversation, &tools));
            assert_eq!(body["tool_choice"], json!({"type": "auto"}), "{model}");
            assert_eq!(body["tools"][0]["strict"], json!(true), "{model}: a closed schema is sent strict");
            let system = body["system"].as_array().unwrap();
            assert_eq!(system.len(), 2, "{model}");
            assert_eq!(system[0]["text"], "Be brief.", "the cached block is unchanged");
            assert!(system[1]["text"].as_str().unwrap().contains("calling the respond tool"), "{model}");
            assert!(system[1].get("cache_control").is_none());
            // An open schema is not strict-compatible: asked, without strict.
            let tools = respond_tool(json!({"type": "object", "properties": {"label": {"type": "string"}}}));
            let body = anthropic_body(&forced_request(&def, &conversation, &tools));
            assert_eq!(body["tool_choice"], json!({"type": "auto"}));
            assert!(body["tools"][0].get("strict").is_none(), "{model}");
        }
        // Only the forced tool is made strict, and nothing is forced without a tool.
        let def = agent("claude-opus-5-5");
        let mut tools = respond_tool(closed_schema());
        tools.insert(0, ToolSpec { name: "lookup".into(), description: "x".into(), input_schema: closed_schema() });
        let body = anthropic_body(&forced_request(&def, &conversation, &tools));
        assert!(body["tools"][0].get("strict").is_none());
        assert_eq!(body["tools"][1]["strict"], json!(true));
        let body = anthropic_body(&CompletionRequest { tools: &[], ..forced_request(&def, &conversation, &tools) });
        assert!(body.get("tool_choice").is_none() && body["system"].as_array().unwrap().len() == 1);
    }

    #[test]
    fn model_names_match_whole_ids_only() {
        assert!(refuses_forced_tools("claude-opus-5-5"));
        assert!(refuses_forced_tools("anthropic/claude-mythos-5-1"));
        assert!(!refuses_forced_tools("claude-opus-5"));
        assert!(!refuses_forced_tools("claude-opus-5-50"));
        assert!(!refuses_forced_tools("xclaude-opus-5-5"));
        assert!(!refuses_forced_tools("claude-haiku-5-5"), "Haiku 5.5 accepts forced tool use");
    }

    #[test]
    fn strict_is_used_only_for_schemas_inside_the_documented_subset() {
        assert!(strict_compatible(&closed_schema()));
        let nested = json!({"type": "object", "additionalProperties": false, "required": ["items"], "properties": {
            "items": {"type": "array", "minItems": 1, "items": {"type": "object", "additionalProperties": false,
                "properties": {"when": {"type": "string", "format": "date"}, "n": {"type": ["integer", "null"]},
                               "kind": {"anyOf": [{"type": "string"}, {"type": "boolean"}]}}}}}});
        assert!(strict_compatible(&nested));
        for (why, schema) in [
            ("open object", json!({"type": "object", "properties": {}})),
            ("open nested object", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"type": "object"}}})),
            ("bounds", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"type": "integer", "minimum": 0}}})),
            ("pattern", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"type": "string", "pattern": "^a"}}})),
            ("ref", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"$ref": "#/$defs/X"}}, "$defs": {"X": {"type": "string"}}})),
            ("oneOf", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"oneOf": [{"type": "string"}]}}})),
            ("anyOf beside type", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"type": "string", "anyOf": [{"type": "string"}]}}})),
            ("minItems 2", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"type": "array", "minItems": 2}}})),
            ("unknown format", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"type": "string", "format": "ipv5"}}})),
            ("nullable", json!({"type": "object", "additionalProperties": false, "properties": {"x": {"type": "string", "nullable": true}}})),
            ("not an object at the root", json!({"type": "array", "items": {"type": "string"}})),
            ("additionalProperties schema", json!({"type": "object", "additionalProperties": {"type": "string"}})),
        ] {
            assert!(!strict_compatible(&schema), "{why}");
        }
        let mut wide = serde_json::Map::new();
        for i in 0..(STRICT_MAX_NODES + 1) {
            wide.insert(format!("f{i}"), json!({"type": "string"}));
        }
        assert!(!strict_compatible(&json!({"type": "object", "additionalProperties": false, "properties": wide})), "too large");
    }

    #[test]
    fn sampling_parameters_are_known_to_be_refused_by_the_newest_models() {
        for m in ["claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-opus-5-5", "anthropic/claude-sonnet-5",
                  "claude-sonnet-5-5", "claude-fable-5-2", "claude-mythos-5-1", "anthropic.claude-opus-5-5"] {
            assert!(rejects_sampling(m), "{m}");
        }
        for m in ["claude-opus-4-6", "claude-opus-4-5-20251101", "claude-opus-4-20250514", "claude-sonnet-4-6",
                  "claude-haiku-4-5", "claude-haiku-5-5", "ollama/qwen3.5:9b", "gpt-5"] {
            assert!(!rejects_sampling(m), "{m}");
        }
    }

    #[test]
    fn refusals_and_a_full_context_window_are_their_own_stop_reasons() {
        let r = parse_anthropic(&json!({"content": [], "stop_reason": "refusal", "model": "claude-fable-5-2",
            "stop_details": {"type": "refusal", "category": "cyber", "explanation": "declined"},
            "usage": {"input_tokens": 412, "output_tokens": 0}}), "m").unwrap();
        assert_eq!(r.stop_reason, StopReason::Refusal);
        assert_eq!(r.refusal, Some(Refusal { category: Some("cyber".into()), explanation: Some("declined".into()) }));
        let e = r.refusal_error().unwrap();
        assert!(e.contains("WC328") && e.contains("cyber") && e.contains("declined"), "{e}");
        assert_eq!(crate::errors::classify_run_error(&e), "WC328");
        // Both detail fields may be null, permanently.
        let r = parse_anthropic(&json!({"content": [], "stop_reason": "refusal",
            "stop_details": {"type": "refusal", "category": null, "explanation": null}}), "m").unwrap();
        assert!(r.refusal_error().unwrap().contains("none given"));
        assert!(!r.skipped_unforced("x"), "a refusal is reported as a refusal, not as a skipped call");
        let r = parse_anthropic(&json!({"content": [{"type": "text", "text": "par"}],
            "stop_reason": "model_context_window_exceeded"}), "m").unwrap();
        assert_eq!(r.stop_reason, StopReason::ContextWindow);
        assert!(r.refusal.is_none() && r.refusal_error().is_none());
    }

    #[test]
    fn every_attempt_in_usage_iterations_is_charged() {
        let r = parse_anthropic(&json!({"model": "claude-opus-4-8", "stop_reason": "end_turn",
            "content": [{"type": "fallback", "from": {"model": "claude-fable-5"}, "to": {"model": "claude-opus-4-8"},
                         "trigger": {"type": "refusal", "category": "cyber"}},
                        {"type": "text", "text": "Hi"}],
            "usage": {"input_tokens": 412, "output_tokens": 264, "iterations": [
                {"type": "message", "model": "claude-fable-5", "input_tokens": 535, "output_tokens": 0,
                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                {"type": "fallback_message", "model": "claude-opus-4-8", "input_tokens": 412, "output_tokens": 264,
                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}]}}), "claude-fable-5").unwrap();
        assert_eq!((r.input_tokens, r.output_tokens), (947, 264));
        assert_eq!(r.model, "claude-opus-4-8");
        assert_eq!(r.text, "Hi");
        assert_eq!(r.raw_content[0]["type"], "fallback", "the fallback block is replayed where it appeared");
    }

    #[test]
    fn api_versions_and_betas_are_validated() {
        assert!(valid_api_version("2026-10-21") && valid_api_version("2023-06-01"));
        for bad in ["2026-10-2", "2026/10/21", "latest", "2026-10-21\r\nx: y", ""] {
            assert!(!valid_api_version(bad), "{bad:?}");
        }
        assert!(beta_problem("server-side-fallback-2026-07-01").is_none());
        for bad in ["", "Fast-Mode", "a,b", "a b", "x\r\nx-api-key: 1", &"a".repeat(65)] {
            assert!(beta_problem(bad).is_some(), "{bad:?}");
        }
        let p = AnthropicProvider::new("k".into(), "http://x.test".into()).unwrap();
        assert_eq!(p.version(), ANTHROPIC_VERSION);
        assert!(p.with_version("2026-13").is_err());
    }

    /// What the stand-in upstream was sent: headers and JSON body, per request.
    type Seen = std::sync::Arc<std::sync::Mutex<Vec<(std::collections::HashMap<String, String>, Value)>>>;

    /// A stand-in for the Messages API on a local port: answers each request
    /// with the next scripted `(status, body)` and keeps what it was sent.
    struct Upstream {
        url: String,
        seen: Seen,
    }

    impl Upstream {
        async fn start(answers: Vec<(u16, Value)>) -> Self {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let url = format!("http://{}", listener.local_addr().unwrap());
            let seen: Seen = Default::default();
            let log = seen.clone();
            tokio::spawn(async move {
                let mut answers = answers.into_iter();
                while let Ok((mut socket, _)) = listener.accept().await {
                    let mut buf = Vec::new();
                    let mut chunk = [0u8; 8192];
                    let (head_end, length) = loop {
                        let n = socket.read(&mut chunk).await.unwrap_or(0);
                        if n == 0 {
                            break (0, 0);
                        }
                        buf.extend_from_slice(&chunk[..n]);
                        if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                            let head = String::from_utf8_lossy(&buf[..i]).to_lowercase();
                            let length = head.lines().find_map(|l| l.strip_prefix("content-length:"))
                                .and_then(|v| v.trim().parse::<usize>().ok()).unwrap_or(0);
                            break (i + 4, length);
                        }
                    };
                    while buf.len() < head_end + length {
                        let n = socket.read(&mut chunk).await.unwrap_or(0);
                        if n == 0 {
                            break;
                        }
                        buf.extend_from_slice(&chunk[..n]);
                    }
                    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
                    let headers = head.lines().skip(1).filter_map(|l| l.split_once(':'))
                        .map(|(k, v)| (k.trim().to_lowercase(), v.trim().to_string())).collect();
                    let body = serde_json::from_slice(&buf[head_end..]).unwrap_or(Value::Null);
                    log.lock().unwrap().push((headers, body));
                    let (status, answer) = answers.next().unwrap_or((500, json!({"error": {"message": "no more answers"}})));
                    let data = answer.to_string();
                    let reply = format!(
                        "HTTP/1.1 {status} X\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{data}",
                        data.len()
                    );
                    let _ = socket.write_all(reply.as_bytes()).await;
                    let _ = socket.shutdown().await;
                }
            });
            Self { url, seen }
        }

        fn bodies(&self) -> Vec<Value> {
            self.seen.lock().unwrap().iter().map(|(_, b)| b.clone()).collect()
        }

        fn headers(&self, i: usize) -> std::collections::HashMap<String, String> {
            self.seen.lock().unwrap()[i].0.clone()
        }
    }

    fn called(name: &str) -> Value {
        json!({"model": "m", "stop_reason": "tool_use", "usage": {"input_tokens": 3, "output_tokens": 2},
               "content": [{"type": "tool_use", "id": "t1", "name": name, "input": {"label": "a"}}]})
    }

    const FORCED_400: &str = "tool_choice: type \"tool\" and \"any\" are not supported for this model.";

    #[tokio::test]
    async fn an_unlisted_model_that_refuses_forcing_is_asked_instead_and_remembered() {
        let model = format!("claude-next-{}", uuid::Uuid::new_v4().simple());
        let up = Upstream::start(vec![
            (400, json!({"type": "error", "error": {"type": "invalid_request_error", "message": FORCED_400}})),
            (200, called("respond")),
            (200, called("respond")),
        ]).await;
        let provider = AnthropicProvider::new("k".into(), up.url.clone()).unwrap();
        let def = agent(&model);
        let conversation = Conversation { messages: vec![super::super::Message { role: "user".into(), content: json!("hi") }] };
        let tools = respond_tool(closed_schema());
        assert!(!refuses_forced_tools(&model));
        let r = provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap();
        assert!(r.unforced && r.calls("respond"));
        let bodies = up.bodies();
        assert_eq!(bodies.len(), 2, "the refused request, then the same step unforced");
        assert_eq!(bodies[0]["tool_choice"]["type"], "tool");
        assert_eq!(bodies[1]["tool_choice"]["type"], "auto");
        assert_eq!(bodies[1]["tools"][0]["strict"], json!(true));
        assert_eq!(bodies[0]["messages"], bodies[1]["messages"]);
        // Remembered for the life of the process: no second 400.
        assert!(refuses_forced_tools(&model));
        provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap();
        assert_eq!(up.bodies().len(), 3);
        assert_eq!(up.bodies()[2]["tool_choice"]["type"], "auto");
        assert_eq!(up.headers(0).get("anthropic-version").map(String::as_str), Some(ANTHROPIC_VERSION));
        assert!(!up.headers(0).contains_key("anthropic-beta"), "no betas, no header");
    }

    #[tokio::test]
    async fn any_other_400_is_reported_not_retried() {
        let up = Upstream::start(vec![(400, json!({"error": {"message": "max_tokens: too large"}}))]).await;
        let provider = AnthropicProvider::new("k".into(), up.url.clone()).unwrap();
        let def = agent(&format!("claude-other-{}", uuid::Uuid::new_v4().simple()));
        let conversation = Conversation::default();
        let tools = respond_tool(closed_schema());
        let e = provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap_err();
        assert!(e.contains("max_tokens: too large"), "{e}");
        assert_eq!(up.bodies().len(), 1);
        assert!(!refuses_forced_tools(&def.model));
    }

    #[tokio::test]
    async fn a_schema_strict_mode_cannot_compile_is_sent_without_strict() {
        // Unique, so the process-wide memory of refused schemas is this test's.
        let schema = json!({"type": "object", "additionalProperties": false, "required": ["label"],
            "properties": {"label": {"type": "string", "description": uuid::Uuid::new_v4().to_string()}}});
        let up = Upstream::start(vec![
            (400, json!({"error": {"message": "tools.0.custom.input_schema: schema is too complex for strict mode"}})),
            (200, called("respond")),
            (200, called("respond")),
        ]).await;
        let provider = AnthropicProvider::new("k".into(), up.url.clone()).unwrap();
        let def = agent("claude-opus-5-5");
        let conversation = Conversation::default();
        let tools = respond_tool(schema);
        let r = provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap();
        assert!(r.unforced && r.calls("respond"));
        let bodies = up.bodies();
        assert_eq!(bodies[0]["tools"][0]["strict"], json!(true));
        assert!(bodies[1]["tools"][0].get("strict").is_none());
        assert_eq!(bodies[1]["tool_choice"]["type"], "auto");
        provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap();
        assert!(up.bodies()[2]["tools"][0].get("strict").is_none(), "remembered");
    }

    #[tokio::test]
    async fn the_api_version_and_betas_go_out_as_headers() {
        let up = Upstream::start(vec![(200, called("respond")), (200, json!({"model": "m", "stop_reason": "refusal",
            "content": [], "stop_details": {"type": "refusal", "category": "bio", "explanation": null}}))]).await;
        let provider = AnthropicProvider::new("k".into(), up.url.clone()).unwrap().with_version("2026-10-21").unwrap();
        let mut def = agent("claude-opus-5");
        def.betas = vec!["server-side-fallback-2026-07-01".into(), "compact-2026-01-12".into()];
        def.options.insert("fallbacks".into(), json!("default"));
        let conversation = Conversation::default();
        let tools = respond_tool(closed_schema());
        provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap();
        let headers = up.headers(0);
        assert_eq!(headers["anthropic-version"], "2026-10-21");
        assert_eq!(headers["anthropic-beta"], "server-side-fallback-2026-07-01,compact-2026-01-12");
        assert_eq!(up.bodies()[0]["fallbacks"], "default");
        let r = provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap();
        assert_eq!(r.refusal.unwrap().category.as_deref(), Some("bio"));
        // 2026-10-21 refuses sampling parameters: said before anything is sent.
        def.temperature = Some(0.2);
        let e = provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap_err();
        assert!(e.contains("temperature") && e.contains("2026-10-21") && e.contains("WC101"), "{e}");
        assert_eq!(up.bodies().len(), 2);
        // A token that could break the header is refused, not sent.
        def.temperature = None;
        def.betas = vec!["x\r\nx-api-key: stolen".into()];
        let e = provider.complete(&forced_request(&def, &conversation, &tools)).await.unwrap_err();
        assert!(e.contains("WC101"), "{e}");
        assert_eq!(up.bodies().len(), 2);
    }

    #[test]
    fn json_is_recovered_from_prose_and_fences() {
        assert_eq!(recover_json(r#"{"a": 1}"#), Some(json!({"a": 1})));
        assert_eq!(recover_json("```json\n{\"a\": 1}\n```"), Some(json!({"a": 1})));
        assert_eq!(
            recover_json("Sure! Here you go: {\"a\": {\"b\": \"}\"}} done"),
            Some(json!({"a": {"b": "}"}}))
        );
        assert_eq!(recover_json("no json here"), None);
        assert_eq!(recover_json("42"), None, "a bare scalar is not structured output");
    }

    #[test]
    fn the_last_json_in_prose_is_the_answer() {
        let answer = json!({"category": "billing", "urgency": 3});
        let a = answer.to_string();
        assert_eq!(recover_json(&format!("Here you go: {a}")), Some(answer.clone()));
        assert_eq!(recover_json(&format!("The fields are {{category, urgency}}. Answer: {a}")), Some(answer.clone()));
        assert_eq!(recover_json(&format!("First guess {{\"category\": \"other\"}}, final answer {a}")), Some(answer.clone()));
        assert_eq!(recover_json(&format!("{a} (fields: {{category, urgency}})")), Some(answer.clone()), "a later group that is not JSON is skipped");
        assert_eq!(recover_json(&format!("It's {{unclosed, then {a} and that's it")), Some(answer.clone()));
        assert_eq!(recover_json(&format!("Draft:\n```json\n{{\"category\": \"bug\"}}\n```\nFinal:\n```json\n{a}\n```\nDone.")), Some(answer.clone()));
        assert_eq!(recover_json(&format!("```\n{a}\n``` and a note {{not json}}")), Some(answer.clone()));
        assert_eq!(recover_json(&format!("Wrapped: {{\"answer\": {a}}}")), Some(json!({"answer": answer})), "the outer group, not the inner one");
        assert_eq!(recover_json("Use {a: 1} or {b}"), None);
        let noisy = "{".repeat(5000) + &a;
        assert_eq!(recover_json(&noisy), Some(answer));
    }
}

/// 2.11.0: what a model provider will send a key to, and what it reads back.
#[cfg(test)]
mod hardening_tests {
    use super::*;
    use std::sync::Arc;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    /// A local server that answers every request with `reply` and counts them.
    async fn raw(reply: Vec<u8>) -> (String, Arc<std::sync::atomic::AtomicUsize>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let count = hits.clone();
        tokio::spawn(async move {
            while let Ok((mut s, _)) = listener.accept().await {
                count.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                let mut buf = [0u8; 65536];
                let _ = s.read(&mut buf).await;
                let _ = s.write_all(&reply).await;
                let _ = s.shutdown().await;
            }
        });
        (url, hits)
    }

    fn json_reply(status: &str, body: &str) -> Vec<u8> {
        format!("HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}", body.len())
            .into_bytes()
    }

    async fn ask(p: &dyn ModelProvider) -> Result<ProviderResponse, String> {
        let def: AgentDef = serde_json::from_value(json!({"name": "a", "model": "claude-opus-5-5"})).unwrap();
        let conversation = Conversation { messages: vec![crate::agent::Message { role: "user".into(), content: json!("hi") }] };
        let req = CompletionRequest { agent: &def, conversation: &conversation, tools: &[], force_tool: None, system_suffix: "" };
        p.complete(&req).await
    }

    const KEY: &str = "sk-ant-api03-hardening-test-key-0000000000";

    #[tokio::test]
    async fn a_redirect_is_not_followed_so_the_key_never_leaves_the_configured_host() {
        let (elsewhere, hits) = raw(json_reply("200 OK", "{}")).await;
        let redirect = format!(
            "HTTP/1.1 307 Temporary Redirect\r\nlocation: {elsewhere}/v1/messages\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"
        );
        let (url, _) = raw(redirect.into_bytes()).await;
        let p = AnthropicProvider::new(KEY.into(), url).unwrap();
        let e = ask(&p).await.unwrap_err();
        assert!(e.contains("307"), "{e}");
        assert_eq!(hits.load(std::sync::atomic::Ordering::SeqCst), 0, "x-api-key and the prompt went to the redirect target");
        let p = OpenAiCompatProvider::new(format!("{}/v1", raw(json_reply("302 Found", "")).await.0), Some(KEY.into()), "openai").unwrap();
        assert!(ask(&p).await.unwrap_err().contains("302"));
    }

    #[tokio::test]
    async fn an_oversized_body_is_refused_unread() {
        let head = format!("HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\n\r\n{{", MAX_PROVIDER_BODY + 1);
        let (url, _) = raw(head.into_bytes()).await;
        let e = ask(&AnthropicProvider::new(KEY.into(), url).unwrap()).await.unwrap_err();
        assert!(e.contains("larger than 32 MiB"), "{e}");
        assert_eq!(crate::errors::classify_run_error(&e), "WC305");
    }

    #[tokio::test]
    async fn a_key_the_upstream_quotes_back_is_masked_and_a_long_error_is_clipped() {
        let long = "x".repeat(5_000);
        let body = format!("{{\"error\": {{\"message\": \"Invalid API key: {KEY} {long}\"}}}}");
        let (url, _) = raw(json_reply("401 Unauthorized", &body)).await;
        let e = ask(&AnthropicProvider::new(KEY.into(), url.clone()).unwrap()).await.unwrap_err();
        assert!(!e.contains(KEY) && e.contains("[redacted]"), "{e}");
        assert!(e.chars().count() < 700, "{} chars", e.chars().count());
        let e = ask(&OpenAiCompatProvider::new(format!("{url}/v1"), Some(KEY.into()), "openai").unwrap()).await.unwrap_err();
        assert!(!e.contains(KEY), "{e}");
    }

    #[tokio::test]
    async fn a_url_with_credentials_is_not_echoed_in_a_connection_error() {
        // Nothing listens on port 9; userinfo must not reach the message.
        let p = OpenAiCompatProvider::new("http://user:hunter2-pass@127.0.0.1:9/v1".into(), None, "openai").unwrap();
        let e = ask(&p).await.unwrap_err();
        assert!(!e.contains("hunter2"), "{e}");
    }

    #[test]
    fn a_key_goes_only_over_https_or_to_this_machine() {
        for ok in ["https://api.anthropic.com", "http://localhost:11434/v1", "http://127.0.0.1:8000", "http://[::1]:1/v1",
                   "http://LOCALHOST", "http://gpu.localhost:1"] {
            assert_eq!(endpoint_refusal("p", ok, true, false), None, "{ok}");
        }
        for bad in ["http://gpu-box:8000/v1", "http://10.0.0.5/v1", "http://127.0.0.1.evil.test/", "http://localhost@evil.test/"] {
            let e = endpoint_refusal("p", bad, true, false).expect(bad);
            assert!(e.contains("WC111") && !e.contains("@"), "{bad}: {e}");
        }
        // Without a key nothing secret travels (a LAN Ollama); with allow_insecure the operator says the network is theirs.
        assert_eq!(endpoint_refusal("p", "http://gpu-box:11434/v1", false, false), None);
        assert_eq!(endpoint_refusal("p", "http://gpu-box:8000/v1", true, true), None);
        // Not http(s) at all is refused whatever.
        assert!(endpoint_refusal("p", "ftp://x", false, true).is_some());
        assert!(endpoint_refusal("p", "file:///etc/passwd", false, false).is_some());
    }

    #[test]
    fn scrubbing_leaves_short_or_absent_secrets_alone() {
        assert_eq!(scrub_secret("a abc b".into(), Some("abc")), "a abc b");
        assert_eq!(scrub_secret("k=longsecret1".into(), Some("longsecret1")), "k=[redacted]");
        assert_eq!(scrub_secret("x".into(), None), "x");
    }
}
