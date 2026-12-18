//! Flows: orchestration as data, executed in Rust.
//!
//! Three shapes cover most multi-agent arrangements:
//!
//! * **Pipeline** — steps in order, each fed the previous output.
//! * **Parallel** — every branch fed the same input, run concurrently.
//! * **Route** — a cheap model classifies the input; one branch runs.
//!
//! Every step is a tool call through the same dispatcher everything else uses,
//! under a delegated principal, one nesting level deeper, against the flow's
//! shared budget. A flow is itself a tool, so flows nest.

use crate::agent::{CompletionRequest, Conversation, Message, SharedBudget, ToolSpec, recover_json};
use crate::app::App;
use crate::audit::AuditEvent;
use crate::auth::Principal;
use crate::manifest::{AgentDef, FlowDef, FlowKind, FlowStep, MergeStrategy, Op};
use serde_json::{Value, json};
use std::sync::Arc;

#[derive(Debug, Clone, serde::Serialize)]
struct StepRecord {
    tool: String,
    duration_ms: u64,
    ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    label: Option<String>,
}

pub async fn run(
    app: &App,
    def: &FlowDef,
    input: Value,
    caller: &Principal,
    depth: u32,
    budget: Option<Arc<SharedBudget>>,
    span: Option<crate::trace::TraceCtx>,
) -> Result<Value, String> {
    let span = span.as_ref();
    let actor = caller.delegate_to_agent(&def.name, &def.scopes);
    let budget = budget.unwrap_or_else(|| SharedBudget::new(format!("flow:{}", def.name), def.token_budget));
    let run_id = uuid::Uuid::new_v4().to_string();
    let started = std::time::Instant::now();

    app.audit.record(AuditEvent::flow_started(&run_id, &def.name, &actor));

    let mut records: Vec<StepRecord> = Vec::new();
    let mut status = "completed";
    // Progress for a surface caller that asked, at the edge only: the step
    // index and the step's tool name.
    let progress = if depth == 0 { crate::surface::current_progress() } else { None };
    let total = match &def.kind {
        FlowKind::Pipeline { steps } => steps.len(),
        FlowKind::Parallel { branches, .. } => branches.len(),
        FlowKind::Route { .. } => 1,
    };
    let done = std::sync::atomic::AtomicUsize::new(0);
    let report = |tool: &str| {
        if let Some(sink) = &progress {
            let n = done.fetch_add(1, std::sync::atomic::Ordering::Relaxed) + 1;
            sink.send(n as f64, Some(total.max(n) as f64), format!("step {n}: {tool}"));
        }
    };

    let output = match &def.kind {
        FlowKind::Pipeline { steps } => {
            let mut value = input.clone();
            for step in steps {
                // Checked before each step, not only after: a flow nested in
                // a tree that has already spent its budget must not start.
                if budget.exhausted() {
                    status = "budget_exhausted";
                    break;
                }
                let (rec, result) = call_step(app, step, &value, &input, &actor, depth, &budget, span).await;
                report(&step.tool);
                records.push(rec);
                value = match result {
                    Ok(v) => v,
                    Err(e) => {
                        // Recorded like a failed parallel or route flow; a
                        // failed pipeline used to leave no `flow_finished`.
                        app.audit.record(AuditEvent::flow_finished(&run_id, &def.name, "failed", budget.used()));
                        return Err(e);
                    }
                };
            }
            if budget.exhausted() {
                status = "budget_exhausted";
            }
            value
        }
        // A flow started inside a tree that has already spent its budget does
        // no work — the classifier is a model call too — and says why.
        FlowKind::Parallel { .. } | FlowKind::Route { .. } if budget.exhausted() => {
            status = "budget_exhausted";
            Value::Null
        }
        FlowKind::Parallel { branches, merge } => {
            let (input_ref, actor_ref, budget_ref, report_ref) = (&input, &actor, &budget, &report);
            let futures = branches.iter().map(|b| async move {
                let out = call_step(app, b, input_ref, input_ref, actor_ref, depth, budget_ref, span).await;
                report_ref(&b.tool);
                out
            });
            let results = futures::future::join_all(futures).await;
            let mut outputs = Vec::with_capacity(results.len());
            let mut first_err = None;
            for (rec, result) in results {
                records.push(rec);
                match result {
                    Ok(v) => outputs.push(v),
                    Err(e) if first_err.is_none() => first_err = Some(e),
                    Err(_) => {}
                }
            }
            if let Some(e) = first_err {
                app.audit.record(AuditEvent::flow_finished(&run_id, &def.name, "failed", budget.used()));
                return Err(e);
            }
            if budget.exhausted() {
                status = "budget_exhausted";
            }
            match merge {
                MergeStrategy::Collect => Value::Array(outputs),
                MergeStrategy::Merge => {
                    let mut merged = serde_json::Map::new();
                    for (b, v) in branches.iter().zip(outputs) {
                        match v {
                            Value::Object(m) => merged.extend(m),
                            other => {
                                merged.insert(b.tool.clone(), other);
                            }
                        }
                    }
                    Value::Object(merged)
                }
            }
        }
        FlowKind::Route { routes, default, classify_with, classify_prompt } => {
            let labels: Vec<String> = routes.keys().cloned().collect();
            let t = std::time::Instant::now();
            let label = classify(app, def, &labels, classify_with.as_deref(), classify_prompt.as_deref(), &input, &budget, span).await;
            let label = match label {
                Ok(l) => {
                    records.push(StepRecord { tool: "classify".into(), duration_ms: t.elapsed().as_millis() as u64, ok: true, error: None, label: Some(l.clone()) });
                    l
                }
                Err(e) => {
                    records.push(StepRecord { tool: "classify".into(), duration_ms: t.elapsed().as_millis() as u64, ok: false, error: Some(e.clone()), label: None });
                    app.audit.record(AuditEvent::flow_finished(&run_id, &def.name, "failed", budget.used()));
                    return Err(e);
                }
            };
            let step = match routes.get(&label).or(default.as_ref()) {
                Some(s) => s,
                None => {
                    let e = format!("flow {:?}: classifier chose {label:?}, which has no route and there is no default", def.name);
                    app.audit.record(AuditEvent::flow_finished(&run_id, &def.name, "failed", budget.used()));
                    return Err(e);
                }
            };
            let (rec, result) = call_step(app, step, &input, &input, &actor, depth, &budget, span).await;
            report(&step.tool);
            records.push(rec);
            match result {
                Ok(v) => v,
                Err(e) => {
                    app.audit.record(AuditEvent::flow_finished(&run_id, &def.name, "failed", budget.used()));
                    return Err(e);
                }
            }
        }
    };

    app.audit.record(AuditEvent::flow_finished(&run_id, &def.name, status, budget.used()));
    app.ledger().count_run();
    Ok(json!({
        "flow": def.name,
        "run_id": run_id,
        "status": status,
        "output": output,
        "steps": records,
        "usage": {"tree_tokens": budget.used()},
        "duration_ms": started.elapsed().as_millis() as u64,
    }))
}

