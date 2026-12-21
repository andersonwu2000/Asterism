//! Asterism's hooks in Codex's `hooks.json` (`$CODEX_HOME/hooks.json`, default `~/.codex/hooks.json`), 2d.
//!
//! For each of `UserPromptSubmit`, `Stop` and `SessionEnd`, one group at the end of that event's list:
//! `{"hooks": [{"type": "command", "command": "<this program> hook", "timeout": 3}]}`. Codex then runs `asterism hook`
//! for these events (hook.rs), once its user has trusted the hooks in Codex.
//!
//! Codex keeps that trust by a hook's position (`<file>:<event>:<group>:<hook>`) and by its hash. So the file is
//! edited as text, at the places that change, and every byte of the rest stays as it was: other tools' groups are
//! never moved, reordered or rewritten, ours is added once at the end of each list (a second `join` adds nothing),
//! and an entry of ours with another command (another path of this program) is replaced where it is. The program
//! never writes the trust itself (`[hooks.state]` of `config.toml`): trusting a hook is its user's act in Codex.
//! A file that is not the JSON this expects is left alone; the caller tells the person what to add by hand.

use serde_json::{json, Value};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

pub const EVENTS: [&str; 3] = ["UserPromptSubmit", "Stop", "SessionEnd"];
const TIMEOUT_S: u64 = 3;

/// Said by `join` (and `allow`) once the hooks are in place. For the person; word for word from the contract.
pub const TRUST: &str = "Asterism added three hooks to Codex (UserPromptSubmit, Stop, SessionEnd). They tell Asterism \
when Codex has put a conversation to sleep, so that messages wait for it instead of piling up. Codex runs them only once \
you trust them, and the Codex app does not ask by itself: run `codex` once in a terminal and choose \"Trust all and \
continue\", or run `/hooks` in Codex. Until then nothing changes.";

pub fn path() -> PathBuf {
    crate::allow::codex_dir().join("hooks.json")
}

/// The command Codex runs: this program with `hook`, and `--home` when the state folder is not the default one. Codex
/// runs a hook's command through PowerShell on Windows (`powershell -NoProfile -Command`) and through the shell
/// elsewhere; both take a single-quoted path whatever it holds (a space, `$`, `&`). The command ends with ` hook`.
pub fn command(exe: &Path, home: &Path) -> String {
    let quote = |p: &Path| {
        let s = p.to_string_lossy();
        if cfg!(windows) {
            format!("'{}'", s.replace('\'', "''"))
        } else {
            format!("'{}'", s.replace('\'', "'\\''"))
        }
    };
    let mut c = if cfg!(windows) { format!("& {}", quote(exe)) } else { quote(exe) };
    if home != crate::state::default_home() {
        c.push_str(&format!(" --home {}", quote(home)));
    }
    c.push_str(" hook");
    c
}

fn group(cmd: &str) -> Value {
    json!({"hooks": [{"type": "command", "command": cmd, "timeout": TIMEOUT_S}]})
}

/// What to add by hand when the file is not what is expected.
pub fn by_hand(cmd: &str) -> String {
    format!(
        "add to the lists \"UserPromptSubmit\", \"Stop\" and \"SessionEnd\" under \"hooks\" in {} the group {}",
        path().display(),
        group(cmd)
    )
}

/// Whether a group is ours: one command hook of this program ending in ` hook`.
fn is_ours(group: &Value) -> bool {
    let Some(hooks) = group.get("hooks").and_then(Value::as_array) else { return false };
    let [hook] = hooks.as_slice() else { return false };
    let cmd = hook.get("command").and_then(Value::as_str).unwrap_or("");
    hook.get("type").and_then(Value::as_str) == Some("command")
        && cmd.trim_end().ends_with(" hook")
        && cmd.to_lowercase().contains("asterism")
}

fn ours_command(group: &Value) -> Option<&str> {
    group.get("hooks")?.as_array()?.first()?.get("command")?.as_str()
}

// ------------------------------------------------------------------------------- the file as text, with its spans

#[derive(Clone, Copy, Debug)]
struct Span {
    start: usize,
    end: usize,
}

