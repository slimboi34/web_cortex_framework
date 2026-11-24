//! Log output that never holds up a request (2.11, tool servers).
//!
//! Through 2.11's first cut every log line was written to stdout or stderr on
//! the thread that produced it. A server whose output is a pipe nobody reads
//! (a harness that launched it and never drains it) blocks on the write once
//! the pipe's buffer is full, and since a refused request writes a line, a few
//! hundred unauthenticated requests stopped the server answering anyone (found
//! by the raw-socket fuzz of `mcp serve --http`).
//!
//! Two things change that:
//!
//! * **A writer thread.** Lines go into a bounded channel ([`CAPACITY`]) that
//!   one thread drains to the real descriptor. A line that finds the channel
//!   full is dropped and counted, never waited for; the writer reports the
//!   count (`dropped N log lines`) once it can write again. The thread that
//!   produced the line only ever pays for a `try_send`.
//! * **Refusal budgets.** Lines a client can cause without a credential (a
//!   refused Host, a cross-origin browser request, a failed credential, a rate
//!   limit, any error answered to an unauthenticated caller, a failed accept)
//!   go through [`refusal`]: a token bucket per kind, a burst of [`BURST`] and
//!   then [`PER_SECOND`] line per second. What a bucket refuses is counted, and
//!   reported both on the next line of that kind (`suppressed=N`) and by the
//!   writer every [`SUMMARY_EVERY`] (`suppressed N similar log lines`).

use std::collections::HashMap;
use std::io::Write;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{RecvTimeoutError, SyncSender, TrySendError, sync_channel};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

/// Lines held for the writer before new ones are dropped.
pub const CAPACITY: usize = 2048;
/// Refusal lines of one kind written at once before the budget applies.
pub const BURST: f64 = 20.0;
/// Refusal lines of one kind written per second after the burst.
pub const PER_SECOND: f64 = 1.0;
/// How often the writer reports what the refusal budgets suppressed.
pub const SUMMARY_EVERY: Duration = Duration::from_secs(5);
/// Distinct refusal kinds tracked; past it, new kinds share one bucket.
const MAX_KINDS: usize = 256;

/// Where a pipe's writer thread writes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Target {
    Stdout,
    Stderr,
}

struct Pipe {
    tx: SyncSender<Vec<u8>>,
    dropped: AtomicU64,
    pending: AtomicUsize,
}

static STDOUT: OnceLock<Arc<Pipe>> = OnceLock::new();
static STDERR: OnceLock<Arc<Pipe>> = OnceLock::new();

fn pipe(target: Target) -> &'static Arc<Pipe> {
    let cell = match target {
        Target::Stdout => &STDOUT,
        Target::Stderr => &STDERR,
    };
    cell.get_or_init(|| start(target))
}

fn start(target: Target) -> Arc<Pipe> {
    let (tx, rx) = sync_channel::<Vec<u8>>(CAPACITY);
    let pipe = Arc::new(Pipe { tx, dropped: AtomicU64::new(0), pending: AtomicUsize::new(0) });
    let me = pipe.clone();
    let spawned = std::thread::Builder::new().name("webcortex-log".into()).spawn(move || {
        let mut last_summary = Instant::now();
        loop {
            match rx.recv_timeout(SUMMARY_EVERY) {
                Ok(line) => {
                    emit(target, &line);
                    me.pending.fetch_sub(1, Ordering::AcqRel);
                }
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => break,
            }
            let dropped = me.dropped.swap(0, Ordering::AcqRel);
            if dropped > 0 {
                let note = format!(
                    "{}  WARN dropped {dropped} log lines: the log output is not being read fast enough\n",
                    crate::audit::rfc3339_now()
                );
                emit(target, note.as_bytes());
            }
            if last_summary.elapsed() >= SUMMARY_EVERY {
                let secs = last_summary.elapsed().as_secs().max(1);
                last_summary = Instant::now();
                for line in LIMITER.summary(secs) {
                    emit(target, format!("{}  WARN {line}\n", crate::audit::rfc3339_now()).as_bytes());
                }
            }
        }
    });
    if spawned.is_err() {
        // No thread: lines are dropped and counted rather than written inline,
        // which is the one thing this module exists to prevent.
        pipe.dropped.fetch_add(1, Ordering::Relaxed);
    }
    pipe
}

