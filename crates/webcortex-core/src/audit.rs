//! The audit trail.
//!
//! Every agent action is recorded — including the ones that were refused, which
//! are usually the interesting ones. Recording is synchronous and infallible
//! from the caller's perspective: an audit sink must never be able to fail a
//! request, and must never be skippable on the error path.

use crate::agent::{RunStatus, Usage};
use crate::auth::Principal;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::sync::Mutex;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuditEvent {
    pub kind: String,
    pub run_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub actor: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool: Option<String>,
    #[serde(default, skip_serializing_if = "Value::is_null")]
    pub detail: Value,
}

impl AuditEvent {
    pub fn agent_started(
        run_id: &str,
        agent: &str,
        actor: &Principal,
        tools: &[crate::agent::ToolSpec],
    ) -> Self {
        Self {
            kind: "agent_started".into(),
            run_id: run_id.into(),
            actor: Some(actor.id.clone()),
            tool: None,
            detail: json!({
                "agent": agent,
                // The granted scope set is the security-relevant fact worth
                // capturing; it proves what the run *could* have done.
                "granted_scopes": actor.scopes,
                "tools": tools.iter().map(|t| &t.name).collect::<Vec<_>>(),
            }),
        }
    }

    pub fn agent_finished(run_id: &str, agent: &str, status: RunStatus, usage: &Usage) -> Self {
        Self {
            kind: "agent_finished".into(),
            run_id: run_id.into(),
            actor: None,
            tool: None,
            detail: json!({
                "agent": agent,
                "status": status,
                "steps": usage.steps,
                "tool_calls": usage.tool_calls,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_write_tokens": usage.cache_write_tokens,
                "handoffs": usage.handoffs,
                "compactions": usage.compactions,
                "tree_tokens": usage.tree_tokens,
            }),

        }
    }

    pub fn agent_failed(run_id: &str, agent: &str, error: &str) -> Self {
        Self {
            kind: "agent_failed".into(),
            run_id: run_id.into(),
            actor: None,
            tool: None,
            detail: json!({"agent": agent, "error": error}),
        }
    }

    pub fn tool_called(
        run_id: &str,
        actor: &Principal,
        tool: &str,
        arguments: &Value,
        ok: bool,
        duration_ms: u64,
    ) -> Self {
        Self {
            kind: "tool_called".into(),
            run_id: run_id.into(),
            actor: Some(actor.id.clone()),
            tool: Some(tool.into()),
            detail: json!({"arguments": arguments, "ok": ok, "duration_ms": duration_ms}),
        }
    }

    pub fn tool_refused(run_id: &str, actor: &Principal, tool: &str, reason: &str) -> Self {
        Self {
            kind: "tool_refused".into(),
            run_id: run_id.into(),
            actor: Some(actor.id.clone()),
            tool: Some(tool.into()),
            detail: json!({"reason": reason}),
        }
    }

    pub fn approval_requested(
        run_id: &str,
        actor: &Principal,
        tool: &str,
        arguments: &Value,
        approval_id: &str,
    ) -> Self {
        Self {
            kind: "approval_requested".into(),
            run_id: run_id.into(),
            actor: Some(actor.id.clone()),
            tool: Some(tool.into()),
            detail: json!({"arguments": arguments, "approval_id": approval_id}),
        }
    }
}

impl AuditEvent {
    pub fn approval_decided(
        run_id: &str,
        actor: &Principal,
        tool: &str,
        approval_id: &str,
        approved: bool,
        note: &str,
    ) -> Self {
        Self {
            kind: "approval_decided".into(),
            run_id: run_id.into(),
            actor: Some(actor.id.clone()),
            tool: Some(tool.into()),
            detail: json!({"approval_id": approval_id, "approved": approved, "note": note}),
        }
    }

    pub fn handoff(run_id: &str, actor: &Principal, from: &str, to: &str, reason: &str) -> Self {
        Self {
            kind: "handoff".into(),
            run_id: run_id.into(),
            actor: Some(actor.id.clone()),
            tool: Some(format!("transfer_to_{to}")),
            detail: json!({"from": from, "to": to, "reason": reason}),
        }
    }

    pub fn flow_started(run_id: &str, flow: &str, actor: &Principal) -> Self {
        Self {
            kind: "flow_started".into(),
            run_id: run_id.into(),
            actor: Some(actor.id.clone()),
            tool: Some(flow.into()),
            detail: json!({"granted_scopes": actor.scopes}),
        }
    }

    pub fn flow_finished(run_id: &str, flow: &str, status: &str, tree_tokens: u64) -> Self {
        Self {
            kind: "flow_finished".into(),
            run_id: run_id.into(),
            actor: None,
            tool: Some(flow.into()),
            detail: json!({"status": status, "tree_tokens": tree_tokens}),
        }
    }
}