#[derive(Debug)]
enum Node {
    Object(Span, Vec<Member>),
    Array(Span, Vec<Node>),
    Scalar(Span),
}

#[derive(Debug)]
struct Member {
    name: String,
    key: Span,
    value: Node,
}

impl Node {
    fn span(&self) -> Span {
        match self {
            Node::Object(s, _) | Node::Array(s, _) | Node::Scalar(s) => *s,
        }
    }
}

/// A reader of JSON text that keeps where each value starts and ends. Run only on text serde_json accepted.
struct Scan<'a> {
    s: &'a [u8],
    text: &'a str,
    i: usize,
}

impl<'a> Scan<'a> {
    fn ws(&mut self) {
        while self.i < self.s.len() && matches!(self.s[self.i], b' ' | b'\t' | b'\n' | b'\r') {
            self.i += 1;
        }
    }
    fn at(&self) -> Option<u8> {
        self.s.get(self.i).copied()
    }
    fn string(&mut self) -> Option<Span> {
        let start = self.i;
        self.i += 1;
        while self.i < self.s.len() {
            match self.s[self.i] {
                b'"' => {
                    self.i += 1;
                    return Some(Span { start, end: self.i });
                }
                b'\\' => self.i += 2,
                _ => self.i += 1,
            }
        }
        None
    }
    fn value(&mut self) -> Option<Node> {
        self.ws();
        match self.at()? {
            b'{' => {
                let start = self.i;
                self.i += 1;
                let mut members = Vec::new();
                self.ws();
                if self.at()? == b'}' {
                    self.i += 1;
                    return Some(Node::Object(Span { start, end: self.i }, members));
                }
                loop {
                    self.ws();
                    if self.at()? != b'"' {
                        return None;
                    }
                    let key = self.string()?;
                    let name: String = serde_json::from_str(&self.text[key.start..key.end]).ok()?;
                    self.ws();
                    if self.at()? != b':' {
                        return None;
                    }
                    self.i += 1;
                    let value = self.value()?;
                    members.push(Member { name, key, value });
                    self.ws();
                    match self.at()? {
                        b',' => self.i += 1,
                        b'}' => {
                            self.i += 1;
                            return Some(Node::Object(Span { start, end: self.i }, members));
                        }
                        _ => return None,
                    }
                }
            }
            b'[' => {
                let start = self.i;
                self.i += 1;
                let mut items = Vec::new();
                self.ws();
                if self.at()? == b']' {
                    self.i += 1;
                    return Some(Node::Array(Span { start, end: self.i }, items));
                }
                loop {
                    items.push(self.value()?);
                    self.ws();
                    match self.at()? {
                        b',' => self.i += 1,
                        b']' => {
                            self.i += 1;
                            return Some(Node::Array(Span { start, end: self.i }, items));
                        }
                        _ => return None,
                    }
                }
            }
            b'"' => self.string().map(Node::Scalar),
            _ => {
                let start = self.i;
                while self.i < self.s.len() && !matches!(self.s[self.i], b',' | b']' | b'}' | b' ' | b'\t' | b'\n' | b'\r') {
                    self.i += 1;
                }
                (self.i > start).then_some(Node::Scalar(Span { start, end: self.i }))
            }
        }
    }
}

/// The text (a UTF-8 byte order mark set apart) and its top value, when it is JSON whose top value is an object.
fn parse(raw: &str) -> Option<(&str, &str, Node)> {
    let (bom, text) = match raw.strip_prefix('\u{feff}') {
        Some(rest) => ("\u{feff}", rest),
        None => ("", raw),
    };
    serde_json::from_str::<Value>(text).ok()?;
    let mut scan = Scan { s: text.as_bytes(), text, i: 0 };
    let top = scan.value()?;
    matches!(top, Node::Object(..)).then_some((bom, text, top))
}

/// The spaces before `pos` on its line, when only spaces are there.
fn indent_at(text: &str, pos: usize) -> String {
    let line_start = text[..pos].rfind('\n').map_or(0, |i| i + 1);
    let before = &text[line_start..pos];
    if before.chars().all(|c| c == ' ' || c == '\t') { before.to_string() } else { String::new() }
}

