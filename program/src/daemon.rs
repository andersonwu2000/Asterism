//! The resident program (`asterism daemon`): one per state folder, started by `join` or by any `mcp` that
//! finds it missing, and left running.
//!
//! For every joined project it holds this computer's connection to the server: it reports the local
//! sessions it can wake right now (`POST /api/computer/sessions`, the complete list, again whenever it
//! changes, with each session's last activity and the products' quotas: report.rs), keeps a poll open
//! (`GET /api/computer/poll`), puts each delivery in front of its session and acknowledges
//! (`POST /api/computer/ack`) only what was put there; the version of the program the server offers, when the
//! poll's answer names one, goes to the update (update.rs). The same poll hands it the writes of the repository's
//! files of the person who chose this computer for them (git.rs): each is done on a thread of its own, one at a
//! time, and answered with `POST /api/computer/write`; a write is never acknowledged (the server hands it out once).
//! Each project has two threads: the reporter (sends the list when it or what it says changed) and the
//! poller (polls, delivers, acknowledges), so that a new session is reported while a poll is held.
//!
//! What it can wake: a Claude Code session while that session's `mcp` holds a connection to us (the
//! message channel and its token come from that connection, because only the session's environment has
//! them); a Codex thread from `threads.json` (written by `join` and `mcp` with the way to start `codex`
//! that the thread's own session found), until its agent leaves or a `codex queue` for it fails.
//!
//! A Codex thread whose session Codex ended cannot take a message: `codex queue` still succeeds, and the message
//! waits in Codex's own queue until the thread is opened again (2d). Codex's hooks tell us (hook.rs, request
//! `hook`): `SessionEnd` makes the thread away (`ended`): it is no longer in the reported list, so the agent is
//! offline and what is sent to it waits on the hub, and nothing is pushed to it; `UserPromptSubmit`, `Stop` (a turn
//! starts or ends) or a tool call of the thread through its `mcp` make it alive again, and it is reported. For a
//! thread from which a hook was heard at least once, a push must be followed by a turn within ASTERISM_CODEX_SEEN_S
//! (default 90 s), counted from the push or from the end of the turn running at the push; otherwise the thread is
//! away (`unseen`): Codex ended its session without saying so. A thread never heard from is pushed to as before and
//! never held away. What was heard (`heard`, `away`) is kept in `threads.json` across restarts.
//!
//! Nothing may stop it: the server away (retry with a growing pause), a revoked credential (that project
//! stops, the others go on), a vanished channel (that delivery is not acknowledged; the server's rules
//! follow), a bug in one thread (the thread is started again).

use crate::http::{self, Fail};
use crate::local;
use crate::model::Product;
use crate::push;
use crate::report;
use crate::state::{self, Project};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};
use std::fs::{self, OpenOptions};
use std::io::{BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::panic::{self, AssertUnwindSafe};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, OnceLock};
use std::time::{Duration, Instant};

const POLL_S: u64 = 25; // one held poll; short enough for any proxy in between
// How often the sessions' activity and the quotas are looked at again; a report goes out only when they changed.
const LOOK_EVERY: Duration = Duration::from_secs(20);
const RELOAD_EVERY: Duration = Duration::from_secs(30);
const LOG_MAX: u64 = 1024 * 1024;
// How long a turn may take to follow a push to a Codex thread whose hooks are heard (ASTERISM_CODEX_SEEN_S).
const SEEN_DEFAULT: Duration = Duration::from_secs(90);

static LOG_PATH: OnceLock<PathBuf> = OnceLock::new();

/// A line in `daemon.log`. Never a secret, never a message text.
fn log(line: &str) {
    if let Some(path) = LOG_PATH.get() {
        append_log(path, line);
    }
}

/// A line in the `daemon.log` of `home`, from a program that is not the resident program (`join`, `mcp`).
pub fn log_in(home: &Path, line: &str) {
    append_log(&home.join("daemon.log"), line);
}

fn append_log(path: &Path, line: &str) {
    if fs::metadata(path).is_ok_and(|m| m.len() > LOG_MAX) {
        let _ = fs::rename(path, path.with_extension("log.1"));
    }
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(path) {
        let _ = writeln!(f, "{} [{}] {line}", crate::sys::utc_iso(), std::process::id());
    }
}

