//! The worker pool: `webcortex._core.Pool`, which `_bridge._Pool` names.
//!
//! Its threads are Python `threading.Thread(daemon=True)` objects, so thread
//! names, `threading.settrace` (coverage and debuggers on handler code),
//! contextvars and daemon semantics are what they always were; but the target
//! each thread runs is the Rust loop in [`Pool::work`]. The loop waits for work
//! detached from the interpreter, attaches once, runs the job, and takes the
//! next queued job without detaching (up to [`BATCH_JOBS`] jobs or
//! [`BATCH_WINDOW`]), which is where most of the per-request hand-off cost of
//! the old `queue.SimpleQueue` pool went.
//!
//! The accounting is the 2.9.1 Python pool's, line for line, in [`PoolState`]
//! (plain Rust, unit- and property-tested without an interpreter):
//!
//! * admission: closed → refused; `limit` reached → refused; `admitted += 1`;
//!   claim an idle thread, else start one while fewer than `size` exist; queue;
//! * completion: `admitted -= 1; idle += 1`;
//! * `close` refuses new work; queued work still drains; idle threads end.
//!
//! With `limit <= size` (the behaviour pool) that accounting guarantees every
//! admitted job a thread of its own at once, which is what lets a behaviour
//! wait on another behaviour without wedging the pool.
//!
//! Locking rules (SECURITY.md has the review note):
//! 1. Python is never called, and nothing blocks, while `state` is locked.
//! 2. A worker waits on the condvar only while detached.
//! 3. "Start a thread" is decided under the lock and done after releasing it:
//!    `Thread.start()` releases the GIL, and a second thread could then block
//!    on the mutex while holding the GIL.
//! 4. `closed` is set under the mutex, then every waiter is notified.
//! 5. A worker that wakes while the interpreter is finalizing parks forever
//!    instead of re-attaching (3.12/3.13 would `pthread_exit` through Rust).
//! 6. A worker takes one job at a time, and only when it is free.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyDict, PyInt, PyList};

/// At most this many jobs run back to back on one attach.
pub(crate) const BATCH_JOBS: usize = 64;
/// …and only while the batch is younger than this.
pub(crate) const BATCH_WINDOW: Duration = Duration::from_micros(500);

/// What a free worker should do next.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Next<J> {
    Run(J),
    Exit,
    Wait,
}

/// The outcome of offering a job to the pool.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Admission<J> {
    /// Closed, or at its limit; the job is handed back.
    Refused(J),
    /// Queued. `start` is the index of a thread the caller must now start
    /// (after releasing the lock).
    Queued { start: Option<usize> },
}

/// The pool's bookkeeping, exactly as the 2.9.1 Python `_Pool` kept it.
#[derive(Debug)]
pub(crate) struct PoolState<J> {
    queue: VecDeque<J>,
    /// Threads that finished a job and have not been claimed by a new one.
    idle: usize,
    /// Threads started (or being started); never more than `size`.
    started: usize,
    /// Jobs accepted and not yet finished, queued or running.
    admitted: usize,
    closed: bool,
    size: usize,
    limit: Option<i64>,
}

impl<J> PoolState<J> {
    pub(crate) fn new(size: usize, limit: Option<i64>) -> Self {
        Self { queue: VecDeque::new(), idle: 0, started: 0, admitted: 0, closed: false, size: size.max(1), limit }
    }

    pub(crate) fn size(&self) -> usize {
        self.size
    }

    pub(crate) fn admitted(&self) -> usize {
        self.admitted
    }

    pub(crate) fn admit(&mut self, job: J) -> Admission<J> {
        if self.closed {
            return Admission::Refused(job);
        }
        if let Some(limit) = self.limit
            && (self.admitted as i64) >= limit
        {
            return Admission::Refused(job);
        }
        self.admitted += 1;
        // Claim an idle thread for this job, or start one, up to size; past
        // size (unlimited pools only) the job waits its turn.
        let mut start = None;
        if self.idle > 0 {
            self.idle -= 1;
        } else if self.started < self.size {
            start = Some(self.started);
            self.started += 1;
        }
        self.queue.push_back(job);
        Admission::Queued { start }
    }

    /// What a free worker does next: the oldest queued job, or exit once the
    /// pool is closed and drained.
    pub(crate) fn next(&mut self) -> Next<J> {
        match self.queue.pop_front() {
            Some(job) => Next::Run(job),
            None if self.closed => Next::Exit,
            None => Next::Wait,
        }
    }