fn eol(text: &str) -> &'static str {
    if text.contains("\r\n") { "\r\n" } else { "\n" }
}

/// What to put after the last of `items` (spans in `text`, inside the container that starts at `open`) to add
/// `added` (each a piece of JSON text) after it, in the container's own layout.
fn after_last(text: &str, open: usize, last: Span, added: &[String]) -> String {
    let multiline = text[open..last.start].contains('\n');
    let indent = indent_at(text, last.start);
    added
        .iter()
        .map(|a| if multiline { format!(",{}{indent}{a}", eol(text)) } else { format!(", {a}") })
        .collect()
}

fn member_text(name: &str, value: &Value) -> String {
    format!("{}: {}", json!(name), value)
}

fn hooks_value(cmd: &str, events: &[&str]) -> Value {
    let mut m = serde_json::Map::new();
    for e in events {
        m.insert((*e).to_string(), json!([group(cmd)]));
    }
    Value::Object(m)
}

/// Apply replacements ([start, end) -> text) that do not overlap.
fn apply(text: &str, mut edits: Vec<(usize, usize, String)>) -> String {
    edits.sort_by_key(|e| std::cmp::Reverse(e.0));
    let mut out = text.to_string();
    for (start, end, new) in edits {
        out.replace_range(start..end, &new);
    }
    out
}

#[derive(Debug, PartialEq)]
pub enum Installed {
    /// They were added (or an entry of ours was replaced in place).
    Added,
    /// They were there already.
    Unchanged,
}

/// Put our group for each of EVENTS into `path` (made when missing). Err: the file is not the JSON expected, or could
/// not be read or written (nothing was changed).
pub fn install_at(path: &Path, cmd: &str) -> Result<Installed, String> {
    let raw = match fs::read(path) {
        Ok(b) => String::from_utf8(b).map_err(|_| format!("{} is not UTF-8 text, so it was left as it is", path.display()))?,
        Err(e) if e.kind() == io::ErrorKind::NotFound => String::new(),
        Err(e) => return Err(format!("cannot read {} ({e})", path.display())),
    };
    let new = if raw.trim().is_empty() {
        let v = json!({"hooks": hooks_value(cmd, &EVENTS)});
        serde_json::to_string_pretty(&v).unwrap_or_default() + "\n"
    } else {
        let Some((bom, text, top)) = parse(&raw) else {
            return Err(format!("{} is not the JSON Asterism expects, so it was left as it is", path.display()));
        };
        let Node::Object(top_span, members) = &top else { unreachable!() };
        let mut edits = Vec::new();
        match members.iter().find(|m| m.name == "hooks") {
            None => {
                let added = member_text("hooks", &hooks_value(cmd, &EVENTS));
                match members.last() {
                    Some(last) => edits.push((last.value.span().end, last.value.span().end, after_last(text, top_span.start, last.key, &[added]))),
                    None => edits.push((top_span.start, top_span.end, format!("{{{added}}}"))),
                }
            }
            Some(Member { value: Node::Object(hooks_span, events), .. }) => {
                let mut missing = Vec::new();
                for e in EVENTS {
                    match events.iter().find(|m| m.name == e) {
                        None => missing.push(e),
                        Some(Member { value: Node::Array(arr, items), .. }) => {
                            let values: Vec<Value> = items
                                .iter()
                                .map(|n| serde_json::from_str(&text[n.span().start..n.span().end]).unwrap_or(Value::Null))
                                .collect();
                            let ours: Vec<usize> = (0..items.len()).filter(|&i| is_ours(&values[i])).collect();
                            if ours.iter().any(|&i| ours_command(&values[i]) == Some(cmd)) {
                                continue;
                            }
                            let g = group(cmd).to_string();
                            if let Some(&i) = ours.first() {
                                // Ours with another command (this program moved): replaced where it is.
                                let s = items[i].span();
                                edits.push((s.start, s.end, g));
                            } else if let Some(last) = items.last() {
                                let s = last.span();
                                edits.push((s.end, s.end, after_last(text, arr.start, s, &[g])));
                            } else {
                                edits.push((arr.start, arr.end, format!("[{g}]")));
                            }
                        }
                        Some(_) => {
                            return Err(format!("{} is not the JSON Asterism expects (hooks.{e} is not a list), so it was left as it is", path.display()));
                        }
                    }
                }
                if !missing.is_empty() {
                    let added: Vec<String> =
                        missing.iter().map(|e| member_text(e, &json!([group(cmd)]))).collect();
                    match events.last() {
                        Some(last) => {
                            let at = last.value.span().end;
                            edits.push((at, at, after_last(text, hooks_span.start, last.key, &added)));
                        }
                        None => edits.push((hooks_span.start, hooks_span.end, format!("{{{}}}", added.join(", ")))),
                    }
                }
            }
            Some(_) => {
                return Err(format!("{} is not the JSON Asterism expects (hooks is not an object), so it was left as it is", path.display()));
            }
        }
        if edits.is_empty() {
            return Ok(Installed::Unchanged);
        }
        format!("{bom}{}", apply(text, edits))
    };
    // What is written must read back as one group of ours per event, and as JSON at all.
    let check: Value = serde_json::from_str(new.trim_start_matches('\u{feff}')).map_err(|e| format!("internal error: {e}"))?;
    for e in EVENTS {
        let n = check["hooks"][e].as_array().map_or(0, |a| a.iter().filter(|g| ours_command(g) == Some(cmd)).count());
        if n == 0 {
            return Err(format!("internal error: the group of {e} was not written"));
        }
    }
    replace(path, new.as_bytes()).map_err(|e| format!("cannot write {} ({e})", path.display()))?;
    Ok(Installed::Added)
}

