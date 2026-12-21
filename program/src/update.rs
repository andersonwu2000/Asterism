//! The resident program keeps itself up to date: it asks the server of its first project for the manifest of
//! builds (`/dl/manifest.json`), and when that offers a version newer than its own (number by number) that it has
//! not acted on yet, it fetches the build for this platform, checks its size and SHA-256, puts it in place of
//! `<state folder>/bin/asterism[.exe]` and starts it as the resident program before it exits. An offer that is not
//! newer is left alone: a session's `mcp` ends a resident program older than itself and starts its own, so a
//! computer taken back to an older build would fight its own open conversations.
//!
//! It checks 3 s after it starts, then once a day (ASTERISM_UPDATE_CHECK_S), and whenever the poll of that same
//! project names a newer version as the one the server offers (2f): then after a random wait in [0, 120 s)
//! (ASTERISM_UPDATE_SPREAD_S), so that after a release the computers do not all download and restart in the same
//! minute. The poll only triggers; what is installed is what the manifest says when the check runs. One check at a
//! time: a trigger that comes while one waits or runs is dropped (the next poll brings it again). After a triggered
//! check ran for a version, a poll triggers the next one for that same version only an hour later
//! (ASTERISM_UPDATE_RETRY_S; kept in memory only), since every poll names the offer again; another version triggers
//! at once, and the check after a start and the daily one are not held back.
//!
//! Only a program running from that very file does this; a development build elsewhere never replaces itself.
//! The version last acted on (installed, or fetched and found impossible to install) is remembered in
//! `update.json`, so the same offer is not fetched again and again. A failed download or a wrong checksum is
//! not remembered, so that a repaired release is taken: the next check tries again.

use crate::daemon::{log_line as log, release_lock, take_lock, write_daemon_again};
use crate::http;
use crate::local;
use crate::state;
use serde_json::json;
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, TryLockError};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const FIRST_CHECK: Duration = Duration::from_secs(3);
/// The random wait before a check that a poll triggered is drawn from [0, SPREAD) (ASTERISM_UPDATE_SPREAD_S).
const SPREAD: Duration = Duration::from_secs(120);
/// After a triggered check ran for a version, how long until a poll may trigger one for that same version again
/// (ASTERISM_UPDATE_RETRY_S): without it a broken release's build would be fetched again about every minute and a half.
const RETRY: Duration = Duration::from_secs(3600);

/// Set by `start` when this program runs from the state folder's `bin/`: only then does a poll trigger a check.
static FROM_BIN: AtomicBool = AtomicBool::new(false);
/// Held while a check runs (and while the leftovers are cleaned, which would take a download's `.new` away): the
/// periodic check and a triggered one never run together.
static RUNNING: Mutex<()> = Mutex::new(());
/// A triggered check waits or runs: another trigger is dropped.
static TRIGGERED: AtomicBool = AtomicBool::new(false);
/// The version the last triggered check ran for, and when it started to run (not when its trigger came).
static LAST_RUN: Mutex<Option<(String, Instant)>> = Mutex::new(None);

pub fn installed(home: &Path) -> PathBuf {
    home.join("bin").join(if cfg!(windows) { "asterism.exe" } else { "asterism" })
}

fn platform() -> Option<String> {
    let system = if cfg!(windows) {
        "windows"
    } else if cfg!(target_os = "macos") {
        "macos"
    } else if cfg!(target_os = "linux") {
        "linux"
    } else {
        return None;
    };
    let arch = if cfg!(target_arch = "x86_64") {
        "x64"
    } else if cfg!(target_arch = "aarch64") {
        "arm64"
    } else {
        return None;
    };
    Some(format!("{system}-{arch}"))
}

fn same_file(a: &Path, b: &Path) -> bool {
    matches!((fs::canonicalize(a), fs::canonicalize(b)), (Ok(x), Ok(y)) if x == y)
}