pub fn log_panic(line: &str) {
    log(line);
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    // A thread that panicked while holding the lock is restarted; the data it guards stays usable.
    m.lock().unwrap_or_else(|e| e.into_inner())
}

struct Claude {
    socket: String,
    token: Option<String>,
    conn: u64,
}

/// A Codex thread of `threads.json`, with what its hooks said (2d).
struct Codex {
    t: state::Thread,
    /// Between a `UserPromptSubmit` and its `Stop`.
    in_turn: bool,
    /// A push that a turn must follow.
    watch: Option<Watch>,
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Watch {
    /// Pushed while a turn ran: counted from that turn's end.
    AfterTurn,
    /// A turn must be heard of by then.
    Until(Instant),
}

impl Codex {
    /// What `status` says of it.
    fn state(&self) -> &'static str {
        match self.t.away.as_deref() {
            Some(state::AWAY_ENDED) => "ended",
            Some(_) => "unseen",
            None if self.t.heard => "alive",
            None => "unheard",
        }
    }
}

#[derive(Default)]
struct Wakeable {
    gen: u64, // raised on every change of what can be woken
    claude: HashMap<String, Claude>,
    codex: BTreeMap<String, Codex>,
    agents: HashMap<String, String>, // session -> agent, for `status` only
    next_conn: u64,
}

struct Proj {
    p: Project,
    stop: AtomicBool,
    force_report: AtomicBool,
    reported: AtomicU64, // the generation last reported; u64::MAX before the first report
    state: Mutex<String>,
}

impl Proj {
    fn stopped(&self) -> bool {
        self.stop.load(Ordering::SeqCst)
    }
    fn set_state(&self, s: &str) {
        let mut st = lock(&self.state);
        if *st != s {
            log(&format!("{}: {s}", self.p.slug));
            *st = s.to_string();
        }
    }
}

struct Daemon {
    home: PathBuf,
    token: String,
    agent: http::Agent,
    w: Mutex<Wakeable>,
    cv: Condvar,
    projects: Mutex<HashMap<String, Arc<Proj>>>,
    report_after: std::time::Instant,
    records: report::Records,
    /// This computer's machine id (state.rs), sent with every sessions report; None when it could not be made.
    machine: Option<String>,
    /// How long a turn may take to follow a push to a Codex thread whose hooks are heard.
    seen: Duration,
}

pub fn run(home: PathBuf) -> i32 {
    if let Err(e) = state::ensure_dir(&home) {
        eprintln!("Cannot create the state folder {} ({e}).", home.display());
        return 1;
    }
    let _ = LOG_PATH.set(home.join("daemon.log"));
    // One per state folder: the lock is released by the system when this process ends, however it ends.
    match take_lock(&home) {
        Ok(true) => {}
        Ok(false) => {
            // Another one runs, normally: the winner of a race between two starters writes daemon.json at once. A
            // holder that does not answer keeps every new one from starting, and that must not go without a trace
            // in daemon.log (a starter used to leave without a word, so minutes without a resident program could
            // not be told apart from no starter at all).
            match wait_for_holder(&home, HOLDER_WAIT) {
                Holder::Answers => return 0,
                Holder::LetGo => {} // this one is the resident program after all
                Holder::Silent => {
                    log(LOCK_HELD);
                    return 0;
                }
            }
        }
        Err(e) => {
            log(&format!("cannot lock daemon.lock: {e}"));
            return 1;
        }
    }
    // Started by a resident program that is replacing itself: the sessions of the one before reconnect
    // within a second or two; reporting an empty list before that would show their agents offline.
    let grace = if std::env::var_os("ASTERISM_REPLACING").is_some() { Duration::from_secs(5) } else { Duration::ZERO };
    let listener = match TcpListener::bind(("127.0.0.1", 0)) {
        Ok(l) => l,
        Err(e) => {
            log(&format!("cannot listen on 127.0.0.1: {e}"));
            return 1;
        }
    };
    crate::sys::no_inherit(&listener);
    let port = listener.local_addr().map(|a| a.port()).unwrap_or(0);
    let token = match crate::sys::random_hex(32) {
        Ok(t) => t,
        Err(e) => {
            log(&e);
            return 1;
        }
    };
    if let Err(e) = state::write_daemon(&home, port, &token) {
        log(&format!("cannot write daemon.json: {e}"));
        return 1;
    }
    let _ = ME.set((port, token.clone()));
    log(&format!("started, version {}, port {port}", crate::VERSION));
    let d = Arc::new(Daemon {
        home: home.clone(),
        token,
        agent: http::agent(),
        w: Mutex::new(Wakeable::default()),
        cv: Condvar::new(),
        projects: Mutex::new(HashMap::new()),
        report_after: std::time::Instant::now() + grace,
        records: report::Records::default(),
        machine: state::machine(&home),
        seen: std::env::var("ASTERISM_CODEX_SEEN_S")
            .ok()
            .and_then(|v| v.trim().parse::<f64>().ok())
            .filter(|s| s.is_finite() && *s > 0.0)
            .map_or(SEEN_DEFAULT, Duration::from_secs_f64),
    });
    d.reload();
    {
        let d = d.clone();
        supervise("watch", move || d.watch_pushes());
    }
    crate::update::start(home);
    {
        let d = d.clone();
        supervise("reload", move || loop {
            std::thread::sleep(RELOAD_EVERY);
            d.reload();
        });
    }
    for stream in listener.incoming() {
        let Ok(stream) = stream else { continue };
        crate::sys::no_inherit(&stream);
        let d = d.clone();
        std::thread::spawn(move || {
            let _ = panic::catch_unwind(AssertUnwindSafe(|| d.serve_local(stream)));
        });
    }
    0
}