    /// A worker finished a job.
    pub(crate) fn finish(&mut self) {
        self.admitted -= 1;
        self.idle += 1;
    }

    /// The next queued job for a worker that just finished one and may run
    /// another without waiting (batching). Never `Exit`: that is decided on
    /// the ordinary path.
    pub(crate) fn take_queued(&mut self) -> Option<J> {
        self.queue.pop_front()
    }

    /// Refuse new work from now on. False when already closed.
    pub(crate) fn close(&mut self) -> bool {
        !std::mem::replace(&mut self.closed, true)
    }
}

/// One unit of work for a pool thread. Run attached, on the thread, with any
/// exception it raises printed (as the Python pool printed it) rather than
/// ending the thread.
pub(crate) enum Job {
    /// A Python callable, called with no arguments (`try_submit(task)`).
    Call(Py<PyAny>),
    /// A handler call (`dispatch.rs`): queued by the runtime without
    /// attaching, or by `Dispatcher.submit` from Python.
    Http(Box<crate::dispatch::HttpJob>),
    /// An async handler call, handed to its event loop from a pool thread.
    Feed(Box<crate::dispatch::HttpJob>),
    /// A behaviour run, admitted by the runtime without attaching.
    Behaviour(Box<crate::dispatch::BehaviourJob>),
}

impl Job {
    fn run(self, py: Python<'_>) {
        let outcome = match self {
            Job::Call(task) => task.bind(py).call0().map(drop),
            Job::Http(job) => crate::dispatch::run_sync(py, *job),
            Job::Feed(job) => crate::dispatch::run_feed(py, *job),
            Job::Behaviour(job) => crate::dispatch::run_behaviour(py, *job),
        };
        if let Err(err) = outcome {
            print_exception(py, &err);
        }
    }
}

/// `traceback.print_exception`.
static PRINT_EXCEPTION: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
/// `threading.Thread`.
static THREAD: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// `traceback.print_exception(err)`: what the Python pool's
/// `traceback.print_exc()` printed. Never `PyErr::print`, which would exit the
/// process for a `SystemExit`.
pub(crate) fn print_exception(py: Python<'_>, err: &PyErr) {
    let printed = PRINT_EXCEPTION
        .import(py, "traceback", "print_exception")
        .and_then(|print| print.call1((err.value(py),)).map(drop));
    // Nowhere to report a failure to print (a closed stderr); the thread
    // carries on either way.
    drop(printed);
}

/// The state shared by a pool's handle and its threads.
pub(crate) struct Shared {
    state: Mutex<PoolState<Job>>,
    ready: Condvar,
    name: String,
    /// `Pool._threads`: the `threading.Thread` objects, in start order.
    threads: Py<PyList>,
}

impl Shared {
    fn lock(&self) -> MutexGuard<'_, PoolState<Job>> {
        // A panic while the lock is held cannot leave the counters half
        // updated (every update is a single statement), so poison is ignored.
        self.state.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// Offer a job. Call attached or detached; never calls Python.
    pub(crate) fn admit(&self, job: Job) -> Admission<Job> {
        let admission = self.lock().admit(job);
        if matches!(admission, Admission::Queued { .. }) {
            self.ready.notify_one();
        }
        admission
    }

    /// Block (detached) until there is a job to run or the pool is closed and
    /// drained.
    fn wait_for_job(&self) -> Option<Job> {
        let mut state = self.lock();
        let next = loop {
            match state.next() {
                Next::Run(job) => break Some(job),
                Next::Exit => break None,
                Next::Wait => state = self.ready.wait(state).unwrap_or_else(|p| p.into_inner()),
            }
        };
        drop(state);
        if crate::thread_state::finalizing() {
            // Re-attaching now would end this thread inside Rust frames (or
            // hang it there on 3.14); park it instead. It is a daemon.
            loop {
                std::thread::park();
            }
        }
        next
    }

    fn finish(&self, take_another: bool) -> Option<Job> {
        let mut state = self.lock();
        state.finish();
        if take_another { state.take_queued() } else { None }
    }

    fn close(&self) {
        let closed = self.lock().close();
        if closed {
            self.ready.notify_all();
        }
    }

    /// Start the thread `index` that an admission asked for. Attached.
    pub(crate) fn start_thread(&self, py: Python<'_>, target: Bound<'_, PyAny>, index: usize) -> PyResult<()> {
        let thread_type = THREAD.import(py, "threading", "Thread")?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("target", target)?;
        kwargs.set_item("daemon", true)?;
        kwargs.set_item("name", format!("{}-{index}", self.name))?;
        let thread = thread_type.call((), Some(&kwargs))?;
        self.threads.bind(py).append(&thread)?;
        thread.call_method0("start")?;
        Ok(())
    }
}

