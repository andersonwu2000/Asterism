//! `asterism status`: what runs and what is connected, for a person. It does not start anything.

use crate::local;
use crate::state;
use serde_json::json;
use std::path::Path;

/// When nothing answers but `daemon.lock` is held, so that no new resident program can start (2e); in this one
/// place, as its wording may still change.
const HELD: &str = "The resident program does not answer, and another process still holds daemon.lock (a resident program that is ending or stuck); a new one starts once it lets go.";

pub fn run(home: &Path) -> i32 {
    let code = connection(home);
    // Read only: whether each product has the tools, and whether it runs them without asking.
    for p in ["claude", "codex"] {
        let name = crate::allow::display(p);
        if !crate::allow::added(p) {
            println!("{name}: Asterism's tools are not added.");
        } else if crate::allow::allowed(p) {
            println!("{name}: Asterism's tools are added and run without asking.");
        } else {
            println!("{name}: Asterism's tools are added and ask for approval (turn that off with `asterism allow`).");
        }
        if p == "codex" && crate::allow::added(p) {
            if crate::codexhooks::present() {
                println!("Codex: Asterism's hooks are in {} (Codex runs them once you trust them there).", crate::codexhooks::path().display());
            } else {
                println!("Codex: Asterism's hooks are not in {} (`asterism allow --client codex` adds them).", crate::codexhooks::path().display());
            }
        }
    }
    code
}

fn connection(home: &Path) -> i32 {
    let projects = state::load_projects(home);
    let got = local::running(home).and_then(|info| local::request(&info, json!({"op": "status"})).ok());
    let Some(st) = got else {
        if crate::daemon::lock_held(home) {
            println!("{HELD}");
        } else {
            println!("The resident program is not running (it starts with the next agent session, or with `asterism join`).");
        }
        if projects.is_empty() {
            println!("This computer has not joined any project.");
        }
        for p in &projects {
            println!("Project {} ({}), as {}: not connected.", p.slug, p.url, p.person);
        }
        return 0;
    };
    println!(
        "The resident program runs (process {}, version {}).",
        st["pid"].as_u64().unwrap_or(0),
        st["version"].as_str().unwrap_or("?")
    );
    let shown = st["projects"].as_array().cloned().unwrap_or_default();
    if shown.is_empty() {
        println!("This computer has not joined any project.");
    }
    for p in &shown {
        println!(
            "Project {} ({}), as {}: {}.",
            p["slug"].as_str().unwrap_or("?"),
            p["url"].as_str().unwrap_or("?"),
            p["person"].as_str().unwrap_or("?"),
            p["state"].as_str().unwrap_or("?")
        );
    }
    let sessions = st["sessions"].as_array().cloned().unwrap_or_default();
    // A Codex thread whose session ended, or that did not take a message pushed to it, is away (2d).
    let away = |s: &serde_json::Value| matches!(s["state"].as_str(), Some("ended") | Some("unseen"));
    let line = |s: &serde_json::Value| {
        let agent = s["agent"].as_str().map(|a| format!("agent {a}")).unwrap_or_else(|| "no agent known yet".into());
        let what = match s["state"].as_str() {
            Some("alive") => ": alive",
            Some("unheard") => ": no hook heard yet",
            Some("ended") => ": away, its session ended",
            Some("unseen") => ": away, a message was not seen",
            _ => "",
        };
        format!("  {} {} ({agent}){what}", s["product"].as_str().unwrap_or("?"), s["session"].as_str().unwrap_or("?"))
    };
    let (gone, here): (Vec<_>, Vec<_>) = sessions.iter().partition(|s| away(s));
    if here.is_empty() {
        println!("No session can be woken right now.");
    } else {
        println!("Sessions it can wake:");
        for s in &here {
            println!("{}", line(s));
        }
    }
    if !gone.is_empty() {
        println!("Codex threads that are away (what is sent to them waits on the server until they run a turn):");
        for s in &gone {
            println!("{}", line(s));
        }
    }
    0
}