/// `daemon.lock`, held while this process is the resident program. Kept here (not on the stack of `run`)
/// so that an update can hand it to the new program, and take it back if that one does not come up.
static LOCK: Mutex<Option<fs::File>> = Mutex::new(None);
/// This program's port and token, to write `daemon.json` again after an update that did not happen.
static ME: OnceLock<(u16, String)> = OnceLock::new();

/// How long a starter that cannot take `daemon.lock` waits for the holder to answer `hello`.
const HOLDER_WAIT: Duration = Duration::from_secs(5);
/// The line of `daemon.log` when it does not answer; in this one place, as its wording may still change.
const LOCK_HELD: &str =
    "daemon.lock is held by another process, but no resident program answers; a new one cannot start until it is let go";

/// What a starter that could not take `daemon.lock` found while it waited.
enum Holder {
    /// A resident program answers `hello`: this starter leaves.
    Answers,
    /// Nobody answered and the lock was let go: this starter holds it now.
    LetGo,
    /// Neither, within the wait.
    Silent,
}

/// Wait up to `within` for the holder of `daemon.lock` to answer `hello`, and meanwhile try the lock again: the
/// system frees an ended program's lock when it gets to it, and `status` holds it for an instant. `hello` is asked
/// first each time, so that a holder that answers is never taken over (the loser of a race leaves once the winner
/// answers).
fn wait_for_holder(home: &Path, within: Duration) -> Holder {
    let end = Instant::now() + within;
    loop {
        if local::running(home).is_some() {
            return Holder::Answers;
        }
        if matches!(take_lock(home), Ok(true)) {
            return Holder::LetGo;
        }
        if Instant::now() >= end {
            return Holder::Silent;
        }
        std::thread::sleep(Duration::from_millis(200));
    }
}

/// Ok(false): another resident program holds the lock.
pub fn take_lock(home: &Path) -> std::io::Result<bool> {
    let f = OpenOptions::new().create(true).truncate(false).write(true).open(home.join("daemon.lock"))?;
    match f.try_lock() {
        Ok(()) => {
            *lock(&LOCK) = Some(f);
            Ok(true)
        }
        Err(fs::TryLockError::WouldBlock) => Ok(false),
        Err(fs::TryLockError::Error(e)) => Err(e),
    }
}

pub fn release_lock() {
    lock(&LOCK).take();
}

/// Whether another process holds `daemon.lock` (for `status`). The lock is tried on a handle of its own and let go
/// at once: a program that only looks must never keep a resident program from starting.
pub fn lock_held(home: &Path) -> bool {
    let Ok(f) = OpenOptions::new().read(true).open(home.join("daemon.lock")) else { return false };
    match f.try_lock() {
        Ok(()) => {
            let _ = f.unlock();
            false
        }
        Err(fs::TryLockError::WouldBlock) => true,
        Err(fs::TryLockError::Error(_)) => false,
    }
}

pub fn write_daemon_again(home: &Path) {
    if let Some((port, token)) = ME.get() {
        let _ = state::write_daemon(home, *port, token);
    }
}

