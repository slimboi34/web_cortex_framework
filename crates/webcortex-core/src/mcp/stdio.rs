//! MCP over stdio: one JSON-RPC message per line in, one per line out.
//!
//! One reader splits lines (`\n`, with a trailing `\r` accepted); each request
//! runs as its own task, at most [`MAX_IN_FLIGHT`] at once (the reader waits);
//! one writer owns the output and writes each message as one line with no
//! embedded newline. `notifications/cancelled {requestId}` aborts that
//! request's task and nothing is written for it. A line longer than the HTTP
//! body limit is answered `-32700` and skipped. At EOF no more requests are
//! accepted, those in flight get up to `shutdown_timeout`, and the loop ends.
//!
//! Nothing but JSON-RPC may reach the output: the embedder points the
//! process's own stdout at stderr before this runs, and logs go to stderr.

use super::{Conn, RpcError, error_obj};
use futures::FutureExt as _;
use crate::app::App;
use crate::auth::Principal;
use crate::surface::{ProgressSink, Surface, progress_notification};
use serde_json::Value;
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

/// Requests running at once; past it the reader waits.
pub const MAX_IN_FLIGHT: usize = 64;

/// The longest line accepted: the HTTP body limit.
pub const MAX_LINE: usize = 32 * 1024 * 1024;

/// What a stdio session ended with.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct Summary {
    pub requests: usize,
    pub cancelled: usize,
    /// Requests still running when the shutdown timeout ran out.
    pub abandoned: usize,
}

/// Serve MCP on `input` / `output` as `caller` until `input` ends.
pub async fn serve<R, W>(app: Arc<App>, input: R, output: W, caller: Principal) -> std::io::Result<Summary>
where
    R: AsyncRead + Unpin + Send + 'static,
    W: AsyncWrite + Unpin + Send + 'static,
{
    let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel::<Value>();
    let writer = tokio::spawn(async move {
        let mut out = output;
        while let Some(msg) = rx.recv().await {
            // Compact JSON escapes every newline inside a string, so this is
            // exactly one line.
            let mut line = serde_json::to_vec(&msg).unwrap_or_else(|_| b"{}".to_vec());
            line.push(b'\n');
            if out.write_all(&line).await.is_err() || out.flush().await.is_err() {
                // The client went away; keep draining so senders never block.
                while rx.recv().await.is_some() {}
                return;
            }
        }
        let _ = out.flush().await;
    });

    let caller = Arc::new(caller);
    let limit = Arc::new(tokio::sync::Semaphore::new(MAX_IN_FLIGHT));
    let in_flight: Arc<Mutex<HashMap<String, tokio::task::AbortHandle>>> = Arc::default();
    let mut tasks = tokio::task::JoinSet::new();
    let mut summary = Summary::default();
    let mut lines = LineReader::new(input);

    loop {
        let line = match lines.next().await? {
            None => break,
            Some(Line::TooLong) => {
                let e = RpcError::new(-32700, format!("a message may be at most {MAX_LINE} bytes"), "WC204");
                let _ = tx.send(error_obj(Value::Null, &e));
                continue;
            }
            Some(Line::Text(l)) => l,
        };
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        let msg: Value = match serde_json::from_slice(&line) {
            Ok(v) => v,
            Err(e) => {
                let _ = tx.send(error_obj(Value::Null, &RpcError::new(-32700, format!("parse error: {e}"), "WC205")));
                continue;
            }
        };
        if msg.get("method").and_then(|m| m.as_str()) == Some("notifications/cancelled") && msg.get("id").is_none() {
            if let Some(id) = msg.pointer("/params/requestId")
                && let Some(handle) = in_flight.lock().unwrap_or_else(|p| p.into_inner()).remove(&id.to_string())
            {
                handle.abort();
                summary.cancelled += 1;
            }
            continue;
        }
        summary.requests += usize::from(super::request_id_of(&msg).is_some());
        let permit = limit.clone().acquire_owned().await.expect("the semaphore is never closed");
        let (app, caller, tx, in_flight_task) = (app.clone(), caller.clone(), tx.clone(), in_flight.clone());
        let key = super::request_id_of(&msg).map(|id| id.to_string());
        let key_task = key.clone();
        // The task is registered before it can finish, under a lock it also
        // takes to remove itself, so a fast request never leaves an entry behind.
        let mut registry = in_flight.lock().unwrap_or_else(|p| p.into_inner());
        let handle = tasks.spawn(async move {
            let _permit = permit;
            // A panic anywhere in the handling is this request's coded error, never a request
            // left unanswered (review round 4, W-A: a panic dropped the answer).
            let id = msg.get("id").cloned();
            let answer = match std::panic::AssertUnwindSafe(one_message(&app, msg, &caller, &tx)).catch_unwind().await {
                Ok(answer) => answer,
                Err(payload) => {
                    let detail = payload
                        .downcast_ref::<&str>()
                        .map(|s| s.to_string())
                        .or_else(|| payload.downcast_ref::<String>().cloned())
                        .unwrap_or_default();
                    tracing::error!(panic = %detail, "an MCP request panicked over stdio; answered with WC001");
                    id.map(|id| error_obj(id, &RpcError::new(-32603, "internal error", "WC001")))
                }
            };
            let still_wanted = match &key_task {
                Some(k) => in_flight_task.lock().unwrap_or_else(|p| p.into_inner()).remove(k).is_some(),
                None => true,
            };
            if still_wanted && let Some(v) = answer {
                let _ = tx.send(v);
            }
        });
        if let Some(k) = key {
            registry.insert(k, handle);
        }
        drop(registry);
        // Reap what has finished, so the set does not grow with the session.
        while tasks.try_join_next().is_some() {}
    }

    // EOF: let what is running finish, within the shutdown timeout.
    let grace = std::time::Duration::from_secs(app.manifest.server.shutdown_timeout_secs.max(1));
    let drained = tokio::time::timeout(grace, async { while tasks.join_next().await.is_some() {} }).await;
    if drained.is_err() {
        summary.abandoned = tasks.len();
        tasks.abort_all();
    }
    drop(tx);
    let _ = writer.await;
    Ok(summary)
}

