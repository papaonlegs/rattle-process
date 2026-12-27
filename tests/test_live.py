"""Live tests: `process_tool run` (rattle_process) beside Python's `subprocess.Popen`
on the same programs, plus checks that only make sense for real processes.

Each scenario runs once through `subprocess.Popen` and once through the Rattle tool, and
compares how it ended, what it wrote, and which error stopped it from starting.
Set PROCESS_TOOL to bazel-bin/tool/process_tool. Linux only. Runs under pytest or as a
script.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

TOOL = os.environ.get("PROCESS_TOOL", "")
SH = "/bin/sh"


def rattle(argv, env=None, cwd=None, session=False, group=False, input=None, timeout_ms=None, grace_ms=None,
           head=None, tail=None, stdin=None, arg0=None, resume_ms=None, stdout=None, stderr=None):
    cmd = [TOOL, "run"]
    for k, v in (env or {}).items():
        cmd += ["--env", f"{k}={v}"]
    if cwd:
        cmd += ["--cwd", cwd]
    if session:
        cmd += ["--session"]
    if group:
        cmd += ["--group"]
    binary = isinstance(input, bytes)
    if binary:
        cmd += ["--input-stdin"]
    elif input is not None:
        cmd += ["--input", input]
    if resume_ms is not None:
        cmd += ["--resume-ms", str(resume_ms)]
    if stdout:
        cmd += ["--stdout", stdout]
    if stderr:
        cmd += ["--stderr", stderr]
    if stdin:
        cmd += ["--stdin", stdin]
    if timeout_ms is not None:
        cmd += ["--timeout-ms", str(timeout_ms)]
    if grace_ms is not None:
        cmd += ["--grace-ms", str(grace_ms)]
    if head is not None:
        cmd += ["--head", str(head)]
    if tail is not None:
        cmd += ["--tail", str(tail)]
    if arg0 is not None:
        cmd += ["--arg0", arg0]
    cmd += ["--"] + list(argv)
    # A regression in pipe scheduling must fail this test rather than hang CI.
    feed = {"input": input} if binary else {"stdin": subprocess.DEVNULL}
    out = subprocess.run(cmd, capture_output=True, check=True, timeout=30, **feed).stdout.decode()
    got = {}
    for line in out.splitlines():
        k, _, v = line.partition(" ")
        got[k] = v
    for k in ("stdout", "stderr"):
        if k in got:
            got[k] = b"" if got[k] == "-" else bytes.fromhex(got[k])
    return got


def python(argv, env=None, cwd=None, session=False, group=False, input=None, timeout_ms=None, grace_ms=None,
           head=None, tail=None, stdin=None):
    try:
        p = subprocess.Popen(
            list(argv), env=env or {}, cwd=cwd, start_new_session=session,
            process_group=0 if group else None,
            stdin=subprocess.PIPE if input is not None else (subprocess.DEVNULL if stdin == "null" else None),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as e:
        return {"error": f"exec {e.errno}"}
    timed_out = False
    try:
        out, err = p.communicate(input=input.encode() if isinstance(input, str) else input,
                                 timeout=None if timeout_ms is None else timeout_ms / 1000)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(p.pid, signal.SIGTERM)
        try:
            out, err = p.communicate(timeout=(grace_ms if grace_ms is not None else 10_000) / 1000)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            out, err = p.communicate()
    rc = p.returncode
    if head is not None:
        out = out[:head]
    if tail is not None:
        err = err[-tail:] if tail else b""
    return {"rc": rc, "timedout": "1" if timed_out else "0", "stdout": out, "stderr": err}


def same(argv, **kw):
    r = rattle(argv, **kw)
    p = python(argv, **kw)
    if "error" in p or "error" in r:
        assert p.get("error") == r.get("error"), (argv, p, r)
        return r, p
    rc = int(r["status"].split()[-1])
    assert (rc, r["timedout"], r["stdout"], r["stderr"]) == (p["rc"], p["timedout"], p["stdout"], p["stderr"]), (argv, p, r)
    return r, p


ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


def test_exit_codes_and_signals():
    for code in [0, 1, 2, 127, 255]:
        same([SH, "-c", f"exit {code}"], env=ENV)
    for sig in [signal.SIGTERM, signal.SIGKILL, signal.SIGINT, signal.SIGSEGV]:
        same([SH, "-c", f"kill -{int(sig)} $$"], env=ENV)


def test_output_and_env_order():
    env = {"ZED": "1", "PATH": "/usr/bin:/bin", "ALPHA": "two words", "EMPTY": "", "UNI": "é", "": "noname"}
    same(["/usr/bin/env"], env=env)
    same([SH, "-c", "printf '%s\\n' \"$0\" \"$@\"", "zero", "a b", "", "é", "--x"], env=ENV)
    same([SH, "-c", "echo out; echo err >&2; echo out2"], env=ENV)


def test_cwd_and_relative_program():
    d = tempfile.mkdtemp()
    try:
        script = os.path.join(d, "hello")
        with open(script, "w") as f:
            f.write("#!/bin/sh\necho hello from $(pwd)\n")
        os.chmod(script, 0o755)
        same(["/bin/pwd"], env=ENV, cwd=d)
        same(["./hello"], env=ENV, cwd=d)
        same(["hello"], env={"PATH": ""}, cwd=d)  # an empty PATH entry is the working directory
        same(["hello"], env={"PATH": ":/usr/bin"}, cwd=d)
    finally:
        shutil.rmtree(d)


def test_search_errors():
    d = tempfile.mkdtemp()
    try:
        noexec = os.path.join(d, "noexec")
        os.mkdir(noexec)
        with open(os.path.join(noexec, "prog"), "w") as f:
            f.write("#!/bin/sh\necho no\n")
        os.chmod(os.path.join(noexec, "prog"), 0o644)
        ok = os.path.join(d, "ok")
        os.mkdir(ok)
        with open(os.path.join(ok, "prog"), "w") as f:
            f.write("#!/bin/sh\necho yes\n")
        os.chmod(os.path.join(ok, "prog"), 0o755)
        afile = os.path.join(d, "afile")
        open(afile, "w").close()
        badfmt = os.path.join(d, "badfmt")
        os.mkdir(badfmt)
        with open(os.path.join(badfmt, "prog"), "wb") as f:
            f.write(b"\x7fELFgarbage")
        os.chmod(os.path.join(badfmt, "prog"), 0o755)
        for path in [
            "/nonexistent",                     # ENOENT
            f"{afile}",                         # ENOTDIR, quietly
            f"{noexec}",                        # EACCES
            f"{noexec}:{ok}",                   # EACCES, then found: runs
            f"/nonexistent:{afile}:/nowhere",   # only quiet misses: the last
            f"{noexec}:{badfmt}",               # EACCES first, then ENOEXEC: the first
            f"{badfmt}:{noexec}",
        ]:
            same(["prog"], env={"PATH": path})
        same([os.path.join(noexec, "prog")], env=ENV)
        same([os.path.join(d, "missing")], env=ENV)
        same([d], env=ENV)  # a directory: EACCES
    finally:
        shutil.rmtree(d)


def test_stdin():
    same(["/bin/cat"], env=ENV, input="piped text\n")
    same(["/bin/cat"], env=ENV, input="")
    same(["/bin/cat"], env=ENV, stdin="null")
    big = "x" * 100_000  # one argument of the tool, under MAX_ARG_STRLEN
    same([SH, "-c", "wc -c"], env=ENV, input=big)


# More than a pipe can hold, with NULs and an unaligned final write.
PAYLOAD = bytes(range(256)) * 8192 + b"end"


def test_output_before_input():
    # The child fills both pipes before reading a byte. Writing all the input
    # first (or neglecting either output) deadlocks.
    script = """
