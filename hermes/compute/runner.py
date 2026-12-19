"""One calculation per Linux process. Lock down before interpreting model code.

The syscall allowlist is the boundary, not the restricted Python import list.
In particular there is no path-based I/O, networking, process creation,
exec, or interaction with other processes after lockdown. The only inherited
descriptors are the request, bounded response pipe, and /dev/null for stderr.
"""

from __future__ import annotations

import builtins
import ctypes
import errno
import importlib
import json
import os
import resource
import sys

_MODULES = (
    "math", "statistics", "decimal", "fractions", "collections", "itertools",
    "functools", "operator", "bisect", "heapq", "json",
)

# CPython's anonymous memory, signals/futex, clock, response stream and exit.
# No open/openat, socket, exec/fork/clone, ptrace, ioctl, or io_uring families.
_SYSCALLS = (
    "brk", "mmap", "munmap", "mremap", "mprotect", "madvise",
    "rt_sigaction", "rt_sigprocmask", "rt_sigreturn", "sigaltstack",
    "clock_gettime", "futex", "write", "writev", "close", "exit", "exit_group",
)


def _lock_down() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_AS, (96 * 1024**2, 96 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.restype = None

    # libseccomp enables no_new_privs on load; Docker also sets it at startup.
    action_errno = 0x00050000 | errno.EPERM
    action_allow = 0x7FFF0000
    policy = seccomp.seccomp_init(action_errno)
    if not policy:
        raise RuntimeError("Could not allocate seccomp policy")
    try:
        for name in _SYSCALLS:
            number = seccomp.seccomp_syscall_resolve_name(name.encode("ascii"))
            if number < 0 or seccomp.seccomp_rule_add(policy, action_allow, number, 0) != 0:
                raise RuntimeError(f"Could not add seccomp rule: {name}")
        if seccomp.seccomp_load(policy) != 0:
            raise RuntimeError("Could not enforce seccomp policy")
    finally:
        seccomp.seccomp_release(policy)


def _run(request: dict) -> dict:
    try:
        modules = {name: importlib.import_module(name) for name in _MODULES}
        _lock_down()
    except (OSError, RuntimeError, ValueError):
        return {"status": "error", "reason": "Compute isolation could not be enforced."}

    def import_math(name, globals=None, locals=None, fromlist=(), level=0):
        if level or name not in modules:
            raise ImportError("Only the compute math modules are available.")
        return modules[name]

    scope = {
        "__builtins__": {**vars(builtins), "__import__": import_math},
        "inputs": request["inputs"],
    }
    try:
        exec(compile(request["code"], "<compute>", "exec"), scope)
    except Exception as exc:
        return {"status": "error", "reason": f"Python calculation failed: {type(exc).__name__}"}
    if "result" not in scope:
        return {"status": "error", "reason": "Assign a JSON value to result; print is ignored."}
    return {"status": "ok", "result": scope["result"]}


def main() -> None:
    # The trusted supervisor has already validated and bounded the request.
    request = json.load(sys.stdin.buffer)
    os.close(0)
    out = sys.stdout.buffer
    sys.stdout = sys.stderr  # print is not the result channel.
    reply = _run(request)
    try:
        encoded = json.dumps(reply, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        encoded = '{"status":"error","reason":"result must be a finite JSON value."}'
    out.write(encoded.encode("ascii"))
    out.flush()


if __name__ == "__main__":
    main()