async fn one_message(
    app: &App,
    msg: Value,
    caller: &Principal,
    tx: &tokio::sync::mpsc::UnboundedSender<Value>,
) -> Option<Value> {
    let progress_tx = tx.clone();
    let factory = move |token: &Value| -> Option<ProgressSink> {
        let (token, tx) = (token.clone(), progress_tx.clone());
        Some(ProgressSink::new(move |p| {
            let _ = tx.send(progress_notification(&token, &p));
        }))
    };
    let mut conn = Conn::local(caller, Surface::McpStdio);
    conn.rate_key = app.rate_limiter.is_some().then(|| "stdio".to_string());
    conn.prepaid = false;
    conn.progress = Some(&factory);
    if msg.is_array() {
        // A handshake-era batch: answered whole.
        let body = serde_json::to_vec(&msg).unwrap_or_default();
        return Box::pin(super::process(app, &body, &conn)).await.body;
    }
    Box::pin(super::handle_message(app, msg, &conn)).await
}

enum Line {
    Text(Vec<u8>),
    TooLong,
}

/// Splits input into lines without ever holding much more than [`MAX_LINE`]
/// bytes of one.
struct LineReader<R> {
    input: R,
    buf: Vec<u8>,
    /// How much of `buf` is known to hold no newline.
    scanned: usize,
    eof: bool,
}

impl<R: AsyncRead + Unpin> LineReader<R> {
    fn new(input: R) -> Self {
        Self { input, buf: Vec::new(), scanned: 0, eof: false }
    }