import hashlib, sys
sys.stdout.buffer.write(b'x' * 262144)
sys.stdout.buffer.flush()
sys.stderr.buffer.write(b'y' * 262144)
sys.stderr.buffer.flush()
data = sys.stdin.buffer.read()
print(hashlib.sha256(data).hexdigest(), file=sys.stderr)
"""
    got, _ = same([sys.executable, "-c", script], env=ENV, input=PAYLOAD, head=9, tail=65)
    assert got["stdout_total"] == "262144" and got["stderr_total"] == "262209", got


def test_echo_during_input_and_eof():
    # Each stream alternates many reads and writes. The last line requires EOF.
    script = """
import os
while data := os.read(0, 2048):
    os.write(1, data)
    os.write(2, data)
os.write(2, b'done')
"""
    got, _ = same([sys.executable, "-c", script], env=ENV, input=PAYLOAD, head=4097, tail=4097)
    assert int(got["stdout_total"]) == len(PAYLOAD)
    assert int(got["stderr_total"]) == len(PAYLOAD) + 4


def test_early_input_close_still_drains_outputs():
    script = "import os; os.close(0); os.write(1, b'out'); os.write(2, b'err'); raise SystemExit(7)"
    got, _ = same([sys.executable, "-c", script], env=ENV, input=PAYLOAD)
    assert got["status"] == "E 7 7" and got["stdout"] == b"out" and got["stderr"] == b"err"


def test_input_after_outputs_close():
    script = "import os, sys; os.close(1); os.close(2); raise SystemExit(len(sys.stdin.buffer.read()) % 256)"
    got, _ = same([sys.executable, "-c", script], env=ENV, input=PAYLOAD)
    assert got["status"] == "E 3 3"
    got = rattle(["/bin/cat"], input=PAYLOAD, stdout="null", stderr="null")
    assert got["status"] == "E 0 0"


def test_stalled_input_times_out():
    got = rattle([sys.executable, "-c", "import time; time.sleep(60)"], env=ENV,
                 input=PAYLOAD, timeout_ms=300, session=True)
    assert got["timedout"] == "1" and got["term"] == "ok" and got["status"].startswith("S 15"), got


def test_resume_partial_input_without_replay():
    script = """