/// Start checking, if this program runs from the state folder's `bin/`.
pub fn start(home: PathBuf) {
    let Ok(me) = std::env::current_exe() else { return };
    if !same_file(&me, &installed(&home)) {
        return;
    }
    let every = std::env::var("ASTERISM_UPDATE_CHECK_S")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .filter(|s| *s > 0)
        .unwrap_or(86400);
    FROM_BIN.store(true, Ordering::SeqCst);
    std::thread::spawn(move || {
        std::thread::sleep(FIRST_CHECK);
        loop {
            {
                // A triggered check that runs is waited for; one that still waits does not hold this one up.
                let _one = RUNNING.lock().unwrap_or_else(|e| e.into_inner());
                clean_leftovers(&home);
                // A bug here must not end the resident program; the next check tries again.
                let _ = std::panic::catch_unwind(|| check(&home));
            }
            std::thread::sleep(Duration::from_secs(every));
        }
    });
}

/// The poll of `from` named `version` as the one its server offers (2f). When that poll is the one of the project
/// whose server `check` asks, `version` is newer than this program and not acted on yet, and no triggered check ran
/// for it within the retry time, check on a thread of its own after a random wait in [0, spread). Dropped while a
/// check waits or runs: the next poll brings it again.
pub fn offered(home: &Path, from: &state::Project, version: &str) {
    if !FROM_BIN.load(Ordering::SeqCst) || !local::older(Some(crate::VERSION), version) {
        return;
    }
    let ran = LAST_RUN.lock().unwrap_or_else(|e| e.into_inner()).clone();
    if !may_trigger(ran.as_ref(), version, Instant::now(), retry())
        || last_acted(home).as_deref() == Some(version)
        || state::load_projects(home).first().map(|p| &p.key) != Some(&from.key)
    {
        return;
    }
    let runs = matches!(RUNNING.try_lock(), Err(TryLockError::WouldBlock));
    if runs || TRIGGERED.swap(true, Ordering::SeqCst) {
        return;
    }
    let (home, version) = (home.to_path_buf(), version.to_string());
    std::thread::spawn(move || {
        // Let go however this thread ends, or no poll would trigger a check again until a restart.
        struct Done;
        impl Drop for Done {
            fn drop(&mut self) {
                TRIGGERED.store(false, Ordering::SeqCst);
            }
        }
        let _done = Done;
        std::thread::sleep(random_wait(spread()));
        let _one = match RUNNING.try_lock() {
            Ok(g) => g,
            Err(TryLockError::Poisoned(e)) => e.into_inner(),
            // The periodic check runs right now and does what this one would. This one did not run, so the next
            // poll may trigger again.
            Err(TryLockError::WouldBlock) => return,
        };
        *LAST_RUN.lock().unwrap_or_else(|e| e.into_inner()) = Some((version, Instant::now()));
        let _ = std::panic::catch_unwind(|| check(&home));
    });
}

/// Whether a poll that names `version` may trigger a check at `now`, given the version the last triggered check ran
/// for and when (`last`): the same version only `retry` after that, another one at once.
fn may_trigger(last: Option<&(String, Instant)>, version: &str, now: Instant, retry: Duration) -> bool {
    match last {
        Some((ran_for, at)) if ran_for == version => now.saturating_duration_since(*at) >= retry,
        _ => true,
    }
}

fn spread() -> Duration {
    seconds_from("ASTERISM_UPDATE_SPREAD_S").unwrap_or(SPREAD)
}

fn retry() -> Duration {
    seconds_from("ASTERISM_UPDATE_RETRY_S").unwrap_or(RETRY)
}

/// A time in seconds (fractions allowed, 0 included) from the environment variable `name`.
fn seconds_from(name: &str) -> Option<Duration> {
    std::env::var(name).ok()?.trim().parse::<f64>().ok().and_then(|s| Duration::try_from_secs_f64(s).ok())
}