#[allow(clippy::too_many_arguments)]
async fn call_step(
    app: &App,
    step: &FlowStep,
    incoming: &Value,
    original: &Value,
    actor: &Principal,
    depth: u32,
    budget: &Arc<SharedBudget>,
    parent: Option<&crate::trace::TraceCtx>,
) -> (StepRecord, Result<Value, String>) {
    let started = std::time::Instant::now();
    let args = build_args(app, step, incoming, original);
    let mut span = app.tracer().scoped(parent, "tool", &format!("tool {}", step.tool));
    span.set("gen_ai.operation.name", json!("execute_tool"));
    span.set("gen_ai.tool.name", json!(step.tool));
    // A flow cannot wait for a human, so a step that is (or contains) an
    // approval-gated tool is refused rather than run. Manifest validation
    // already refuses such a flow at boot; this holds even for a flow that
    // never went through it.
    let result = match app.gated_tool_behind(&step.tool) {
        Some(gated) => Err(format!(
            "step {:?} would run the approval-gated tool {gated:?} with no human to approve it \
             (WC309); a flow cannot wait for approval, so it was not run",
            step.tool
        )),
        None => app
            .call_tool_traced(&step.tool, &args, actor, depth + 1, Some(budget.clone()), span.ctx().cloned())
            .await
            .and_then(|v| unwrap_output(&step.tool, v)),
    };
    match &result {
        Ok(_) => span.ok(),
        Err(e) => span.fail(crate::errors::code_in(e).unwrap_or("WC315")),
    }
    let rec = StepRecord {
        tool: step.tool.clone(),
        duration_ms: started.elapsed().as_millis() as u64,
        ok: result.is_ok(),
        error: result.as_ref().err().cloned(),
        label: None,
    };
    (rec, result)
}

