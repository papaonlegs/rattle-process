"""Differential tests: rattle_process_core against CPython itself.

Each case asks `process_tool diff` and asks the Python standard library the same,
then compares byte for byte:

- `cand`: the files `subprocess.Popen` tries, as `_execute_child` computes them
  (`os.get_exec_path(env)` and `os.path.join`, the real functions).
- `decode`: `os.WIFEXITED` ... `os.WIFCONTINUED` and the `returncode` that
  `Popen._handle_exitstatus` sets.
- `entry`: the environment entry `_execute_child` builds, or its `ValueError`.
- `keep`: `out[:n]` and `err[-n:]` of everything pushed.
- `pollms`, `search`, `sig`: the rules written out from CPython's C sources
  (`_posixsubprocess.c`) and glibc's `sigset_t`, which Python can't call directly.

Set PROCESS_TOOL to bazel-bin/tool/process_tool. Runs under pytest or as a script.
"""

from __future__ import annotations

import math
import os
import random
import subprocess
import sys

TOOL = os.environ.get("PROCESS_TOOL", "")


def h(b: bytes) -> str:
    return b.hex() or "-"


def tool(lines: list[str]) -> list[str]:
    out = subprocess.run([TOOL, "diff"], input=("\n".join(lines) + "\n").encode(), capture_output=True, check=True)
    answers = out.stdout.decode().split("\n")[:-1]
    assert len(answers) == len(lines), (len(answers), len(lines))
    return answers


def check(cases: list[tuple[str, str]]) -> int:
    got = tool([c for c, _ in cases])
    bad = [(c, want, g) for (c, want), g in zip(cases, got) if want != g]
    for c, want, g in bad[:10]:
        print("MISMATCH", c, "python:", want, "rattle:", g)
    assert not bad, f"{len(bad)} of {len(cases)} differ"
    return len(cases)


# --- where to look ------------------------------------------------------------------

def py_candidates(program: bytes, path: bytes | None) -> list[bytes]:
    env = {} if path is None else {"PATH": os.fsdecode(path)}
    executable = program
    if os.path.dirname(executable):
        return [executable]
    return [os.path.join(os.fsencode(d), executable) for d in os.get_exec_path(env)]


def test_candidates():
    rng = random.Random(1)
    alphabet = [b"a", b"b", b"/", b":", b".", b"-", b" ", b"\xc3\xa9", b"x"]
    programs = [b"ls", b"claude", b"./x", b"/bin/sh", b"a/b", b"", b"..", b"x y"]
    paths = [None, b"", b":", b"::", b"/bin", b"/bin/", b"/bin:/usr/bin", b":/bin", b"/bin:", b"/a//b/:c", b"rel:../up"]
    for _ in range(400):
        programs.append(b"".join(rng.choice(alphabet) for _ in range(rng.randint(0, 6))))
        paths.append(b"".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12))))
    cases = []
    for p in programs:
        for q in rng.sample(paths, 12) + [None, b""]:
            want = ",".join(h(c) for c in py_candidates(p, q))
            cases.append((f"cand {h(p)} {'none' if q is None else h(q)}", want))
    return check(cases)


# --- wait statuses ------------------------------------------------------------------

def py_returncode(sts: int) -> int:
    # Popen._handle_exitstatus
    if os.WIFSTOPPED(sts):
        return -os.WSTOPSIG(sts)
    try:
        return os.waitstatus_to_exitcode(sts)
    except ValueError:
        return 0  # WIFCONTINUED: Python has no returncode for it


def py_decode(sts: int) -> str:
    if os.WIFEXITED(sts):
        head = f"E {os.WEXITSTATUS(sts)}"
    elif os.WIFSIGNALED(sts):
        head = f"S {os.WTERMSIG(sts)} {1 if os.WCOREDUMP(sts) else 0}"
    elif os.WIFSTOPPED(sts):
        head = f"T {os.WSTOPSIG(sts)}"
    else:
        assert os.WIFCONTINUED(sts), sts
        head = "C"
    return f"{head} {py_returncode(sts)}"