/// A thread pool whose threads are daemons, started as work arrives.
///
/// `Pool(size, name, *, limit=None)`: at most `max(1, int(size))` threads;
/// `limit` caps how many jobs may be admitted at once (queued or running),
/// and `try_submit` refuses past it instead of queueing. See the module
/// documentation for the accounting.
#[pyclass(frozen, module = "webcortex._core", name = "Pool")]
pub(crate) struct Pool {
    pub(crate) shared: Arc<Shared>,
}

/// How often a runtime (tokio) thread attached to the interpreter, by reason.
/// The design rule is that it attaches only to start a pool thread (at most
/// `size` times per pool); the rest are cold paths (a refusal at shutdown, an
/// unknown handler) that steady-state traffic never takes.
pub(crate) static RUNTIME_ATTACH_THREAD_START: AtomicU64 = AtomicU64::new(0);
pub(crate) static RUNTIME_ATTACH_COLD: AtomicU64 = AtomicU64::new(0);

impl Pool {
    /// Admit `job` from a runtime thread, without attaching unless a thread
    /// must be started. The job is handed back when the pool refuses it.
    pub(crate) fn submit_detached(pool: &Py<Pool>, job: Job) -> Result<(), Job> {
        let shared = &pool.get().shared;
        match shared.admit(job) {
            Admission::Refused(job) => Err(job),
            Admission::Queued { start: None } => Ok(()),
            Admission::Queued { start: Some(index) } => {
                RUNTIME_ATTACH_THREAD_START.fetch_add(1, Ordering::Relaxed);
                Python::attach(|py| {
                    let started = pool
                        .bind(py)
                        .getattr(pyo3::intern!(py, "_work"))
                        .and_then(|target| shared.start_thread(py, target, index));
                    if let Err(err) = started {
                        // The job stays queued for the threads that exist.
                        print_exception(py, &err);
                    }
                });
                Ok(())
            }
        }
    }

    /// Admit `job`, starting a thread if the admission asks for one. False
    /// when refused. Attached; `slf` supplies the thread target.
    pub(crate) fn submit_job(slf: &Bound<'_, Self>, job: Job) -> PyResult<bool> {
        let shared = &slf.get().shared;
        match shared.admit(job) {
            Admission::Refused(_job) => Ok(false),
            Admission::Queued { start } => {
                if let Some(index) = start {
                    shared.start_thread(slf.py(), slf.getattr(pyo3::intern!(slf.py(), "_work"))?, index)?;
                }
                Ok(true)
            }
        }
    }
}

#[pymethods]
impl Pool {
    #[new]
    #[pyo3(signature = (size, name, *, limit = None))]
    fn new(py: Python<'_>, size: &Bound<'_, PyAny>, name: &Bound<'_, PyAny>, limit: Option<i64>) -> PyResult<Self> {
        // `max(1, int(size))`, as the Python pool computed it.
        let size: i64 = py.get_type::<PyInt>().call1((size,))?.extract().unwrap_or(i64::MAX);
        let size = usize::try_from(size.max(1)).unwrap_or(usize::MAX);
        Ok(Self {
            shared: Arc::new(Shared {
                state: Mutex::new(PoolState::new(size, limit)),
                ready: Condvar::new(),
                name: name.str()?.to_string(),
                threads: PyList::empty(py).unbind(),
            }),
        })
    }

    /// The most threads this pool runs.
    #[getter]
    fn size(&self) -> usize {
        self.shared.lock().size()
    }

    /// Tasks accepted and not yet finished.
    #[getter]
    fn admitted(&self) -> usize {
        self.shared.lock().admitted()
    }

    /// The pool's `threading.Thread` objects, in start order.
    #[getter]
    fn _threads(&self, py: Python<'_>) -> Py<PyList> {
        self.shared.threads.clone_ref(py)
    }

    /// Queue `task` (called with no arguments on a pool thread); False when
    /// the pool is closed or at its limit.
    fn try_submit(slf: &Bound<'_, Self>, task: Py<PyAny>) -> PyResult<bool> {
        Self::submit_job(slf, Job::Call(task))
    }

    /// Refuse new work and let idle threads end. Never waits: a thread still
    /// running a task is a daemon and does not hold the process.
    fn shutdown(&self) {
        self.shared.close();
    }