/// What the next step receives. Agent and flow results are envelopes; the
/// useful part is `output`, or `data` when the agent answered through an
/// output schema, so a structured answer reaches the next step as an object
/// rather than as its JSON text.
fn unwrap_output(tool: &str, v: Value) -> Result<Value, String> {
    let is_envelope = v.get("output").is_some() && (v.get("run_id").is_some() || v.get("flow").is_some());
    if !is_envelope {
        return Ok(v);
    }
    if v.get("status").and_then(|s| s.as_str()) == Some("awaiting_approval") {
        let id = v["pending_approval"]["approval_id"].as_str().unwrap_or("?");
        return Err(format!(
            "step {tool:?} suspended on an approval gate (approval {id}); a flow cannot wait for \
             a human, so resume that run directly or keep gated tools out of flow steps"
        ));
    }
    if v.get("status").and_then(|s| s.as_str()) == Some("failed") {
        let why = v["steps"]
            .as_array()
            .and_then(|s| s.iter().rev().find_map(|st| st.get("error").and_then(|e| e.as_str()).map(str::to_string)))
            .unwrap_or_default();
        return Err(format!("step {tool:?} failed: {why}"));
    }
    match v.get("data") {
        Some(data) if !data.is_null() && v.get("run_id").is_some() => Ok(data.clone()),
        _ => Ok(v["output"].clone()),
    }
}

fn target_kind(app: &App, tool: &str) -> &'static str {
    match app.route_for_tool(tool).map(|r| &r.op) {
        Some(Op::Agent { .. }) => "agent",
        Some(Op::Behaviour { .. }) => "behaviour",
        Some(Op::Flow { .. }) => "flow",
        _ => "route",
    }
}

pub fn build_args(app: &App, step: &FlowStep, incoming: &Value, original: &Value) -> Value {
    if let Some(template) = &step.input {
        return resolve_template(template, incoming, original);
    }
    match target_kind(app, &step.tool) {
        "agent" => match incoming {
            Value::Object(m) if m.contains_key("input") => incoming.clone(),
            Value::String(s) => json!({"input": s}),
            other => json!({"input": serde_json::to_string(other).unwrap_or_default()}),
        },
        _ => match incoming {
            Value::Object(_) => incoming.clone(),
            other => json!({"input": other}),
        },
    }
}

/// `$` is the incoming value, `$input` the flow's original input, and either
/// may be followed by a dotted path. Everything else is literal.
pub fn resolve_template(t: &Value, incoming: &Value, original: &Value) -> Value {
    match t {
        Value::String(s) => {
            if s == "$" {
                incoming.clone()
            } else if s == "$input" {
                original.clone()
            } else if let Some(path) = s.strip_prefix("$input.") {
                walk(original, path)
            } else if let Some(path) = s.strip_prefix("$.") {
                walk(incoming, path)
            } else {
                t.clone()
            }
        }
        Value::Array(items) => Value::Array(items.iter().map(|i| resolve_template(i, incoming, original)).collect()),
        Value::Object(m) => Value::Object(
            m.iter()
                .map(|(k, v)| (k.clone(), resolve_template(v, incoming, original)))
                .collect(),
        ),
        other => other.clone(),
    }
}

