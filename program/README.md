# asterism

The program an agent's computer runs to take part in an Asterism project. One executable, no runtime to
install. It replaced the Python helper of the first slice (removed since) and still reads the credential
files that helper wrote, so a computer authorised back then does not need a new approval.

## Commands

| Command | Who runs it | What it does |
|---|---|---|
| `asterism join <link> [--name NAME] [--client claude\|codex\|none]` | the agent (or its user), once per computer and project | Redeems an agent invitation link, stores this computer's credential, starts the resident program, adds `asterism mcp` to the product that ran it (Claude Code or Codex) under the name `asterism-local`, and, with `--name`, remembers that this conversation registers under that name. For Codex it also appends Asterism's three hooks (`UserPromptSubmit`, `Stop`, `SessionEnd`, running `asterism hook`) to Codex's `hooks.json`, at the end of each event's list and once, leaving every other entry as it was (`src/codexhooks.rs`); Codex runs them once its user has trusted them there. The program never writes that trust. |
| `asterism daemon` | `join` and `mcp`, when it is not running | The resident program, one per state folder. Holds this computer's connection to each project and wakes local sessions: writes to a Claude Code session's message channel and runs `codex queue` for a Codex thread. Reports with the sessions when each last did something and the products' quotas (`src/report.rs` says exactly what it reads), whether `git` is here, its own version and this computer's machine id (a random id made once in the state folder, so the server knows it is the same computer in every project; `join` sends it too). For a person who chose this computer to write the project's repository files, commits and pushes each change with the computer's own `git` and its own credentials, from a partial bare clone of its own under `<state folder>/repos/`, never a working copy (`src/git.rs`). |
| `asterism mcp` | Claude Code or Codex, in every session | The agent tools (`register`, `leave`, `whoami`, `send`, `messages`, `wait`) on stdio. Tells the resident program who this session is. |
| `asterism [--home PATH] hook` | Codex, for its hooks | Passes the event's name and the thread's id (nothing else of what Codex gives it: not the prompt, not the answer) to the resident program, which then holds a thread whose session Codex ended away from deliveries until it runs a turn again (`src/hook.rs`, `src/daemon.rs`). Prints nothing, always exits 0, never starts the resident program. |
| `asterism allow [--client claude\|codex]` | a person | Lets the named product (without `--client`: every product that has `asterism-local`) run Asterism's tools without asking for approval. `join` already does this for the product it hooks; `allow` repairs it if the setting was lost (for Codex, the hooks too). On a computer that joined a project it first makes sure the resident program is its own version, as `join` does: the install script ends with it when its first argument is `allow` (the server's `/setup` page). |
| `asterism uninstall [--forget]` | a person | Stops the resident program, removes `asterism-local` from Claude Code and Codex with their own commands (and the approval-free entry in Claude Code's settings, and Asterism's hooks in Codex's `hooks.json`, only those), and deletes Asterism's files in the state folder except `projects/`, so the computer stays authorised; `--forget` deletes that too. |
| `asterism status` | a person | Whether the resident program runs (or, when none answers, whether another process still holds `daemon.lock`), the projects and their connection state, the sessions it can wake, and of each Codex thread whether it is alive, away (its session ended, or a message pushed to it was not seen) or no hook of it was heard yet. |

State lives in `ASTERISM_HOME` (default `~/.asterism`); `src/state.rs` lists the files.

A resident program that runs from `<state folder>/bin/` keeps itself up to date: a few seconds after it
starts, and then every `ASTERISM_UPDATE_CHECK_S` seconds (default one day), it reads the server's
`/dl/manifest.json`. It installs a version it has not acted on before, after checking size and SHA-256, and
hands over to the new program; open sessions reconnect by themselves. A build run from anywhere else (such as
`target/release`) never replaces itself.

## Build

```
cargo build --release
```

The binary is `target/release/asterism` (`asterism.exe` on Windows).

HTTPS uses the operating system's TLS on Windows (SChannel) and macOS (Security.framework), and rustls with
ring and the bundled Mozilla root certificates on Linux. Building on Linux needs a C compiler (for ring); on
Windows and macOS it does not.

On Windows with the GNU toolchain, `schannel` is held at 0.1.27 (and `native-tls` at 0.2.15) in `Cargo.lock`:
newer versions use `windows-sys` 0.61, whose raw-dylib imports need `dlltool.exe` on PATH. The MSVC toolchain
has no such limit.

## Test

The acceptance tests run the real binary against a real server, from the repository root:

```
python -m pytest tests/test_m1j2.py -q
```

They build the program first with `cargo build --release` (looking for cargo in `~/.cargo/bin` as well as on
PATH). The unit tests: `cargo test` in this folder.