/// A random time in [0, spread) (zero when `spread` is), from the system's random source.
fn random_wait(spread: Duration) -> Duration {
    let n = spread.as_nanos();
    if n == 0 {
        return Duration::ZERO;
    }
    let r = crate::sys::random_hex(8)
        .ok()
        .and_then(|h| u64::from_str_radix(&h, 16).ok())
        // Without the system's random numbers the clock's nanoseconds still differ from one computer to the next.
        .unwrap_or_else(|| u64::from(SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.subsec_nanos())));
    // At most `r`, so it fits in a u64.
    Duration::from_nanos((u128::from(r) % n) as u64)
}

/// Files of earlier updates: the program moved aside (on Windows a running file can be moved, not deleted,
/// so it is removed once nothing runs from it any more) and an unfinished download; and the program the Windows
/// install script moved aside (`asterism.old.<pid>.exe`), which that script clears only when it installs again.
fn clean_leftovers(home: &Path) {
    let Ok(dir) = fs::read_dir(home.join("bin")) else { return };
    for e in dir.flatten() {
        let name = e.file_name().to_string_lossy().into_owned();
        let ours = name.starts_with("asterism") && (name.contains(".old-") || name.ends_with(".new"));
        if ours || moved_aside_by_script(&name) {
            let _ = fs::remove_file(e.path());
        }
    }
}

/// `asterism.old.<pid>.exe`, as install.ps1 names the program it moves out of the way.
fn moved_aside_by_script(name: &str) -> bool {
    name.strip_prefix("asterism.old.")
        .and_then(|rest| rest.strip_suffix(".exe"))
        .is_some_and(|pid| !pid.is_empty() && pid.bytes().all(|b| b.is_ascii_digit()))
}

fn last_acted(home: &Path) -> Option<String> {
    state::read_json(&home.join("update.json"))?["version"].as_str().map(String::from)
}

fn remember(home: &Path, version: &str) {
    let _ = state::write_private(&home.join("update.json"), json!({"version": version}).to_string().as_bytes());
}

