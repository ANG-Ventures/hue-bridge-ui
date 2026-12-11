"""The agent step of .github/workflows/factory-worker.yml: run the coding agent once, bounded.

The job extracts this file from the workflow's own commit (`git show $GITHUB_SHA:factory/agent_run.py`) before the
agent starts, so a branch cannot replace it. It:

- builds the agent's environment from nothing: no variable of the job reaches the agent except the fixed list in
  `agent_env` (no GH_TOKEN, GITHUB_TOKEN, ACTIONS_* or anything else the runner sets);
- puts the agent behind an OS boundary, because it runs as the runner's uid:
  - Landlock: it can read the system dirs (`SYSTEM_RO`) and its inputs, read and write only its work tree, `--out`
    and `--scratch`, and cannot signal, ptrace or read the environment of any process outside the sandbox. So it
    cannot reach the runner's credentials (`/actions-runner`), its file-command files under `$RUNNER_TEMP`
    (GITHUB_ENV, GITHUB_PATH), the job's checkout or a later step's token;
  - a network namespace of its own with only loopback: no TCP or UDP leaves it. Its processes may bind and connect
    on that private loopback (127.0.0.1, ::1) as they like, so an issue's tests can listen there;
    the runner's own loopback is in another namespace and out of reach. The relay gate is reached through
    a forwarder on 127.0.0.1:<gate port> inside (this file, `--inside`) that asks, over a socketpair it inherits,
    for each connection; the forwarder outside connects to the gate and nowhere else, at most RELAY_MAX_CONNS at a
    time, and passes the connection back as an fd;
  - seccomp: socket(AF_UNIX), and socketpair(AF_UNIX) of any type but SOCK_STREAM, fail, so nothing in the sandbox
    can reach a unix socket by path (Landlock mediates neither a connect nor a datagram sent to one); prlimit64 works
    only on the caller itself (pid 0), so the agent cannot change a limit of this process; SysV IPC calls
    fail, so it cannot attach a segment of the runner's (the IPC namespace is the container's).
  No Landlock (ABI < 6), or no namespace, or this script started as root: the agent does not start, the run is a crash;
- puts `--pyenv` (the job's pinned pytest venv, read-only) first on the agent's PATH, so `python3 -m pytest` works;
- starts Claude Code headless against that forwarder, with the worker prompt and the build rules (factory/build_rules.md)
  appended to its system prompt;
- is a child subreaper, so every process the agent starts stays its descendant even after `setsid` or a double
  fork: when the agent exits, and at the wall limit (SIGTERM to the group, SIGKILL after GRACE_S), every descendant
  is killed before this script reads anything the agent wrote;
- hands the agent's commits to the job as a git bundle that a second sandboxed process makes from the work tree
  (`--handoff`), so the job never runs git against the agent's repository and gets only what the sandbox could see;
- accepts the agent's `$FACTORY_OUT/result.json` (a regular file, never a symlink or a fifo) only as outcome
  `success`, or `blocked` with a non-empty question, and then writes the job's result (`$RESULT`). Anything else
  (another outcome, no file, bad JSON, the wall limit) writes nothing: the job's result step turns that into `crashed`;
- copies the regular files at the top of `--out` (never through a symlink) to `--art`, the only directory the job
  uploads. `--out` is pinned by a directory fd opened before the agent starts.

It exits 0 whatever the agent did, so the job still collects and pushes the agent's commits. Every line it prints
is a constant: no input, path or agent output reaches the log.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

GRACE_S = 30
CONNECT_TIMEOUT_S = 30                      # connecting to the gate only; a response may take as long as it takes
BUNDLE_WALL_S = 600
PLACEHOLDER_KEY = "relay-gate-takes-no-key"   # not a secret: the gate drops it, the relay needs no credential
PROMPT = ("Do the one factory job described by the files in $FACTORY_IN, following your system prompt. "
          "Your last act is writing $FACTORY_OUT/result.json.")
SUMMARY_MAX = 2000
QUESTION_MAX = 1000
ART_MAX_FILES = 20
ART_MAX_BYTES = 50 * 1024 * 1024
STAGE_FIRST = ("pr_body.md", "verdicts.txt", "transcript.jsonl")   # worker_prompt.md's outputs, then the transcript
HANDOFF_MAX_BYTES = 2 * 1024 ** 3
RELAY_MAX_CONNS = 64                        # open relay connections at once; more wait (threads and fds outside)

# what the agent may read (and run) besides its own dirs; never `/`, `/opt`, `/tmp`, `/run` or `$RUNNER_TEMP`
SYSTEM_RO = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/proc", "/sys")
DEVICES_RW = ("/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom", "/dev/tty")

# Landlock (include/uapi/linux/landlock.h); the syscall numbers are the same on every architecture
_SYS_CREATE, _SYS_ADD, _SYS_RESTRICT = 444, 445, 446
_CREATE_VERSION = 1
_RULE_PATH = 1
FS_EXECUTE, FS_WRITE, FS_READ, FS_READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
FS_TRUNCATE, FS_IOCTL_DEV = 1 << 14, 1 << 15
FS_ALL = (1 << 16) - 1                      # every fs right up to ABI 5 (REFER, TRUNCATE, IOCTL_DEV included)
FS_FILE = FS_EXECUTE | FS_WRITE | FS_READ | FS_TRUNCATE | FS_IOCTL_DEV   # the rights a non-directory can carry
FS_RO = FS_EXECUTE | FS_READ | FS_READ_DIR
SCOPE_ABSTRACT_UNIX, SCOPE_SIGNAL = 1 << 0, 1 << 1
MIN_ABI = 6                                 # 6: signal and abstract-socket scoping
_PR_SET_NO_NEW_PRIVS, _PR_SET_CHILD_SUBREAPER = 38, 36
_CLONE_NEWUSER, _CLONE_NEWNET = 0x10000000, 0x40000000
_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER = 22, 2
# seccomp: socket(AF_UNIX, ...) fails with EPERM in the sandbox, so no process in it can connect() to a pathname unix
# socket (Landlock does not mediate that connect); socketpair(AF_UNIX, t) fails too unless t is SOCK_STREAM, because an
# unbound datagram end can sendto() any pathname socket. The relay is reached through fds passed in, never by path.
# prlimit64: only on the caller itself (pid 0). The agent shares the runner's uid, so without this it could
# lower a limit of this supervisor (RLIMIT_NOFILE) and turn its run into a crash; Landlock does not mediate prlimit.
# SysV IPC (shm*, sem*, msg*): the agent shares the runner container's IPC namespace and uid, so it
# could attach a 0600 segment of the runner and write it. A private IPC namespace is refused there (the pool's seccomp
# lets an unprivileged uid unshare USER|NET only: unshare(USER|NET|IPC) is EPERM), so the calls fail here.
_AUDIT_ARCH, _SYS_SOCKET, _SYS_SOCKETPAIR, _SYS_PRLIMIT64 = {
    "x86_64": (0xC000003E, 41, 53, 302), "aarch64": (0xC00000B7, 198, 199, 261)}.get(os.uname().machine, (0, 0, 0, 0))
_SYSV_RANGES = {"x86_64": ((29, 31), (64, 71), (220, 220)),     # shmget..shmctl, semget..msgctl, semtimedop
                "aarch64": ((186, 197),) * 3}.get(os.uname().machine, ((0, 0),) * 3)   # msgget..shmdt
_AF_UNIX, _SOCK_STREAM, _SOCK_TYPE_MASK, _X32_BIT = 1, 1, 0xF, 0x40000000
_RET_ALLOW, _RET_EPERM = 0x7FFF0000, 0x00050000 | 1


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def _seccomp_prog():
    """(fprog, its buffer): deny socket(AF_UNIX), socketpair(AF_UNIX) but SOCK_STREAM, prlimit64 on any pid but 0
    (the caller), SysV IPC, x32 syscalls and any other arch; allow everything else."""
    if not _AUDIT_ARCH:
        raise SandboxError("unknown arch")
    ld, jeq, jge, jgt, and_, ret = 0x20, 0x15, 0x35, 0x25, 0x54, 0x06
    (a0, b0), (a1, b1), (a2, b2) = _SYSV_RANGES
    ins = [(ld, 0, 0, 4), (jeq, 0, 21, _AUDIT_ARCH),          # 0-1 arch, else deny (23)
           (ld, 0, 0, 0), (jge, 19, 0, _X32_BIT),             # 2-3 nr; x32 -> deny (23)
           (jge, 0, 1, a0), (jgt, 0, 17, b0),                 # 4-5 a0 <= nr <= b0 -> deny (23)
           (jge, 0, 1, a1), (jgt, 0, 15, b1),                 # 6-7 a1 <= nr <= b1 -> deny (23)
           (jge, 0, 1, a2), (jgt, 0, 13, b2),                 # 8-9 a2 <= nr <= b2 -> deny (23)
           (jeq, 2, 0, _SYS_SOCKET),                          # 10 socket -> 13
           (jeq, 3, 0, _SYS_SOCKETPAIR),                      # 11 socketpair -> 15
           (jeq, 7, 9, _SYS_PRLIMIT64),                       # 12 prlimit64 -> 20, else allow (22)
           (ld, 0, 0, 16), (jeq, 8, 7, _AF_UNIX),             # 13-14 socket: AF_UNIX -> deny (23), else allow (22)
           (ld, 0, 0, 16), (jeq, 0, 5, _AF_UNIX),             # 15-16 socketpair: not AF_UNIX -> allow (22)
           (ld, 0, 0, 24), (and_, 0, 0, _SOCK_TYPE_MASK),     # 17-18 the type, without SOCK_NONBLOCK/SOCK_CLOEXEC
           (jeq, 2, 3, _SOCK_STREAM),                         # 19 SOCK_STREAM -> allow (22), else deny (23)
           (ld, 0, 0, 16), (jeq, 0, 1, 0),                    # 20-21 prlimit64: pid (an int: the low word) 0 -> allow
           (ret, 0, 0, _RET_ALLOW), (ret, 0, 0, _RET_EPERM)]  # 22 allow, 23 deny
    buf = ctypes.create_string_buffer(b"".join(struct.pack("=HBBI", *i) for i in ins))
    return _SockFprog(len(ins), ctypes.cast(buf, ctypes.c_void_p)), buf
_SIOCSIFFLAGS, _IFF_UP_LOOPBACK_RUNNING = 0x8914, 0x1 | 0x8 | 0x40

_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


class SandboxError(Exception):
    pass


def _sys(nr: int, *args) -> int:
    r = _libc.syscall(ctypes.c_long(nr), *args)
    if r < 0:
        raise SandboxError(f"syscall {nr}: errno {ctypes.get_errno()}")
    return r


def landlock_abi() -> int:
    try:
        return _sys(_SYS_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint32(_CREATE_VERSION))
    except SandboxError:
        return 0


def build_ruleset(ro: list[str], rw: list[str], dev: list[str]) -> int:
    """A Landlock ruleset fd: read `ro`, read+write `rw` and `dev`, scoped signals and abstract sockets. TCP is not
    handled here: the network namespace (only its own loopback) is the network boundary."""
    if landlock_abi() < MIN_ABI:
        raise SandboxError("landlock unavailable")
    attr = ctypes.create_string_buffer(struct.pack("=QQQ", FS_ALL, 0, SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL))
    fd = _sys(_SYS_CREATE, attr, ctypes.c_size_t(len(attr.raw)), ctypes.c_uint32(0))
    try:
        for paths, rights in ((ro, FS_RO), (rw, FS_ALL), (dev, FS_READ | FS_WRITE | FS_IOCTL_DEV)):
            for p in paths:
                try:
                    pfd = os.open(p, os.O_PATH | os.O_CLOEXEC)
                except FileNotFoundError:
                    continue
                try:
                    r = rights if stat.S_ISDIR(os.fstat(pfd).st_mode) else rights & FS_FILE
                    rule = ctypes.create_string_buffer(struct.pack("=Qi", r, pfd))
                    _sys(_SYS_ADD, ctypes.c_int(fd), ctypes.c_int(_RULE_PATH), rule, ctypes.c_uint32(0))
                finally:
                    os.close(pfd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _enter(fd: int):
    """For preexec_fn: the child takes a user+network namespace (loopback only), then enters the Landlock ruleset."""
    uid, gid = os.getuid(), os.getgid()
    prog, keep = _seccomp_prog()

    def go():
        _ = keep
        try:
            if _libc.unshare(_CLONE_NEWUSER | _CLONE_NEWNET) != 0:
                os._exit(125)
            for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
                with open(f"/proc/self/{name}", "w", encoding="utf-8") as fh:
                    fh.write(text)
            with socket.socket() as s:
                fcntl.ioctl(s, _SIOCSIFFLAGS, struct.pack("16sH22x", b"lo", _IFF_UP_LOOPBACK_RUNNING))
            if _libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
                os._exit(125)
            if _libc.syscall(ctypes.c_long(_SYS_RESTRICT), ctypes.c_int(fd), ctypes.c_uint32(0)) != 0:
                os._exit(125)
            if _libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(prog), 0, 0) != 0:
                os._exit(125)
        except BaseException:
            os._exit(125)
    return go


def sandbox_ok(ruleset: int) -> bool:
    """Whether a child can enter the sandbox here (Landlock, plus user and network namespaces)."""
    try:
        return subprocess.run([sys.executable, "-I", "-c", "import socket\ntry:\n socket.socket(socket.AF_UNIX)\n"
                               "except PermissionError:\n raise SystemExit(0)\nraise SystemExit(1)"], env={}, stdin=subprocess.DEVNULL, close_fds=True,
                              preexec_fn=_enter(ruleset), timeout=60).returncode == 0   # the fd is O_CLOEXEC
    except (OSError, subprocess.SubprocessError):
        return False


def sandbox_available() -> bool:
    """For tests: the whole sandbox works on this host."""
    try:
        fd = build_ruleset(ro=[*SYSTEM_RO, sys.prefix, sys.base_prefix,
                               os.path.dirname(os.path.realpath(sys.executable))], rw=[], dev=[])
    except (SandboxError, OSError):
        return False
    try:
        return sandbox_ok(fd)
    finally:
        os.close(fd)


def agent_env(home: str, tmp: str, bin_dir: str, base_url: str, fin: str, fout: str, py_bin: str = "") -> dict[str, str]:
    """The agent's whole environment. Nothing is inherited. py_bin (the pinned pytest venv's bin) goes first."""
    return {
        "HOME": home, "TMPDIR": tmp, "LANG": "C.UTF-8", "CI": "true",
        "PATH": f"{py_bin + ':' if py_bin else ''}{bin_dir}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_API_KEY": PLACEHOLDER_KEY,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
        # the two partners of NONESSENTIAL_TRAFFIC (floor ne_pair_floor): with GrowthBook off the CLI re-writes
        # the whole conversation to the prompt cache every turn unless the tokens reminder is off, and the
        # behaviour flags fall to their off defaults unless they are read from the disk cache
        "CLAUDE_CODE_TOTAL_TOKENS_REMINDER": "off", "CLAUDE_CODE_GB_DISK_CACHE_WHEN_TELEMETRY_OFF": "1",
        "FACTORY_IN": fin, "FACTORY_OUT": fout,
    }


# ---------------------------------------------------------------- the forwarders
def _pump(a: socket.socket, b: socket.socket) -> None:
    def one(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s, how in ((dst, socket.SHUT_WR), (src, socket.SHUT_RD)):
                try:
                    s.shutdown(how)
                except OSError:
                    pass
    t = threading.Thread(target=one, args=(b, a), daemon=True)
    t.start()
    one(a, b)
    t.join()
    a.close()
    b.close()


def _serve(listener: socket.socket, connect) -> None:
    """Accept forever; each connection is pumped to connect() in its own thread."""
    def handle(c):
        try:
            up = connect()
        except OSError:
            c.close()
            return
        _pump(c, up)
    while True:
        try:
            c, _ = listener.accept()
        except OSError:
            return
        threading.Thread(target=handle, args=(c,), daemon=True).start()


def gate_conn(host: str, port: int) -> socket.socket:
    """A connection to the gate: a deadline for connecting only, then blocking (a model may think for minutes)."""
    up = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S)
    up.settimeout(None)
    return up


def relay_out(host: str, port: int) -> tuple[socket.socket, socket.socket]:
    """Outside: (ours, theirs), a socketpair. Each byte read on ours is a request for one connection to the gate
    (host, port) and nowhere else; the answer is one end of a fresh socketpair, sent back as an fd (SCM_RIGHTS).
    At most RELAY_MAX_CONNS connections are open at once: a request past that waits for one to close, so the
    sandbox cannot make this side hold unbounded threads or fds."""
    ctl, peer = socket.socketpair()
    slots = threading.BoundedSemaphore(RELAY_MAX_CONNS)

    def up(a):
        try:
            try:
                g = gate_conn(host, port)
            except OSError:
                a.close()
                return
            _pump(a, g)
        finally:
            slots.release()

    def serve():
        while True:
            try:
                if not ctl.recv(1):
                    return
            except OSError:
                return
            slots.acquire()
            try:
                a, b = socket.socketpair()
            except OSError:
                slots.release()
                return
            try:
                socket.send_fds(ctl, [b"x"], [b.fileno()])
            except OSError:
                a.close()
                slots.release()
                return
            finally:
                b.close()
            threading.Thread(target=up, args=(a,), daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    return ctl, peer


def inside(ctl_fd: int, port: int, argv: list[str]) -> int:
    """Inside the namespace: 127.0.0.1:port -> a connection asked for on ctl_fd; then run argv, return its code."""
    ctl, lock = socket.socket(fileno=ctl_fd), threading.Lock()
    lst = socket.socket()
    lst.bind(("127.0.0.1", port))
    lst.listen(16)

    def connect():
        with lock:
            ctl.sendall(b"x")
            _, fds, _, _ = socket.recv_fds(ctl, 1, 1)
        if not fds:
            raise OSError("relay closed")
        return socket.socket(fileno=fds[0])
    threading.Thread(target=_serve, args=(lst, connect), daemon=True).start()
    return subprocess.call(argv, stdin=subprocess.DEVNULL)   # close_fds: the agent never holds ctl


# ---------------------------------------------------------------- reading what the agent left
def _read_regular(name: str, dir_fd: int, limit: int) -> bytes | None:
    """At most limit+1 bytes of a regular file in dir_fd, never through a symlink and never blocking on a fifo."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, left = [], limit + 1
        while left > 0:
            b = os.read(fd, min(left, 1 << 20))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def accept(dir_fd: int) -> dict | None:
    """The agent's result as {outcome, question, summary} when it is `success` or `blocked` + question, else None."""
    raw = _read_regular("result.json", dir_fd, 256 * 1024)
    if raw is None or len(raw) > 256 * 1024:
        return None
    try:
        d = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(d, dict):
        return None
    outcome, question, summary = d.get("outcome"), d.get("question", ""), d.get("summary", "")
    if not isinstance(question, str) or not isinstance(summary, str):
        return None
    if outcome == "success" or (outcome == "blocked" and question.strip()):
        return {"outcome": outcome, "question": question.strip()[:QUESTION_MAX] if outcome == "blocked" else "",
                "summary": summary.strip()[:SUMMARY_MAX]}
    return None