fn emit(target: Target, bytes: &[u8]) {
    // The only blocking write, on the writer thread. A failed write (a closed
    // pipe) loses the line: there is nowhere else to say so.
    let _ = match target {
        Target::Stdout => {
            let mut out = std::io::stdout().lock();
            out.write_all(bytes).and_then(|_| out.flush())
        }
        Target::Stderr => {
            let mut err = std::io::stderr().lock();
            err.write_all(bytes).and_then(|_| err.flush())
        }
    };
}

/// A `tracing_subscriber` writer for `target`: each event's formatted line is
/// handed to the writer thread, or dropped and counted when it is behind.
#[derive(Clone, Copy, Debug)]
pub struct MakeLogWriter(pub Target);

impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for MakeLogWriter {
    type Writer = LineSender;

    fn make_writer(&'a self) -> Self::Writer {
        LineSender(pipe(self.0).clone())
    }
}

/// One line (or one record) at a time into a pipe; never blocks.
pub struct LineSender(Arc<Pipe>);

impl LineSender {
    /// A sender to stderr: the audit log's `"-"` target uses it.
    pub fn stderr() -> Self {
        Self(pipe(Target::Stderr).clone())
    }
}

impl Write for LineSender {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        if buf.is_empty() {
            return Ok(0);
        }
        self.0.pending.fetch_add(1, Ordering::AcqRel);
        match self.0.tx.try_send(buf.to_vec()) {
            Ok(()) => {}
            Err(TrySendError::Full(_)) | Err(TrySendError::Disconnected(_)) => {
                self.0.pending.fetch_sub(1, Ordering::AcqRel);
                self.0.dropped.fetch_add(1, Ordering::Relaxed);
            }
        }
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

/// Wait, at most `timeout`, for the lines already handed over to be written:
/// at the end of `serve` and of the stdio transport, and from Python at exit.
pub fn flush(timeout: Duration) {
    let deadline = Instant::now() + timeout;
    for cell in [&STDOUT, &STDERR] {
        let Some(pipe) = cell.get() else { continue };
        while pipe.pending.load(Ordering::Acquire) > 0 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(2));
        }
    }
}

/// How many lines were dropped since the writer last reported (tests).
pub fn dropped(target: Target) -> u64 {
    pipe(target).dropped.load(Ordering::Relaxed)
}

// ---------------------------------------------------------------------- refusal budgets --

struct Bucket {
    tokens: f64,
    last: Instant,
    suppressed: u64,
}

/// Token buckets keyed by refusal kind.
pub struct Limiter {
    buckets: Mutex<HashMap<String, Bucket>>,
    burst: f64,
    per_second: f64,
}

impl Limiter {
    pub fn new(burst: f64, per_second: f64) -> Self {
        Self { buckets: Mutex::new(HashMap::new()), burst, per_second }
    }

    /// `Some(n)`: write the line, noting `n` lines of this kind suppressed since
    /// the last one written; `None`: suppress it (counted).
    pub fn allow_at(&self, kind: &str, now: Instant) -> Option<u64> {
        let mut map = self.buckets.lock().unwrap_or_else(|p| p.into_inner());
        let key = if map.contains_key(kind) || map.len() < MAX_KINDS { kind } else { "other" };
        let burst = self.burst;
        let bucket = map
            .entry(key.to_string())
            .or_insert(Bucket { tokens: burst, last: now, suppressed: 0 });
        let elapsed = now.saturating_duration_since(bucket.last).as_secs_f64();
        bucket.tokens = (bucket.tokens + elapsed * self.per_second).min(self.burst);
        bucket.last = now;
        if bucket.tokens >= 1.0 {
            bucket.tokens -= 1.0;
            Some(std::mem::take(&mut bucket.suppressed))
        } else {
            bucket.suppressed += 1;
            None
        }
    }