pub fn log_line(line: &str) {
    log(line);
}

/// Run `body` on its own thread and start it again if it panics (after a pause). A body that returns
/// normally is done.
fn supervise(name: &'static str, body: impl Fn() + Send + 'static) {
    std::thread::spawn(move || loop {
        match panic::catch_unwind(AssertUnwindSafe(&body)) {
            Ok(()) => return,
            Err(_) => {
                log(&format!("{name}: restarted after an internal error"));
                std::thread::sleep(Duration::from_secs(5));
            }
        }
    });
}

/// Sleep, but wake early when the project is stopped.
fn nap(p: &Proj, d: Duration) {
    let mut left = d;
    while !left.is_zero() && !p.stopped() {
        let step = left.min(Duration::from_millis(250));
        std::thread::sleep(step);
        left -= step;
    }
}

struct Backoff(u64);
impl Backoff {
    fn next(&mut self) -> Duration {
        self.0 = (self.0 * 2).clamp(2, 30);
        Duration::from_secs(self.0)
    }
    fn reset(&mut self) {
        self.0 = 1;
    }
}

impl Daemon {
    fn changed(&self, w: &mut Wakeable) {
        w.gen += 1;
        self.cv.notify_all();
    }

    /// Read `projects/` and `threads.json` again; start, keep or stop each project's threads.
    fn reload(self: &Arc<Self>) {
        let threads = state::load_threads(&self.home);
        {
            let mut w = lock(&self.w);
            let same = w.codex.len() == threads.len() && threads.iter().all(|(k, t)| w.codex.get(k).is_some_and(|c| &c.t == t));
            if !same {
                // What is known only here (a turn running, a push to follow) stays with the thread.
                let mut old = std::mem::take(&mut w.codex);
                w.codex = threads
                    .into_iter()
                    .map(|(k, t)| {
                        let (in_turn, watch) = old.remove(&k).map_or((false, None), |c| (c.in_turn, c.watch));
                        (k, Codex { t, in_turn, watch })
                    })
                    .collect();
                self.changed(&mut w);
            }
        }
        let files = state::load_projects(&self.home);
        let mut projects = lock(&self.projects);
        projects.retain(|key, old| {
            let keep = files.iter().any(|p| p == &old.p);
            if !keep {
                log(&format!("{}: no longer served ({key})", old.p.slug));
                old.stop.store(true, Ordering::SeqCst);
            }
            keep
        });
        for p in files {
            if projects.contains_key(&p.key) {
                continue;
            }
            let proj = Arc::new(Proj {
                p,
                stop: AtomicBool::new(false),
                force_report: AtomicBool::new(false),
                reported: AtomicU64::new(u64::MAX),
                state: Mutex::new("connecting".into()),
            });
            log(&format!("{}: serving {}", proj.p.slug, proj.p.url));
            projects.insert(proj.p.key.clone(), proj.clone());
            let (d1, p1) = (self.clone(), proj.clone());
            supervise("reporter", move || d1.reporter(&p1));
            let (d2, p2) = (self.clone(), proj);
            supervise("poller", move || d2.poller(&p2));
        }
        self.cv.notify_all();
    }

    fn revoked(&self, p: &Proj) {
        p.set_state("stopped: the server no longer accepts this computer's credential (revoked); join again with a new invitation link");
        p.stop.store(true, Ordering::SeqCst);
        self.cv.notify_all();
    }

    fn call(&self, p: &Proj, method: &str, path: &str, body: Option<&Value>, query: &[(String, String)], t: Duration) -> Result<Value, Fail> {
        let auth = format!("Bearer {}", p.p.credential);
        http::call(&self.agent, method, &format!("{}/api/computer/{path}", p.p.url), body, &[("Authorization", &auth)], query, t)
    }