pub fn install(cmd: &str) -> Result<Installed, String> {
    install_at(&path(), cmd)
}

#[derive(Debug, PartialEq)]
pub struct Removed {
    pub path: PathBuf,
    /// A group of another tool came after one of ours: its place changed, so Codex will ask to trust it again.
    pub moved_others: bool,
}

/// Take our groups out of `path`, from every event's list, and nothing else; an event's list that only held ours
/// goes with them. Ok(None): there was nothing of ours.
pub fn remove_at(path: &Path) -> Result<Option<Removed>, String> {
    let raw = match fs::read(path) {
        Ok(b) => String::from_utf8(b).map_err(|_| format!("{} is not UTF-8 text, so it was left as it is", path.display()))?,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("cannot read {} ({e})", path.display())),
    };
    let Some((bom, text, top)) = parse(&raw) else {
        return Err(format!("{} is not the JSON Asterism expects, so Asterism's hooks in it were left as they are", path.display()));
    };
    let Node::Object(_, members) = &top else { unreachable!() };
    let Some(Member { value: Node::Object(hooks_span, events), .. }) = members.iter().find(|m| m.name == "hooks") else {
        return Ok(None);
    };
    let mut edits = Vec::new();
    let mut emptied = Vec::new();
    let mut moved_others = false;
    for ev in events {
        let Node::Array(_, items) = &ev.value else { continue };
        let ours: Vec<bool> = items
            .iter()
            .map(|n| serde_json::from_str::<Value>(&text[n.span().start..n.span().end]).is_ok_and(|v| is_ours(&v)))
            .collect();
        if !ours.contains(&true) {
            continue;
        }
        if ours.iter().all(|o| *o) {
            emptied.push(ev.name.clone());
            continue;
        }
        if let Some(first) = ours.iter().position(|o| *o) {
            moved_others |= ours[first..].contains(&false);
        }
        // The kept groups, each as its own text, joined as the first two were.
        let sep = &text[items[0].span().end..items[1].span().start];
        let kept: Vec<&str> =
            items.iter().zip(&ours).filter(|(_, o)| !**o).map(|(n, _)| &text[n.span().start..n.span().end]).collect();
        let (start, end) = (items[0].span().start, items[items.len() - 1].span().end);
        edits.push((start, end, kept.join(sep)));
    }
    if edits.is_empty() && emptied.is_empty() {
        return Ok(None);
    }
    if !emptied.is_empty() {
        // The members whose list held only ours, the same way within "hooks".
        let gone: Vec<bool> = events.iter().map(|m| emptied.contains(&m.name)).collect();
        if gone.iter().all(|g| *g) {
            edits.retain(|e| e.0 < hooks_span.start || e.1 > hooks_span.end);
            edits.push((hooks_span.start, hooks_span.end, "{}".into()));
        } else {
            let sep = &text[events[0].value.span().end..events[1].key.start];
            let (start, end) = (events[0].key.start, events[events.len() - 1].value.span().end);
            // Edits inside members that stay are made in their text first.
            let kept: Vec<String> = events
                .iter()
                .zip(&gone)
                .filter(|(_, g)| !**g)
                .map(|(m, _)| {
                    let (s, e) = (m.key.start, m.value.span().end);
                    let inner: Vec<(usize, usize, String)> = edits
                        .iter()
                        .filter(|x| x.0 >= s && x.1 <= e)
                        .map(|x| (x.0 - s, x.1 - s, x.2.clone()))
                        .collect();
                    apply(&text[s..e], inner)
                })
                .collect();
            edits.retain(|x| x.1 <= start || x.0 >= end);
            edits.push((start, end, kept.join(sep)));
        }
    }
    let new = format!("{bom}{}", apply(text, edits));
    serde_json::from_str::<Value>(new.trim_start_matches('\u{feff}')).map_err(|e| format!("internal error: {e}"))?;
    replace(path, new.as_bytes()).map_err(|e| format!("cannot write {} ({e})", path.display()))?;
    Ok(Some(Removed { path: path.to_path_buf(), moved_others }))
}