    /// The thread target: wait for work detached, run it attached, repeat
    /// until the pool is closed and drained.
    fn _work(&self, py: Python<'_>) {
        let shared = &*self.shared;
        loop {
            let Some(mut job) = py.detach(|| shared.wait_for_job()) else {
                return;
            };
            let began = Instant::now();
            let mut ran = 0;
            loop {
                job.run(py);
                ran += 1;
                let batch = ran < BATCH_JOBS && began.elapsed() < BATCH_WINDOW;
                match shared.finish(batch) {
                    Some(next) => job = next,
                    None => break,
                }
            }
        }
    }

    fn __repr__(&self) -> String {
        let state = self.shared.lock();
        format!(
            "<webcortex._core.Pool {:?} size={} admitted={} started={}>",
            self.shared.name, state.size, state.admitted, state.started
        )
    }
}

#[cfg(test)]
mod tests {
    //! The intent of the 2.9.1 mutation killers for `_Pool`, on the state
    //! machine itself (the Python mutants no longer exist).
    use super::*;
    use proptest::prelude::*;

    fn queued(a: Admission<u32>) -> Option<usize> {
        match a {
            Admission::Queued { start } => start,
            Admission::Refused(_) => panic!("refused"),
        }
    }

    #[test]
    fn size_is_at_least_one() {
        assert_eq!(PoolState::<u32>::new(0, None).size(), 1);
        assert_eq!(PoolState::<u32>::new(3, None).size(), 3);
    }

    #[test]
    fn admitted_counts_queued_and_running_jobs() {
        let mut p = PoolState::new(1, None);
        assert_eq!(queued(p.admit(1)), Some(0));
        assert_eq!(p.admitted(), 1);
        assert_eq!(p.next(), Next::Run(1));
        assert_eq!(p.admitted(), 1);
        p.finish();
        assert_eq!(p.admitted(), 0);
    }

    #[test]
    fn an_idle_thread_is_reused_rather_than_a_new_one_started() {
        let mut p = PoolState::new(4, None);
        for job in 0..3 {
            let start = queued(p.admit(job));
            assert_eq!(start, if job == 0 { Some(0) } else { None }, "job {job}");
            assert_eq!(p.next(), Next::Run(job));
            p.finish();
        }
        assert_eq!(p.started, 1);
    }

    #[test]
    fn a_pool_never_starts_more_threads_than_its_size() {
        let mut p = PoolState::new(1, None);
        assert_eq!(queued(p.admit(1)), Some(0));
        assert_eq!(queued(p.admit(2)), None);
        assert_eq!(queued(p.admit(3)), None);
        assert_eq!(p.started, 1);
        assert_eq!(p.admitted(), 3);
    }

    #[test]
    fn every_admitted_job_has_a_thread_at_once_on_a_warm_pool() {
        let mut p = PoolState::new(3, Some(3));
        assert_eq!(queued(p.admit(0)), Some(0));
        assert_eq!(p.next(), Next::Run(0));
        p.finish();
        // One warm idle thread: the first claims it, the next two start threads.
        assert_eq!(queued(p.admit(1)), None);
        assert_eq!(queued(p.admit(2)), Some(1));
        assert_eq!(queued(p.admit(3)), Some(2));
        assert!(matches!(p.admit(4), Admission::Refused(4)));
    }

    #[test]
    fn a_limited_pool_refuses_past_its_limit_and_admits_again_after() {
        let mut p = PoolState::new(2, Some(2));
        queued(p.admit(1));
        queued(p.admit(2));
        assert!(matches!(p.admit(3), Admission::Refused(3)));
        assert_eq!(p.next(), Next::Run(1));
        p.finish();
        assert_eq!(queued(p.admit(4)), None);
    }

    #[test]
    fn admitted_never_goes_negative_so_the_limit_holds() {
        let mut p = PoolState::new(2, Some(2));
        for job in 0..4 {
            queued(p.admit(job));
            assert_eq!(p.next(), Next::Run(job));
            p.finish();
            assert_eq!(p.admitted(), 0);
        }
        queued(p.admit(10));
        queued(p.admit(11));
        assert!(matches!(p.admit(12), Admission::Refused(12)));
        assert!(p.started <= 2);
    }