    /// The report: each session with its last activity where its record is here, and the quotas (report.rs).
    /// Files are read outside the lock.
    fn report_body(&self, list: &[(String, Product)]) -> Value {
        let mut sessions = Vec::new();
        let (mut claude_records, mut rollouts) = (false, Vec::new());
        for (id, product) in list {
            let name = if *product == Product::Codex { "codex" } else { "claude-code" };
            let mut s = json!({"session": id, "product": name});
            if let Some(path) = self.records.path(*product, id) {
                if let Some(t) = report::modified(&path) {
                    s["active_at"] = json!(t);
                }
                match product {
                    Product::ClaudeCode => claude_records = true,
                    Product::Codex => rollouts.push(path),
                }
            }
            sessions.push(s);
        }
        let mut body = json!({"sessions": sessions, "quotas": report::quotas(claude_records, &rollouts),
                              "git": crate::git::available(), "version": crate::VERSION});
        if let Some(m) = &self.machine {
            body["machine"] = json!(m);
        }
        body
    }

    /// Send the list of wakeable sessions whenever it, or what it says of them, changed (or the server may
    /// have lost it).
    fn reporter(&self, p: &Proj) {
        let wait = self.report_after.saturating_duration_since(std::time::Instant::now());
        nap(p, wait);
        let mut pause = Backoff(1);
        let mut sent: Option<Value> = None; // the body the server took last
        let mut look_at = std::time::Instant::now();
        loop {
            let (gen, list, forced) = {
                let mut w = lock(&self.w);
                let forced = loop {
                    if p.stopped() {
                        return;
                    }
                    let last = p.reported.load(Ordering::SeqCst);
                    let forced = p.force_report.swap(false, Ordering::SeqCst);
                    if last != w.gen || forced || std::time::Instant::now() >= look_at {
                        break forced;
                    }
                    let left = look_at.saturating_duration_since(std::time::Instant::now());
                    w = self.cv.wait_timeout(w, left).map(|r| r.0).unwrap_or_else(|e| e.into_inner().0);
                };
                let mut list: Vec<(String, Product)> = w.claude.keys().map(|s| (s.clone(), Product::ClaudeCode)).collect();
                // A Codex thread that is away is not reported: to the server its session closed (2d).
                list.extend(
                    w.codex
                        .iter()
                        .filter(|(t, c)| !w.claude.contains_key(*t) && c.t.away.is_none())
                        .map(|(t, _)| (t.clone(), Product::Codex)),
                );
                (w.gen, list, forced)
            };
            look_at = std::time::Instant::now() + LOOK_EVERY;
            let body = self.report_body(&list);
            if !forced && p.reported.load(Ordering::SeqCst) == gen && sent.as_ref() == Some(&body) {
                continue; // nothing new to say
            }
            let n = list.len();
            match self.call(p, "POST", "sessions", Some(&body), &[], Duration::from_secs(30)) {
                Ok(_) => {
                    sent = Some(body);
                    p.reported.store(gen, Ordering::SeqCst);
                    // The server took the list; the poll opens right after, but answers only after up to POLL_S.
                    p.set_state("connected");
                    log(&format!("{}: reported {n} session(s)", p.p.slug));
                    pause.reset();
                    self.cv.notify_all();
                }
                Err(e) if e.is_revoked() => return self.revoked(p),
                Err(Fail::Unreachable(e)) => {
                    p.set_state(&format!("connecting: the server cannot be reached ({e})"));
                    nap(p, pause.next());
                }
                Err(Fail::Refused { message, .. }) => {
                    p.set_state(&format!("refused: {message}"));
                    nap(p, Duration::from_secs(30));
                }
            }
        }
    }

    /// Keep the computer's poll open; deliver and acknowledge what it hands out.
    fn poller(&self, p: &Proj) {
        // The server keeps the last list it was given; polling before ours is in would serve sessions of
        // an earlier run of this program. Except when we replace a running one: its list is the right one
        // until its sessions have reconnected, and a poll left closed that long would show them offline.
        let replacing = self.report_after > std::time::Instant::now();
        if !replacing {
            let mut w = lock(&self.w);
            while p.reported.load(Ordering::SeqCst) == u64::MAX {
                if p.stopped() {
                    return;
                }
                w = self.cv.wait_timeout(w, Duration::from_secs(1)).map(|r| r.0).unwrap_or_else(|e| e.into_inner().0);
            }
        }
        let mut pause = Backoff(1);
        let query = [("timeout".to_string(), POLL_S.to_string())];
        loop {
            if p.stopped() {
                return;
            }
            match self.call(p, "GET", "poll", None, &query, Duration::from_secs(POLL_S + 20)) {
                Ok(got) => {
                    p.set_state("connected");
                    pause.reset();
                    if let Some(ds) = got["deliveries"].as_array().filter(|a| !a.is_empty()) {
                        self.deliver(p, ds);
                    }
                    // The version the server offers (2f; a server before it names none): update.rs decides.
                    if let Some(version) = got["program"].as_str() {
                        crate::update::offered(&self.home, &p.p, version);
                    }
                }
                Err(e) if e.is_revoked() => return self.revoked(p),
                Err(Fail::Unreachable(e)) => {
                    p.set_state(&format!("connecting: the server cannot be reached ({e})"));
                    // It may come back as a new process: tell it the sessions again.
                    p.force_report.store(true, Ordering::SeqCst);
                    self.cv.notify_all();
                    nap(p, pause.next());
                }
                Err(Fail::Refused { message, .. }) => {
                    p.set_state(&format!("refused: {message}"));
                    nap(p, Duration::from_secs(30));
                }
            }
        }
    }