    async fn next(&mut self) -> std::io::Result<Option<Line>> {
        let mut skipping = false;
        loop {
            if let Some(at) = self.buf[self.scanned..].iter().position(|b| *b == b'\n') {
                let nl = self.scanned + at;
                let mut line: Vec<u8> = self.buf.drain(..=nl).collect();
                self.scanned = 0;
                line.pop();
                if line.last() == Some(&b'\r') {
                    line.pop();
                }
                if skipping || line.len() > MAX_LINE {
                    return Ok(Some(Line::TooLong));
                }
                return Ok(Some(Line::Text(line)));
            }
            self.scanned = self.buf.len();
            if self.buf.len() > MAX_LINE {
                // Keep nothing of an oversized line; answer once it ends.
                self.buf.clear();
                self.scanned = 0;
                skipping = true;
            }
            if self.eof {
                if self.buf.is_empty() && !skipping {
                    return Ok(None);
                }
                let line = std::mem::take(&mut self.buf);
                self.scanned = 0;
                return Ok(Some(if skipping || line.len() > MAX_LINE { Line::TooLong } else { Line::Text(line) }));
            }
            let mut chunk = vec![0u8; 64 * 1024];
            let n = self.input.read(&mut chunk).await?;
            if n == 0 {
                self.eof = true;
            } else {
                self.buf.extend_from_slice(&chunk[..n]);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    async fn app() -> Arc<App> {
        let m: crate::manifest::Manifest = serde_json::from_value(json!({
            "name": "s",
            "routes": [{"id": 0, "method": "GET", "path": "/a", "op": {"kind": "static", "body": {"ok": true}},
                        "tool": {"expose": true, "name": "a", "read_only": true}}]
        }))
        .unwrap();
        App::build_without_python(m).await.unwrap().into_arc()
    }

    async fn run(input: &str) -> (Vec<Value>, Summary) {
        let (mut client, server_out) = tokio::io::duplex(1 << 20);
        let input = input.as_bytes().to_vec();
        let summary = serve(app().await, std::io::Cursor::new(input), server_out, Principal::anonymous()).await.unwrap();
        let mut out = String::new();
        client.read_to_string(&mut out).await.unwrap();
        let lines = out.lines().map(|l| serde_json::from_str(l).expect("every line is JSON")).collect();
        (lines, summary)
    }

    #[tokio::test]
    async fn a_transcript_gives_one_line_per_request() {
        let modern = r#""_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}"#;
        let input = format!(
            "{{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"server/discover\",\"params\":{{{modern}}}}}\r\n\
             {{\"jsonrpc\":\"2.0\",\"method\":\"notifications/initialized\"}}\n\
             \n\
             {{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/list\",\"params\":{{{modern}}}}}\n\
             {{\"jsonrpc\":\"2.0\",\"id\":\"three\",\"method\":\"tools/call\",\"params\":{{\"name\":\"a\",{modern}}}}}\n\
             not json\n\
             {{\"jsonrpc\":\"2.0\",\"id\":4,\"method\":\"tools/call\",\"params\":{{\"name\":\"a\"}}}}"
        );
        let (lines, summary) = run(&input).await;
        assert_eq!(lines.len(), 5, "{lines:?}");
        let by_id = |id: Value| lines.iter().find(|l| l["id"] == id).unwrap().clone();
        assert_eq!(by_id(json!(1))["result"]["supportedVersions"], json!(["2026-07-28"]));
        assert_eq!(by_id(json!(2))["result"]["tools"][0]["name"], "a");
        assert_eq!(by_id(json!("three"))["result"]["structuredContent"], json!({"ok": true}));
        assert_eq!(by_id(json!(4))["result"]["isError"], false, "the last line needs no newline");
        assert_eq!(by_id(Value::Null)["error"]["code"], -32700);
        assert_eq!(summary.requests, 4);
    }

    #[tokio::test]
    async fn an_oversized_line_is_refused_and_skipped() {
        let huge = format!("{{\"x\":\"{}\"}}\n", "a".repeat(MAX_LINE + 10));
        let input = format!("{huge}{{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"ping\"}}\n");
        let (lines, _) = run(&input).await;
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[0]["error"]["code"], -32700);
        assert_eq!(lines[0]["error"]["data"]["code"], "WC204");
        assert_eq!(lines[1]["id"], 1);
    }
}
