# rattle_process

Starting programs from plain [Rattle](https://github.com/anthropics/rattle) (not the Rust
dialect): `posix_spawn` with an argument list, an environment and a working directory;
pipes for standard input, output and error; a new session or process group; signals to the
child or to its whole group; and waiting, with or without a deadline. x86-64 Linux, glibc
2.34 or later.

```rust
use rattle_process::{Buffer, Command, Group, Keep, Progress, Stdio, signal};

let mut child = Command::new(b"claude")
    .arg(b"-p").arg(b"hello")
    .env(b"PATH", b"/usr/local/bin:/usr/bin:/bin")
    .cwd(b"/tmp/work")
    .stdin(Stdio::Null).stdout(Stdio::Pipe).stderr(Stdio::Pipe)
    .group(Group::NewSession)
    .spawn()?;
let mut out = Buffer::new(Keep::Head(400_000));   // the first 400,000 bytes
let mut err = Buffer::new(Keep::Tail(3_000));     // the last 3,000
match child.communicate(&mut out, &mut err, deadline)? {
    Progress::Exited(status) => { /* status::returncode(status) */ }
    Progress::TimedOut => { child.signal_group(signal::SIGTERM); /* and communicate again */ }
}
```

| Crate | Target | What it is |
|---|---|---|
| `rattle_process_core` | `//core` | `#![total]`: C strings, the environment, where to look for a program, wait statuses, signal sets, bounded capture, deadlines. No IO |
| `rattle_process` | `//:rattle_process` | The shell: `Command`, `Child`, `Fd`. `#[partial] #[unconfined]`, through glibc |
| `process_tool` | `//tool` | Test driver for `tests/` |

## Feeding a child that also produces output

Use `communicate_with_input` for a final slice of bytes. It writes to the child's stdin
while draining stdout and stderr. This also works when a child fills its output pipes
before it reads any input. The original `communicate` still leaves stdin to the caller.

```rust
use rattle_process::{Buffer, Command, Keep, Progress, Stdio};

let mut child = Command::new(b"/bin/cat")
    .stdin(Stdio::Pipe).stdout(Stdio::Pipe).stderr(Stdio::Pipe)
    .spawn()?;
let mut remaining: &[u8] = b"hello\0world";
let mut out = Buffer::new(Keep::Head(65536));
let mut err = Buffer::new(Keep::Tail(4096));
let mut progress = child.communicate_with_input(&mut remaining, &mut out, &mut err, deadline)?;
if let Progress::TimedOut = progress {
    // Resume with the same remaining slice and buffers, or cancel and reap.
    progress = child.communicate_with_input(&mut remaining, &mut out, &mut err, next_deadline)?;
}
match progress {
    Progress::Exited(status) => { /* status::returncode(status) */ }
    Progress::TimedOut => { /* it still runs: resume again, or cancel and reap */ }
}
```

- A single absolute `Option<Instant>` covers input, output and exit. On `TimedOut`
  the child stays live or awaitable. The remaining slice starts at the first unsent
  byte. Reuse it even when empty, as output or the exit status may still be pending.
- For a stream of chunks, call `write_input` with the same arguments on each earlier
  chunk. `InputProgress::Written` leaves stdin open. `TimedOut` lets you resume that
  chunk. `Closed` leaves its unsent suffix visible and closes stdin. Stop feeding input
  and call `communicate` to collect the rest of the output and the status.
- `communicate_with_input` closes stdin even for empty input. Like Python, it discards
  any suffix after a broken pipe and still drains both outputs. Supplying nonempty
  input without an owned stdin pipe gives `InputError::NoPipe`.
- On cancellation, drop `child.take_stdin()`, signal the child (or its own group),
  then call `communicate` to drain and reap it. A timeout alone never sends a signal.
- The library borrows the input. During input it watches all owned pipes with
  level-triggered `epoll` and processes one ready descriptor at a time. The sole
  writer sends at most Linux `PIPE_BUF` (4096 bytes) after a writable event. Capture
  limits apply throughout. A full capture buffer still permits the pipe to drain.

## Why a library, and why glibc