    fn deliver(&self, p: &Proj, ds: &[Value]) {
        enum To {
            Claude(String, Option<String>),
            Codex(Vec<String>),
            Away,
        }
        let mut done = Vec::new();
        for d in ds {
            if p.stopped() {
                break;
            }
            if d["kind"].as_str() == Some("write") {
                self.write(p, d);
                continue;
            }
            let (Some(id), Some(frame), Some(session)) = (d["delivery"].as_i64(), d["frame"].as_str(), d["session"].as_str()) else {
                continue;
            };
            let to = {
                let mut w = lock(&self.w);
                if let Some(agent) = d["agent"].as_str() {
                    w.agents.insert(session.to_string(), agent.to_string());
                }
                if let Some(c) = w.claude.get(session) {
                    Some(To::Claude(c.socket.clone(), c.token.clone()))
                } else {
                    w.codex.get(session).map(|c| if c.t.away.is_some() { To::Away } else { To::Codex(c.t.argv.clone()) })
                }
            };
            let result = match &to {
                Some(To::Claude(socket, token)) => push::push_claude(socket, token.as_deref(), frame),
                Some(To::Codex(argv)) => push::push_codex(argv, session, frame),
                // Handed out just before the thread went away: not pushed and not acknowledged, so it waits.
                Some(To::Away) => Err("the thread is away (it is not reported any more)".into()),
                None => Err("the session is not known here (any more)".into()),
            };
            match result {
                Ok(()) => {
                    log(&format!("{}: delivery {id} to {session}", p.p.slug));
                    done.push(id);
                    if matches!(to, Some(To::Codex(_))) {
                        self.pushed(session);
                    }
                }
                Err(e) => {
                    log(&format!("{}: delivery {id} to {session} failed: {e}", p.p.slug));
                    if matches!(to, Some(To::Codex(_))) {
                        self.forget_thread(session);
                    }
                }
            }
        }
        if done.is_empty() {
            return;
        }
        match self.call(p, "POST", "ack", Some(&json!({"deliveries": done})), &[], Duration::from_secs(30)) {
            Ok(_) => {}
            Err(e) if e.is_revoked() => self.revoked(p),
            // The server hands them out again later; delivering twice is better than losing one.
            Err(Fail::Unreachable(e)) => log(&format!("{}: acknowledging failed ({e})", p.p.slug)),
            Err(Fail::Refused { message, .. }) => log(&format!("{}: acknowledging refused ({message})", p.p.slug)),
        }
    }

    /// A write of the repository's files (git.rs), done on a thread of its own so that the poll goes on meanwhile,
    /// and answered to the server. Its content and message are never logged.
    fn write(&self, p: &Proj, d: &Value) {
        let Some(id) = d["delivery"].as_str().filter(|i| i.len() <= 64 && i.chars().all(|c| c.is_ascii_alphanumeric())) else {
            return;
        };
        let (id, d, home, agent, project) = (id.to_string(), d.clone(), self.home.clone(), self.agent.clone(), p.p.clone());
        std::thread::spawn(move || {
            let op = d["op"].as_str().unwrap_or("?").to_string();
            let mut answer = crate::git::write(&home, &d);
            let result = answer["result"].as_str().unwrap_or("?").to_string();
            match answer["detail"].as_str() {
                Some(why) => log(&format!("{}: write {id} ({op}): {result}: {why}", project.slug)),
                None => log(&format!("{}: write {id} ({op}): {result}", project.slug)),
            }
            answer["delivery"] = json!(id);
            let auth = format!("Bearer {}", project.credential);
            let url = format!("{}/api/computer/write", project.url);
            if let Err(e) = http::call(&agent, "POST", &url, Some(&answer), &[("Authorization", &auth)], &[], Duration::from_secs(30)) {
                let why = match e {
                    Fail::Unreachable(e) => e,
                    Fail::Refused { message, .. } => message,
                };
                log(&format!("{}: answering write {id} failed ({why})", project.slug));
            }
        });
    }