pub trait AuditSink: Send + Sync + 'static {
    fn record(&self, event: AuditEvent);
    /// Most recent events, newest last. For the control-plane endpoint.
    fn recent(&self, _limit: usize) -> Vec<AuditEvent> {
        Vec::new()
    }
}

/// Writes events to the tracing subscriber. The default: audit output lands
/// wherever the operator already collects logs, with no extra infrastructure.
pub struct TracingAudit;

impl AuditSink for TracingAudit {
    fn record(&self, event: AuditEvent) {
        tracing::info!(
            target: "webcortex::audit",
            kind = %event.kind,
            run_id = %event.run_id,
            actor = event.actor.as_deref().unwrap_or("-"),
            tool = event.tool.as_deref().unwrap_or("-"),
            detail = %event.detail,
            "audit"
        );
    }
}

/// Keeps a bounded in-memory ring, in addition to logging. Powers
/// `GET /_webcortex/audit` so an operator can see agent activity without shipping
/// logs anywhere first.
pub struct MemoryAudit {
    events: Mutex<std::collections::VecDeque<AuditEvent>>,
    capacity: usize,
}

impl Default for MemoryAudit {
    fn default() -> Self {
        Self::with_capacity(1000)
    }
}

impl MemoryAudit {
    pub fn with_capacity(capacity: usize) -> Self {
        Self {
            events: Mutex::new(std::collections::VecDeque::with_capacity(capacity.min(256))),
            capacity,
        }
    }

    #[cfg(test)]
    pub fn contains(&self, kind: &str) -> bool {
        self.events
            .lock()
            .map(|e| e.iter().any(|ev| ev.kind == kind))
            .unwrap_or(false)
    }
}

impl AuditSink for MemoryAudit {
    fn record(&self, event: AuditEvent) {
        TracingAudit.record(event.clone());
        let mut events = match self.events.lock() {
            Ok(e) => e,
            Err(p) => p.into_inner(),
        };
        if events.len() >= self.capacity {
            events.pop_front();
        }
        events.push_back(event);
    }

    fn recent(&self, limit: usize) -> Vec<AuditEvent> {
        let events = match self.events.lock() {
            Ok(e) => e,
            Err(p) => p.into_inner(),
        };
        events.iter().rev().take(limit).rev().cloned().collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn event(kind: &str) -> AuditEvent {
        AuditEvent {
            kind: kind.into(),
            run_id: "r".into(),
            actor: None,
            tool: None,
            detail: Value::Null,
        }
    }

    #[test]
    fn recent_returns_events_oldest_first() {
        let a = MemoryAudit::default();
        a.record(event("one"));
        a.record(event("two"));
        let recent = a.recent(10);
        assert_eq!(recent[0].kind, "one");
        assert_eq!(recent[1].kind, "two");
    }

    #[test]
    fn the_ring_is_bounded() {
        let a = MemoryAudit::with_capacity(3);
        for i in 0..10 {
            a.record(event(&format!("e{i}")));
        }
        let recent = a.recent(100);
        assert_eq!(recent.len(), 3, "must not grow without bound");
        assert_eq!(recent[2].kind, "e9", "newest event must survive");
    }

    #[test]
    fn limit_takes_the_newest_events() {
        let a = MemoryAudit::default();
        for i in 0..5 {
            a.record(event(&format!("e{i}")));
        }
        let recent = a.recent(2);
        assert_eq!(recent.len(), 2);
        assert_eq!(recent[1].kind, "e4");
    }

    #[test]
    fn started_event_captures_granted_scopes_for_forensics() {
        let p = Principal {
            id: "agent:a#u1".into(),
            kind: crate::auth::PrincipalKind::Agent,
            scopes: vec!["read".into()],
            claims: Default::default(),
        };
        let ev = AuditEvent::agent_started("r", "a", &p, &[]);
        assert_eq!(ev.detail["granted_scopes"], json!(["read"]));
    }
}

// ---------------------------------------------------------------------------
// The JSONL audit log of agent-surface calls (2.11, tool servers)
// ---------------------------------------------------------------------------

/// One JSON object per line, per tool call, resource read and prompt get on an agent surface,
/// in the shape of the shared agent-CLI contract (10.6, `"audit": 1`): who, what, through which
/// door, the digest and keys of the arguments (values only when the tool says
/// `audit_args="redacted"`, redacted), the outcome, its code, the time and the output size.
/// Never a result body, never a secret value.
///
/// The file is created 0600 and opened for appending; each record is one `write_all`. A sink
/// that fails is reported once (a warning) and never fails a call. `"-"` writes to stderr.
pub struct CallLog {
    sink: Option<Mutex<Box<dyn std::io::Write + Send>>>,
    path: Option<String>,
    warned: std::sync::atomic::AtomicBool,
}

impl CallLog {
    /// A log at `path` (`None`: disabled; `"-"`: stderr). A path that cannot be opened (or is a
    /// symbolic link) disables the log with a warning.
    pub fn open(path: Option<String>) -> Self {
        let Some(path) = path else {
            return Self { sink: None, path: None, warned: Default::default() };
        };
        let sink: Option<Box<dyn std::io::Write + Send>> = if path == "-" {
            // Through the log writer thread: a stderr nobody reads must not
            // hold up a call. A record that finds it behind is dropped and
            // counted ("dropped N log lines"); a file path keeps every record.
            Some(Box::new(crate::logpipe::LineSender::stderr()))
        } else {
            match open_private_append(&path) {
                Ok(f) => Some(Box::new(f)),
                Err(e) => {
                    tracing::warn!(path = %path, error = %e, "audit log cannot be opened; calls are not recorded");
                    None
                }
            }
        };
        Self { sink: sink.map(Mutex::new), path: Some(path), warned: Default::default() }
    }