def stage(dir_fd: int, art: str, wrote: list[str] | None = None) -> None:
    """Copy the regular files at the top of dir_fd to art: no symlink, no fifo, no subdir, capped in count and size.
    The files the worker prompt names (STAGE_FIRST) take their slots before the rest.
    Each file this call creates is appended to `wrote` before the write, so a caller can undo exactly it; a file
    already in art is overwritten and not listed."""
    os.makedirs(art, exist_ok=True)
    try:
        names = sorted(os.listdir(dir_fd), key=lambda n: (n not in STAGE_FIRST, n))
    except OSError:
        return
    n = 0
    for name in names:
        if n >= ART_MAX_FILES or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name):
            continue
        data = _read_regular(name, dir_fd, ART_MAX_BYTES)
        if data is None:
            continue
        path = os.path.join(art, name)
        try:
            fh = open(path, "xb")       # created by this call: the rollback may delete it
        except FileExistsError:
            fh = open(path, "wb")       # already in art: overwritten, never deleted
        else:
            if wrote is not None:
                wrote.append(path)
        with fh:
            fh.write(data[:ART_MAX_BYTES])
        n += 1


def stage_or_reclaim(dir_fd: int, art: str) -> str:
    """stage(), and on a write failure (a full disk) delete what it staged so the result and collect have the room
    they had before staging. A staging failure must not fail the step: the handoff bundle is already in place and
    collect imports it. Returns "" or the failure note for the result's summary."""
    existed, wrote = os.path.isdir(art), []
    try:
        stage(dir_fd, art, wrote)
    except OSError as exc:
        for path in wrote:   # only what this attempt wrote: files already in art stay
            with contextlib.suppress(OSError):
                os.unlink(path)
        if not existed:
            with contextlib.suppress(OSError):
                os.rmdir(art)
        note = f"staging the agent's files failed ({errno.errorcode.get(exc.errno or 0, 'OSError')})"
        print(f"::warning::agent: {note}; the staged files were deleted, the handoff stands")
        return note
    return ""