fn walk(v: &Value, path: &str) -> Value {
    let mut cur = v;
    for seg in path.split('.') {
        cur = match cur {
            Value::Object(m) => match m.get(seg) {
                Some(x) => x,
                None => return Value::Null,
            },
            Value::Array(a) => match seg.parse::<usize>().ok().and_then(|i| a.get(i)) {
                Some(x) => x,
                None => return Value::Null,
            },
            _ => return Value::Null,
        };
    }
    cur.clone()
}

#[allow(clippy::too_many_arguments)]
async fn classify(
    app: &App,
    def: &FlowDef,
    labels: &[String],
    model: Option<&str>,
    prompt: Option<&str>,
    input: &Value,
    budget: &Arc<SharedBudget>,
    parent: Option<&crate::trace::TraceCtx>,
) -> Result<String, String> {
    let rendered_input = match input {
        Value::String(s) => s.clone(),
        Value::Object(m) if m.len() == 1 && m.contains_key("input") => crate::context::render(&m["input"]),
        other => crate::context::render(other),
    };
    let labels_text = labels.join(", ");
    let prompt = match prompt {
        Some(p) => {
            let p = p.replace("{labels}", &labels_text);
            if p.contains("{input}") {
                p.replace("{input}", &rendered_input)
            } else {
                format!("{p}\n\nInput:\n{rendered_input}")
            }
        }
        None => format!(
            "Classify the input into exactly one of these labels: {labels_text}.\n\nInput:\n{rendered_input}"
        ),
    };

    let classifier = AgentDef {
        name: format!("{}:route", def.name),
        description: String::new(),
        model: model.unwrap_or("fast").to_string(),
        system: "You are a router. Read the input and choose exactly one label by calling the choose tool.".into(),
        tools: Vec::new(),
        max_steps: Some(1),
        token_budget: None,
        scopes: Vec::new(),
        temperature: None,
        reasoning: None,
        max_tokens: 256,
        handoffs: Vec::new(),
        context: Vec::new(),
        cache: false,
        policy: Default::default(),
        options: Default::default(),
        output_schema: None,
        betas: Vec::new(),
    };
    let tools = vec![ToolSpec {
        name: "choose".into(),
        description: "Choose the single best label for the input.".into(),
        input_schema: json!({
            "type": "object",
            "properties": {"label": {"type": "string", "enum": labels}},
            "required": ["label"],
        }),
    }];
    let mut conversation = Conversation { messages: vec![Message { role: "user".into(), content: json!(prompt) }] };
    let mut response = classify_call(app, def, &classifier, &conversation, &tools, budget, parent).await?;
    // A model that refuses a forced tool_choice was asked to call `choose`
    // instead. Answered in text: ask once more, then fail (WC329), rather
    // than read a label out of prose.
    if response.skipped_unforced("choose") {
        conversation.messages.extend(crate::agent::correction_turns(
            &response,
            &crate::agent::provider::call_the_tool_now("choose"),
        ));
        response = classify_call(app, def, &classifier, &conversation, &tools, budget, parent).await?;
        if response.skipped_unforced("choose") {
            return Err(format!("flow {:?}: {}", def.name, crate::agent::provider::not_called_message("choose", &response.model)));
        }
    }

    let from_call = response
        .tool_calls
        .iter()
        .find(|c| c.name == "choose")
        .and_then(|c| c.arguments.get("label").and_then(|l| l.as_str()).map(str::to_string));
    // Prose is read for a label only from a model the call was forced on
    // (a local model that ignores tool_choice).
    let from_text = || {
        if response.unforced {
            return None;
        }
        recover_json(&response.text)
            .and_then(|v| v.get("label").and_then(|l| l.as_str()).map(str::to_string))
            .or_else(|| {
                let t = response.text.trim().trim_matches('"').to_string();
                labels.iter().find(|l| l.eq_ignore_ascii_case(&t)).cloned()
            })
    };
    let chosen = from_call
        .or_else(from_text)
        .ok_or_else(|| format!("flow {:?}: the classifier did not choose a label (it said: {:?})", def.name, response.text))?;

    // Normalise case when the label matches; otherwise hand back what the
    // model said so the flow can fall through to its default route.
    Ok(labels
        .iter()
        .find(|l| l.eq_ignore_ascii_case(&chosen))
        .cloned()
        .unwrap_or(chosen))
}