import hashlib, os, sys, time
os.write(1, b'before')
os.write(2, b'error')
time.sleep(1.5)
print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())
"""
    argv = [sys.executable, "-c", script]
    got = rattle(argv, env=ENV, input=PAYLOAD, timeout_ms=500, resume_ms=10000)
    assert got["timedout"] == "1" and "term" not in got, got
    assert 0 < int(got["remaining"]) < len(PAYLOAD), got
    expected = python(argv, env=ENV, input=PAYLOAD)
    assert got["status"] == "E 0 0"
    assert (got["stdout"], got["stderr"]) == (expected["stdout"], expected["stderr"])


def test_empty_input_closes_pipe_and_missing_pipe_rejects_data():
    same(["/bin/cat"], input=b"")
    assert rattle(["/bin/true"], input=b"data", stdin="null")["status"] == "error"


def test_big_output_is_bounded():
    # 50 MB on stdout and 5 MB on stderr; keep the first 400,000 and the last 3,000.
    cmd = [SH, "-c", "head -c 50000000 /dev/zero | tr '\\0' a; head -c 5000000 /dev/zero | tr '\\0' b >&2; echo END >&2"]
    r, p = same(cmd, env=ENV, head=400_000, tail=3000)
    assert r["stdout_total"] == "50000000" and r["stderr_total"] == "5000004", r


def test_closes_other_descriptors():
    # The child sees only 0, 1 and 2 (and the descriptor `ls` opens to list them).
    r, p = same([SH, "-c", "ls /proc/self/fd | wc -l"], env=ENV)


def test_session_and_group():
    cmd = [SH, "-c", "ps -o pid=,pgid=,sid= -p $$"]
    for runner in (rattle, python):
        pid, pgid, sid = runner(cmd, env=ENV, session=True)["stdout"].split()
        assert pid == pgid == sid, (runner, pid, pgid, sid)
        pid, pgid, sid = runner(cmd, env=ENV, group=True)["stdout"].split()
        assert pid == pgid and sid != pid, (runner, pid, pgid, sid)
        pid, pgid, sid = runner(cmd, env=ENV)["stdout"].split()
        assert pid != pgid, (runner, pid, pgid, sid)


def alive_in_group(pgid: int) -> list[str]:
    out = subprocess.run(["ps", "-eo", "pid=,pgid=,stat=,comm="], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if l.split()[1] == str(pgid) and not l.split()[2].startswith("Z")]


def test_timeout_kills_the_whole_group():
    # A shell that starts three sleepers (one of them ignoring SIGTERM) and waits.
    script = "trap '' TERM; (trap '' TERM; sleep 300) & sleep 300 & (sleep 300 &) ; echo started; wait"
    t0 = time.monotonic()
    r = rattle([SH, "-c", script], env=ENV, session=True, timeout_ms=700, grace_ms=500)
    took = time.monotonic() - t0
    assert r["timedout"] == "1" and r["term"] == "ok" and r["kill"] == "ok", r
    assert r["stdout"] == b"started\n", r
    assert r["status"].startswith("S 9"), r
    time.sleep(0.3)
    assert alive_in_group(int(r["pid"])) == [], alive_in_group(int(r["pid"]))
    assert took < 5, took
    p = python([SH, "-c", script], env=ENV, session=True, timeout_ms=700, grace_ms=500)
    assert (p["rc"], p["timedout"], p["stdout"]) == (-9, "1", b"started\n"), p


def test_timeout_term_is_enough():
    r = rattle([SH, "-c", "sleep 300 & sleep 300; echo never"], env=ENV, session=True, timeout_ms=300)
    assert r["timedout"] == "1" and "kill" not in r and r["status"].startswith("S 15"), r
    time.sleep(0.3)
    assert alive_in_group(int(r["pid"])) == []


def test_errors_before_start():
    # A working directory that can't be entered: both report its errno (Python names
    # the directory in its message; rattle_process reports it as `Exec`).
    same(["/bin/true"], env=ENV, cwd="/nonexistent-dir")
    same(["/bin/true"], env=ENV, cwd="/etc/passwd")
    # argv[0] other than the program's name.
    r = rattle([SH, "-c", "echo $0"], env=ENV, arg0="renamed")
    assert r["stdout"] == b"renamed\n", r


if __name__ == "__main__":
    if not TOOL:
        sys.exit("set PROCESS_TOOL")
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name}: ok")
            n += 1
    print(f"all {n} live tests pass")