# ---------------------------------------------------------------- processes
def _descendants(root: int) -> list[int]:
    kids: dict[int, list[int]] = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat", "rb") as fh:   # bytes: the process name may be anything
                ppid = int(fh.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        kids.setdefault(ppid, []).append(int(d))
    out, todo = [], [root]
    while todo:
        for c in kids.get(todo.pop(), []):
            out.append(c)
            todo.append(c)
    return out


def _reap() -> None:
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def sweep(limit_s: float = 30.0) -> bool:
    """SIGKILL every descendant (orphans included: this process is their subreaper) until none is left."""
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        live = _descendants(os.getpid())
        if not live:
            return True
        for pid in live:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.05)
        _reap()
    return not _descendants(os.getpid())


def _subreaper() -> bool:
    return _libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0


def run(argv: list[str], env: dict[str, str], cwd: str, wall: float, log_path: str, ruleset: int,
        fds: tuple[int, ...] = ()) -> str:
    """Run argv sandboxed in its own session; 'exited' or 'killed' (the wall limit hit), or 'unswept' when a
    descendant outlived the sweep (then nothing it wrote may be read). The ruleset fd is entered in preexec_fn and
    never crosses exec (O_CLOEXEC, not in pass_fds), so no sandboxed process holds it."""
    with open(log_path, "wb") as log:
        p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, close_fds=True, pass_fds=fds, preexec_fn=_enter(ruleset))
        try:
            p.wait(timeout=wall)
            how = "exited"
        except subprocess.TimeoutExpired:
            how = "killed"
            try:
                os.killpg(p.pid, signal.SIGTERM)    # the session leader's pid is the group id
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + GRACE_S
            while time.monotonic() < deadline and _descendants(os.getpid()):
                p.poll()
                _reap()
                time.sleep(0.2)
        if not sweep():
            return "unswept"
        p.wait()
        return how