    #[test]
    fn a_closed_pool_refuses_work_drains_its_queue_then_ends_its_threads() {
        let mut p = PoolState::new(1, None);
        queued(p.admit(1));
        queued(p.admit(2));
        assert!(p.close());
        assert!(!p.close(), "a second close is a no-op");
        assert!(matches!(p.admit(3), Admission::Refused(3)));
        assert_eq!(p.next(), Next::Run(1));
        p.finish();
        assert_eq!(p.next(), Next::Run(2));
        p.finish();
        assert_eq!(p.next(), Next::Exit);
        assert_eq!(p.admitted(), 0);
    }

    #[test]
    fn a_batching_worker_takes_only_what_is_queued_and_never_exits_early() {
        let mut p = PoolState::new(2, None);
        queued(p.admit(1));
        assert_eq!(p.next(), Next::Run(1));
        p.close();
        p.finish();
        assert_eq!(p.take_queued(), None);
        assert_eq!(p.next(), Next::Exit);
    }

    #[derive(Debug, Clone)]
    enum Op {
        Admit,
        /// A waiting thread (by index, modulo) asks for work.
        Take(usize),
        /// A busy thread (by index, modulo) finishes; `bool`: batch another.
        Finish(usize, bool),
        Close,
    }

    fn op() -> impl Strategy<Value = Op> {
        prop_oneof![
            4 => Just(Op::Admit),
            3 => (0usize..16).prop_map(Op::Take),
            3 => (0usize..16, any::<bool>()).prop_map(|(i, b)| Op::Finish(i, b)),
            1 => Just(Op::Close),
        ]
    }

    proptest! {
        #![proptest_config(ProptestConfig {
            cases: 2_000,
            failure_persistence: None,
            ..ProptestConfig::default()
        })]

        /// Against a model of the threads themselves: the counters match what
        /// the threads are doing, and with `limit <= size` every queued job
        /// has a free thread to run it.
        #[test]
        fn accounting_matches_the_threads(size in 1usize..6, limit_kind in 0u8..3, ops in proptest::collection::vec(op(), 1..120)) {
            let limit = match limit_kind { 0 => None, 1 => Some(size as i64), _ => Some((size as i64 - 1).max(1)) };
            let mut p = PoolState::new(size, limit);
            // Per started thread: Some(job) while busy, None while free.
            let mut threads: Vec<Option<u32>> = Vec::new();
            let mut exited: Vec<bool> = Vec::new();
            let (mut next_job, mut accepted, mut finished) = (0u32, 0usize, 0usize);
            for op in ops {
                match op {
                    Op::Admit => {
                        let before = p.admitted();
                        match p.admit(next_job) {
                            Admission::Refused(j) => {
                                prop_assert_eq!(j, next_job);
                                prop_assert!(p.closed || limit.is_some_and(|l| before as i64 >= l));
                            }
                            Admission::Queued { start } => {
                                prop_assert_eq!(p.admitted(), before + 1);
                                accepted += 1;
                                if let Some(i) = start {
                                    prop_assert_eq!(i, threads.len());
                                    threads.push(None);
                                    exited.push(false);
                                }
                            }
                        }
                        next_job += 1;
                    }
                    Op::Take(i) => {
                        let free: Vec<usize> = (0..threads.len()).filter(|&t| threads[t].is_none() && !exited[t]).collect();
                        if free.is_empty() { continue; }
                        let t = free[i % free.len()];
                        match p.next() {
                            Next::Run(job) => threads[t] = Some(job),
                            Next::Exit => exited[t] = true,
                            Next::Wait => {}
                        }
                    }
                    Op::Finish(i, batch) => {
                        let busy: Vec<usize> = (0..threads.len()).filter(|&t| threads[t].is_some()).collect();
                        if busy.is_empty() { continue; }
                        let t = busy[i % busy.len()];
                        p.finish();
                        finished += 1;
                        threads[t] = if batch { p.take_queued() } else { None };
                    }
                    Op::Close => { p.close(); }
                }
                let busy = threads.iter().filter(|t| t.is_some()).count();
                let free = threads.len() - busy - exited.iter().filter(|e| **e).count();
                prop_assert!(p.started <= p.size);
                prop_assert_eq!(p.started, threads.len());
                prop_assert_eq!(p.admitted(), p.queue.len() + busy, "admitted = queued + running");
                prop_assert_eq!(p.admitted(), accepted - finished);
                if limit.is_some_and(|l| l <= size as i64) {
                    // Exact for capped pools: every queued job claimed a free thread.
                    prop_assert_eq!(p.idle + p.queue.len(), threads.len() - busy);
                    prop_assert!(p.queue.len() <= free);
                } else {
                    prop_assert!(p.idle + p.queue.len() >= threads.len() - busy);
                }
            }
        }
    }
}