pub fn remove() -> Result<Option<Removed>, String> {
    remove_at(&path())
}

/// Whether the file holds our group for every event (read only; `status`).
pub fn present() -> bool {
    let Ok(raw) = fs::read_to_string(path()) else { return false };
    let Ok(v) = serde_json::from_str::<Value>(raw.trim_start_matches('\u{feff}')) else { return false };
    EVENTS.iter().all(|e| v["hooks"][e].as_array().is_some_and(|a| a.iter().any(is_ours)))
}

/// Replace the whole file at once, keeping the permissions it had.
fn replace(path: &Path, data: &[u8]) -> io::Result<()> {
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir)?;
    }
    let tmp = path.with_file_name(format!(
        "{}.asterism.{}.part",
        path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default(),
        std::process::id()
    ));
    fs::write(&tmp, data)?;
    if let Ok(meta) = fs::metadata(path) {
        let _ = fs::set_permissions(&tmp, meta.permissions());
    }
    fs::rename(&tmp, path).inspect_err(|_| {
        let _ = fs::remove_file(&tmp);
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const CMD: &str = "& 'C:\\Program Files\\x\\asterism.exe' hook";

    fn tmp(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("asterism-hooks-{}-{name}", crate::sys::random_hex(4).unwrap()));
        fs::create_dir_all(&dir).unwrap();
        dir.join("hooks.json")
    }

    fn groups(p: &Path, e: &str) -> Vec<Value> {
        let v: Value = serde_json::from_str(fs::read_to_string(p).unwrap().trim_start_matches('\u{feff}')).unwrap();
        v["hooks"][e].as_array().cloned().unwrap_or_default()
    }

    #[test]
    fn others_keep_every_byte_and_ours_go_last_once() {
        let p = tmp("others");
        let before = "{\r\n  \"hooks\": {\r\n    \"Stop\": [\r\n      {\r\n        \"hooks\": [ { \"type\": \"command\", \"command\": \"other.exe stop\", \"timeout\": 10.0 } ]\r\n      }\r\n    ],\r\n    \"SessionStart\": [{\"matcher\": \"*\", \"hooks\": [{\"type\":\"command\",\"command\":\"other.exe start\"}]}]\r\n  },\r\n  \"kept\": {\"as\": \"it was\"}\r\n}\r\n";
        fs::write(&p, before).unwrap();
        assert_eq!(install_at(&p, CMD).unwrap(), Installed::Added);
        assert_eq!(install_at(&p, CMD).unwrap(), Installed::Unchanged);
        let after = fs::read_to_string(&p).unwrap();
        assert!(after.contains("{ \"type\": \"command\", \"command\": \"other.exe stop\", \"timeout\": 10.0 }"), "{after}");
        assert!(after.contains("\"SessionStart\": [{\"matcher\": \"*\", \"hooks\": [{\"type\":\"command\",\"command\":\"other.exe start\"}]}]"));
        for e in EVENTS {
            let g = groups(&p, e);
            assert!(is_ours(g.last().unwrap()), "{e}: {g:?}");
            assert_eq!(g.iter().filter(|x| is_ours(x)).count(), 1);
        }
        assert_eq!(groups(&p, "Stop")[0]["hooks"][0]["command"], "other.exe stop");
        // Removed again: the file is as it was.
        let r = remove_at(&p).unwrap().unwrap();
        assert!(!r.moved_others);
        assert_eq!(fs::read_to_string(&p).unwrap(), before);
        assert_eq!(remove_at(&p).unwrap(), None);
    }

    #[test]
    fn a_missing_or_empty_file_is_made_and_a_strange_one_left_alone() {
        let p = tmp("missing");
        assert_eq!(install_at(&p, CMD).unwrap(), Installed::Added);
        for e in EVENTS {
            assert_eq!(groups(&p, e).len(), 1);
        }
        let q = tmp("strange");
        for bad in ["[1, 2]", "{ not json", "{\"hooks\": []}", "{\"hooks\": {\"Stop\": {}}}"] {
            fs::write(&q, bad).unwrap();
            assert!(install_at(&q, CMD).is_err(), "{bad}");
            assert_eq!(fs::read_to_string(&q).unwrap(), bad);
        }
        fs::write(&q, "{}").unwrap();
        install_at(&q, CMD).unwrap();
        assert_eq!(groups(&q, "SessionEnd").len(), 1);
        fs::write(&q, "\u{feff}{\"hooks\": {}}").unwrap();
        install_at(&q, CMD).unwrap();
        assert!(fs::read_to_string(&q).unwrap().starts_with('\u{feff}'));
        assert_eq!(groups(&q, "Stop").len(), 1);
        remove_at(&q).unwrap().unwrap();
        assert_eq!(fs::read_to_string(&q).unwrap(), "\u{feff}{\"hooks\": {}}");
    }

    #[test]
    fn ours_with_another_path_is_replaced_where_it_is() {
        let p = tmp("moved");
        let old = "& 'D:\\old\\asterism.exe' hook";
        install_at(&p, old).unwrap();
        // Another tool adds a group after ours.
        let mut v: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
        v["hooks"]["Stop"].as_array_mut().unwrap().push(json!({"hooks": [{"type": "command", "command": "later.exe"}]}));
        fs::write(&p, serde_json::to_string_pretty(&v).unwrap()).unwrap();
        assert_eq!(install_at(&p, CMD).unwrap(), Installed::Added);
        let g = groups(&p, "Stop");
        assert_eq!(g.len(), 2);
        assert_eq!(ours_command(&g[0]), Some(CMD), "in place, not moved");
        assert_eq!(g[1]["hooks"][0]["command"], "later.exe");
        let r = remove_at(&p).unwrap().unwrap();
        assert!(r.moved_others, "the later group's place changed");
        assert_eq!(groups(&p, "Stop").len(), 1);
        assert!(groups(&p, "SessionEnd").is_empty());
    }

    #[test]
    fn the_command_ends_with_hook() {
        let c = command(Path::new("C:\\a b\\it's\\asterism.exe"), Path::new("D:\\state home"));
        assert!(c.ends_with(" hook") && c.contains("--home"), "{c}");
        if cfg!(windows) {
            assert_eq!(c, "& 'C:\\a b\\it''s\\asterism.exe' --home 'D:\\state home' hook");
        }
    }
}