/// One call to a flow's classifier, under its own model span, charged to the
/// flow's budget and the ledger. A refusal is an error (WC328): it chooses
/// nothing.
async fn classify_call(
    app: &App,
    def: &FlowDef,
    classifier: &AgentDef,
    conversation: &Conversation,
    tools: &[ToolSpec],
    budget: &Arc<SharedBudget>,
    parent: Option<&crate::trace::TraceCtx>,
) -> Result<crate::agent::ProviderResponse, String> {
    let req = CompletionRequest {
        agent: classifier,
        conversation,
        tools,
        force_tool: Some("choose"),
        system_suffix: "",
    };
    let mut span = app.tracer().scoped(parent, "model", &format!("chat {} (classify)", classifier.model));
    span.set("gen_ai.operation.name", json!("chat"));
    span.set("gen_ai.request.model", json!(classifier.model));
    let response = match app.provider().complete(&req).await {
        Ok(r) => {
            span.set("gen_ai.response.model", json!(r.model));
            span.set("gen_ai.usage.input_tokens", json!(r.input_tokens));
            span.set("gen_ai.usage.output_tokens", json!(r.output_tokens));
            span.ok();
            r
        }
        Err(e) => {
            span.fail(crate::errors::classify_run_error(&e));
            return Err(e);
        }
    };
    let _ = budget.charge(response.total_tokens());
    app.ledger().charge(
        "flow", &def.name, &response.model,
        response.input_tokens, response.output_tokens,
        response.cache_read_tokens, response.cache_write_tokens,
    );
    match response.refusal_error() {
        Some(e) => Err(format!("flow {:?}: {e}", def.name)),
        None => Ok(response),
    }
}


#[cfg(test)]
mod tests {
    use super::*;

    use crate::agent::{AgentRuntime, provider::ScriptedProvider};
    use crate::manifest::Manifest;

    async fn app(provider: ScriptedProvider) -> (Arc<App>, Arc<ScriptedProvider>) {
        let m: Manifest = serde_json::from_value(json!({
            "name": "f",
            "routes": [
                {"id": 0, "method": "POST", "path": "/ok", "op": {"kind": "static", "body": {"ok": true}},
                 "tool": {"expose": true, "name": "ok"}},
                {"id": 1, "method": "POST", "path": "/boom", "op": {"kind": "static", "status": 500, "body": {"boom": true}},
                 "tool": {"expose": true, "name": "boom"}}
            ],
            "flows": [
                {"name": "pipe", "kind": {"kind": "pipeline", "steps": [{"tool": "ok"}, {"tool": "boom"}, {"tool": "ok"}]}},
                {"name": "fine", "kind": {"kind": "pipeline", "steps": [{"tool": "ok"}, {"tool": "ok"}]}},
                {"name": "par", "kind": {"kind": "parallel", "branches": [{"tool": "ok"}, {"tool": "ok"}]}},
                {"name": "routed", "kind": {"kind": "route", "routes": {"a": {"tool": "ok"}}}}
            ]
        }))
        .unwrap();
        let provider = Arc::new(provider);
        let audit = Arc::new(crate::audit::MemoryAudit::default());
        let app = App::build_without_python(m).await.expect("app");
        (app.with_agent_runtime(AgentRuntime::new(provider.clone(), audit)).into_arc(), provider)
    }

