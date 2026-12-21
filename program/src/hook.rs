//! `asterism hook` (2d): run by Codex for its hook events `UserPromptSubmit`, `Stop` and `SessionEnd`, with the event
//! as one JSON object on stdin (codexhooks.rs puts it into Codex's `hooks.json`).
//!
//! It passes the event's name and the thread's id (`session_id`) to the resident program of its state folder
//! (request `hook` of local.rs), and nothing else: the rest of the input (the prompt of `UserPromptSubmit`, which is
//! every prompt of every Codex thread on this computer, the last answer of `Stop`) is read past and dropped, never
//! kept, logged or sent. It prints nothing and always exits 0 within a second or two: with no resident program
//! running, a thread that is not one of ours, or anything it cannot read, it does nothing. It never starts the
//! resident program.

use crate::state;
use serde_json::Value;
use std::io::Read;
use std::path::Path;
use std::sync::mpsc;
use std::time::Duration;

/// The events passed on; any other is dropped here.
const EVENTS: [&str; 3] = ["UserPromptSubmit", "Stop", "SessionEnd"];
/// More input than this is not read (an event is far smaller, a long prompt included).
const MAX_INPUT: u64 = 16 * 1024 * 1024;

pub fn run(home: &Path) -> i32 {
    if let Some((event, session)) = read_event() {
        if let Some(info) = state::read_daemon(home) {
            crate::local::hook(&info, &event, &session);
        }
    }
    0
}

/// The event's name and the thread's id from stdin, if they are there and look right. Reading waits at most a
/// couple of seconds (Codex closes stdin; a person running it by hand may not).
fn read_event() -> Option<(String, String)> {
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = std::io::stdin().take(MAX_INPUT).read_to_end(&mut buf);
        // Only the two fields leave this thread; the rest of the input is dropped with `buf` and `v`.
        let got = serde_json::from_slice::<Value>(&buf).ok().and_then(|v| {
            let event = v.get("hook_event_name")?.as_str()?.to_string();
            let session = v.get("session_id")?.as_str()?.to_string();
            Some((event, session))
        });
        let _ = tx.send(got);
    });
    let (event, session) = rx.recv_timeout(Duration::from_secs(2)).ok()??;
    (EVENTS.contains(&event.as_str()) && state::valid_thread(&session)).then_some((event, session))
}