    pub fn enabled(&self) -> bool {
        self.sink.is_some()
    }

    pub fn path(&self) -> Option<&str> {
        self.path.as_deref()
    }

    /// Append one record. Infallible from the caller's side.
    pub fn write(&self, record: &Value) {
        let Some(sink) = &self.sink else { return };
        let mut line = serde_json::to_vec(record).unwrap_or_default();
        line.push(b'\n');
        let mut w = match sink.lock() {
            Ok(w) => w,
            Err(p) => p.into_inner(),
        };
        if let Err(e) = w.write_all(&line).and_then(|_| w.flush())
            && !self.warned.swap(true, std::sync::atomic::Ordering::Relaxed)
        {
            tracing::warn!(error = %e, "audit log write failed; calls are still served (reported once)");
        }
    }
}

fn open_private_append(path: &str) -> std::io::Result<std::fs::File> {
    if std::fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink()) {
        return Err(std::io::Error::other("the audit log path is a symbolic link"));
    }
    let mut options = std::fs::OpenOptions::new();
    options.create(true).append(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options.open(path)
}

/// `now` as RFC 3339 UTC with milliseconds (`2026-11-24T17:02:03.456Z`).
pub fn rfc3339_now() -> String {
    let d = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap_or_default();
    let secs = d.as_secs() as i64;
    let (days, rem) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    // Civil date from days since 1970-01-01 (Howard Hinnant's algorithm).
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!("{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{:03}Z", rem / 3600, rem % 3600 / 60, rem % 60,
            d.subsec_millis())
}

/// `value` with object entries whose value is null removed, recursively (the canonical form
/// the shared core digests).
pub fn without_nulls(value: &Value) -> Value {
    match value {
        Value::Object(map) => Value::Object(
            map.iter().filter(|(_, v)| !v.is_null()).map(|(k, v)| (k.clone(), without_nulls(v))).collect(),
        ),
        Value::Array(items) => Value::Array(items.iter().map(without_nulls).collect()),
        other => other.clone(),
    }
}

/// The hex sha256 of `value`'s canonical JSON (sorted keys, no spaces, nulls dropped).
pub fn digest(value: &Value) -> String {
    use sha2::Digest as _;
    let bytes = serde_json::to_vec(&without_nulls(value)).unwrap_or_default();
    sha2::Sha256::digest(&bytes).iter().map(|b| format!("{b:02x}")).collect()
}

#[cfg(test)]
mod call_log_tests {
    use super::*;

    #[test]
    fn rfc3339_is_well_formed() {
        let ts = rfc3339_now();
        assert_eq!(ts.len(), 24, "{ts}");
        assert!(ts.ends_with('Z') && ts.as_bytes()[10] == b'T' && ts.starts_with("20"), "{ts}");
    }

    #[test]
    fn digests_ignore_key_order_and_nulls() {
        let a = serde_json::json!({"b": 1, "a": [1, {"y": null, "x": "é"}], "n": null});
        let b = serde_json::json!({"a": [1, {"x": "é"}], "b": 1});
        assert_eq!(digest(&a), digest(&b));
        assert_eq!(digest(&serde_json::json!({})), "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a");
    }

    #[test]
    fn the_log_is_private_and_appends_one_line_per_record() {
        let dir = std::env::temp_dir().join(format!("wc-calllog-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("audit.jsonl");
        let log = CallLog::open(Some(path.to_string_lossy().into_owned()));
        assert!(log.enabled());
        log.write(&serde_json::json!({"audit": 1, "id": "a"}));
        log.write(&serde_json::json!({"audit": 1, "id": "b"}));
        let text = std::fs::read_to_string(&path).unwrap();
        assert_eq!(text.lines().count(), 2);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        }
        #[cfg(unix)]
        {
            let link = dir.join("link.jsonl");
            std::os::unix::fs::symlink(&path, &link).unwrap();
            assert!(!CallLog::open(Some(link.to_string_lossy().into_owned())).enabled(), "a symlink is refused");
        }
        let _ = std::fs::remove_dir_all(dir);
    }
}