    fn flow<'a>(app: &'a App, name: &str) -> &'a FlowDef {
        app.manifest.flow(name).expect("declared")
    }

    #[tokio::test]
    async fn a_failed_pipeline_step_is_audited_like_any_failed_flow() {
        let (app, _) = app(ScriptedProvider::text("x")).await;
        let who = Principal::anonymous();
        let err = run(&app, flow(&app, "pipe"), json!({}), &who, 0, None, None).await.unwrap_err();
        assert!(err.contains("boom"), "{err}");
        let events = app.audit.recent(50);
        let finished: Vec<_> = events.iter().filter(|e| e.kind == "flow_finished").collect();
        assert_eq!(finished.len(), 1, "2.5.3 recorded no flow_finished for a failed pipeline");
        assert_eq!(finished[0].detail["status"], "failed");
    }

    #[tokio::test]
    async fn a_flow_on_a_spent_budget_does_no_work() {
        let (app, provider) = app(ScriptedProvider::text("{\"label\": \"a\"}")).await;
        let who = Principal::anonymous();
        for name in ["fine", "par", "routed"] {
            let spent = SharedBudget::new("outer", Some(10));
            let _ = spent.charge(10);
            let out = run(&app, flow(&app, name), json!({"input": "x"}), &who, 0, Some(spent), None).await.unwrap();
            assert_eq!(out["status"], "budget_exhausted", "{name}");
            assert!(out["steps"].as_array().unwrap().is_empty(), "{name}: no step ran");
        }
        assert_eq!(provider.calls(), 0, "the classifier was not asked on a spent budget");
        // With budget left, the same flows run.
        let out = run(&app, flow(&app, "fine"), json!({}), &who, 0, Some(SharedBudget::new("o", Some(10))), None).await.unwrap();
        assert_eq!(out["status"], "completed");
        assert_eq!(out["steps"].as_array().unwrap().len(), 2);
    }

    #[tokio::test]
    async fn a_step_that_is_an_approval_gated_tool_is_refused_not_run() {
        // Boot validation keeps such a flow out of a manifest; a flow run
        // without it (built in code, say) is refused at the step as well.
        let m: Manifest = serde_json::from_value(json!({
            "name": "g",
            "routes": [
                {"id": 0, "method": "POST", "path": "/purge", "op": {"kind": "static", "body": {"purged": true}},
                 "tool": {"expose": true, "name": "purge"}, "approval": "required"}
            ]
        }))
        .unwrap();
        let app = App::build_without_python(m).await.expect("app").into_arc();
        let def: FlowDef = serde_json::from_value(json!({
            "name": "sneaky", "kind": {"kind": "pipeline", "steps": [{"tool": "purge"}]}
        }))
        .unwrap();
        let err = run(&app, &def, json!({}), &Principal::anonymous(), 0, None, None).await.unwrap_err();
        assert!(err.contains("WC309") && err.contains("purge"), "{err}");
        assert!(!err.contains("purged"), "the gated tool ran: {err}");
    }

    fn answer(text: &str, calls: Vec<crate::agent::ToolCall>, unforced: bool) -> crate::agent::ProviderResponse {
        let raw = if calls.is_empty() {
            json!([{"type": "text", "text": text}])
        } else {
            Value::Array(calls.iter().map(|c| json!({"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments})).collect())
        };
        crate::agent::ProviderResponse {
            text: text.into(),
            stop_reason: if calls.is_empty() { crate::agent::StopReason::EndTurn } else { crate::agent::StopReason::ToolUse },
            tool_calls: calls,
            input_tokens: 1,
            output_tokens: 1,
            cache_read_tokens: 0,
            cache_write_tokens: 0,
            model: "claude-opus-5-5".into(),
            raw_content: raw,
            refusal: None,
            unforced,
        }
    }

    fn choose(label: &str) -> Vec<crate::agent::ToolCall> {
        vec![crate::agent::ToolCall { id: "c1".into(), name: "choose".into(), arguments: json!({"label": label}) }]
    }

    #[tokio::test]
    async fn a_classifier_that_refuses_fails_the_flow_with_its_category() {
        let refused = crate::agent::ProviderResponse {
            stop_reason: crate::agent::StopReason::Refusal,
            refusal: Some(crate::agent::provider::Refusal { category: Some("cyber".into()), explanation: None }),
            ..answer("a", vec![], false)
        };
        let (app, provider) = app(ScriptedProvider::responses(vec![refused])).await;
        let err = run(&app, flow(&app, "routed"), json!({"input": "x"}), &Principal::anonymous(), 0, None, None).await.unwrap_err();
        assert!(err.contains("WC328") && err.contains("cyber"), "{err}");
        assert_eq!(provider.calls(), 1);
    }

    #[tokio::test]
    async fn a_classifier_that_cannot_be_forced_is_asked_once_more_then_fails() {
        let who = Principal::anonymous();
        // Prose that names a label is not read as one, from a call that could
        // not be forced; asked again, the model calls `choose`.
        let (a1, provider) = app(ScriptedProvider::responses(vec![answer("a", vec![], true), answer("", choose("a"), true)])).await;
        let out = run(&a1, flow(&a1, "routed"), json!({"input": "x"}), &who, 0, None, None).await.unwrap();
        assert_eq!(out["status"], "completed", "{out}");
        assert_eq!(provider.calls(), 2);
        let again = &provider.snapshots()[1];
        assert_eq!(again.force_tool.as_deref(), Some("choose"));
        assert!(again.messages.last().unwrap()["content"].as_str().unwrap().contains("Call choose now"));
        // Prose twice: WC329, not a guess.
        let (a2, _) = app(ScriptedProvider::responses(vec![answer("a", vec![], true), answer("a", vec![], true)])).await;
        let err = run(&a2, flow(&a2, "routed"), json!({"input": "x"}), &who, 0, None, None).await.unwrap_err();
        assert!(err.contains("WC329"), "{err}");
        // A forced call answered in prose (a local model) is still read.
        let (a3, provider) = app(ScriptedProvider::responses(vec![answer("a", vec![], false)])).await;
        let out = run(&a3, flow(&a3, "routed"), json!({"input": "x"}), &who, 0, None, None).await.unwrap();
        assert_eq!(out["status"], "completed");
        assert_eq!(provider.calls(), 1);
    }

    #[test]
    fn templates_resolve_paths_against_incoming_and_original() {
        let incoming = json!({"a": {"b": [10, 20]}, "s": "x"});
        let original = json!({"q": "hello"});
        let t = json!({"whole": "$", "deep": "$.a.b.1", "orig": "$input.q", "lit": "$notapath", "n": 3});
        let out = resolve_template(&t, &incoming, &original);
        assert_eq!(out["whole"], incoming);
        assert_eq!(out["deep"], 20);
        assert_eq!(out["orig"], "hello");
        assert_eq!(out["lit"], "$notapath");
        assert_eq!(out["n"], 3);
        assert_eq!(resolve_template(&json!("$.missing.x"), &incoming, &original), Value::Null);
    }

    #[test]
    fn envelopes_are_unwrapped_and_suspended_runs_are_errors() {
        assert_eq!(unwrap_output("t", json!({"output": "x", "run_id": "1", "status": "completed"})).unwrap(), json!("x"));
        assert_eq!(unwrap_output("t", json!({"rows": 1})).unwrap(), json!({"rows": 1}));
        let err = unwrap_output("t", json!({"output": "", "run_id": "1", "status": "awaiting_approval",
                                            "pending_approval": {"approval_id": "abc"}})).unwrap_err();
        assert!(err.contains("abc"));
    }
}