fn check(home: &Path) {
    let Some(project) = state::load_projects(home).into_iter().next() else { return };
    let Some((server, _)) = project.url.rsplit_once('/') else { return };
    let agent = http::agent();
    let manifest = match http::call(&agent, "GET", &format!("{server}/dl/manifest.json"), None, &[], &[], Duration::from_secs(30)) {
        Ok(m) => m,
        Err(e) => {
            log(&format!("update check failed: {e:?}"));
            return;
        }
    };
    let Some(version) = manifest["version"].as_str().filter(|v| !v.is_empty()) else { return };
    // Only ever towards a newer version (an unreadable one is not newer).
    if !local::older(Some(crate::VERSION), version) || last_acted(home).as_deref() == Some(version) {
        return;
    }
    let Some(file) = platform().and_then(|p| manifest["files"].get(&p).cloned()) else {
        log(&format!("version {version} is offered, but not for this platform"));
        remember(home, version);
        return;
    };
    let (Some(name), Some(sha), Some(size)) = (file["name"].as_str(), file["sha256"].as_str(), file["size"].as_u64()) else {
        log(&format!("update to {version} failed: the manifest's entry is incomplete"));
        return;
    };
    let url = file["url"].as_str().map(String::from).unwrap_or_else(|| format!("{server}/dl/{name}"));
    let target = installed(home);
    let new = target.with_file_name(format!("{}.new", target.file_name().unwrap_or_default().to_string_lossy()));
    let fetched = http::download(&agent, &url, &new, size, Duration::from_secs(600));
    let ok = match fetched {
        Err(e) => Err(format!("the download failed ({e:?})")),
        Ok(n) if n != size => Err(format!("the download has {n} bytes, the manifest says {size}")),
        Ok(_) => match fs::read(&new) {
            Ok(bytes) if hex(&Sha256::digest(&bytes)) == sha.to_ascii_lowercase() => Ok(()),
            Ok(_) => Err("the download does not match its SHA-256".into()),
            Err(e) => Err(format!("the download cannot be read ({e})")),
        },
    };
    if let Err(e) = ok {
        log(&format!("update to {version} failed: {e}"));
        let _ = fs::remove_file(&new);
        return;
    }
    // From here on the offer counts as acted on, whether it takes or not: no fetching it again and again.
    remember(home, version);
    install(home, &target, &new, version);
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Move the running program aside, put the new one in its place, and hand over to it. If it does not answer
/// in time, put the old file back and go on as before.
fn install(home: &Path, target: &Path, new: &Path, version: &str) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(new, fs::Permissions::from_mode(0o755));
    }
    let aside = target.with_file_name(format!(
        "{}.old-{}",
        target.file_name().unwrap_or_default().to_string_lossy(),
        std::process::id()
    ));
    if let Err(e) = fs::rename(target, &aside) {
        log(&format!("update to {version} failed: the program cannot be moved aside ({e})"));
        let _ = fs::remove_file(new);
        return;
    }
    if let Err(e) = fs::rename(new, target) {
        let _ = fs::rename(&aside, target);
        log(&format!("update to {version} failed: the new program cannot be put in place ({e})"));
        return;
    }
    release_lock();
    let env = [("ASTERISM_HOME", home.as_os_str()), ("ASTERISM_REPLACING", std::ffi::OsStr::new("1"))];
    let started = crate::sys::spawn_detached(target, &["daemon"], &env, home).is_ok();
    let end = Instant::now() + Duration::from_secs(20);
    while started && Instant::now() < end {
        if local::running(home).is_some_and(|info| info.pid != std::process::id()) {
            log(&format!("updated from {} to {version}", crate::VERSION));
            // The sessions' `mcp` see our connections end and find the new program through daemon.json.
            std::process::exit(0);
        }
        std::thread::sleep(Duration::from_millis(200));
    }
    // It did not come up: the old program goes back in place and keeps serving.
    let failed = target.with_file_name(format!("{}.new", target.file_name().unwrap_or_default().to_string_lossy()));
    let _ = fs::rename(target, &failed);
    let _ = fs::rename(&aside, target);
    match take_lock(home) {
        Ok(true) => {}
        _ => log("after a failed update the lock could not be taken back"),
    }
    write_daemon_again(home);
    log(&format!("update to {version} failed: the new program did not start; still running {}", crate::VERSION));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_wait_before_a_triggered_check_stays_within_the_spread() {
        assert_eq!(random_wait(Duration::ZERO), Duration::ZERO, "spread 0: no wait");
        for spread in [Duration::from_nanos(1), Duration::from_millis(1), Duration::from_secs(1), SPREAD] {
            let waits: Vec<Duration> = (0..1000).map(|_| random_wait(spread)).collect();
            assert!(waits.iter().all(|w| *w < spread), "{spread:?}: {:?}", waits.iter().max());
            if spread >= Duration::from_millis(1) {
                assert!(waits.iter().any(|w| *w != waits[0]), "{spread:?}: the waits are drawn, not fixed");
            }
        }
    }

    #[test]
    fn a_poll_triggers_the_same_version_again_only_after_the_retry_time() {
        let (t0, retry) = (Instant::now(), Duration::from_secs(3600));
        let last = ("9.9.9".to_string(), t0);
        assert!(may_trigger(None, "9.9.9", t0, retry), "no triggered check ran yet");
        assert!(!may_trigger(Some(&last), "9.9.9", t0, retry), "the same version right after");
        assert!(!may_trigger(Some(&last), "9.9.9", t0 + retry - Duration::from_millis(1), retry), "and before the retry time");
        assert!(may_trigger(Some(&last), "9.9.9", t0 + retry, retry), "the same version once the retry time is over");
        assert!(may_trigger(Some(&last), "9.9.10", t0, retry), "another version at once");
        assert!(may_trigger(Some(&last), "9.9.9", t0, Duration::ZERO), "retry 0: no holding back");
    }
}