def test_decode():
    statuses = list(range(0, 0x10000))
    rng = random.Random(2)
    statuses += [rng.randint(0, 0x7FFFFFFF) for _ in range(5000)]
    cases = []
    for s in statuses:
        # Python's macros take an int; only statuses Linux can give matter, but any
        # 31-bit value must decode the same way.
        try:
            want = py_decode(s)
        except AssertionError:
            continue
        cases.append((f"decode {s}", want))
    return check(cases)


# --- environment entries ------------------------------------------------------------

def py_entry(k: bytes, v: bytes) -> str:
    # _execute_child: `if b'=' in k: raise ValueError(...)`, then fork_exec refuses an
    # embedded null byte in any entry.
    if b"=" in k:
        return "name="
    if b"\0" in k:
        return "name0"
    if b"\0" in v:
        return "value0"
    return h(k + b"=" + v + b"\0")


def test_entries():
    rng = random.Random(3)
    alphabet = [b"A", b"=", b"\0", b"x", b"_", b"\xff", b" "]
    cases = []
    for _ in range(3000):
        k = b"".join(rng.choice(alphabet) for _ in range(rng.randint(0, 5)))
        v = b"".join(rng.choice(alphabet) for _ in range(rng.randint(0, 5)))
        cases.append((f"entry {h(k)} {h(v)}", py_entry(k, v)))
    return check(cases)


# --- keeping head and tail -----------------------------------------------------------

def test_keep():
    rng = random.Random(4)
    cases = []
    for _ in range(3000):
        how = rng.choice(["head", "tail", "all", "none"])
        n = rng.randint(0, 40)
        chunks = [bytes(rng.randrange(256) for _ in range(rng.randint(0, 30))) for _ in range(rng.randint(0, 6))]
        whole = b"".join(chunks)
        kept = {"head": whole[:n], "tail": whole[-n:] if n else b"", "all": whole, "none": b""}[how]
        line = f"keep {how} {n}" + "".join(" " + h(c) for c in chunks)
        cases.append((line, f"{h(kept)} {len(whole)}"))
    return check(cases)


# --- rules written from C ------------------------------------------------------------

def py_search(errors: list[int]) -> int:
    # _posixsubprocess.c, child_exec: try each file; remember the first errno that
    # isn't ENOENT or ENOTDIR; report it, or else the last errno.
    saved = 0
    last = 0
    for e in errors:
        last = e
        if e not in (2, 20) and saved == 0:
            saved = e
    return saved or last


def test_rules():
    rng = random.Random(5)
    cases = []
    for _ in range(2000):
        errs = [rng.choice([2, 20, 13, 8, 26, 40, 36, 1]) for _ in range(rng.randint(1, 5))]
        cases.append((f"search {','.join(map(str, errs))}", str(py_search(errs))))
    for ns in [0, 1, 999_999, 1_000_000, 1_000_001, 2_147_483_647_000_000, 2_147_483_648_000_000, 2**64 - 1]:
        want = min(math.ceil(ns / 1_000_000) if ns < 2**53 else -(-ns // 1_000_000), 2**31 - 1)
        cases.append((f"pollms {ns}", str(want)))
    for _ in range(500):
        ns = rng.randint(0, 2**64 - 1) if rng.random() < 0.5 else rng.randint(0, 10**10)
        cases.append((f"pollms {ns}", str(min(-(-ns // 1_000_000), 2**31 - 1))))
    for _ in range(500):
        sigs = [rng.randint(-2, 70) for _ in range(rng.randint(1, 6))]
        word = 0
        for s in sigs:
            if 1 <= s <= 64:
                word |= 1 << (s - 1)
        if word >= 2**63:
            word -= 2**64
        cases.append((f"sig {','.join(map(str, sigs))}", str(word)))
    return check(cases)


if __name__ == "__main__":
    if not TOOL:
        sys.exit("set PROCESS_TOOL")
    total = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            n = fn()
            print(f"{name}: {n} cases agree")
            total += n
    print(f"all {total} cases agree")