    /// A push to a Codex thread whose hooks are heard: a turn must follow it (an earlier push already watched keeps
    /// its own time).
    fn pushed(&self, thread: &str) {
        let mut w = lock(&self.w);
        if let Some(c) = w.codex.get_mut(thread) {
            if c.t.heard && c.watch.is_none() {
                c.watch = Some(if c.in_turn { Watch::AfterTurn } else { Watch::Until(Instant::now() + self.seen) });
            }
        }
    }

    /// A hook event of a Codex thread (or `ToolCall`: it called a tool through its `mcp`). Only the event's name and
    /// the thread id ever arrive here. A thread that is not ours is dropped without a trace.
    fn codex_event(&self, thread: &str, event: &str) {
        let (persist, came) = {
            let mut w = lock(&self.w);
            let seen = self.seen;
            let Some(c) = w.codex.get_mut(thread) else { return };
            let before = (c.t.heard, c.t.away.clone());
            match event {
                "UserPromptSubmit" => {
                    c.t.heard = true;
                    c.in_turn = true;
                    c.watch = None;
                    c.t.away = None;
                }
                "Stop" => {
                    c.t.heard = true;
                    c.in_turn = false;
                    if c.watch == Some(Watch::AfterTurn) {
                        c.watch = Some(Watch::Until(Instant::now() + seen));
                    }
                    c.t.away = None;
                }
                "SessionEnd" => {
                    c.t.heard = true;
                    c.in_turn = false;
                    c.watch = None;
                    c.t.away = Some(state::AWAY_ENDED.into());
                }
                "ToolCall" => {
                    // A tool call after a push made while no turn ran: a turn runs.
                    if matches!(c.watch, Some(Watch::Until(_))) {
                        c.watch = None;
                    }
                    c.t.away = None;
                }
                _ => return,
            }
            let after = (c.t.heard, c.t.away.clone());
            let first = !before.0 && after.0;
            if before.1 != after.1 {
                self.changed(&mut w);
            }
            ((before != after).then(|| after.clone()), (before.1 != after.1 || first).then_some((before.1, after.1, first)))
        };
        if let Some((heard, away)) = persist {
            if let Err(e) = state::mark_thread(&self.home, thread, heard, away.as_deref()) {
                log(&format!("cannot update threads.json: {e}"));
            }
        }
        match came {
            Some((_, Some(_), _)) if event == "SessionEnd" => {
                log(&format!("codex thread {thread}: its session ended; away until it runs a turn"))
            }
            Some((Some(_), None, _)) => log(&format!("codex thread {thread}: a turn ran; it takes messages again")),
            Some((_, _, true)) => log(&format!("codex thread {thread}: its hooks are heard")),
            _ => {}
        }
    }

    /// A push to a thread whose hooks are heard that no turn followed in time: Codex ended its session without saying
    /// so. The thread is away (`unseen`) until it runs a turn.
    fn watch_pushes(&self) {
        loop {
            std::thread::sleep(Duration::from_millis(250));
            let now = Instant::now();
            let gone: Vec<String> = {
                let mut w = lock(&self.w);
                let mut gone = Vec::new();
                for (t, c) in w.codex.iter_mut() {
                    if matches!(c.watch, Some(Watch::Until(at)) if now >= at) {
                        c.watch = None;
                        c.in_turn = false;
                        c.t.away = Some(state::AWAY_UNSEEN.into());
                        gone.push(t.clone());
                    }
                }
                if !gone.is_empty() {
                    self.changed(&mut w);
                }
                gone
            };
            for t in gone {
                if let Err(e) = state::mark_thread(&self.home, &t, true, Some(state::AWAY_UNSEEN)) {
                    log(&format!("cannot update threads.json: {e}"));
                }
                log(&format!("codex thread {t}: no turn followed a message pushed to it; away until it runs a turn"));
            }
        }
    }

