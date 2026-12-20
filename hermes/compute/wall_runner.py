"""One trusted wall calculation per Linux process under the same lockdown.

The supervisor validates the closed request before spawning this worker.
Model code is never passed here; the worker only runs wall.py operations.
Lockdown is applied before evaluating any operation, using the same syscall
allowlist and resource limits as runner.py.
"""

from __future__ import annotations

import ctypes
import errno
import importlib.util
import json
import os
import resource
import sys
from pathlib import Path

_OPERATIONS_PATH = Path(__file__).with_name("wall.py")

# CPython's anonymous memory, signals/futex, clock, response stream and exit.
# No open/openat, socket, exec/fork/clone, ptrace, ioctl, or io_uring families.
_SYSCALLS = (
    "brk", "mmap", "munmap", "mremap", "mprotect", "madvise",
    "rt_sigaction", "rt_sigprocmask", "rt_sigreturn", "sigaltstack",
    "clock_gettime", "futex", "write", "writev", "close", "exit", "exit_group",
)


def _load_wall_module():
    spec = importlib.util.spec_from_file_location("compute_wall", _OPERATIONS_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load wall operations")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
        wall = _load_wall_module()
        _lock_down()
    except (OSError, RuntimeError, ValueError):
        return {"status": "error", "reason": "Wall isolation could not be enforced."}
    return wall.analyze(request)


def main() -> None:
    request = json.load(sys.stdin.buffer)
    os.close(0)
    out = sys.stdout.buffer
    sys.stdout = sys.stderr
    reply = _run(request)
    try:
        encoded = json.dumps(reply, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        encoded = '{"status":"error","reason":"wall result must be finite JSON."}'
    out.write(encoded.encode("ascii"))
    out.flush()


if __name__ == "__main__":
    main()