def handoff(workdir: str, scratch: str, dest: str, env: dict[str, str], policy: dict) -> str:
    """A bundle of the work tree's HEAD, made by git inside the sandbox, copied (never through a symlink) to dest
    through a temporary file renamed into place, so a failed copy leaves no partial bundle.
    The sandbox is a fresh ruleset built from `policy` (build_ruleset's arguments), never the agent's. Returns
    'unswept' when a bundle descendant outlived the sweep (it could still be writing the out dir), else ''."""
    part = dest + ".part"
    for f in (dest, part):
        if os.path.lexists(f):
            os.unlink(f)
    try:
        ruleset = build_ruleset(**policy)
    except (SandboxError, OSError):
        return ""
    d = tempfile.mkdtemp(prefix="handoff-", dir=scratch)   # made after the sweep: no agent process is left
    dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if run(["git", "-C", workdir, "bundle", "create", "-q", os.path.join(d, "h.bundle"), "HEAD"], env, workdir,
               BUNDLE_WALL_S, os.devnull, ruleset) == "unswept":
            return "unswept"
        try:
            src = os.open("h.bundle", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
        except OSError:
            return ""
        with os.fdopen(src, "rb") as fin:
            if not stat.S_ISREG(os.fstat(fin.fileno()).st_mode) or os.fstat(fin.fileno()).st_size > HANDOFF_MAX_BYTES:
                return ""
            try:
                with open(part, "xb") as fout:
                    shutil.copyfileobj(fin, fout)
                os.replace(part, dest)
            except BaseException:
                if os.path.lexists(part):
                    os.unlink(part)
                raise
        return ""
    finally:
        os.close(dfd)
        os.close(ruleset)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if os.getuid() == 0 or os.geteuid() == 0:   # the sandbox is built for an unprivileged runner uid
        print("::error::agent: started as root; the agent did not start (crash)")
        return 0
    if argv[:1] == ["--inside"]:                # the forwarder in the namespace: --inside CTL_FD PORT -- argv...
        return inside(int(argv[1]), int(argv[2]), argv[4:])
    ap = argparse.ArgumentParser()
    ap.add_argument("--claude", required=True)
    ap.add_argument("--system", required=True, help="file appended to the agent's system prompt")
    ap.add_argument("--in", dest="fin", required=True)
    ap.add_argument("--out", dest="fout", required=True)
    ap.add_argument("--art", required=True, help="dir the job uploads: regular files copied from --out")
    ap.add_argument("--handoff", required=True, help="where the bundle of the agent's HEAD goes")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--effort", required=True)
    ap.add_argument("--wall", type=float, required=True)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--scratch", required=True, help="dir for the agent's HOME and TMPDIR")
    ap.add_argument("--ro", action="append", default=[], help="another read-only path (tests: the interpreter)")
    ap.add_argument("--pyenv", default="", help="the job's pytest venv: read-only, its bin first on the agent's PATH")
    a = ap.parse_args(argv)
    home, tmp = os.path.join(a.scratch, "home"), os.path.join(a.scratch, "tmp")
    for d in (home, tmp, a.fout):
        os.makedirs(d, exist_ok=True)
    out_fd = os.open(a.fout, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)   # pinned before launch
    try:
        os.unlink("result.json", dir_fd=out_fd)
    except FileNotFoundError:
        pass
    url = urllib.parse.urlsplit(a.base_url)
    port = url.port or 80
    bin_dir = os.path.dirname(os.path.abspath(a.claude))
    me = os.path.abspath(__file__)
    pyenv = [os.path.abspath(a.pyenv)] if a.pyenv else []
    policy = dict(ro=[*SYSTEM_RO, bin_dir, me, a.system, a.fin, *pyenv, *a.ro], rw=[a.workdir, a.fout, a.scratch],
                  dev=list(DEVICES_RW))
    try:
        ruleset = build_ruleset(**policy)
    except (SandboxError, OSError):
        ruleset = None
    if ruleset is None or not sandbox_ok(ruleset):
        if ruleset is not None:
            os.close(ruleset)
        print("::error::agent: the sandbox (Landlock ABI 6+, user and network namespaces) is unavailable; "
              "the agent did not start (crash)")
        return 0
    if not _subreaper():
        os.close(ruleset)
        print("::error::agent: could not make this process the agent's subreaper; the agent did not start (crash)")
        return 0
    ctl, peer = relay_out(url.hostname, port)
    inner = urllib.parse.urlunsplit((url.scheme, f"127.0.0.1:{port}", url.path, "", ""))
    env = agent_env(home, tmp, bin_dir, inner, a.fin, a.fout, os.path.join(pyenv[0], "bin") if pyenv else "")
    cmd = [sys.executable, "-I", me, "--inside", str(peer.fileno()), str(port), "--",
           a.claude, "--bare", "-p", PROMPT, "--model", a.model, "--effort", a.effort,
           "--permission-mode", "bypassPermissions", "--append-system-prompt-file", a.system,
           "--output-format", "stream-json", "--verbose"]
    try:
        how = run(cmd, env, a.workdir, a.wall, os.path.join(a.fout, "transcript.jsonl"), ruleset, (peer.fileno(),))
        if how != "unswept" and handoff(a.workdir, a.scratch, a.handoff, env, policy) == "unswept":
            how = "unswept"
    except (OSError, subprocess.SubprocessError):
        print("::error::agent: could not start the agent (crash)")
        return 0
    finally:
        ctl.close()
        peer.close()
        os.close(ruleset)
    if how == "unswept":
        print("::error::agent: an agent process outlived the sweep; nothing handed off or staged (crash)")
        return 0
    staged = stage_or_reclaim(out_fd, a.art)
    if how == "killed":
        print("::error::agent: wall limit reached, every agent process killed; no result (crash)")
        return 0
    got = accept(out_fd)
    if got is None:
        print("::error::agent: no valid result (success, or blocked with a question); crash")
        return 0
    if staged:
        note = f" [{staged}]"
        got["summary"] = got["summary"][:SUMMARY_MAX - len(note)] + note
    with open(os.environ["RESULT"], "w", encoding="utf-8") as fh:
        json.dump({"job_id": f"{os.environ['ISSUE']}#{os.environ['ATTEMPT']}", "pr_number": None, "head_sha": "",
                   **got}, fh)
    print(f"agent: result accepted: {got['outcome']}")   # a constant of two values
    return 0


if __name__ == "__main__":
    sys.exit(main())