    /// A Codex thread whose `codex queue` failed can no longer be woken from here.
    fn forget_thread(&self, thread: &str) {
        if let Err(e) = state::set_thread(&self.home, thread, None) {
            log(&format!("cannot update threads.json: {e}"));
        }
        let mut w = lock(&self.w);
        if w.codex.remove(thread).is_some() {
            self.changed(&mut w);
        }
    }

    // ------------------------------------------------------------------- the local protocol (see local.rs)

    fn serve_local(self: &Arc<Self>, stream: TcpStream) {
        let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
        let Ok(read_half) = stream.try_clone() else { return };
        crate::sys::no_inherit(&read_half);
        let mut r = BufReader::new(read_half);
        let Ok(Some(req)) = local::read_line(&mut r) else { return };
        if !same_secret(req["token"].as_str().unwrap_or(""), &self.token) {
            return;
        }
        let mut out = stream;
        let mut answer = |v: Value| out.write_all((v.to_string() + "\n").as_bytes()).is_ok();
        match req["op"].as_str().unwrap_or("") {
            "hello" => {
                answer(json!({"ok": true, "pid": std::process::id(), "version": crate::VERSION}));
            }
            "reload" => {
                self.reload();
                answer(json!({"ok": true}));
            }
            "stop" => {
                // `asterism uninstall`.
                log("stopped on request");
                answer(json!({"ok": true}));
                std::process::exit(0);
            }
            "status" => {
                answer(self.status());
            }
            "hook" => {
                if let (Some(event), Some(session)) = (req["event"].as_str(), req["session"].as_str()) {
                    self.codex_event(session, event);
                }
                answer(json!({"ok": true}));
            }
            "agent" => {
                if let Some(session) = req["session"].as_str() {
                    let mut w = lock(&self.w);
                    match req["agent"].as_str() {
                        Some(a) => w.agents.insert(session.to_string(), a.to_string()),
                        None => w.agents.remove(session),
                    };
                }
                answer(json!({"ok": true}));
            }
            "claude" => {
                let session = req["session"].as_str().unwrap_or("");
                let socket = req["socket"].as_str().unwrap_or("");
                if !state::valid_session(session) || socket.is_empty() {
                    answer(json!({"ok": false, "error": "a session id and a message channel are needed"}));
                    return;
                }
                let conn = {
                    let mut w = lock(&self.w);
                    w.next_conn += 1;
                    let conn = w.next_conn;
                    let token = req["socket_token"].as_str().map(String::from);
                    w.claude.insert(session.to_string(), Claude { socket: socket.to_string(), token, conn });
                    self.changed(&mut w);
                    conn
                };
                log(&format!("claude-code session {session} connected"));
                if answer(json!({"ok": true})) {
                    // Until the session's `mcp` ends: only then is the session gone.
                    local::wait_for_close(&mut r);
                }
                let mut w = lock(&self.w);
                // A restarted `mcp` of the same session may have connected meanwhile; keep that one.
                if w.claude.get(session).is_some_and(|c| c.conn == conn) {
                    w.claude.remove(session);
                    self.changed(&mut w);
                    log(&format!("claude-code session {session} gone"));
                }
            }
            _ => {
                answer(json!({"ok": false, "error": "unknown op"}));
            }
        }
    }

    fn status(&self) -> Value {
        let projects: Vec<Value> = {
            let ps = lock(&self.projects);
            let mut v: Vec<&Arc<Proj>> = ps.values().collect();
            v.sort_by(|a, b| a.p.key.cmp(&b.p.key));
            v.iter()
                .map(|p| json!({"slug": p.p.slug, "url": p.p.url, "person": p.p.person, "state": *lock(&p.state)}))
                .collect()
        };
        let w = lock(&self.w);
        let mut sessions: Vec<Value> =
            w.claude.keys().map(|s| json!({"session": s, "product": "claude-code", "agent": w.agents.get(s)})).collect();
        sessions.extend(w.codex.iter().filter(|(t, _)| !w.claude.contains_key(*t)).map(|(t, c)| {
            json!({"session": t, "product": "codex", "agent": w.agents.get(t), "state": c.state()})
        }));
        json!({"ok": true, "pid": std::process::id(), "version": crate::VERSION, "projects": projects, "sessions": sessions})
    }
}

fn same_secret(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}