    /// The periodic report of what was suppressed, one line per kind, and the
    /// counts reset (so a later line of that kind does not report them again).
    pub fn summary(&self, secs: u64) -> Vec<String> {
        let mut map = self.buckets.lock().unwrap_or_else(|p| p.into_inner());
        let mut out: Vec<String> = map
            .iter_mut()
            .filter(|(_, b)| b.suppressed > 0)
            .map(|(kind, b)| {
                let n = std::mem::take(&mut b.suppressed);
                format!("suppressed {n} similar log lines ({kind}) in the last {secs} s")
            })
            .collect();
        out.sort();
        out
    }
}

static LIMITER: std::sync::LazyLock<Limiter> = std::sync::LazyLock::new(|| Limiter::new(BURST, PER_SECOND));

/// The process-wide refusal budget: see [`Limiter::allow_at`].
pub fn refusal(kind: &str) -> Option<u64> {
    LIMITER.allow_at(kind, Instant::now())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_burst_then_one_per_second_per_kind() {
        let l = Limiter::new(20.0, 1.0);
        let t0 = Instant::now();
        for _ in 0..20 {
            assert_eq!(l.allow_at("host", t0), Some(0));
        }
        for _ in 0..500 {
            assert_eq!(l.allow_at("host", t0), None);
        }
        // Another kind has its own budget.
        assert_eq!(l.allow_at("auth", t0), Some(0));
        // A second later one more line, carrying what was suppressed.
        assert_eq!(l.allow_at("host", t0 + Duration::from_secs(1)), Some(500));
        assert_eq!(l.allow_at("host", t0 + Duration::from_secs(1)), None);
        // The budget refills to the burst, not beyond.
        let later = t0 + Duration::from_secs(3600);
        assert_eq!((0..25).filter(|_| l.allow_at("host", later).is_some()).count(), 20);
    }

    #[test]
    fn the_summary_reports_each_kind_once() {
        let l = Limiter::new(1.0, 1.0);
        let t0 = Instant::now();
        assert_eq!(l.allow_at("host", t0), Some(0));
        for _ in 0..7 {
            assert_eq!(l.allow_at("host", t0), None);
        }
        assert_eq!(l.allow_at("WC603", t0), Some(0));
        assert_eq!(l.allow_at("WC603", t0), None);
        assert_eq!(
            l.summary(5),
            vec![
                "suppressed 1 similar log lines (WC603) in the last 5 s".to_string(),
                "suppressed 7 similar log lines (host) in the last 5 s".to_string(),
            ]
        );
        assert!(l.summary(5).is_empty(), "reported once");
        assert_eq!(l.allow_at("host", t0 + Duration::from_secs(2)), Some(0), "already reported");
    }

    #[test]
    fn kinds_are_bounded() {
        let l = Limiter::new(1.0, 0.0);
        let t0 = Instant::now();
        for i in 0..MAX_KINDS {
            assert!(l.allow_at(&format!("k{i}"), t0).is_some());
        }
        assert!(l.allow_at("one-more", t0).is_some(), "the shared bucket's first line");
        assert!(l.allow_at("and-another", t0).is_none(), "shares the full bucket");
        assert_eq!(l.buckets.lock().unwrap().len(), MAX_KINDS + 1);
    }

    #[test]
    fn a_full_channel_drops_and_counts_and_never_blocks() {
        // A pipe whose writer never drains: the channel fills, then every line
        // is dropped and counted, each send returning at once.
        let (tx, _rx) = sync_channel::<Vec<u8>>(4);
        let pipe = Arc::new(Pipe { tx, dropped: AtomicU64::new(0), pending: AtomicUsize::new(0) });
        let mut w = LineSender(pipe.clone());
        let started = Instant::now();
        for _ in 0..10_000 {
            assert_eq!(w.write(b"a refused request\n").unwrap(), 18);
        }
        assert!(started.elapsed() < Duration::from_secs(2));
        assert_eq!(pipe.dropped.load(Ordering::Relaxed), 10_000 - 4);
        assert_eq!(pipe.pending.load(Ordering::Relaxed), 4);
    }
}