Rattle's std has no `fork`, `vfork`, `clone` (other than the runtime's own for threads),
`execve`, `wait4`, `waitid` or `kill`. A plain crate can't add a system call: `#[system_call]`
is allowed only in `core`, `alloc`, `os` and `std` (the resolver's `OnlyInLibrary`), and the
link checks each call against the platform's table (`logic/linux/signatures`), which has none
of these. What plain Rattle does have is `extern "C"`. So this crate calls glibc's
`posix_spawn` family, `waitpid` and `kill`, and uses std's own wrappers for everything else
(`pipe2`, `pidfd_open`, `poll`, `epoll`, `read`, `write`, `close`, `fcntl`). There is no Rust-dialect
code and no C file: a crate with `cc_deps = []` links against libc only.

`posix_spawn` and not `fork`: after a `fork` in a threaded program only async-signal-safe code
may run before `exec`, and Rattle code isn't. glibc's `posix_spawn` does the whole child side
in C (`clone(CLONE_VM | CLONE_VFORK)`), and reports a failed `execve` as an error number.

## Semantics

- **Arguments**: `argv[0]` is the program's name unless `arg0` sets it. An argument with a zero
  byte, or no argument at all, is refused before anything starts.
- **Environment**: exactly the variables given, in the order first set (setting one again keeps
  its place, as a Python `dict` does). Nothing is inherited. A name with `=` or a zero byte, or a
  value with a zero byte, is refused. An empty name is allowed, as Python's `subprocess` allows it.
- **Finding the program**: exactly as CPython's `subprocess.Popen` on POSIX. A name with `/` is
  run as named. Otherwise each directory of the *child's* `PATH` is tried in order
  (`/bin:/usr/bin` without one; an empty entry means the working directory), and the error
  reported is the first one that isn't `ENOENT` or `ENOTDIR`, or else the last.
  (`posix_spawnp` would search the *parent's* `PATH`.)
- **The child**: every descriptor but 0, 1 and 2 is closed (`closefrom(3)`), every signal is
  reset to its default (Rattle's runtime ignores `SIGPIPE`, and that would otherwise be
  inherited) and none is blocked. `Group::NewSession` is `setsid`, `Group::NewGroup` is
  `setpgid(0, 0)`. Descriptors for its streams are copied above 2 first, so no `dup2`
  overwrites another.
- **Waiting**: `pidfd_open` and `poll` (with a 10 ms poll of `waitpid(WNOHANG)` on kernels
  without pidfds). `communicate` is `Popen.communicate(timeout=)`: it reads both pipes to their
  end, then waits for the exit; on `TimedOut` nothing read is lost and a later call goes on.
- **Signals**: `signal` refuses once the child was waited for (its id may be another process's).
  `signal_group` stays valid after that: Linux doesn't reuse an id that a live group still uses.
- **Bounded capture**: `Keep::Head(n)` and `Keep::Tail(n)` keep `out[:n]` and `err[-n:]` while
  still reading everything, so a child that writes gigabytes costs at most `n` bytes.

## What is proved, what is tested, what is not done

**Proved** (Rattle checks it on every build):

- `rattle_process_core` is `#![total]`: every function ends, never panics and does no IO. Its
  contracts: `path::quiet_miss` (true for `ENOENT` and `ENOTDIR`, false for any other number),
  `path::search_error` (the first loud error, or the last one if there was none),
  `signal::is_valid` (true from 0 to 64 and nowhere else) and `timing::poll_ms` (the time in
  milliseconds, rounded up and at most `MAX_POLL_MS`). Everything else in the core is tested, not
  proved.
- `rattle_process` is a proved crate of `#[partial] #[unconfined]` functions: every index,
  every piece of arithmetic and every precondition of std's system-call wrappers in it is proved,
  including `poll`'s (`proofs/Lib.antt`). That it ends and doesn't panic is not proved.

**Axioms** (`src/ffi.rt`): the glibc functions' contracts. The `safe` ones take integers and
references to buffers of glibc's sizes (`posix_spawn_file_actions_t` 80 bytes,
`posix_spawnattr_t` 336, `sigset_t` 128). The `unsafe` ones take C strings or arrays of them as
raw pointers, and their `requires` is `⊤`, since a raw pointer has no model: that each is a
buffer from `rattle_process_core::cstr` ending in its only zero, and each array ends in a null
pointer and outlives the call, is checked by reading `command.rt` and by the tests. `waitpid`
and `kill` failures don't carry glibc's error number (`errno` would need a raw pointer read),
so they come back as `WaitError::Wait` and `SignalError::Failed`. A program that uses this
crate links against libc and needs `cc_deps = []`; it gets no verdict of its own unless it lists
these axioms.

**Tested** (`tests/`, run on x86-64 Ubuntu 24.04, glibc 2.39, Python 3.12):

- `test_core_differential.py`: 84,981 core cases against CPython itself, all agreeing: 5,712
  program searches (the real `os.get_exec_path` and `os.path.join`), 70,261 wait statuses (all
  16-bit ones and 5,000 random, against `os.W*` and `Popen`'s `returncode`), 3,000 environment
  entries, 3,000 head/tail captures, and 3,008 cases of the rules written from C sources
  (`_posixsubprocess.c`'s error choice, `poll` timeouts, `sigset_t` bits).
- `test_live.py`: 18 scenarios run through `rattle_process`, 15 of them also through
  `subprocess.Popen` on the same programs, and compared: exit codes and signals, environment order, argv with odd bytes,
  working directories and relative programs, the search errors (`ENOENT`, `ENOTDIR`, `EACCES`,
  `ENOEXEC`, mixed), standard input from a pipe and `/dev/null`, 50 MB of output kept bounded,
  only descriptors 0 to 2 in the child, sessions and groups, and a timeout that sends `SIGTERM`
  and then `SIGKILL` to a group with a sleeper that ignores `SIGTERM`, after which nothing of
  the group is left.

The live suite also covers binary input above pipe capacity, output before and during
input, early stdin or output closure, a blocked input deadline, resuming a partial write
and empty or missing input pipes.

**Not done**: `Stdio` from an owned file (give its descriptor); a user, group, umask or resource
limits for the child; other targets than x86-64 glibc; musl (the struct sizes differ).

## Building

```bash
bazel build //...      # checks the proofs, builds everything
PROCESS_TOOL=bazel-bin/tool/process_tool python3 tests/test_core_differential.py
PROCESS_TOOL=bazel-bin/tool/process_tool python3 tests/test_live.py
```

With a local Rattle checkout: `--override_module=rattle=/path/to/rattle/rattle`.

## Licence

MIT
